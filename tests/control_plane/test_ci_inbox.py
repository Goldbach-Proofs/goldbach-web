from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy.web import core_postgres
from deploy.web.control_plane.ci_inbox import CiInbox
from deploy.web.control_plane.ci_v4 import sign_ci_v4_webhook
from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.routes.submissions import ci_batch
from deploy.web.control_plane.store import PlatformStore
from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, raw_copy, register


class InboxTests(unittest.TestCase):
    def setup_store(self, postgres=False):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        if postgres:
            creds = self.parent / "creds"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
            pg.PostgresFixture.configure_core(self, creds)
            core_postgres.close_pools()
            self.addCleanup(core_postgres.close_pools)
        store = self.enterContext(closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)))
        with store._tx():
            store._conn.execute("INSERT INTO actors(id,handle,created_at) VALUES(1,'worker',1)")
            store._conn.execute("""INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
                bundle_sha256,file_count,total_bytes,files_json,state,created_at)
                VALUES('s','goldbach','g','prove','m','m.lean',1,'worker','sha',1,1,'[]','queued',1)""")
            store._conn.execute("""INSERT INTO jobs(id,kind,desk,target_id,payload_json,created_at)
                VALUES('j','verify','goldbach','s','{"statement_sha256":"sha-g"}',1)""")
        self.store = store
        self.plane = Mock(store=store, app_view=SimpleNamespace(
            DESKS={"goldbach": SimpleNamespace(three_db_lifecycle=store.three_db_lifecycle)}))
        self.queue = self.plane.ci_inbox = CiInbox(self.plane)
        self.result = dict(event_id="r", job_id="j", event_type="completed", verdict="accepted")
        self.win = dict(event_id="w", job_id="j", task_id="g", module="m",
                        archive_status="archived", commit_sha="a"*40)

    def test_signature_atomicity_and_replay(self):
        self.setup_store()
        self.plane.ci_v4_dispatcher.client.token = "test"
        events = [dict(self.result, event_id=str(i), event_type="phase") for i in range(32)]
        raw = json.dumps(dict(events=events)).encode()
        self.plane._read_body.return_value = raw
        req = Mock(plane=self.plane)
        req.handler.headers = {}
        with self.assertRaises(StoreError) as err:
            ci_batch(req)
        self.assertEqual(err.exception.status, 401)
        for invalid in ([], events + [self.win], [self.win, {}]):
            with self.assertRaises(StoreError):
                self.queue.accept(invalid)
        self.assertEqual(self.queue.drain(), 0)
        ts, sig = sign_ci_v4_webhook("test", raw)
        req.handler.headers = {"X-Goldbach-CI-Timestamp": ts, "X-Goldbach-CI-Signature": sig}
        ci_batch(req)
        req.send_json.assert_called_once_with(202, {"accepted": [str(i) for i in range(32)]})
        self.plane._handle_ci_v4_event_outcome.assert_not_called()
        ci_batch(req)
        self.assertEqual(self.queue.drain(), 16)
        self.assertEqual(self.queue.drain(), 16)
        ci_batch(req)
        self.assertEqual(self.queue.drain(), 0)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM ci_v4_events").fetchone()[0], 32)

    def check_fence(self):
        store = self.store
        def available():
            return [t["id"] for t in store.list_tasks(desk="goldbach", summary=True)["tasks"]]
        self.assertIn("g", available())
        for i, changes in enumerate([dict(task_id="wrong"), dict(module="wrong"), dict(archive_status="alternative")]):
            self.queue.accept([dict(self.win, event_id=str(i), **changes)])
        self.assertIn("g", available())
        self.queue.accept([self.result, self.win])
        self.assertNotIn("g", available())
        self.assertEqual(store.get_task("g")["status"], "closed")
        self.assertEqual(register(store.three_db_lifecycle)[0], 409)
        with self.assertRaises(StoreError) as err:
            store.prepare_task_target("g")
        self.assertEqual(err.exception.status, 409)
        store.set_ci_closing({})
        restarted = CiInbox(self.plane)
        self.assertNotIn("g", available())
        self.assertFalse(store.ci_closing("g", "new-sha"))
        with patch.object(restarted, "_apply", side_effect=TimeoutError):
            self.assertEqual(restarted.drain(), 1)
        self.assertEqual(restarted.drain(), 0)
        with store._tx():
            store._conn.execute("UPDATE core_outbox SET next_retry_at=0 WHERE kind='ci4.result'")
        with patch.object(restarted, "_apply") as apply:
            self.assertEqual(restarted.drain(), 1)
            self.assertEqual(apply.call_args.args[0], "ci4.result")
            self.assertEqual(restarted.drain(), 4)
        self.assertFalse(store.ci_closing("g", "sha-g"))
        restarted.accept([self.win])
        self.assertFalse(store.ci_closing("g", "sha-g"))

    def test_fence_and_order(self):
        self.setup_store()
        self.check_fence()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_fence_and_order(self):
        self.setup_store(postgres=True)
        self.check_fence()
        self.queue.accept([dict(self.win, event_id=f"alt-{i}", archive_status="alternative") for i in range(3)])
        with patch.object(self.queue, "_apply") as single:
            self.assertEqual(self.queue.drain(), 3)
            single.assert_not_called()

    def test_batch_audit_survives_checkpoint_loss(self):
        self.setup_store()
        events = [dict(self.win, event_id=str(i), job_id=f"j{i}",
                       archive_status="duplicate" if i % 2 else "alternative") for i in range(16)]
        self.queue.accept(events)
        self.queue._audit_batch(self.queue._pick(False))
        with patch.object(self.queue, "_apply") as single:
            self.assertEqual(self.queue.drain(), 16)
            single.assert_not_called()
        db = self.store._conn
        self.assertEqual(db.execute("SELECT count(*) FROM ci_v4_events").fetchone()[0], 16)
        self.assertEqual(db.execute("SELECT count(*) FROM audit_log WHERE action LIKE 'proof.archive_%'").fetchone()[0], 16)
        self.assertEqual(self.store.get_task("g")["status"], "open")

    def test_telemetry_isolated_and_receipt_replay(self):
        self.setup_store()
        obs = dict(event_id="obs", job_id="j", event_type="leck_observation")
        self.queue.accept([obs, dict(self.win, archive_status="alternative")])
        self.plane._handle_ci_v4_archived_outcome.side_effect = TimeoutError
        self.assertEqual(self.queue.drain(), 1)
        with self.store._tx():
            self.store._conn.execute("UPDATE core_outbox SET next_retry_at=0 WHERE kind='ci4.archive'")
        self.plane._handle_ci_v4_archived_outcome.side_effect = None
        self.assertEqual(self.queue.drain(), 1)
        self.assertTrue(self.plane._handle_ci_v4_archived_outcome.call_args.args[0]["duplicate"])
        with patch.object(self.store, "record_leck_observation") as record:
            self.assertEqual(self.queue.drain(True), 1)
            record.assert_called_once_with(obs)
