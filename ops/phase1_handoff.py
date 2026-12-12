"""Serve only approved public snapshots while the exclusive writer changes hands."""
from concurrent.futures import Future
from contextlib import closing
import json
import re
import socket
import sqlite3
import sys
from threading import BoundedSemaphore, Event, Lock, Thread
import time
from urllib.parse import urlsplit


def public_scope(work):
    """Check the public desk/task set against live data, including moves and withdrawals."""
    if __package__:
        from deploy.web.core_postgres import connect
    else:
        from web.core_postgres import connect
    path = work / 'goldbach.sqlite3'
    pg = connect(path, read_only=True, pooled=True, timeout=2)
    tables = """ FROM desks d LEFT JOIN tasks t ON t.desk=d.slug AND t.visibility='public'
                 WHERE d.visibility='public'"""
    with closing(pg or sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        if pg:
            # Return one fingerprint instead of transferring the task catalogue per request.
            return pg.pg.execute("""
                SELECT sha256(convert_to(coalesce(string_agg(
                    json_build_array(d.slug,t.id,t.task_rev)::text, ',' ORDER BY d.slug,t.id
                ), ''), 'UTF8'))""" + tables).fetchone()[0]
        return frozenset(tuple(row) for row in db.execute("SELECT d.slug,t.id,t.task_rev" + tables))


class ScopeGuard:
    """Batch queued readers into one fresh visibility query after they arrive."""
    def __init__(self, work, expected):
        self.work = work
        self.expected = expected
        self.lock = Lock()
        self.query = Lock()
        self.next_batch = Future()

    def __call__(self):
        with self.lock:
            batch = self.next_batch
        if not self.query.acquire(timeout=3):
            return False
        try:
            if not batch.done():
                with self.lock:
                    self.next_batch = Future()
                try:
                    batch.set_result(public_scope(self.work) == self.expected)
                except Exception:
                    batch.set_result(False)
            return batch.result()
        finally:
            self.query.release()


def snapshot_key(target):
    # A full response is valid for a client carrying a prior revision token.
    path, _, query = target.partition('?')
    if path == '/api/overview' and re.fullmatch(r'lang=(zh|en)&known_tracks=[0-9a-f]{64}', query):
        return target.split('&', 1)[0]
    if path == '/api/catalogue-status' and re.fullmatch(r'view=compact&known_manifest=[0-9a-f]{64}', query):
        return target.split('&', 1)[0]
    if path == '/api/tasks' and re.fullmatch(r'limit=100&offset=[0-9]{1,6}&view=compact', query):
        return target.replace('&offset=0&', '&')
    return target


def public_responses(app):
    """Freeze anonymous responses for an explicit set of cheap, common read routes."""
    from web.handler_get import GetRoutesMixin

    class Capture(GetRoutesMixin):
        APP = app

        def public_json(self, payload, **kwargs):
            return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()

        def reply(self, *args, **kwargs):
            return None

    capture = Capture()
    board = app.board_snapshot(app.DESK)
    responses = {}
    for lang in (None, 'zh', 'en'):
        suffix = '?lang=' + lang if lang else ''
        responses['/api/overview' + suffix] = capture.public_json(app.board_overview(app.DESK, board, lang))
        query = {'lang': lang} if lang else {}
        body = capture.public_json(app.task_page(app.DESK, board, query))
        responses['/api/task-page' + suffix] = body
        if lang:
            responses['/api/task-page' + suffix + '&page=1&state=all'] = body
            responses['/api/task-page' + suffix + '&page=1&q=&state=all&program='] = body
    responses['/api/catalogue-status?view=compact'] = capture.public_json(
        app.catalogue_status(app.DESK, board, {'view': 'compact'}))
    responses['/api/presence'] = capture.public_json(app.counts())
    compact = '/api/tasks?limit=100&view=compact'
    for path in ('/api/tasks', '/api/tasks?view=compact', '/api/tasks?limit=3', '/api/rankings', compact):
        method = capture._get_api_rankings if path == '/api/rankings' else capture._get_api_tasks
        body = method(app.DESK, urlsplit(path))
        if body is not None:
            responses[path] = body
    if compact in responses:
        available = json.loads(responses[compact])['available']
        for offset in range(100, min(available, 1000), 100):
            path = f'/api/tasks?limit=100&offset={offset}&view=compact'
            body = capture._get_api_tasks(app.DESK, urlsplit(path))
            if body is not None:
                responses[path] = body
    frozen = {path: (body, 'application/json') for path, body in responses.items()}
    # Staging and clients without a CDN route load the homepage bundle on this socket.
    for name in ('site.css', 'site.js', 'theme.js', 'presence.js', 'agent-icons.svg',
                 'goldbach-icon.svg', 'katex.css', 'katex.js', 'latex-boot.js'):
        version = app.ASSET_VERSIONS.get(name)
        if version:
            path = '/' + name
            asset = ((app.ROOT / name).read_bytes(), app.ASSETS[path])
            frozen[path] = frozen[path + '?v=' + version] = asset
    return frozen


def request_line(request):
    # The actual HTTP handler still parses and authorizes the original bytes.
    # Never consume a write or forward it after dispatch.
    try:
        first = request.recv(2048, socket.MSG_PEEK).split(b'\r\n', 1)[0].split()
        if len(first) == 3:
            return first[0], first[1].decode('ascii')
    except (OSError, UnicodeError):
        pass
    return b'', ''


class Handoff:
    """Exactly one activation per validated candidate. Never own the writer lock here."""
    def __init__(self, gate, snapshot, paths, expires=float('inf')):
        self.gate = gate
        self.snapshot = snapshot
        self.paths = paths
        self.expires = expires
        self.started = False
        self.lock = Lock()
        self.ready = Event()
        self.result = gate.unavailable
        # Keep workers available for public reads and the publisher's health check.
        self.waiters = BoundedSemaphore(24)
        self.callbacks = BoundedSemaphore(8)
        self.probes = BoundedSemaphore(4)

    def start(self, guard):
        with self.lock:
            if not self.started:
                self.started = True
                Thread(target=self._promote, args=(guard,), name='writer-promotion', daemon=True).start()
        return self

    def _promote(self, guard):
        started = time.monotonic()
        try:
            with guard:
                self.result = self.gate.current()
        finally:
            self.ready.set()
            print(json.dumps(dict(event='writer_handoff', stage='promotion',
                                  ok=self.result is self.gate.writer,
                                  elapsed_ms=round((time.monotonic() - started) * 1000, 1))),
                  file=sys.stderr, flush=True)
            try:
                if self.result is self.gate.writer:
                    self.result.warm_board()
            except Exception:
                # The live route can retry a failed cache build. Never demote a valid writer.
                pass
            finally:
                if self.gate.handoff is self:
                    self.gate.handoff = None

    def __call__(self, request, address, server):
        gate = self.gate
        if not self.ready.is_set() or (gate.handoff is self and time.monotonic() < self.expires):
            method, path = request_line(request)
            if (method in (b'GET', b'HEAD') and snapshot_key(path) in self.paths
                    and gate.handoff is self and time.monotonic() < self.expires):
                board = path.partition('?')[0] in ('/api/overview', '/api/task-page', '/api/tasks', '/api/catalogue-status')
                if not self.ready.is_set() or (board and self.result is gate.writer):
                    return self.snapshot(request, address, server)
        else:
            method, path = b'', ''
        if not self.ready.is_set():
            if method in (b'GET', b'HEAD') and path == '/health':
                # The live health probe must see the actual writer, never standby success.
                slots, timeout = self.probes, 120
            else:
                callback = method == b'POST' and path in ('/api/v1/ci-v4/events', '/api/v1/ci-v4/archived')
                slots, timeout = (self.callbacks, 25) if callback else (self.waiters, 2)
            if slots.acquire(blocking=False):
                try:
                    self.ready.wait(timeout)
                finally:
                    slots.release()
        if not self.ready.is_set() or self.result is not gate.writer:
            return gate.refused_request(request, address, server)
        # Writer.__call__ revalidates route, hold and grant under its normal drain protocol.
        return self.result(request, address, server)
