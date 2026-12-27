"""Offline approval and runtime routing for maintenance, read-only and read-write service."""
import argparse
import base64
import fcntl
from functools import lru_cache
import hashlib
import hmac
from html import escape
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sqlite3
import subprocess
import sys
import time
import uuid

if __package__:
    from . import phase1_writer as writer
    from .phase1_handoff import Handoff, ScopeGuard, snapshot_key
else:
    import phase1_writer as writer
    from phase1_handoff import Handoff, ScopeGuard, snapshot_key

OPS = Path(__file__).resolve().parent
WEB = OPS.parent / 'deploy'
CATALOGUE = ('revision', 'gaps.json', 'problems.json', 'history.json')
OPTIONAL = ('openings.json', 'verified-imports.json', 'proof-base-revision', 'dependency-overlay.json', 'ROADMAP.md')
DATABASES = ('goldbach.sqlite3', 'activity.sqlite3', 'fact-graph.sqlite', 'workspace.json')
FILES = tuple('work/' + x for x in DATABASES) + tuple('catalogue/' + x for x in CATALOGUE)
RELEASE_MANIFEST = OPS / 'compose/three-db-release.json'


def digest(path):
    with path.open('rb') as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
        return h.hexdigest()


def control(state, env, sha):
    if env not in ('production', 'staging', 'local') or not re.fullmatch('[a-f0-9]{40}', sha):
        raise ValueError('Require environment and full deployed Git SHA')
    return state / ('phase1-' + env + '-' + sha)


def release_policy(path):
    regular_file = regular(path)
    if regular_file[2] > 1024:
        raise ValueError('Oversized three-database release manifest')
    return _read_release_policy(path, regular_file)


@lru_cache(maxsize=4)
def _read_release_policy(path, file_identity):
    # Re-read a replaced manifest, without opening the file on every HTTP request.
    doc = json.loads(path.read_bytes())
    if (not isinstance(doc, dict) or set(doc) != {'action', 'data_epoch'}
            or doc['action'] not in ('reuse', 'migration')
            or type(doc['data_epoch']) is not int or doc['data_epoch'] < 1):
        raise ValueError('Invalid three-database release manifest')
    return doc


def release_serves(doc, sha, policy, *, routed):
    # The original manual grant stays intact across ordinary releases. Only a
    # Compose runner with an actual Unix socket ownership check can inherit it.
    epoch = doc.get('data_epoch', 1)
    return (doc['enabled'] and not doc.get('sealing') and type(epoch) is int
            and epoch == policy['data_epoch'] and
            (doc['site_revision'] == sha or (routed and policy['action'] == 'reuse' and bool(doc.get('data_ids')))))


def regular(path):
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1:
        raise ValueError('Expected a private regular file')
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns


def fingerprint(root):
    for folder in (root, root/'work', root/'catalogue'):
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise ValueError('Unexpected directory link')
    for name in DATABASES[:2]:
        for suffix in ('-wal', '-journal'):
            path = root/'work'/(name + suffix)
            try:
                if regular(path)[2]:
                    raise ValueError('Unexpected writes on read-only batch')
            except FileNotFoundError:
                pass
    return tuple(regular(root / name) for name in FILES)


def load_app(root, origin):
    from serve_sqlite_3db import build
    app = build(root/'work', root/'catalogue', origin)
    revision = (root/'catalogue/revision').read_text(encoding='ascii').strip()
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('Invalid catalogue revision')
    app.RELEASE_SHA = revision
    return app


def authorize(args, folder):
    """Re-run the independent checks before creating a new, immutable approval."""
    from prepare_sqlite_3db import prepare, snapshot
    from sqlite_3db.files import safe_output
    if args.action == 'open-readonly' and os.path.lexists(folder/'approved.json'):
        raise ValueError('Already open. Pause before replacing the batch.')
    marker = folder / 'approved.json'
    if os.path.lexists(marker):
        regular(marker)
    batch = uuid.uuid4().hex
    root = safe_output(folder / batch, (args.backup_root, args.merged_dir, args.catalogue))
    root.mkdir(mode=0o700)
    before = snapshot(args.merged_dir)
    names = list(CATALOGUE)
    if args.action == 'open':
        names.extend(n for n in OPTIONAL if os.path.lexists(args.catalogue/n))
        key_hash = writer.key_digest(folder.parent)
    catalog_hashes = {n:digest(args.catalogue/n) for n in names}
    for name in ('verify_sqlite_3db', 'audit_sqlite_3db_history', 'compare_sqlite_3db_results'):
        cmd = [sys.executable, '-B', str(OPS/(name+'.py')), '--backup-root', str(args.backup_root),
               '--merged-dir', str(args.merged_dir), '--report', str(root/(name+'.json'))]
        if name == 'compare_sqlite_3db_results':
            cmd.append('--with-runtime')
        if name == 'audit_sqlite_3db_history':
            cmd += ['--review', str(root/'review.json')]
        subprocess.run(cmd, check=True)
    prepared = prepare(args.merged_dir, root/'work')
    if snapshot(args.merged_dir) != before or prepared['source_sha256'] != before:
        raise ValueError('Frozen migration batch changed')
    (root/'catalogue').mkdir(mode=0o700)
    for name in names:
        src = args.catalogue / name
        if not src.is_file() or src.is_symlink():
            raise ValueError('Missing catalogue file: ' + name)
        shutil.copyfile(src, root/'catalogue'/name)
        if digest(root/'catalogue'/name) != catalog_hashes[name]:
            raise ValueError('Catalogue changed during verification')
    if args.environment != 'local' or args.action == 'open':
        graph = args.catalogue/'fact-graph.sqlite'
        if digest(graph) != before['fact-graph.sqlite']:
            raise ValueError('Catalogue graph does not match the frozen graph')
    before_read = fingerprint(root)
    app = load_app(root, 'http://127.0.0.1')
    for desk in app.DESKS.values():
        app.board_snapshot(desk)
    if before_read != fingerprint(root) or any(
            digest(args.catalogue/name) != value for name, value in catalog_hashes.items()):
        raise ValueError('Read probe changed working set')
    receipt = dict(version=1, environment=args.environment, site_revision=args.site_sha, batch=batch,
                   operation_id=args.operation_id,
                   hashes={name:digest(root/name) for name in FILES})
    if args.action == 'open':
        receipt.update(version=2, owner=args.site_sha, enabled=True, key_hash=key_hash,
                       data_epoch=release_policy(RELEASE_MANIFEST)['data_epoch'])
        receipt['hashes'].update({'catalogue/' + name: value for name, value in catalog_hashes.items()})
        receipt.update(data_ids=writer.data_ids(root), held_hashes=writer.pair_hashes(root, checkpoint=True))
        writer.atomic_json(root / 'approval.json', receipt)
        writer.validate_writer(folder.parent, receipt)
        # A missing binding must never silently re-seed an already written pair.
        marker.unlink(missing_ok=True)
        binding = writer.writer_path(folder.parent, args.environment)
        writer.atomic_json(writer.pin_path(folder.parent, args.environment), writer.pin(receipt))
        writer.atomic_json(binding, dict(receipt, enabled=False))
        writer.enable(binding, receipt)
    else:
        writer.atomic_json(root / 'approval.json', receipt)
        writer.atomic_json(folder / 'approved.json', receipt)
        print('已放行三库只读浏览，写入仍关闭。验收记录', root)


def operate(args, state, folder):
    binding = writer.writer_path(state, args.environment)
    bound = os.path.lexists(binding)
    maintenance = writer.manual_hold_path(state, args.environment)
    if args.action == 'hold' and not args.if_operation:
        # Make an explicit hold visible even when damaged data cannot be sealed.
        writer.atomic_json(maintenance, dict(environment=args.environment, site_revision=args.site_sha))
    if not bound and os.path.lexists(writer.pin_path(state, args.environment)):
        raise ValueError('可写工作集绑定已丢失，禁止重新导入，请核对原批次并恢复绑定')
    marker = folder / 'approved.json'
    if args.action == 'status':
        if os.path.lexists(maintenance):
            print('人工维护已开启，请核对 /health')
            return
        if bound:
            doc = writer.read_binding(binding, args.environment)
            if not doc['enabled']:
                print('当前批次已停写，请核对 /health')
                return
            if release_serves(doc, args.site_sha, release_policy(RELEASE_MANIFEST), routed=True):
                print('已批准三库读写，请核对 /health')
                return
        elif marker.is_file():
            print('存在只读放行记录，请核对 /health')
            return
        print('未开放服务，请核对 /health 和维护开关')
        return
    if args.action == 'hold':
        if bound:
            doc = writer.read_binding(binding, args.environment)
            # Revocation is environment-wide, including a retired release after a slot change.
            if args.if_operation and doc.get('operation_id') != args.if_operation:
                raise ValueError('放行操作号不匹配，未撤销其它操作')
            if doc['enabled']:
                doc = dict(doc, enabled=False, sealing=True)
                writer.atomic_json(binding, doc)
        if not bound and args.if_operation:
            if not marker.is_file() or json.loads(marker.read_bytes()).get('operation_id') != args.if_operation:
                raise ValueError('只读放行操作号不匹配')
        if args.if_operation:
            writer.atomic_json(maintenance, dict(environment=args.environment))
        if not bound:
            marker.unlink(missing_ok=True)
        with writer.writer_lock(state, args.environment, wait=90):
            if bound:
                writer.finish_hold(state, doc)
            print('维护中，站点写进程已退出。保留原工作库及验收档案。')
        return
    if not args.confirm_writers_stopped:
        raise ValueError('请确认旧槽和独立写入任务均已停止，并传入 --confirm-writers-stopped')
    with writer.writer_lock(state, args.environment):
        if bound:
            if args.action != 'open' or any((args.backup_root, args.merged_dir, args.catalogue)):
                raise ValueError('已有可写工作集，禁止重新导入或退回旧只读快照。用 open 恢复现有数据')
            doc = writer.read_binding(binding, args.environment)
            if doc['enabled']:
                raise ValueError('请先对原写端执行 hold')
            writer.validate_writer(state, doc)
            writer.enable(binding, dict(doc, enabled=True, site_revision=args.site_sha,
                                        data_epoch=release_policy(RELEASE_MANIFEST)['data_epoch'],
                                        operation_id=args.operation_id))
            writer.clear_manual_hold(state, args.environment)
            return
        if not args.backup_root or not args.merged_dir:
            raise ValueError('首次放行需要 --backup-root 和 --merged-dir')
        args.catalogue = args.catalogue or args.backup_root / 'content/current'
        authorize(args, folder)
        writer.clear_manual_hold(state, args.environment)


def main():
    os.umask(0o077)
    sys.path.insert(0, str(WEB))
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('status','hold','open-readonly','open'))
    p.add_argument('--state-dir', type=Path, required=True)
    p.add_argument('--environment', choices=('local','staging','production'), required=True)
    p.add_argument('--site-sha', required=True)
    p.add_argument('--backup-root', type=Path)
    p.add_argument('--merged-dir', type=Path)
    p.add_argument('--catalogue', type=Path)
    p.add_argument('--confirm-writers-stopped', action='store_true')
    p.add_argument('--operation-id', default=uuid.uuid4().hex)
    p.add_argument('--if-operation', help='仅撤销指定操作号的授权')
    args = p.parse_args()
    if (not re.fullmatch('[a-f0-9]{32}', args.operation_id)
            or (args.if_operation is not None and (args.action != 'hold' or not re.fullmatch('[a-f0-9]{32}', args.if_operation)))):
        p.error('无效的操作号')
    state = args.state_dir.resolve(strict=True)
    folder = control(state, args.environment, args.site_sha)
    if folder.is_symlink():
        p.error('Refusing control directory symlink')
    try:
        if args.action == 'status':
            operate(args, state, folder)
            return
        for source in (args.backup_root, args.merged_dir, args.catalogue):
            if source is not None:
                source = source.resolve(strict=True)
                if state.is_relative_to(source) or source.is_relative_to(state):
                    raise ValueError('State directory must be separate from protected input')
        folder.mkdir(mode=0o700, exist_ok=True)
        with (state / f'phase1-{args.environment}-operator.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            operate(args, state, folder)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        p.error(str(exc))


def _clear_runtime_proof_imports_cache():
    if __package__:
        from deploy.web.dep_overlay import clear_runtime_proof_imports_cache
    else:
        from web.dep_overlay import clear_runtime_proof_imports_cache
    clear_runtime_proof_imports_cache()


class Gate:
    def __init__(self, state, env, sha, origin, creds, active_slot, *, writer_factory=None):
        self.folder = control(state, env, sha)
        self.env, self.sha, self.creds, self.origin = env, sha, creds, origin
        self.binding = writer.writer_path(state, env)
        self.writer_factory = writer_factory
        # Both the installed and current Compose runners set this callback after
        # binding their private Unix socket. A standalone process stays SHA-bound.
        self.is_active = None
        self.writer = None
        self.handoff = None
        self._asset_cache = None
        self.slot = active_slot
        self.manifest = RELEASE_MANIFEST
        self.scratch = Path('/socket')
        self.route = Path('/routing/active.sock')
        self.hold = writer.manual_hold_path(state, env)
        self.template = (WEB/'web/maintenance.html').read_text(encoding='utf-8')
        self.maintenance = self.wrap(BaseHTTPRequestHandler, None, mode='maintenance')
        self.unavailable = self.wrap(BaseHTTPRequestHandler, None, mode='unavailable')

    def active(self):
        if self.is_active is None:
            return os.getenv('STATE_DIRECTORY') != '/state'
        return self.is_active()

    def refused_request(self, request, address, server):
        if os.path.lexists(self.hold):
            return self.maintenance(request, address, server)
        if self.writer is not None and self.is_active is not None and not self.active():
            return self.retired_request(request, address, server)
        return self.unavailable(request, address, server)

    def retired_request(self, request, address, server):
        if __package__:
            from .phase1_relay import forward
        else:
            from phase1_relay import forward
        handler = self.unavailable
        try:
            if os.path.lexists(self.hold):
                handler = self.maintenance
            else:
                doc = writer.read_binding(self.binding, self.env)
                if release_serves(doc, self.sha, release_policy(self.manifest), routed=True):
                    queued = getattr(getattr(server, 'connection', None), 'arrived_active', False)
                    # The request has not reached any HTTP handler. Forward it while
                    # draining or if the listener accepted it on the previous route.
                    if (queued or not self.writer.done.is_set()) and forward(request, self.route, self.scratch):
                        return
                    if self.writer.done.is_set():
                        handler = self.prepare_standby(doc)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            pass
        return handler(request, address, server)

    def handoff_handler(self, guard):
        pending = self.handoff
        if pending is not None and self.writer is None and self.active() and not os.path.lexists(self.hold):
            return pending.start(guard)
        return None

    def running_writer(self):
        """Read-only lookup for an already active writer, without serializing file checks."""
        current = self.writer
        if current is None or self.writer_factory is None or current.done.is_set():
            return None
        try:
            policy = release_policy(self.manifest)
            if not release_serves(current.doc, self.sha, policy, routed=self.is_active is not None):
                return None
            # valid() verifies the active socket, hold, binding, pin and file identities.
            # Writer.__call__ rechecks on entry, including after a concurrent switch.
            if current.valid() and self.writer is current and not current.done.is_set():
                pending = getattr(self, 'handoff', None)
                if pending is not None and pending.result is current:
                    return pending
                return current
        except (OSError, KeyError, ValueError, TypeError):
            pass
        return None

    def current(self):
        marker = self.folder / 'approved.json'
        try:
            if os.path.lexists(self.hold):
                return self.maintenance
            if os.path.lexists(self.binding):
                doc = writer.read_binding(self.binding, self.env)
                if not doc['enabled']:
                    # Existing stopped v2 grants predate the separate manual marker.
                    return self.maintenance if 'data_epoch' not in doc else self.unavailable
                policy = release_policy(self.manifest)
                routed = self.is_active is not None
                if self.writer_factory is None or not release_serves(doc, self.sha, policy, routed=routed):
                    return self.unavailable
                if not self.active():
                    if not routed:
                        return self.unavailable
                    if self.writer is not None:
                        return self.retired_request
                    standby = self.prepare_standby(doc)
                    if self.handoff is None:
                        self.handoff = Handoff(self, standby.transfer, standby.paths, standby.expires)
                    return standby
                if self.writer is None or self.writer.done.is_set():
                    if routed and doc['site_revision'] != self.sha:
                        # Also covers a process restarted between its private probe and the route switch.
                        self.prepare_standby(doc)
                    asset_cache = self._take_asset_cache()
                    try:
                        self.writer = writer.Writer(self.binding, doc, self.writer_factory, self.refused_request, self.active,
                                                    drain_timeout=60 if routed else 0, asset_cache=asset_cache)
                    finally:
                        self._asset_cache = None
                        _clear_runtime_proof_imports_cache()
                if self.writer.doc == doc and self.writer.valid():
                    return self.writer
                return self.refused_request
            if os.path.lexists(writer.pin_path(self.folder.parent, self.env)):
                return self.unavailable
            if self.folder.is_symlink() or regular(marker)[2] > 8192:
                return self.unavailable
            raw = marker.read_bytes()
            data = json.loads(raw)
            if (data['version'] != 1 or data['environment'] != self.env or data['site_revision'] != self.sha
                    or not re.fullmatch('[a-f0-9]{32}', data['batch'])):
                return self.unavailable
            root = self.folder / data['batch']
            return self.opened(raw, root, fingerprint(root))
        except FileNotFoundError:
            return self.unavailable
        except Exception as exc:
            print('Phase 1 approval rejected:', type(exc).__name__, file=sys.stderr)
            return self.unavailable

    def _take_asset_cache(self):
        cached = self._asset_cache
        self._asset_cache = None
        if cached is not None and cached[0] == str(self.binding.parent.resolve()):
            return cached[1]
        return {}

    def prepare_standby(self, doc):
        root = writer.working_root(self.binding.parent, doc)
        identity = tuple(writer.file_identity(root, doc))
        key = (json.dumps(doc, sort_keys=True), identity, writer.key_digest(self.binding.parent))
        cached = self.standby(*key)
        if cached.expires <= time.monotonic() or self._asset_cache is None:
            self.standby.cache_clear()
            cached = self.standby(*key)
        return cached

    @lru_cache(maxsize=1)
    def standby(self, binding, identity, key_digest):
        if __package__:
            from .phase1_standby import preview
        else:
            from phase1_standby import preview
        doc = json.loads(binding)
        root, checked = writer.verify_binding_files(self.binding.parent, doc)
        if tuple(checked) != identity or key_digest != doc['key_hash']:
            raise ValueError('Working set changed during standby validation')
        self._asset_cache = None
        asset_cache = {}
        try:
            with writer.timed('standby'):
                revision, pages, responses, scope = preview(
                    self.binding.parent, root, doc, self.scratch, self.origin, load_app,
                    asset_cache=asset_cache)
            if (writer.read_binding(self.binding, self.env) != doc or writer.file_identity(root, doc) != checked
                    or writer.key_digest(self.binding.parent) != key_digest):
                raise ValueError('Working set changed during standby validation')
        except BaseException:
            self._asset_cache = None
            _clear_runtime_proof_imports_cache()
            raise
        self._asset_cache = (str(self.binding.parent.resolve()), asset_cache)
        expires = time.monotonic() + 180
        scope_valid = ScopeGuard(root / 'work', scope)

        def valid_snapshot():
            try:
                pending = self.handoff
                return (time.monotonic() < expires and self.active() and not os.path.lexists(self.hold)
                        and pending is not None and pending.snapshot is standby.transfer
                        and release_serves(doc, self.sha, release_policy(self.manifest), routed=True)
                        and writer.read_binding(self.binding, self.env) == doc
                        and writer.file_identity(root, doc) == checked
                        and writer.key_digest(self.binding.parent) == key_digest
                        and scope_valid() and self.active() and not os.path.lexists(self.hold)
                        and (not pending.ready.is_set() or pending.result is self.writer))
            except Exception:
                return False

        standby = self.wrap(BaseHTTPRequestHandler, None, mode='three-db-standby', pages=pages, revision=revision)
        standby.paths = frozenset(responses) | {'/', '/?lang=zh'}
        standby.expires = expires
        standby.transfer = self.wrap(BaseHTTPRequestHandler, None, mode='three-db-handoff', pages=pages,
                                     responses=responses, valid_snapshot=valid_snapshot)
        return standby

    @lru_cache(maxsize=1)
    def opened(self, raw, root, signature):
        from serve_sqlite_3db import make_handler
        if json.loads(raw)['hashes'] != {name:digest(root/name) for name in FILES}:
            raise ValueError('Read-only batch mismatch')
        app = load_app(root, self.origin)
        if signature != fingerprint(root):
            raise ValueError('Working set changed during load')
        return self.wrap(make_handler(app, published=self.env != 'local'), app)

    def wrap(self, base, app, *, mode='three-db-readonly', pages=None, revision=None,
             responses=None, valid_snapshot=None):
        from web import static_release
        gate = self

        class Handler(base):
            def log_message(self, *args):
                # Never log OAuth URLs, webhook bodies or authorization headers.
                pass

            def respond(self, status, body, mime='application/json'):
                if isinstance(body, dict):
                    body = json.dumps(body).encode()
                self.close_connection = True
                self.send_response(status)
                self.send_header('Content-Type', mime + '; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store, max-age=0')
                if mode == 'three-db-handoff':
                    self.send_header('X-Goldbach-Mode', mode)
                self.send_header('Connection', 'close')
                self.send_header('X-Robots-Tag', 'noindex, nofollow')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Referrer-Policy', 'no-referrer')
                if mode == 'three-db-handoff':
                    self.send_header('Content-Security-Policy', "default-src 'self' https://static.goldbach.tech; "
                                     "connect-src 'self'; img-src 'self' https://static.goldbach.tech data: blob:; "
                                     "style-src 'self' https://static.goldbach.tech 'unsafe-inline'; "
                                     "font-src 'self' https://static.goldbach.tech data:; "
                                     "frame-ancestors 'none'; object-src 'none'; form-action 'none'; base-uri 'none'")
                else:
                    self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self' 'unsafe-inline' https://static.goldbach.tech; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
                if status == 401:
                    self.send_header('WWW-Authenticate', 'Basic realm="Goldbach staging"')
                if status == 503 or (mode == 'maintenance' and mime == 'text/html'):
                    self.send_header('Retry-After', '5' if mode in ('unavailable', 'three-db-standby', 'three-db-handoff') else '120')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)

            def parse_request(self):
                if not super().parse_request():
                    return False
                if gate.env == 'staging':
                    try:
                        key = (gate.creds/'staging-basic').read_bytes().strip()
                    except OSError:
                        key = b''
                    expected = b'Basic ' + base64.b64encode(key)
                    if not key or not any(hmac.compare_digest(self.headers.get(k,'').encode(), expected)
                                          for k in ('Authorization','X-Goldbach-Staging-Auth')):
                        self.respond(401, {'error':'unauthorized'})
                        return False
                # Intercept before method dispatch, including unknown methods and callbacks.
                read = self.command in ('GET','HEAD')
                path = self.path.partition('?')[0]
                if mode == 'three-db-handoff':
                    home = self.path in ('/', '/?lang=zh')
                    key = snapshot_key(self.path)
                    if not read or not (home or key in responses) or not valid_snapshot():
                        self.respond(503, {'error': 'service_unavailable', 'retry_after': 5})
                    elif home:
                        host = self.headers.get('Host', '').partition(':')[0].lower().rstrip('.')
                        html = pages.get(host, pages['localhost']).decode()
                        self.respond(200, html.replace('本地只读', '只读浏览').encode(), 'text/html')
                    else:
                        self.respond(200, *responses[key])
                elif mode == 'unavailable':
                    if read and path == '/health':
                        self.respond(503, dict(status='unavailable', environment=gate.env, site_revision=gate.sha,
                            active_slot=gate.slot(), writer_slot_active=gate.active(), maintenance=False,
                            writes_enabled=False, mode='unavailable'))
                    else:
                        self.respond(503, {'error':'service_unavailable', 'retry_after':5})
                elif read and path == '/health':
                    code, frontend = static_release.health(gate.sha)
                    self.respond(code, dict(frontend, environment=gate.env, site_revision=gate.sha,
                        active_slot=gate.slot(), maintenance=mode == 'maintenance', writes_enabled=False,
                        writer_slot_active=gate.active(), mode=mode,
                        catalogue_revision=app.RELEASE_SHA if app else revision, proof_base_revision=None))
                elif mode == 'three-db-standby':
                    if read and path == '/':
                        host = self.headers.get('Host', '').partition(':')[0].lower().rstrip('.')
                        self.respond(200, pages.get(host, pages['localhost']), 'text/html')
                    else:
                        self.respond(503, {'error':'standby', 'retry_after':5})
                elif not read or (app is None and ('/api/' in path or path.startswith(('/internal/', '/downloads/')))):
                    self.respond(503, {'error':'maintenance' if app is None else 'read_only', 'retry_after':120})
                elif app is not None:
                    return True
                elif path == '/site.css':
                    self.respond(200, b'/* Maintenance styles are embedded. */', 'text/css')
                else:
                    _, frontend = static_release.health(gate.sha)
                    css = escape(frontend.get('static_stylesheet_url') or 'site.css', quote=True)
                    # Existing host-side slot probes require HTML 200 + the pinned CSS at /.
                    self.respond(200 if path == '/' else 503,
                                 gate.template.replace('__STYLESHEET__', css).encode(), 'text/html')
                return False

        return Handler


if __name__ == '__main__':
    main()
