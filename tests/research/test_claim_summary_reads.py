"""Settled points depend on historical aliases scoped to the original desk."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import board, core_postgres

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


class ClaimSummaryReadTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        with database(self.work / "goldbach.sqlite3") as db:
            # The current catalogue omits retired aliases and has a new owner
            # for "moved". Both original desks have kept their own bindings.
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,visibility,
                          opened_at,created_at,updated_at)
                          VALUES('moved','erdos','m','m.lean','m','sha','reserve',0,0,0)""")
            db.executemany("INSERT INTO goldbach_resolution_targets VALUES(?,?,?)", [
                ("goldbach", "a", "g"), ("goldbach", "retired", "g"), ("goldbach", "moved", "g"),
                ("goldbach", "nested", "a"), ("goldbach", "self", "self"),
                ("erdos", "moved", "h"),
            ])
            # Approval time, finish time and run ID all break ties. Insert the
            # later winner first so insertion order cannot decide the result.
            db.executemany("""
                INSERT INTO goldbach_leases(desk,lease_seq,token_hash,handle,ip_key,claimed_at,expires_at,
                    absolute_expires_at,gap,statement_sha256,run_id,points,kernel_verified_at,finished_at,
                    kind,verdict,reward_pool_id)
                VALUES(?,?,?,'worker','ip',1,2,3,?,'sha',?,?,?,?,?,?,?)
            """, [(row[0], i, str(i), *row[1:]) for i, row in enumerate([
                ("goldbach", "g",       35, 30, None, 20, "prove",  "ACCEPTED", None),
                ("goldbach", "a",       33, 31, 19,   25, "refute", "ACCEPTED", None),
                ("goldbach", "retired", 32, 32, 19,   24, "prove",  "ACCEPTED", None),
                ("goldbach", "moved",   31, 33, 19,   24, "prove",  "ACCEPTED", None),
                ("goldbach", "a",       34, 34, 18,   40, "prove",  "ACCEPTED", None),
                ("goldbach", "nested",  36, 35, 21,   30, "prove",  "ACCEPTED", None),
                ("goldbach", "self",    37, None, 3,   4, "prove",  "ACCEPTED", None),
                ("goldbach", "g",       38, 98, 2,     3, "cut",    "ACCEPTED", None),
                ("goldbach", "g",       39, 98, 2,     3, "prove",  "REJECTED", None),
                ("goldbach", "g",     None, 98, 2,     3, "prove",  "ACCEPTED", None),
                ("goldbach", "g",       40, 98, 2,     3, "prove",  "ACCEPTED", 1),
                ("erdos", "moved",      31, 87, 2,     3, "prove",  "ACCEPTED", None),
                ("erdos", "g",          32, 88, 2,     3, "prove",  "ACCEPTED", None),
            ], 31)])
            db.executemany("""
                INSERT INTO point_adjustments(desk,id,handle,points,reason,gap,effective_at,created_at)
                VALUES('goldbach',?,'worker',?,?,'adjusted',?,1)
            """, [(1, 99, "hard_flag:test", 1), (2, -1, "correction", 2),
                  (3, 15, "award", 10), (4, 16, "award", 10)])
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")

    def check_scoring(self):
        gap = dict(id="g", statement="g", proved=False, resolved=False, points=12, readiness="blocked_refuted",
                   claims_closed=True, claims_closed_reason="superseded_by_parent")
        desk = Desk.from_three_db(self.work, [gap], b"test")
        other = Desk.from_three_db(self.work, [], b"test", slug="erdos")
        with desk.transaction() as db:
            self.assertEqual(db.hidden_task_ids(), {"moved"})
            for key, now, expected in [
                ("g", 19, None), ("g", 20, 30), ("g", 24, 33), ("g", 30, 33),
                ("a", 30, 33), ("moved", 30, 33), ("retired", 30, 33),
                ("g", 40, 34), ("nested", 30, 35), ("self", 30, 1),
                ("adjusted", 9, None), ("adjusted", 10, 15), ("absent", 10, None),
            ]:
                with self.subTest(key=key, now=now):
                    summary = desk.claim_summary_for(db, key, now)
                    self.assertEqual(summary["settled_points"], expected)
            self.assertEqual(desk.claim_summary_for(db, "a", 30)["claim_history"]["total_claims"], 2)
        with other.transaction() as db:
            self.assertEqual(other.claim_summary_for(db, "h", 30)["settled_points"], 87)
            self.assertEqual(other.claim_summary_for(db, "g", 30)["settled_points"], 88)
        cache = board.BoardCache()
        app = SimpleNamespace(BOARD_CACHE=cache, DESK=desk, DESKS={"goldbach": desk})
        cache.snapshots[desk] = (time.monotonic() + 60, {"desk": {"assignments": {}}},
                                 {"by_id": {"g": gap}, "dependents": {}})
        detail = board.task_detail_cached(app, desk, "g")
        self.assertEqual(detail["readiness"], "blocked_refuted")
        self.assertTrue(detail["claims_closed"])
        self.assertIsNone(detail["points"])
        self.assertEqual(detail["settled_points"], 34)
        for alias in ("retired", "moved"):
            self.assertIsNone(board.task_detail_cached(app, desk, alias))

    def test_sqlite_scoped_aliases(self):
        self.check_scoring()

    def test_standalone_desk_only_shares_points_for_an_unambiguous_statement(self):
        gaps = [
            {"id": "p", "statement": "P"}, {"id": "p2", "statement": "P"},
            {"id": "not-p", "statement": "¬ (P)"},
            {"id": "q", "statement": "Q"}, {"id": "not-q", "statement": "¬ (Q)"},
        ]
        desk = Desk(self.parent / "legacy.sqlite3", gaps, b"test")
        with desk.transaction(write=True) as db:
            db.executemany("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,claimed_at,
                       expires_at,absolute_expires_at,run_id,finished_at,kind,verdict,points)
                VALUES(?,?,'sha','worker','ip',1,2,3,?,20,'refute','ACCEPTED',?)
            """, [("one", "not-p", 1, 7), ("two", "not-q", 2, 8)])
            for key, expected in [("p", None), ("p2", None), ("not-p", 7), ("q", 8), ("not-q", 8)]:
                self.assertEqual(desk.claim_summary_for(db, key, 20)["settled_points"], expected)

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_scoped_aliases(self):
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        core_postgres.close_pools()
        self.addCleanup(core_postgres.close_pools)
        self.check_scoring()
        self.assertEqual(core_postgres.pool_stats()["timeouts"], 0)
