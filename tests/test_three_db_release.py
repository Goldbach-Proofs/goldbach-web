"""Run the real socket server in two processes against an isolated, generated three-database site."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from ops import phase1_writer as writer
from ops.sqlite_3db.schema import create_agent_exchange

if __package__:
    from .test_phase1_release import ApprovalFixture, ROOT, SHA
else:
    from test_phase1_release import ApprovalFixture, ROOT, SHA


NEXT = 'b' * 40
CLICK = b'{"key":"github-outbound","target":"release-test"}'
BASIC = 'Basic c3RhZ2luZzpmaXh0dXJl'  # staging:fixture
# The latch holds one admitted request to exercise the outgoing writer's drain.
RUN_SLOT = """
import os, sqlite3, sys, threading, time
from pathlib import Path
from contextlib import closing
sys.path[:0] = [str(Path.cwd() / 'ops'), str(Path.cwd() / 'deploy')]
import runtime, phase1_gate
from compose import socket_server
slot, route, manifest, failure = sys.argv[1:]
slot = Path(slot)
runtime.phase1.manifest = Path(manifest)
load = phase1_gate.load_app
if failure in ('ddl', 'backfill'):
    def regression(root, origin):
        with closing(sqlite3.connect(root / 'work/activity.sqlite3')) as db:
            if failure == 'ddl':
                db.execute('CREATE TABLE unexpected_migration(id)')
            else:
                db.execute("UPDATE link_click_targets SET total=total+100")
                db.commit()
        return load(root, origin)
    phase1_gate.load_app = regression
factory = runtime.phase1.writer_factory
def start(root):
    handler, stop = factory(root)
    def serve(*args):
        if (slot / 'pause-request').exists():
            (slot / 'admitted').touch()
            deadline = time.monotonic() + 12
            while not (slot / 'finish-request').exists() and time.monotonic() < deadline:
                time.sleep(.01)
        return handler(*args)
    def warm_board():
        if (slot / 'pause-board').exists():
            (slot / 'warming').touch()
            deadline = time.monotonic() + 12
            while not (slot / 'finish-board').exists() and time.monotonic() < deadline:
                time.sleep(.01)
        handler.warm_board()
        (slot / 'warmed').touch()
    serve.warm_board = warm_board
    return serve, stop
runtime.phase1.writer_factory = start
dispatch = socket_server.Gateway.finish_request
def delayed(server, request, address):
    if (slot / 'delay-dispatch').exists():
        (slot / ('queued-' + str(threading.get_ident()))).touch()
        deadline = time.monotonic() + 12
        while not (slot / 'allow-dispatch').exists() and time.monotonic() < deadline:
            time.sleep(.01)
    return dispatch(server, request, address)
socket_server.Gateway.finish_request = delayed
socket_server.serve_slot(slot / 'site.sock', active_socket=Path(route))
"""


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'requires Unix sockets')
class ThreeDatabaseReleaseTests(ApprovalFixture):
    def setUp(self):
        super().setUp()
        # A short absolute socket path also works on macOS and BSD.
        folder = tempfile.TemporaryDirectory(dir='/tmp', prefix='gb-slot-')
        self.addCleanup(folder.cleanup)
        self.slots = Path(folder.name)
        self.active = self.slots / 'active.sock'
        self.original = self.snapshot()
        (self.control/'ip-count.key').write_bytes(b'k' * 32)
        (self.parent/'webhook').write_bytes(b'fixture-webhook')
        (self.parent/'staging-basic').write_bytes(b'staging:fixture')
        self.env = 'production'

    def approve(self):
        self.command('open', '--environment', self.env, '--backup-root', str(self.root), '--merged-dir', str(self.out),
                     '--confirm-writers-stopped')
        self.binding = writer.writer_path(self.control, self.env)
        doc = json.loads(self.binding.read_bytes())
        self.work = writer.working_root(self.control, doc) / 'work'
        # Both installed environments can already have a v2 grant without an epoch.
        doc.pop('data_epoch')
        writer.atomic_json(self.binding, doc)
        self.before = self.binding.read_bytes()

    def start(self, slot, sha, *, failure='', action='reuse', epoch=1):
        path = self.slots / slot
        path.mkdir()
        manifest = path / 'release.json'
        if failure != 'missing':
            manifest.write_text('{' if failure == 'malformed' else json.dumps(dict(action=action, data_epoch=epoch)))
        env = dict(os.environ, WEB_ENV=self.env, SITE_SHA=sha, PUBLIC_ORIGIN='http://127.0.0.1',
                   GOLDBACH_IMAGE_CDN='0', GOLDBACH_STATIC_CDN='0', DATA_ROOT=str(self.parent/'no-current'),
                   CREDENTIALS_DIRECTORY=str(self.parent), STATE_DIRECTORY=str(self.control), RELEASE_ROOT=str(self.parent))
        log = self.enterContext((path/'runtime.log').open('w+'))
        proc = subprocess.Popen([sys.executable, '-B', '-c', RUN_SLOT, str(path), str(self.active), str(manifest), failure],
                                env=env, cwd=ROOT, stdout=log, stderr=log)
        def stop():
            proc.terminate()
            proc.wait(timeout=10)
        self.addCleanup(stop)
        self.wait_for(lambda: (path/'site.sock').exists() or proc.poll() is not None)
        if proc.poll() is not None:
            log.seek(0)
            self.fail(log.read())
        return path / 'site.sock'

    def wait_for(self, ready):
        deadline = time.monotonic() + 15
        while not ready():
            self.assertLess(time.monotonic(), deadline, 'timed out waiting for slot')
            time.sleep(.01)

    def switch(self, slot):
        temp = self.slots / '.next'
        temp.symlink_to(slot + '/site.sock')
        os.replace(temp, self.active)

    def request(self, path, *, target=None, method='GET', data=None, status=200, authenticated=True,
                handoff=False):
        target = target or self.active
        with closing(HTTPConnection('localhost', timeout=12)) as conn:
            conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.sock.settimeout(12)
            conn.sock.connect(str(target))
            headers = {'Host': 'www.goldbach.tech'}
            if self.env == 'staging' and authenticated:
                headers['Authorization'] = BASIC
            try:
                conn.request(method, path, body=data, headers=headers)
            except BrokenPipeError:
                # A standby slot may send its 503 and close after reading just
                # the headers. Still require a complete response on this socket.
                if status != 503 or not data:
                    raise
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, (path, body[:220]))
            if handoff:
                self.assertEqual(response.getheader('X-Goldbach-Mode'), 'three-db-handoff')
                self.assertIn('no-store', response.getheader('Cache-Control'))
            return json.loads(body) if path == '/health' else body

    def healthy_home(self, target):
        home = self.request('/', target=target)
        self.assertIn(b'site.css', home)
        self.assertNotIn('服务器维护中'.encode(), home)

    def ordinary_release(self):
        self.approve()
        if self.env == 'staging':
            # Preview warms every desk even when the shared settings table
            # has no impact rewards. Keep the older layout in the other run.
            with closing(sqlite3.connect(self.work / 'goldbach.sqlite3')) as db, db:
                create_agent_exchange(db)
        self.switch('blue')
        old = self.start('blue', SHA)
        self.healthy_home(self.active)
        self.assertTrue(self.request('/health')['writes_enabled'])
        self.request('/api/track', method='POST', data=CLICK)
        new = self.start('green', NEXT)
        self.healthy_home(new)
        self.assertEqual(self.request('/health', target=new)['mode'], 'three-db-standby')
        self.request('/api/track', method='POST', data=CLICK, target=new, status=503)
        self.assertEqual(self.request('/health')['site_revision'], SHA)
        if self.env == 'staging':
            self.request('/health', target=new, authenticated=False, status=401)
        # One old POST remains in flight as the next requests reach the new slot.
        (old.parent/'pause-request').touch()
        (new.parent/'pause-board').touch()
        with ThreadPoolExecutor(4) as clients:
            outgoing = clients.submit(self.request, '/api/track', method='POST', data=CLICK)
            self.wait_for((old.parent/'admitted').exists)
            self.switch('green')
            incoming = clients.submit(self.request, '/api/track', method='POST', data=CLICK)
            home = clients.submit(self.request, '/?lang=zh', handoff=True)
            health = clients.submit(self.request, '/health')
            self.assertIn(b'site.css', home.result(timeout=3))
            self.assertTrue(self.request('/site.css', handoff=True))
            self.assertTrue(self.request('/site.js', handoff=True))
            for path, field in [('/api/overview?lang=zh', 'counts'), ('/api/task-page', 'gaps'),
                                ('/api/task-page?lang=zh&page=1&q=&state=all&program=', 'gaps'),
                                ('/api/catalogue-status?view=compact', 'manifest')]:
                self.assertIn(field, json.loads(self.request(path, handoff=True)))
            self.assertEqual(self.request('/', method='HEAD', handoff=True), b'')
            if self.env == 'staging':
                self.request('/', authenticated=False, status=401)
            self.assertFalse(health.done(), 'handoff advertised writable health prematurely')
            self.assertFalse(incoming.done(), 'new writer overlapped the outgoing request')
            (old.parent/'finish-request').touch()
            outgoing.result()
            incoming.result()
            self.assertTrue(health.result()['writes_enabled'])
            self.wait_for((new.parent/'warming').exists)
            self.assertIn('counts', json.loads(self.request('/api/overview?lang=zh', handoff=True)))
            (new.parent/'finish-board').touch()
            self.wait_for((new.parent/'warmed').exists)
        self.assertTrue(self.request('/health')['writes_enabled'])
        self.assertEqual(self.request('/health')['site_revision'], NEXT)
        self.assertEqual(json.loads(self.request('/api/tasks?view=compact', status=410))['error'], 'endpoint_retired')
        self.request('/api/track', target=old, method='POST', data=CLICK, status=503)
        with closing(sqlite3.connect((self.work/'activity.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
            self.assertEqual(db.execute("SELECT total FROM link_click_targets WHERE target='release-test'").fetchone(), (3,))
        self.assertEqual(self.binding.read_bytes(), self.before)
        self.assertEqual(self.snapshot(), self.original)
        self.assertFalse(list(self.slots.glob('*/.phase1-preview-*')))

    def test_production_serves_normal_pages_and_drains_inflight_writes(self):
        self.ordinary_release()

    def test_staging_serves_normal_pages_and_keeps_basic_auth(self):
        self.env = 'staging'
        self.ordinary_release()

    def test_manual_hold_survives_deploy_and_requires_a_manual_open(self):
        self.approve()
        self.switch('blue')
        self.start('blue', SHA)
        self.healthy_home(self.active)
        self.command('hold')
        self.assertIn('服务器维护中'.encode(), self.request('/'))
        self.start('green', NEXT)
        self.switch('green')
        self.assertEqual(self.request('/health')['mode'], 'maintenance')
        self.request('/api/track', method='POST', data=CLICK, status=503)
        self.command('open', '--site-sha', NEXT, '--confirm-writers-stopped')
        self.assertFalse(self.request('/health')['maintenance'])
        self.healthy_home(self.active)
        self.request('/api/track', method='POST', data=CLICK)

    def queued_cutover(self, *, hold):
        self.approve()
        self.switch('blue')
        blue = self.start('blue', SHA).parent
        self.healthy_home(self.active)
        self.start('green', NEXT)
        (blue/'delay-dispatch').touch()
        with ThreadPoolExecutor(2) as clients:
            home = clients.submit(self.request, '/')
            post = clients.submit(self.request, '/api/track', method='POST', data=CLICK, status=503 if hold else 200)
            self.wait_for(lambda: len(list(blue.glob('queued-*'))) == 2)
            self.switch('green')
            self.assertTrue(self.request('/health')['writes_enabled'])
            if hold:
                self.command('hold', '--site-sha', NEXT)
            (blue/'allow-dispatch').touch()
            body = home.result()
            post.result()
        self.assertEqual('服务器维护中'.encode() in body, hold)
        if not hold:
            self.assertIn(b'site.css', body)
        with closing(sqlite3.connect((self.work/'activity.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
            count = db.execute("SELECT total FROM link_click_targets WHERE target='release-test'").fetchone()
            self.assertEqual(count, None if hold else (1,))

    def test_connections_accepted_by_old_slot_before_cutover_are_delivered_once(self):
        self.queued_cutover(hold=False)

    def test_operator_hold_wins_over_queued_connections(self):
        self.queued_cutover(hold=True)

    def test_unsuitable_candidates_fail_probes_while_old_slot_continues_to_write(self):
        self.approve()
        self.switch('blue')
        self.start('blue', SHA)
        for name, options in [('migration', dict(action='migration')), ('epoch', dict(epoch=2)),
                              ('missing', dict(failure='missing')), ('malformed', dict(failure='malformed')),
                              ('ddl', dict(failure='ddl')), ('backfill', dict(failure='backfill'))]:
            with self.subTest(reason=name):
                candidate = self.start(name, NEXT, **options)
                self.assertFalse(self.request('/health', target=candidate, status=503)['maintenance'])
                self.assertNotIn('服务器维护中'.encode(), self.request('/', target=candidate, status=503))
                self.healthy_home(self.active)
                self.request('/api/track', method='POST', data=CLICK)
        self.assertEqual(self.binding.read_bytes(), self.before)
        with closing(sqlite3.connect((self.work/'activity.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_schema WHERE name='unexpected_migration'").fetchone())
