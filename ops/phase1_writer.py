"""Durable, single-writer binding for the verified phase-one working set."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import tempfile
import sys
import threading
import time


@contextmanager
def timed(stage):
    """Record each release phase without including paths, request data or credentials."""
    started = time.monotonic()
    ok = False
    try:
        yield
        ok = True
    finally:
        print(json.dumps(dict(event='writer_handoff', stage=stage, ok=ok,
                              elapsed_ms=round((time.monotonic() - started) * 1000, 1))),
              file=sys.stderr, flush=True)


def atomic_json(path, data):
    # Both the file and its directory must be durable before reporting success.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(json.dumps(data, sort_keys=True).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def writer_path(state, env):
    return state / f'phase1-{env}-writer.json'


def manual_hold_path(state, env):
    return state / f'phase1-{env}-maintenance.json'


def clear_manual_hold(state, env):
    path = manual_hold_path(state, env)
    if not os.path.lexists(path):
        return
    path.unlink()
    directory = os.open(state, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def pin_path(state, env):
    return state / f'phase1-{env}-origin.json'


def pin(doc):
    return dict(owner=doc['owner'], batch=doc.get('origin_batch', doc['batch']), environment=doc['environment'])


def owns_socket(path, own):
    try:
        link = os.lstat(path)
        return (stat.S_ISLNK(link.st_mode) and os.path.samestat(os.stat(path), own)
                and os.path.samestat(link, os.lstat(path)))
    except OSError:
        return False


def read_binding(path, env):
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or item.st_size > 16384:
        raise ValueError('Invalid writer binding file')
    doc = json.loads(path.read_bytes())
    if (doc['version'] != 2 or doc['environment'] != env or type(doc['enabled']) is not bool
            or not re.fullmatch('[a-f0-9]{40}', doc['owner'])
            or not re.fullmatch('[a-f0-9]{40}', doc['site_revision'])
            or not re.fullmatch('[a-f0-9]{32}', doc['batch'])):
        raise ValueError('Invalid writer binding')
    if json.loads(pin_path(path.parent, env).read_bytes()) != pin(doc):
        raise ValueError('Writer origin mismatch')
    return doc


def working_root(state, doc):
    owner = state / ('phase1-' + doc['environment'] + '-' + doc['owner'])
    root = owner / doc['batch']
    for directory in (owner, root, root / 'work', root / 'catalogue'):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError('Invalid working set directory')
    return root


def key_digest(state):
    key = state / 'ip-count.key'
    if not stat.S_ISREG(key.lstat().st_mode) or key.stat().st_size != 32:
        raise ValueError('需要状态目录下原有的 32 字节 ip-count.key')
    return hashlib.sha256(key.read_bytes()).hexdigest()


def file_identity(root, doc):
    # SQLite updates size and time on every checkpoint. Only the data files
    # may change in place. The graph, metadata and catalogue stay frozen.
    identity = []
    for name in sorted(doc['hashes']):
        if Path(name).parent not in (Path('work'), Path('catalogue')):
            raise ValueError('Invalid pinned file')
        path = root / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Invalid working set file')
        identity.append((info.st_dev, info.st_ino))
        if name not in ('work/goldbach.sqlite3', 'work/activity.sqlite3'):
            identity.append((info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return identity


def verify_binding_files(state, doc):
    """Verify the live grant and pinned files without invoking application database code."""
    root = working_root(state, doc)
    saved = json.loads((root / 'approval.json').read_bytes())
    if (saved['hashes'] != doc['hashes'] or saved['batch'] != doc['batch']
            or saved['environment'] != doc['environment'] or saved['site_revision'] != doc['owner']
            or saved['key_hash'] != doc['key_hash'] or key_digest(state) != doc['key_hash']):
        raise ValueError('Writer receipt mismatch')
    if not {'work/goldbach.sqlite3', 'work/activity.sqlite3', 'work/workspace.json',
            'work/fact-graph.sqlite', 'catalogue/revision', 'catalogue/gaps.json',
            'catalogue/history.json', 'catalogue/problems.json'} <= doc['hashes'].keys():
        raise ValueError('Incomplete approval')
    if doc['environment'] != 'local' and not {
            'catalogue/openings.json', 'catalogue/verified-imports.json',
            'catalogue/proof-base-revision', 'catalogue/dependency-overlay.json'} <= doc['hashes'].keys():
        raise ValueError('Incomplete production catalogue')
    if {f'catalogue/{p.name}' for p in (root / 'catalogue').iterdir()} != {
            name for name in doc['hashes'] if name.startswith('catalogue/')}:
        raise ValueError('存在未登记的题库文件或缺少文件')
    identity = file_identity(root, doc)
    if doc.get('data_ids') is not None and doc['data_ids'] != data_ids(root):
        raise ValueError('工作库被替换，请在新目录整组恢复，禁止单库回灌')
    if not doc['enabled']:
        verify_hold(root, doc)
    for name, expected in doc['hashes'].items():
        if name in ('work/goldbach.sqlite3', 'work/activity.sqlite3'):
            continue
        if Path(name).parent not in (Path('work'), Path('catalogue')):
            raise ValueError('Invalid pinned file')
        if digest(root / name) != expected:
            raise ValueError('Pinned file changed')
    return root, identity


_TELEMETRY_COLUMNS = frozenset({'reasoning_effort', 'token_usage', 'task_time_ms'})


def _validate_postgres_telemetry(pg, schema):
    scope = 'scope_' + schema.removeprefix('core_')
    for namespace, table in (
        (schema, 'submissions'),
        (schema, 'goldbach_leases'),
        (scope, 'goldbach_leases'),
    ):
        cols = {
            row[0]
            for row in pg.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s",
                (namespace, table),
            )
        }
        if not _TELEMETRY_COLUMNS <= cols:
            raise ValueError(f'PostgreSQL {namespace}.{table} requires the submission telemetry migration')


def validate_work(state, doc, root, *, asset_cache=None):
    if __package__:
        from deploy.web.desk.three_db_lifecycle import Lifecycle, _connect
        from .phase1_assets import validate_assets
    else:
        from web.desk.three_db_lifecycle import Lifecycle, _connect
        from phase1_assets import validate_assets
    work = root / 'work'
    lifecycle = Lifecycle(work)
    if lifecycle._workspace != json.loads((work / 'workspace.json').read_bytes())['workspace_id']:
        raise ValueError('Working pair identity mismatch')
    for file in (lifecycle.core_path, lifecycle.activity_path):
        stage = 'core_validation' if file == lifecycle.core_path else 'activity_validation'
        with timed(stage), closing(_connect(file)) as db:
            if hasattr(db, 'pg'):
                invalid = db.pg.execute("""SELECT 1 FROM pg_constraint WHERE connamespace=to_regnamespace(%s)
                    AND NOT convalidated UNION ALL SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                    WHERE c.relnamespace=to_regnamespace(%s) AND NOT i.indisvalid LIMIT 1""",
                    (db.schema, db.schema)).fetchone()
                if invalid or lifecycle._identity(db) != lifecycle._workspace:
                    raise ValueError('PostgreSQL core constraints, indexes or workspace failed validation')
                _validate_postgres_telemetry(db.pg, db.schema)
                continue
            if (db.execute('PRAGMA quick_check').fetchone()[0] != 'ok'
                    or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
                raise ValueError('Writer database integrity failure')
    with timed('assets'):
        validate_assets(doc['environment'], state, work, root / 'catalogue', asset_cache=asset_cache)


def validate_writer(state, doc, *, asset_cache=None):
    with timed('binding_files'):
        root, identity = verify_binding_files(state, doc)
    with timed('writer_validation'):
        validate_work(state, doc, root, asset_cache=asset_cache)
    if file_identity(root, doc) != identity:
        raise ValueError('Working pair replaced during validation')
    return root, identity


@contextmanager
def writer_lock(state, env, *, wait=0):
    with (state / f'phase1-{env}-writer.lock').open('a') as stream:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('写进程仍在运行，请检查在途请求和后台任务')
                time.sleep(0.1)
        yield


class Writer:
    """One process owns the site, including its requests and background jobs."""

    def __init__(self, path, doc, factory, closed, is_active, *, drain_timeout=0, asset_cache=None):
        self.is_active = is_active
        self.path = path
        self.doc = doc
        self.closed = closed
        self._condition = threading.Condition()
        self._requests = 0
        self._draining = False
        self.site = None
        self.stop = None
        self.done = threading.Event()
        self._lock = writer_lock(path.parent, doc['environment'], wait=drain_timeout)
        with timed('writer_lock_wait'):
            self._lock.__enter__()
        try:
            if not self.approved():
                raise ValueError('Writer approval changed while draining')
            self.root, self.identity = validate_writer(path.parent, doc, asset_cache=asset_cache)
            if not self.valid():
                raise ValueError('Writer approval revoked')
            with timed('application_start'):
                self.site, self.stop = factory(self.root)
            threading.Thread(target=self._watch, name='phase1-writer', daemon=True).start()
        except BaseException:
            if self.stop is not None:
                # Fail closed like _watch(): only release writer.lock if background workers stopped cleanly.
                self.stop()
                self.site = self.stop = None
            self._lock.__exit__(None, None, None)
            raise

    def approved(self):
        env = self.doc['environment']
        return (self.is_active() and not os.path.lexists(manual_hold_path(self.path.parent, env))
                and read_binding(self.path, env) == self.doc)

    def valid(self):
        try:
            return self.approved() and file_identity(self.root, self.doc) == self.identity
        except (OSError, KeyError, ValueError, TypeError):
            return False

    def _watch(self):
        # Revocation must also stop background workers when HTTP is idle.
        while self.valid():
            time.sleep(0.2)
        with timed('requests_drain'):
            with self._condition:
                self._draining = True
                self._condition.wait_for(lambda: self._requests == 0)
        with timed('background_stop'):
            self.stop()
        # The gate can keep this Writer until its replacement has fully started.
        # Drop both owners of the retired application before handing off the lock.
        self.site = self.stop = None
        self._lock.__exit__(None, None, None)
        self.done.set()

    def __call__(self, *args):
        return self._dispatch(self._serve, self.closed, *args)

    def _serve(self, *args):
        # Only take an application reference after admission. A late request may
        # still be validating its files when the watcher finishes draining.
        return self.site(*args)

    def warm_board(self):
        # Count this read as admitted work so shutdown cannot close its DB mid-build.
        self._dispatch(self._warm_board, lambda: None)

    def _warm_board(self):
        warm = getattr(self.site, 'warm_board', None)
        if warm is not None:
            with timed('board_warmup'):
                warm()

    def _dispatch(self, serve, closed, *args):
        # File checks can block. Let independent readers validate concurrently,
        # then linearize admission against the watcher's drain under the condition.
        valid = self.valid()
        with self._condition:
            accepted = not self._draining and valid
            if accepted:
                self._requests += 1
        if not accepted:
            return closed(*args)
        try:
            return serve(*args)
        finally:
            with self._condition:
                self._requests -= 1
                self._condition.notify_all()


DATA_FILES = ('goldbach.sqlite3', 'activity.sqlite3')


def digest(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('需要独立的普通文件')
    with path.open('rb') as f:
        value = hashlib.sha256()
        for block in iter(lambda: f.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def data_ids(root):
    return {name: (root / 'work' / name).lstat().st_ino for name in DATA_FILES}


def pair_hashes(root, *, checkpoint=False):
    """Seal only after revocation and drain. Never checkpoint a frozen input or backup."""
    result = {}
    for name in DATA_FILES:
        path = root / 'work' / name
        for suffix in ('', '-wal', '-shm', '-journal'):
            file = path.with_name(name + suffix)
            if os.path.lexists(file):
                info = file.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError('工作库或旁文件异常')
        if checkpoint:
            with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=5)) as db:
                if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] != 0:
                    raise ValueError('工作库仍在使用，请先排空其它写端')
        for suffix in ('-wal', '-journal'):
            log = path.with_name(name + suffix)
            if log.exists() and log.stat().st_size:
                raise ValueError('停写检查点存在未合并的数据库日志')
        result[name] = digest(path)
    work = root / 'work'
    if json.loads((work / 'workspace.json').read_bytes()).get('postgres_schema'):
        if __package__:
            from .postgres_core.workspace import generation
        else:
            from postgres_core.workspace import generation
        result['postgres'] = generation(work / 'goldbach.sqlite3')
    return result


def verify_hold(root, doc):
    if doc['enabled'] or not doc.get('held_hashes') or doc.get('sealing'):
        raise ValueError('尚未完成停写封存，请确认 hold 已成功')
    if doc['held_hashes'] != pair_hashes(root):
        raise ValueError('工作库与停写时摘要不符，禁止混用不同恢复点')


def finish_hold(state, doc):
    root = working_root(state, doc)
    if not doc.get('sealing'):
        # Repeating hold must never bless a replacement database.
        verify_hold(root, doc)
        return
    if doc.get('data_ids') is not None and doc['data_ids'] != data_ids(root):
        raise ValueError('工作库已被替换，请从配套备份恢复')
    sealed = dict(doc, enabled=False, data_ids=data_ids(root), held_hashes=pair_hashes(root, checkpoint=True))
    sealed.pop('sealing')
    atomic_json(writer_path(state, doc['environment']), sealed)


def enable(path, doc):
    """The caller keeps the exclusive writer lock until publication or revocation completes."""
    try:
        atomic_json(path, doc)
    except BaseException:
        # replace may have succeeded before directory fsync failed.
        if path.is_file() and json.loads(path.read_bytes()) == doc:
            atomic_json(path, dict(doc, enabled=False))
        raise


@contextmanager
def maintenance(state, env):
    if env not in ('production', 'staging', 'local'):
        raise ValueError('Invalid environment')
    state = Path(state).resolve(strict=True)
    with (state / f'phase1-{env}-operator.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with writer_lock(state, env):
            doc = read_binding(writer_path(state, env), env)
            if doc['enabled']:
                raise ValueError('先执行 hold 并确认所有写端已停')
            root, _ = validate_writer(state, doc)
            yield root, doc


@contextmanager
def offline_update(state, env):
    """Prepare a new held revision. Exceptions leave the previous pointer untouched."""
    if __package__:
        from .phase1_recovery import candidate
    else:
        from phase1_recovery import candidate
    state = Path(state).resolve(strict=True)
    with maintenance(state, env) as (root, doc):
        with candidate(state, root, doc) as stage:
            yield stage
