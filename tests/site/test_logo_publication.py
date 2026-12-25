from contextlib import closing
import json
from pathlib import Path
import os
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from deploy import sponsors
from deploy.web import logo_publication as flow


class PublicationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "logos.sqlite3"
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        sponsors.setup(self.db)
        self.enterContext(patch.dict(os.environ, WEB_ENV="production", GOLDBACH_UPLOADS_CDN="1", GOLDBACH_IMAGE_CDN="1"))
        self.cloud = self.enterContext(patch.object(flow, "oss_cdn", autospec=True))
        self.enterContext(patch.object(flow.image_cdn, "publication", return_value=("bundle", {}, {"7-1.png", "8-1.png", "9-1.png"})))

    def add(self, ident, revision, state):
        with self.db:
            self.db.execute("""INSERT INTO sponsor_logos(id, owner, name, png, submitted, state, revision, access_type)
                            VALUES(?,?,?,x'70',0,?,?,'legacy')""", (ident, str(ident), "Lab", state, revision))

    def sync(self):
        return flow.sync_batch(self.path, lambda *a, **k: (b"public", "image/png"))

    def test_adopts_existing_public_objects_and_pre_rollout_withdrawal(self):
        self.add(7, 1, "approved")
        self.add(8, 2, "withdrawn")
        self.assertEqual(self.sync(), 2)
        self.assertIn("/uploads/sponsors/7-1.png", sponsors.wall(self.path, "zh", ""))
        self.cloud.put.assert_not_called()
        self.cloud.delete_logo.assert_called_once_with("uploads/sponsors/8-1.png")
        self.cloud.refresh_logo.assert_called_once_with("uploads/sponsors/8-1.png")
        self.assertEqual(self.sync(), 0)
        self.cloud.delete_logo.assert_called_once()

    def test_missing_migrated_object_falls_back_then_repairs(self):
        from urllib.error import HTTPError
        self.add(7, 1, "approved")
        self.cloud.verify.side_effect = HTTPError("https://static.goldbach.tech/", 404, "Missing", {}, None)
        self.assertEqual(self.sync(), 1)
        self.cloud.put.assert_not_called()
        self.assertIn("../sponsors/logo/7-1.png", sponsors.wall(self.path, "en", "../"))
        with self.db:
            self.db.execute("UPDATE logo_publications SET retry_at=0")
        self.cloud.verify.side_effect = None
        self.assertEqual(self.sync(), 1)
        self.cloud.put.assert_called_once_with("uploads/sponsors/7-1.png", b"public", "image/png", immutable=False)
        self.assertIn("/uploads/sponsors/7-1.png", sponsors.wall(self.path, "en", "../"))

    def test_partial_restore_adopts_later_records_and_withholds_unverified_links(self):
        self.add(7, 1, "approved")
        with self.db:
            self.db.execute("INSERT INTO logo_publication_imports VALUES ('original-receipt')")
        def unavailable(*args):
            self.assertIn("../sponsors/logo/7-1.png", sponsors.wall(self.path, "en", "../"))
            raise TimeoutError("CDN unavailable")
        self.cloud.verify.side_effect = unavailable
        self.assertEqual(self.sync(), 1)
        self.cloud.put.assert_not_called()
        self.add(8, 1, "withdrawn")
        self.assertEqual(self.sync(), 1)
        self.cloud.delete_logo.assert_called_once_with("uploads/sponsors/8-1.png")
        self.cloud.refresh_logo.assert_called_once_with("uploads/sponsors/8-1.png")
        self.assertEqual(self.sync(), 0)
        with self.db:
            self.db.execute("UPDATE logo_publications SET retry_at=0")
        self.cloud.verify.side_effect = None
        self.assertEqual(self.sync(), 1)
        self.cloud.put.assert_not_called()
        self.assertIn("/uploads/sponsors/7-1.png", sponsors.wall(self.path, "en", ""))

    def test_proofs_ledger_migrates_only_this_target_and_resumes_at_the_saved_operation(self):
        self.add(11, 1, "approved")
        self.add(12, 2, "withdrawn")
        self.cloud.BUCKET, self.cloud.REGION = "goldbach-web", "cn-beijing"
        with self.db:
            self.db.execute("CREATE TABLE sponsor_cdn_target(id INTEGER PRIMARY KEY, target TEXT)")
            self.db.execute("CREATE TABLE sponsor_cdn_objects(logo_id,revision,url,retry_after,retiring,uploaded)")
            self.db.execute("CREATE TABLE sponsor_cdn_imports(logo_id,revision)")
            self.db.execute("INSERT INTO sponsor_cdn_target VALUES(1,?)",
                            (json.dumps(["other-bucket","cn-beijing",flow.image_cdn.ORIGIN]),))
            self.db.execute("""INSERT INTO sponsor_cdn_objects VALUES
                            (11,1,'old',0,0,1),(12,1,NULL,0,2,1),(15,3,'old',0,0,1)""")
            self.db.execute("INSERT INTO sponsor_cdn_imports VALUES (8,1)")
        sponsors.setup(self.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM logo_publications").fetchone()[0], 0)
        with self.db:
            self.db.execute("UPDATE sponsor_cdn_target SET target=?",
                            (json.dumps(["goldbach-web","cn-beijing",flow.image_cdn.ORIGIN]),))
        sponsors.setup(self.db)
        self.assertIn("sponsors/logo/11-1.png", sponsors.wall(self.path, "en", ""))
        self.assertEqual(self.sync(), 2)
        self.cloud.put.assert_not_called()
        self.cloud.verify.assert_called_once_with("uploads/sponsors/11-1.png", b"public", "image/png")
        self.cloud.delete_logo.assert_not_called()
        self.cloud.refresh_logo.assert_called_once_with("uploads/sponsors/12-1.png")
        self.add(8, 2, "withdrawn")
        sponsors.setup(self.db)
        # Ledger entry 15-3 must survive while its moderation record is missing or older.
        self.add(15, 2, "withdrawn")
        self.assertEqual(self.sync(), 0)
        self.cloud.delete_logo.assert_not_called()
        with self.db:
            self.db.execute("UPDATE sponsor_logos SET revision=3, state='approved' WHERE id=15")
        self.assertEqual(self.sync(), 1)
        self.cloud.verify.assert_called_with("uploads/sponsors/15-3.png", b"public", "image/png")
        self.cloud.put.assert_not_called()
        self.cloud.delete_logo.assert_not_called()

    def test_rollback_finishes_withdrawals_without_uploading_and_explicit_drain_retires_approved(self):
        self.add(11, 1, "approved")
        self.add(12, 1, "approved")
        self.assertEqual(self.sync(), 2)
        with patch.dict(os.environ, GOLDBACH_UPLOADS_CDN="0", GOLDBACH_DRAIN_UPLOADS="0"):
            self.add(13, 1, "approved")
            self.assertEqual(self.sync(), 0)
            with self.db:
                self.db.execute("UPDATE sponsor_logos SET state='withdrawn',revision=2 WHERE id=11")
            self.cloud.refresh_logo.side_effect = OSError("offline")
            self.assertEqual(self.sync(), 1)
            self.cloud.delete_logo.assert_called_once_with("uploads/sponsors/11-1.png")
            with self.db:
                self.db.execute("UPDATE logo_publications SET retry_at=0")
            self.cloud.refresh_logo.side_effect = None
            self.assertEqual(self.sync(), 1)
            self.cloud.delete_logo.assert_called_once()
            with patch.dict(os.environ, GOLDBACH_DRAIN_UPLOADS="1"):
                self.assertIn("sponsors/logo/12-1.png", sponsors.wall(self.path, "en", ""))
                self.assertEqual(self.sync(), 1)
                self.cloud.delete_logo.assert_called_with("uploads/sponsors/12-1.png")
                self.cloud.refresh_logo.assert_called_with("uploads/sponsors/12-1.png")
        self.assertEqual(self.cloud.put.call_count, 2)

    def test_concurrent_worker_edit_and_restart(self):
        self.add(10, 1, "approved")
        def edit(*args, **kwargs):
            self.assertEqual(self.sync(), 0)
            with self.db:
                self.db.execute("UPDATE sponsor_logos SET state='pending',revision=2 WHERE id=10")
        self.cloud.put.side_effect = edit
        self.cloud.delete_logo.side_effect = OSError("offline")
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.db.execute("SELECT phase FROM logo_publications").fetchone()[0], "delete")
        self.assertNotIn("/uploads/sponsors/", sponsors.wall(self.path, "zh", ""))
        self.cloud.delete_logo.side_effect = None
        with self.db:
            self.db.execute("UPDATE logo_publications SET retry_at=0")
            self.db.execute("UPDATE sponsor_logos SET state='approved',revision=3 WHERE id=10")
        self.cloud.put.side_effect = None
        self.assertEqual(self.sync(), 2)
        self.cloud.refresh_logo.assert_called_once_with("uploads/sponsors/10-1.png")
        self.assertIn("/uploads/sponsors/10-3.png", sponsors.wall(self.path, "zh", ""))
        with patch.dict(os.environ, GOLDBACH_IMAGE_CDN="0"):
            self.assertIn("../sponsors/logo/10-3.png", sponsors.wall(self.path, "zh", "../"))

    def test_background_worker_picks_up_approval_and_stops(self):
        self.add(10, 0, "pending")
        stop, uploaded = Event(), Event()
        self.cloud.verify.side_effect = lambda *_: uploaded.set()
        thread = flow.start(self.path, lambda *a, **k: (b"public", "image/png"), stop)
        try:
            with self.db:
                self.db.execute("UPDATE sponsor_logos SET state='approved',revision=1 WHERE id=10")
            self.assertTrue(uploaded.wait(12))
        finally:
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIn("/uploads/sponsors/10-1.png", sponsors.wall(self.path, "zh", ""))

    def test_staging_and_local_never_modify_production_objects(self):
        self.add(10, 1, "approved")
        for env in ("staging", "local"):
            with patch.dict(os.environ, WEB_ENV=env):
                self.assertEqual(self.sync(), 0)
        self.assertEqual(self.cloud.mock_calls, [])

    def test_permission_and_transient_delete_errors_back_off_and_log_sanitized_reason(self):
        from deploy.web.oss_cdn import CloudOperationError

        self.add(8, 2, "withdrawn")
        self.cloud.delete_logo.side_effect = CloudOperationError(
            "OSS delete", "uploads/sponsors/8-1.png", 403, "AccessDenied"
        )
        with patch.object(flow.time, "time", return_value=10_000):
            with self.assertLogs(flow.LOG, level="WARNING") as logs:
                processed, succeeded = flow._sync_batch(self.path, lambda *a, **k: (b"public", "image/png"))
            self.assertEqual((processed, succeeded), (1, 0))
            retry_1 = self.db.execute("SELECT retry_at FROM logo_publications WHERE logo_id=8").fetchone()[0]
            self.assertEqual(retry_1, 10_000 + flow.PERMISSION_BACKOFF_BASE)
            self.assertTrue(any("OSS delete: 403 AccessDenied" in msg for msg in logs.output))

            with self.db:
                self.db.execute("UPDATE logo_publications SET retry_at=0")
            self.sync()
            retry_2 = self.db.execute("SELECT retry_at FROM logo_publications WHERE logo_id=8").fetchone()[0]
            self.assertEqual(retry_2, 10_000 + flow.PERMISSION_BACKOFF_BASE * 2)

            with self.db:
                self.db.execute("UPDATE logo_publications SET retry_at=0")
            self.sync()
            retry_3 = self.db.execute("SELECT retry_at FROM logo_publications WHERE logo_id=8").fetchone()[0]
            self.assertEqual(retry_3, 10_000 + flow.MAX_RETRY_BACKOFF)

        # Once permissions are fixed, deletion succeeds and clears the failure streak.
        self.cloud.delete_logo.side_effect = None
        with self.db:
            self.db.execute("UPDATE logo_publications SET retry_at=0")
        processed, succeeded = flow._sync_batch(self.path, lambda *a, **k: (b"public", "image/png"))
        self.assertEqual((processed, succeeded), (1, 1))
        self.assertNotIn((str(self.path), 8, 1), flow._FAILURE_STREAKS)

        # Transient failures follow 60s -> 120s exponential backoff.
        self.add(9, 2, "withdrawn")
        self.cloud.delete_logo.side_effect = OSError("temporary reset")
        with patch.object(flow.time, "time", return_value=20_000):
            self.sync()
            t1 = self.db.execute("SELECT retry_at FROM logo_publications WHERE logo_id=9").fetchone()[0]
            self.assertEqual(t1, 20_000 + flow.TRANSIENT_BACKOFF_BASE)
            with self.db:
                self.db.execute("UPDATE logo_publications SET retry_at=0")
            self.sync()
            t2 = self.db.execute("SELECT retry_at FROM logo_publications WHERE logo_id=9").fetchone()[0]
            self.assertEqual(t2, 20_000 + flow.TRANSIENT_BACKOFF_BASE * 2)
