"""Steady-state admission and revocation against disposable writer files."""
from concurrent.futures import ThreadPoolExecutor
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Condition, Event
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
import weakref

from ops import phase1_writer as writer
from ops.phase1_gate import Gate


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.gate = gate = Gate.__new__(Gate)
        gate.env = "production"
        gate.sha = "a" * 40
        gate.writer_factory = Mock()
        gate.is_active = lambda: True
        gate.manifest = root / "manifest.json"
        write_json(gate.manifest, {"action": "reuse", "data_epoch": 1})
        # No real writer lock, watcher thread, database or application startup.
        self.current = current = gate.writer = writer.Writer.__new__(writer.Writer)
        current.path = writer.writer_path(root, gate.env)
        current.is_active = gate.active
        current.root = root
        (root / "catalogue").mkdir()
        (root / "catalogue/revision").write_text("test")
        current.doc = dict(version=2, enabled=True, environment=gate.env, owner=gate.sha,
                           site_revision=gate.sha, batch="b" * 32, data_epoch=1,
                           hashes={"catalogue/revision": "test"})
        write_json(current.path, current.doc)
        write_json(writer.pin_path(root, gate.env), writer.pin(current.doc))
        current.identity = writer.file_identity(root, current.doc)
        current.done = Event()
        current._condition = Condition()
        current._draining = False
        current._requests = 0
        current.site = Mock(return_value="served")
        current.closed = Mock(return_value="closed")

    def test_existing_writer_rechecked_on_dispatch(self):
        selected = self.gate.running_writer()
        self.assertIs(selected, self.current)
        self.assertEqual(selected(), "served")
        self.gate.is_active = lambda: False
        self.assertIsNone(self.gate.running_writer())
        self.assertEqual(selected(), "closed")
        self.assertEqual(self.current.site.call_count, 1)
        self.assertEqual(self.current._requests, 0)

    def test_revocation_and_file_replacement_stop_fast_lookup(self):
        w = self.current
        hold = writer.manual_hold_path(w.root, self.gate.env)
        hold.touch()
        self.assertIsNone(self.gate.running_writer())
        self.assertEqual(w(), "closed")
        hold.unlink()
        write_json(w.path, dict(w.doc, enabled=False))
        self.assertIsNone(self.gate.running_writer())
        write_json(w.path, w.doc)
        self.assertIs(self.gate.running_writer(), w)
        (w.root / "catalogue/revision").write_text("changed")
        self.assertIsNone(self.gate.running_writer())
        self.assertEqual(w(), "closed")
        w.site.assert_not_called()

    def test_missing_writer_incompatible_release_and_finished_writer_fall_back(self):
        self.gate.writer = None
        self.assertIsNone(self.gate.running_writer())
        self.gate.writer = self.current
        write_json(self.gate.manifest, {"action": "migration", "data_epoch": 2})
        self.assertIsNone(self.gate.running_writer())
        write_json(self.gate.manifest, {"action": "reuse", "data_epoch": 1})
        self.current.done.set()
        self.assertIsNone(self.gate.running_writer())
        self.gate.writer_factory.assert_not_called()

    def test_validations_overlap_and_drain_wins_before_admission(self):
        w = self.current
        rendezvous = Barrier(3, timeout=5)
        release = Event()

        def validate():
            rendezvous.wait()
            return release.wait(5)

        with patch.object(w, "valid", side_effect=validate), ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(w) for _ in range(2)]
            try:
                rendezvous.wait()
                with w._condition:
                    w._draining = True
            finally:
                release.set()
            self.assertEqual([req.result(5) for req in requests], ["closed", "closed"])
        self.assertEqual(w._requests, 0)
        w.site.assert_not_called()

    def test_handler_error_does_not_strand_active_request(self):
        self.current.site.side_effect = RuntimeError("request failed")
        with self.assertRaises(RuntimeError):
            self.current()
        self.assertEqual(self.current._requests, 0)

    def test_watcher_releases_application_before_unlock_despite_late_validators(self):
        w = self.current
        site = weakref.ref(w.site)
        stopped = []
        w.stop = lambda app=w.site: stopped.append(app is site())
        stop = weakref.ref(w.stop)
        w._lock = MagicMock()
        checking, resume = Barrier(3, timeout=5), Event()

        def validate():
            checking.wait()
            return resume.wait(10)

        def unlock(*_):
            self.assertEqual(stopped, [True])
            self.assertFalse(w.done.is_set())
            gc.collect()
            self.assertIsNone(site())
            self.assertIsNone(stop())

        w._lock.__exit__.side_effect = unlock
        w.valid = validate
        with ThreadPoolExecutor(2) as pool:
            request = pool.submit(w, 'late', 1)
            warmup = pool.submit(w.warm_board)
            try:
                checking.wait()
                w.valid = lambda: False
                w._watch()
                w._lock.__exit__.assert_called_once()
                self.assertTrue(w.done.is_set())
                self.assertIs(self.gate.writer, w)
                # Even if approval returns, a retired Writer stays closed.
                w.valid = lambda: True
            finally:
                resume.set()
            self.assertEqual(request.result(2), 'closed')
            self.assertIsNone(warmup.result(2))
        w.closed.assert_called_once_with('late', 1)
        self.assertEqual(w('after'), 'closed')
        self.assertIsNone(w.warm_board())

    def test_drain_waits_for_live_request_and_warmup_before_stopping(self):
        w = self.current
        entered, finish, stopped = Barrier(3, timeout=5), Event(), Event()
        w._lock = MagicMock()

        def serve(*args):
            entered.wait()
            self.assertTrue(finish.wait(5))
            return args

        def stop():
            self.assertEqual(w._requests, 0)
            self.assertIsNotNone(w.site)
            w._lock.__exit__.assert_not_called()
            stopped.set()

        wait_for = w._condition.wait_for

        def drain(idle):
            self.assertEqual(w._requests, 2)
            self.assertIsNotNone(w.site)
            self.assertFalse(stopped.is_set())
            finish.set()
            self.assertTrue(wait_for(idle, timeout=5))

        w.site.side_effect = w.site.warm_board.side_effect = serve
        w.stop = stop
        with patch.object(w._condition, 'wait_for', drain), ThreadPoolExecutor(2) as pool:
            request = pool.submit(w, 'socket', 'address', 'context')
            warmup = pool.submit(w.warm_board)
            try:
                entered.wait()
                self.gate.is_active = lambda: False
                w._watch()
            finally:
                finish.set()
            self.assertEqual(request.result(2), ('socket', 'address', 'context'))
            self.assertIsNone(warmup.result(2))
        self.assertTrue(stopped.is_set())
        self.assertTrue(w.done.is_set())
        self.assertIsNone(w.site)
        self.assertIsNone(w.stop)

    def test_failed_stop_does_not_release_application_or_writer_lock(self):
        w = self.current
        self.gate.is_active = lambda: False
        w._lock = MagicMock()
        w.stop = Mock(side_effect=RuntimeError('stop failed'))
        with self.assertRaisesRegex(RuntimeError, 'stop failed'):
            w._watch()
        self.assertIsNotNone(w.site)
        self.assertFalse(w.done.is_set())
        w._lock.__exit__.assert_not_called()

    def test_writer_init_stops_application_before_releasing_lock_if_watcher_start_fails(self):
        lock_ctx = MagicMock()
        stop_called = []

        def fake_stop():
            lock_ctx.__exit__.assert_not_called()
            stop_called.append(True)

        fake_doc = {'environment': 'production'}
        with patch.object(writer, 'writer_lock', return_value=lock_ctx), \
             patch.object(writer, 'read_binding', return_value=fake_doc), \
             patch.object(writer, 'validate_writer', return_value=(Path('/tmp'), ('id',))), \
             patch.object(writer, 'file_identity', return_value=('id',)), \
             patch.object(writer.os.path, 'lexists', return_value=False), \
             patch.object(writer.threading.Thread, 'start', side_effect=RuntimeError('pids_limit')):
            with self.assertRaisesRegex(RuntimeError, 'pids_limit'):
                writer.Writer(
                    Path('/tmp/binding.json'),
                    fake_doc,
                    lambda _root: (object(), fake_stop),
                    lambda *a: None,
                    lambda: True,
                )
        self.assertEqual(stop_called, [True])
        lock_ctx.__exit__.assert_called_once()

    def test_prepare_standby_rebuilds_when_cached_standby_expired_or_asset_cache_consumed(self):
        gate = self.gate
        gate.binding = self.current.path
        calls = []

        def fake_standby(binding, identity, key_digest):
            calls.append(len(calls) + 1)
            gate._asset_cache = ('root', {'k': len(calls)})
            obj = Mock()
            obj.expires = time.monotonic() + (180.0 if len(calls) > 1 else -1.0)
            return obj

        fake_cached = writer.functools.lru_cache(maxsize=1)(fake_standby) if hasattr(writer, 'functools') else __import__('functools').lru_cache(maxsize=1)(fake_standby)
        gate.standby = fake_cached
        fake_doc = {'environment': 'production'}
        with patch.object(writer, 'working_root', return_value=Path('/tmp/work')), \
             patch.object(writer, 'file_identity', return_value=['id']), \
             patch.object(writer, 'key_digest', return_value='digest'):
            # First call returns expired standby -> must automatically clear cache and rebuild
            s1 = gate.prepare_standby(fake_doc)
            self.assertEqual(len(calls), 2)
            self.assertGreater(s1.expires, time.monotonic())
            # Warm non-expired standby with intact _asset_cache hits cache
            s2 = gate.prepare_standby(fake_doc)
            self.assertIs(s2, s1)
            self.assertEqual(len(calls), 2)
            # Once _asset_cache is consumed by promotion, subsequent prepare_standby must rebuild
            gate._asset_cache = None
            s3 = gate.prepare_standby(fake_doc)
            self.assertEqual(len(calls), 3)
            self.assertIsNot(s3, s1)
