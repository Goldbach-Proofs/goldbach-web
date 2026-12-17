"""Check the external inputs needed by an offline, production writer."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat


def _require(condition, message):
    if not condition:
        raise ValueError(message)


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
    if __package__:
        from deploy.web.dep_overlay import SUPPORTED_OVERLAY_VERSIONS
    else:
        from web.dep_overlay import SUPPORTED_OVERLAY_VERSIONS

    revision = _regular(catalogue, 'revision').read_text(encoding='ascii').strip()
    imports = _regular(catalogue, 'verified-imports.json').read_bytes()
    base = _regular(catalogue, 'proof-base-revision').read_text(encoding='ascii').strip()
    _require(base == hashlib.sha256(imports).hexdigest()[:16], 'Proof baseline revision mismatch')
    modules = json.loads(imports)
    _require(isinstance(modules, dict) and all(
        k and isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v) for k, v in modules.items()
    ), 'Invalid verified-imports.json')
    openings = json.loads(_regular(catalogue, 'openings.json').read_bytes())
    _require(isinstance(openings, dict) and all(
        k and type(v) is int and v >= 0 for k, v in openings.items()
    ), 'Invalid openings.json')
    overlay = json.loads(_regular(catalogue, 'dependency-overlay.json').read_bytes())
    _require(isinstance(overlay, dict) and type(overlay.get('version')) is int
             and overlay['version'] in SUPPORTED_OVERLAY_VERSIONS
             and re.fullmatch('[0-9a-f]{40}', revision) and overlay.get('source_sha') == revision,
             'Invalid or mismatched dependency-overlay.json')


def _check_files(state, prefix, manifest, entry_file, checked, *, pending=False):
    # Only queued verification bundles may contain precompiled companions.
    suffixes = ('.lean', '.olean', '.olean.server', '.olean.private') if pending else ('.lean',)
    _require(isinstance(entry_file, str) and entry_file.endswith('.lean'), 'Invalid Lean entry file')
    records = json.loads(manifest)
    _require(isinstance(records, list) and records, 'Missing file manifest')
    files = {}
    for item in records:
        _require(isinstance(item, dict), 'Invalid file manifest')
        name, size, digest = item.get('path'), item.get('bytes'), item.get('sha256')
        _require(isinstance(name, str) and name.startswith('lean/') and name.endswith(suffixes)
                 and name not in files and type(size) is int and size >= 0
                 and isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest),
                 'Invalid file manifest entry')
        relative = prefix + '/' + name
        # Each verified helper also has a row of its own. Read each file only once.
        if relative not in checked:
            path = _regular(state, relative)
            h = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    h.update(block)
            checked[relative] = (path.stat().st_size, h.hexdigest())
        _require(checked[relative] == (size, digest), 'Asset size or digest mismatch: ' + relative)
        files[name] = (size, digest)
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


def validate_assets(env: str, state: Path, work: Path, catalogue: Path):
    """Called under the writer lock, before starting jobs or opening the site."""
    if env == 'local':
        # Offline database-only rehearsals deliberately omit real proof blobs.
        return
    _require(env in ('production', 'staging'), 'Unknown writer environment')
    _check_catalogue(catalogue)
    core = _regular(work, 'goldbach.sqlite3')
    # A previously active pair may have committed rows in WAL. immutable=1
    # would silently ignore them. Never create, checkpoint or replay a data DB.
    checked = {}
    if __package__:
        from deploy.web.core_postgres import connect
    else:
        from web.core_postgres import connect
    pg = connect(core, read_only=True)
    with closing(pg or sqlite3.connect(core.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        for entry, digest, manifest in db.execute(
                'SELECT entry_file,entry_sha256,files_json FROM verified_proofs'):
            files = _check_files(state, 'control-plane/proofs', manifest, entry, checked)
            _require(files[entry][1] == digest, 'Verified proof entry digest mismatch')
        # Either side of a pending verification can refer to a live bundle.
        # Assembly and statement jobs carry their sources in the DB itself.
        for sid, entry, manifest, count, size, digest in db.execute("""
                WITH pending AS (
                    SELECT id FROM submissions WHERE state IN ('queued','running')
                    UNION
                    SELECT target_id FROM jobs WHERE kind='verify' AND state IN ('queued','running')
                )
                SELECT s.id,s.entry_file,s.files_json,s.file_count,s.total_bytes,s.bundle_sha256
                FROM pending p LEFT JOIN submissions s ON s.id=p.id"""):
            _require(isinstance(sid, str) and '/' not in sid, 'Missing or invalid pending submission')
            files = _check_files(state, 'control-plane/submissions/' + sid, manifest, entry, checked, pending=True)
            # Same canonical byte stream as PlatformStore.create_submission.
            bundle = hashlib.sha256()
            for name in sorted(files):
                bundle.update(f'{name}\0{files[name][1]}\n'.encode('utf-8'))
            _require(len(files) == count and sum(f[0] for f in files.values()) == size
                     and bundle.hexdigest() == digest, 'Pending submission bundle mismatch')
