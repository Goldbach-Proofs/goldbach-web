"""Steady-state admission and revocation against disposable writer files."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Condition, Event
import unittest
from unittest.mock import Mock, patch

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
