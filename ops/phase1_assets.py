"""Check the external inputs needed by an offline, production writer."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import errno
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

_ASSET_READ_CHUNK = 1024 * 1024
_ASSET_BATCH_SIZE = 256
_PARALLEL_FILE_THRESHOLD = 32
_RACY_FILE_WINDOW_NS = 2_000_000_000
_PROOF_IMPORT_PREFIX = 'control-plane/proofs/'
_CONJECTURE_PREFIX = 'control-plane/proofs/lean/Conjectures/'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _dep_overlay_module():
    if __package__:
        from deploy.web import dep_overlay
        return dep_overlay
    from web import dep_overlay
    return dep_overlay


def _stat_identity(item):
    return (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)


class _DirChecker:
    """Verify root and every unique intermediate parent directory is a real directory."""

    def __init__(self, root: Path):
        self.root = root
        self._verified = set()

    def verify_path(self, relative: str) -> Path:
        # Manifest components were validated before indexing. Keep directory
        # checks on the submitting thread, after closing the source database.
        parts = relative.split('/')
        path = self.root
        if '' not in self._verified:
            _require(stat.S_ISDIR(path.lstat().st_mode), 'Unsafe asset directory')
            self._verified.add('')
        prefix = ''
        for part in parts[:-1]:
            prefix = part if not prefix else prefix + '/' + part
            path = path / part
            if prefix not in self._verified:
                _require(stat.S_ISDIR(path.lstat().st_mode), 'Unsafe asset directory')
                self._verified.add(prefix)
        return path / parts[-1]


def _regular(root, relative):
    """Reject links in *every* path component before reading a state file."""
    path = root
    for part in relative.split('/'):
        _require(part not in ('', '.', '..') and '\\' not in part and '\0' not in part,
                 'Unsafe asset path')
        _require(stat.S_ISDIR(path.lstat().st_mode), 'Unsafe asset directory')
        path = path / part
    item = path.lstat()
    _require(stat.S_ISREG(item.st_mode) and item.st_nlink == 1, 'Unsafe asset file')
    return path


def _check_catalogue(catalogue):
    supported = _dep_overlay_module().SUPPORTED_OVERLAY_VERSIONS

    revision = _regular(catalogue, 'revision').read_text(encoding='ascii').strip()
    imports = _regular(catalogue, 'verified-imports.json').read_bytes()
    base = _regular(catalogue, 'proof-base-revision').read_text(encoding='ascii').strip()
    _require(base == hashlib.sha256(imports).hexdigest()[:16], 'Proof baseline revision mismatch')
    modules = json.loads(imports)
    _require(isinstance(modules, dict) and all(
        k and isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v) for k, v in modules.items()
    ), 'Invalid verified-imports.json')
    del imports, modules
    openings = json.loads(_regular(catalogue, 'openings.json').read_bytes())
    _require(isinstance(openings, dict) and all(
        k and type(v) is int and v >= 0 for k, v in openings.items()
    ), 'Invalid openings.json')
    del openings
    overlay = json.loads(_regular(catalogue, 'dependency-overlay.json').read_bytes())
    _require(isinstance(overlay, dict) and type(overlay.get('version')) is int
             and overlay['version'] in supported
             and re.fullmatch('[0-9a-f]{40}', revision) and overlay.get('source_sha') == revision,
             'Invalid or mismatched dependency-overlay.json')


def _parse_manifest(prefix, manifest, entry_file, *, pending=False):
    # Only queued verification bundles may contain precompiled companions.
    suffixes = ('.lean', '.olean', '.olean.server', '.olean.private') if pending else ('.lean',)
    _require(isinstance(entry_file, str) and entry_file.endswith('.lean'), 'Invalid Lean entry file')
    records = json.loads(manifest)
    _require(isinstance(records, list) and records, 'Missing file manifest')
    files = {}
    while records:
        item = records.pop()
        _require(isinstance(item, dict), 'Invalid file manifest')
        name, size, digest = item.get('path'), item.get('bytes'), item.get('sha256')
        _require(isinstance(name, str) and name.startswith('lean/') and name.endswith(suffixes)
                 and name not in files and type(size) is int and size >= 0
                 and isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                 'Invalid file manifest entry')
        relative = prefix + '/' + name
        for part in relative.split('/'):
            _require(part not in ('', '.', '..') and '\\' not in part and '\0' not in part,
                     'Unsafe asset path')
        files[name] = (relative, size, digest)
    _require(entry_file in files, 'Entry file missing from manifest')
    if pending:
        # Mirror PlatformStore.create_submission. Never load or execute attachments.
        sources = {name for name in files if name.endswith('.lean')}
        attachments = files.keys() - sources
        if attachments:
            expected = {name[:-5] + '.olean' for name in sources}
            for base in tuple(expected):
                pair = {base + '.server', base + '.private'}
                if pair & attachments:
                    expected.update(pair)
            _require(attachments == expected, 'Invalid precompiled attachment set')
    return files


def _manifest_rows(db, sql):
    # Bound the Python rows retained by both sqlite3 and the PostgreSQL adapter.
    # The latter uses a client-side cursor, so release each result before the next query.
    with closing(db.execute(sql)) as cursor:
        while rows := cursor.fetchmany(_ASSET_BATCH_SIZE):
            yield from rows


def _index_files(targets, files, *, pending):
    for relative, size, digest in files.values():
        expected = (size, digest, pending)
        # Verified proofs and pending submissions have disjoint prefixes. Every
        # reference to a shared path must agree before one read can validate all.
        _require(targets.setdefault(relative, expected) == expected,
                 'Asset size or digest mismatch: ' + relative)


def _load_targets(db):
    """Keep one expectation per unique path. No filesystem lookups during the read transaction."""
    targets = {}
    # One scan and one snapshot. Keep bulky manifest_json and archive metadata
    # out of the result for ordinary proofs. A reserved ID alone is never enough:
    # inconsistent attribution yields a NULL manifest and fails validation.
    archive_columns = ', '.join(
        f"CASE WHEN substr(submission_id,1,13)='lib:assembly:' THEN {column} END"
        for column in (
            'submission_id', 'module',
            "CASE WHEN desk='' AND task_id='' AND decl_name='' AND ci_backend='v4' THEN manifest_json END",
            'archived_commit_sha', 'archived_pr_url', 'verified_at', 'archived_at',
        )
    )
    for row in _manifest_rows(db, f'SELECT entry_file,entry_sha256,files_json,{archive_columns} FROM verified_proofs'):
        entry, digest, manifest, sid = row[:4]
        if sid is not None:
            if __package__:
                from deploy.web.control_plane.assembly_archive import check_index_row
            else:
                from web.control_plane.assembly_archive import check_index_row
            check_index_row(*row)
            continue
        files = _parse_manifest('control-plane/proofs', manifest, entry)
        _require(files[entry][2] == digest, 'Verified proof entry digest mismatch')
        _index_files(targets, files, pending=False)

    # Either side of a pending verification can refer to a live bundle.
    # Assembly and statement jobs carry their sources in the DB itself.
    for sid, entry, manifest, count, size, digest in _manifest_rows(db, """
            WITH pending AS (
                SELECT id FROM submissions WHERE state IN ('queued','running')
                UNION
                SELECT target_id FROM jobs WHERE kind='verify' AND state IN ('queued','running')
            )
            SELECT s.id,s.entry_file,s.files_json,s.file_count,s.total_bytes,s.bundle_sha256
            FROM pending p LEFT JOIN submissions s ON s.id=p.id"""):
        _require(isinstance(sid, str) and '/' not in sid, 'Missing or invalid pending submission')
        files = _parse_manifest('control-plane/submissions/' + sid, manifest, entry, pending=True)
        # Same canonical byte stream as PlatformStore.create_submission.
        bundle = hashlib.sha256()
        for name in sorted(files):
            bundle.update(f'{name}\0{files[name][2]}\n'.encode('utf-8'))
        _require(len(files) == count and sum(f[1] for f in files.values()) == size
                 and bundle.hexdigest() == digest, 'Pending submission bundle mismatch')
        _index_files(targets, files, pending=True)
    return targets


def _verify_file(relative, path, is_pending, state_key, asset_cache, now_ns, parse_prefix, max_blob_bytes):
    item = path.lstat()
    _require(stat.S_ISREG(item.st_mode) and item.st_nlink == 1, 'Unsafe asset file')
    identity = _stat_identity(item)
    if not is_pending and asset_cache is not None:
        cached = asset_cache.get((state_key, relative))
        if cached is not None and cached[0] == identity:
            return relative, (item.st_size, cached[1]), None, None

    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError('Unsafe asset file') from exc
        raise
    try:
        fitem = os.fstat(fd)
        _require(
            stat.S_ISREG(fitem.st_mode)
            and fitem.st_nlink == 1
            and (fitem.st_dev, fitem.st_ino) == (item.st_dev, item.st_ino),
            'Unsafe asset file',
        )
        h = hashlib.sha256()
        prime_imports = (
            not is_pending
            and asset_cache is not None
            and parse_prefix is not None
            and relative.startswith(_CONJECTURE_PREFIX)
            and relative.endswith('.lean')
            and fitem.st_size <= max_blob_bytes
        )
        first_block = None
        complete = True
        total_bytes = 0
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            block = stream.read(_ASSET_READ_CHUNK)
            if prime_imports:
                first_block = block
            if block:
                total_bytes += len(block)
                h.update(block)
                while True:
                    nxt = stream.read(_ASSET_READ_CHUNK)
                    if not nxt:
                        break
                    complete = False
                    total_bytes += len(nxt)
                    h.update(nxt)
    finally:
        if fd >= 0:
            os.close(fd)

    digest = h.hexdigest()
    non_racy = (
        total_bytes == fitem.st_size
        and (now_ns - max(fitem.st_mtime_ns, fitem.st_ctime_ns)) >= _RACY_FILE_WINDOW_NS
    )
    cache_entry = (_stat_identity(fitem), digest) if (not is_pending and asset_cache is not None and non_racy) else None
    import_entry = None
    if prime_imports and non_racy:
        parsed = parse_prefix(first_block or b'', complete=complete)
        if parsed is not None:
            import_entry = (relative[len(_PROOF_IMPORT_PREFIX):], fitem, parsed)
    return relative, (total_bytes, digest), cache_entry, import_entry


def validate_assets(env: str, state: Path, work: Path, catalogue: Path, *, asset_cache=None):
    """Called under the writer lock, before starting jobs or opening the site."""
    if env == 'local':
        # Offline database-only rehearsals deliberately omit real proof blobs.
        return
    _require(env in ('production', 'staging'), 'Unknown writer environment')
    _check_catalogue(catalogue)
    core = _regular(work, 'goldbach.sqlite3')
    # A previously active pair may have committed rows in WAL. immutable=1
    # would silently ignore them. Never create, checkpoint or replay a data DB.
    if __package__:
        from deploy.web.core_postgres import connect
    else:
        from web.core_postgres import connect
    pg = connect(core, read_only=True)
    with closing(pg or sqlite3.connect(core.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        targets = _load_targets(db)

    dep_overlay = _dep_overlay_module() if asset_cache is not None else None
    parse_prefix = dep_overlay.parse_lean_imports_bytes_prefix if dep_overlay is not None else None
    max_blob_bytes = dep_overlay.MAX_BLOB_BYTES if dep_overlay is not None else 0
    state_key = str(state.resolve()) if asset_cache is not None else ''
    now_ns = time.time_ns()
    dir_checker = _DirChecker(state)

    def _run_one(item):
        relative, path, (size, digest, pending) = item
        _, measured, cache_entry, import_entry = _verify_file(
            relative, path, pending, state_key, asset_cache, now_ns, parse_prefix, max_blob_bytes
        )
        _require(measured == (size, digest), 'Asset size or digest mismatch: ' + relative)
        return relative, cache_entry, import_entry

    # Python 3.13 Executor.map submits the entire iterable eagerly. Bound both
    # the Path objects and futures, and consume each batch before submitting more.
    workers = min(8, max(2, os.cpu_count() or 4))
    parallel = len(targets) >= _PARALLEL_FILE_THRESHOLD
    items = ((rel, dir_checker.verify_path(rel), expected) for rel, expected in targets.items())
    new_cache_entries = {}
    import_entries = []
    with ThreadPoolExecutor(max_workers=workers) if parallel else nullcontext() as pool:
        run = pool.map if pool is not None else map
        while batch := list(islice(items, _ASSET_BATCH_SIZE)):
            for relative, cache_entry, import_entry in run(_run_one, batch):
                if cache_entry is not None:
                    new_cache_entries[(state_key, relative)] = cache_entry
                if import_entry is not None:
                    import_entries.append(import_entry)

    # Publish only after every manifest and every file has passed.
    del targets, dir_checker
    if asset_cache is not None:
        asset_cache.update(new_cache_entries)
    del new_cache_entries
    if dep_overlay is not None and import_entries:
        dep_overlay.cache_runtime_proof_imports_batch(state / 'control-plane/proofs', import_entries, now_ns=now_ns)
