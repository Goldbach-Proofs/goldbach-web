"""Exercise independent audits and offline app reads on generated 15-desk data."""
from contextlib import closing
import sqlite3

from ops import audit_sqlite_3db_history as history
from ops import compare_sqlite_3db_results as business
from ops import prepare_sqlite_3db as working
from ops import verify_sqlite_3db as independent
from ops.sqlite_3db import convert

if __package__:
    from .test_sqlite_3db_migration import SnapshotFixture
    from .test_sqlite_3db_staging import add_staging_desks
else:
    from test_sqlite_3db_migration import SnapshotFixture
    from test_sqlite_3db_staging import add_staging_desks


class StagingAuditTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        add_staging_desks(self)
        self.edit("contributor-links", """
            INSERT INTO sponsor_logos(id, owner, name, submitted, revision)
            VALUES (7,'mirror:7','fixture',0,13);
        """)
        self.migrate()

    def test_all_desks_in_independent_history_and_runtime_checks(self):
        before = self.snapshot()
        report = dict(sources={}, targets={}, integrity={})
        independent.verify(self.root, self.out, report)
        self.assertEqual(report["summary"]["source_files"], 23)
        self.assertEqual(report["summary"]["sequences"], 80)
        self.assertEqual(report["targets"][convert.CORE]["auxiliary"]["desk_sequences"], 75)
        for name in ("legendre", "sieve-parity", "planar-jacobian", "tfc"):
            self.assertEqual(report["sources"][name]["absent"]["verdicts"], 0)
            self.assertEqual(report["sources"][name]["tables"]["goldbach_task_openings"]["target_rows"], 1)
        result = history.audit(self.root, self.out, self.parent / "history.json")
        self.assertTrue(result["通过"])
        self.assertEqual(result["核对输入文件数"], 19)
        work = self.parent / "runtime"
        working.prepare(self.out, work)
        for runtime in (None, working.Lifecycle(work)):
            results = business.run(self.root, self.out, lifecycle=runtime)
            self.assertEqual(results["differences"], [])
            self.assertEqual(len(results["desk_coverage"]), 15)
            self.assertIn("tfc", results["desk_coverage"])
            self.assertIn("planar-jacobian", results["desk_coverage"])
            self.assertEqual(results["checks"]["全站/预发镜像标志及版本"]["old_items"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_detect_same_count_logo_change_and_unexpected_desk_verdict(self):
        with closing(sqlite3.connect(self.out / convert.CORE)) as db, db:
            db.execute("UPDATE mirrored_cdn_logos SET revision=14 WHERE logo_id=7")
        report = dict(sources={}, targets={}, integrity={})
        with self.assertRaisesRegex(ValueError, "逐值"):
            independent.verify(self.root, self.out, report)
        self.assertEqual((report["summary"]["missing_rows"], report["summary"]["extra_rows"]), (1, 1))
        self.assertEqual(business.run(self.root, self.out)["differences"], ["全站/预发镜像标志及版本"])
        with closing(sqlite3.connect(self.out / convert.CORE)) as db, db:
            db.execute("INSERT INTO verdicts(desk,run_id,attempt,body) VALUES('tfc',1,1,?)",
                       ('{"lemma_id":"shared","verdict":"ACCEPTED"}',))
        with self.assertRaisesRegex(ValueError, "tfc 未提供"):
            independent.verify(self.root, self.out, dict(sources={}, targets={}, integrity={}))
        result = history.audit(self.root, self.out, self.parent / "history.json")
        self.assertFalse(result["通过"])
        self.assertEqual(result["身份差异"]["裁决无租约"]["新增"], 1)
