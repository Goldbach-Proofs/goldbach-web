"""Exercise the handoff router without a real release or writable backend."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ops.phase1_handoff import Handoff, ScopeGuard, public_scope, snapshot_key


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.ready = Event()
        self.entered = Event()
        self.writer = Mock(return_value='live')
        self.gate = SimpleNamespace(writer=None, unavailable=Mock(), current=Mock(side_effect=self.activate),
                                    refused_request=Mock(return_value='refused'))
        self.snapshot = Mock(return_value='snapshot')
        self.transfer = self.gate.handoff = Handoff(self.gate, self.snapshot, {'/', '/api/overview?lang=zh'})
        self.guard = RLock()

    def activate(self):
        self.entered.set()
        self.ready.wait(5)
        self.gate.writer = self.writer
        return self.writer

    def request(self, line):
        left, right = socket.socketpair()
        with left, right:
            data = line + b' HTTP/1.1\r\nHost: localhost\r\n\r\n'
            left.sendall(data)
            handler = self.transfer.start(self.guard)
            result = handler(right, None, None)
            self.assertEqual(right.recv(4096), data)
            return result

    def test_single_promotion_waiters_do_not_block_snapshot_or_callback(self):
        with ThreadPoolExecutor(12) as workers:
            try:
                health = workers.submit(self.request, b'GET /health')
                self.assertTrue(self.entered.wait(2))
                for _ in range(24):
                    self.assertTrue(self.transfer.waiters.acquire(blocking=False))
                callback = workers.submit(self.request, b'POST /api/v1/ci-v4/archived')
                self.assertEqual(self.request(b'POST /'), 'refused')
                self.assertEqual(self.request(b'GET /api/v1/me'), 'refused')
                self.assertEqual(self.request(b'GET /?private=1'), 'refused')
                reads = [workers.submit(self.request, b'GET /') for _ in range(32)]
                self.assertEqual([req.result(2) for req in reads], ['snapshot'] * 32)
                self.assertFalse(health.done())
                self.assertFalse(callback.done())
                self.writer.assert_not_called()
            finally:
                self.ready.set()
            self.assertEqual(health.result(2), 'live')
            self.assertEqual(callback.result(2), 'live')
        self.gate.current.assert_called_once()
        self.assertEqual(self.writer.call_count, 2)

    def test_probe_limit_leaves_snapshot_workers_available(self):
        for _ in range(4):
            self.assertTrue(self.transfer.probes.acquire(blocking=False))
        try:
            self.assertEqual(self.request(b'GET /health'), 'refused')
            self.assertEqual(self.request(b'GET /'), 'snapshot')
        finally:
            self.ready.set()
        self.assertTrue(self.transfer.ready.wait(2))

    def test_cold_board_does_not_delay_health_writes_or_public_reads(self):
        warming, finish = Event(), Event()

        def warm():
            warming.set()
            finish.wait(5)

        self.writer.warm_board.side_effect = warm
        self.ready.set()
        try:
            self.assertEqual(self.request(b'GET /health'), 'live')
            self.assertTrue(warming.wait(2))
            self.assertEqual(self.request(b'GET /api/overview?lang=zh'), 'snapshot')
            self.assertEqual(self.request(b'POST /api/presence'), 'live')
            self.assertEqual(self.request(b'GET /'), 'live')
            self.transfer.expires = 0
            self.assertEqual(self.request(b'GET /api/overview?lang=zh'), 'live')
        finally:
            finish.set()

    def test_queued_reads_share_a_fresh_scope_check_and_fail_closed(self):
        scope = ScopeGuard('work', 'visible')
        barrier = Barrier(8, timeout=3)
        acquire = scope.query.acquire

        def queued(**kwargs):
            barrier.wait()
            return acquire(**kwargs)

        with patch('ops.phase1_handoff.public_scope', side_effect=['visible', 'private', OSError]) as query:
            with patch.object(scope, 'query', Mock(wraps=scope.query, acquire=queued)):
                with ThreadPoolExecutor(8) as workers:
                    reads = [workers.submit(scope) for _ in range(8)]
                    self.assertTrue(all(read.result(5) for read in reads))
            query.assert_called_once_with('work')
            self.assertFalse(scope())
            self.assertFalse(scope())
            self.assertEqual(query.call_count, 3)

    def test_failed_promotion_cannot_serve_preview_or_write(self):
        self.gate.current.side_effect = None
        self.gate.current.return_value = self.gate.unavailable
        self.assertEqual(self.request(b'GET /health'), 'refused')
        self.assertEqual(self.request(b'GET /'), 'refused')
        self.assertEqual(self.request(b'POST /api/v1/ci-v4/events'), 'refused')
        self.snapshot.assert_not_called()
        self.writer.assert_not_called()

    def test_known_tokens_only_and_no_unapproved_parameters(self):
        path = '/api/overview?lang=zh'
        token = path + '&known_tracks=' + 'a' * 64
        self.assertEqual(snapshot_key(token), path)
        for other in (token + '&lang=en', token + '&auth=1', token[:-1], '/api/v1/tasks'):
            self.assertEqual(snapshot_key(other), other)

    def test_visibility_fence_changes_on_withdrawal_or_replacement(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(closing(sqlite3.connect(root / 'goldbach.sqlite3')))
        db.executescript("""
            CREATE TABLE desks(slug,visibility);
            CREATE TABLE tasks(id,desk,task_rev,visibility);
            INSERT INTO desks VALUES('goldbach','public');
            INSERT INTO tasks VALUES('x','goldbach',1,'public');
        """)
        before = public_scope(root)
        for sql in ("UPDATE tasks SET visibility='reserve'", "UPDATE desks SET visibility='reserve'",
                    "UPDATE tasks SET task_rev=2", "DELETE FROM tasks"):
            db.execute(sql)
            db.commit()
            self.assertNotEqual(before, public_scope(root))
            db.executescript("UPDATE desks SET visibility='public'; DELETE FROM tasks; "
                             "INSERT INTO tasks VALUES('x','goldbach',1,'public');")
