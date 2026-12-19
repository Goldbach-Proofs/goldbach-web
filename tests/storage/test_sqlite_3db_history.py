"""Historical exceptions are keyed by desk and identity, never aggregate counts alone."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

from ops import audit_sqlite_3db_history as history
from ops.sqlite_3db import convert, files

from tests.storage.test_sqlite_3db_migration import SnapshotFixture


class HistoryTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.report = self.parent / "summary.json"
        self.review = self.parent / "controlled.json"
        self.edit("platform", """
            INSERT INTO tasks(id,desk,route_id,module,file,statement,statement_sha256,
                              opened_at,created_at,updated_at)
            VALUES ('private-id','goldbach','private-route','m','f','secret-statement','s',0,0,0),
                   ('fallback','goldbach','default','n','g','secret-statement','s',0,0,0),
                   ('draft','goldbach','track','k','h','secret-statement','s',0,0,0);
            INSERT INTO jobs(id,kind,desk,target_id,payload_json,created_at)
            VALUES ('j','check_statement','goldbach','t','{}',0);
            INSERT INTO pending_task_drafts(job_id,desk,actor_id,handle,tasks_json,created_at)
            VALUES ('j','goldbach',1,'private-handle','[{"id":"draft","route_id":"track"}]',0);
        """)
        self.edit("verdicts", """
            INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                claimed_at,expires_at,absolute_expires_at,run_id,kind,verdict,finished_at)
            VALUES ('secret-token','absent','sha','private-handle','test-ip',1,2,3,300,'cut','ACCEPTED',1);
            INSERT INTO verdicts VALUES (100,1,'{"lemma_id":"absent","kind":"cut","verdict":"ACCEPTED"}');
            INSERT INTO verdicts VALUES (300,1,'{"lemma_id":"absent","kind":"cut","verdict":"ACCEPTED"}');
            INSERT INTO goldbach_baseline_replays VALUES (100,1,'r',2,200), (200,2,'r',3,300);
            INSERT INTO reductions VALUES (100,'absent','m','live',NULL);
            INSERT INTO cut_premises VALUES (100,1,'child');
        """)
        self.migrate()

    def run_audit(self):
        return history.audit(self.root, self.out, self.report, self.review)

    def test_positive_review_is_minimal_and_reports_are_private(self):
        before = self.snapshot()
        merged = {p: files.digest(p) for p in self.out.iterdir()}
        args = ["--backup-root", str(self.root), "--merged-dir", str(self.out),
                "--report", str(self.report), "--review", str(self.review)]
        self.assertEqual(history.main(args), 0)
        report = json.loads(self.report.read_text())
        self.assertTrue(report["通过"])
        self.assertEqual(report["源库解释线索"]["证据"]["裁决_两跳"], 1)
        self.assertEqual(report["源库解释线索"]["证据"]["拆题_旧活跃前提数"], 1)
        self.assertEqual(report["身份差异"]["租约无开题"]["原有"], 1)
        self.assertEqual(report["身份差异"]["平台任务无路线"]["原有"], 3)
        self.assertNotIn("private-", self.report.read_text())
        self.assertNotIn("secret-", self.report.read_text())
        self.assertEqual(json.loads(self.review.read_text()), [
            dict(desk="goldbach", id="private-id", route_id="private-route", status="open")])
        for path in (self.report, self.review):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(merged, {p: files.digest(p) for p in self.out.iterdir()})
        with self.assertRaises(FileExistsError):
            self.run_audit()

    def test_detect_equal_count_replacement_and_same_key_evidence_change(self):
        with closing(sqlite3.connect(self.out / convert.CORE)) as db, db:
            db.execute("UPDATE tasks SET route_id='other' WHERE id='private-id'")
            db.execute("UPDATE goldbach_leases SET lease_seq=90")
            db.execute("UPDATE desk_reductions SET state='superseded'")
            db.execute("UPDATE verdicts SET attempt=2 WHERE run_id=100")
        report = self.run_audit()
        self.assertFalse(report["通过"])
        self.assertFalse(self.review.exists())
        results = report["身份差异"]
        for rule in ("裁决无租约", "平台任务无路线", "租约无开题"):
            self.assertEqual(results[rule]["原有"], results[rule]["现有"])
            self.assertEqual((results[rule]["新增"], results[rule]["消失"]), (1, 1))
        self.assertEqual(results["拆题无租约"]["同身份所查证据变化"], 1)

    def test_no_output_in_or_over_sources_and_no_report_on_unmerged_log(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        for path in (self.root / "new", self.out / "new", alias / "new", self.report):
            with self.subTest(path=path), self.assertRaises(ValueError):
                history.audit(self.root, self.out, self.report, path)
        self.review.write_text("existing")
        with self.assertRaises(FileExistsError):
            self.run_audit()
        self.assertEqual(self.review.read_text(), "existing")
        self.review.unlink()
        for path in (self.paths["verdicts"], self.out / convert.CORE):
            sidecar = Path(str(path) + "-wal")
            sidecar.write_bytes(b"frame")
            with self.assertRaisesRegex(ValueError, "未合并日志"):
                self.run_audit()
            self.assertEqual(sidecar.read_bytes(), b"frame")
            sidecar.unlink()
        self.assertFalse(self.report.exists())

    def test_source_change_while_reading_prevents_report(self):
        original = history.collect

        def change(*args):
            result = original(*args)
            if not args[-1]:
                self.edit("verdicts", "DELETE FROM cut_premises")
            return result

        with patch.object(history, "collect", side_effect=change), self.assertRaisesRegex(ValueError, "已变化"):
            self.run_audit()
        self.assertFalse(self.report.exists())
        self.assertFalse(self.review.exists())
