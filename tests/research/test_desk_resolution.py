"""Compare resolution sets on independent, scoped SQLite and PostgreSQL desks."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import board, core_postgres

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


class DeskResolutionTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        with database(self.work / "goldbach.sqlite3") as db:
            for slug in ("goldbach", "erdos"):
                for run, (name, kind, verdict) in enumerate((
                    ("proof", None, "ACCEPTED"), ("proof", "prove", "REJECTED"),
                    ("other", "prove", "ACCEPTED"), ("cut", "cut", "ACCEPTED"),
                    ("wrong", "refute", "ACCEPTED"), ("failed", "prove", "REJECTED"),
                ), 1):
                    body = {"lemma_id": f"{slug}-{name}", "verdict": verdict}
                    if kind:
                        body["kind"] = kind
                    db.execute("INSERT INTO verdicts VALUES(?,?,1,?)", (slug, run, json.dumps(body).encode()))
                db.execute("INSERT INTO assembled_proofs VALUES(?,?,7,'{}')", (slug, f"{slug}-assembly"))
                db.execute("INSERT INTO goldbach_resolution_targets VALUES(?,?,?)",
                           (slug, f"{slug}-alias", f"{slug}-negative"))
                for seq, verdict in ((21, "ACCEPTED"), (22, "ACCEPTED"), (23, "REJECTED")):
                    gap = f"{slug}-negative" if seq != 23 else f"{slug}-failed"
                    db.execute("""
                        INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,handle,
                            ip_key,claimed_at,expires_at,absolute_expires_at,kind,verdict,run_id)
                        VALUES(?,?,?,?,'sha','a','ip',0,1,1,'refute',?,?)
                    """, (slug, seq, str(seq), gap, verdict, seq))
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")

    def read_sets(self, *, postgres=False):
        results = {}
        for slug in ("goldbach", "erdos"):
            desk = Desk.from_three_db(self.work, [], b"test", slug=slug)
            proved = {f"{slug}-{name}" for name in ("proof", "other", "assembly")}
            negative = {f"{slug}-negative"}
            with desk.transaction() as conn:
                with patch.object(conn, "execute", wraps=conn.execute) as execute:
                    results[slug] = desk.resolution_sets(conn)
                    if postgres:
                        execute.assert_called_once()
                self.assertEqual(results[slug], (proved | negative | {f"{slug}-alias"}, negative))
                self.assertEqual(desk.resolution_sets(conn, set()), (proved, set()))
                self.assertEqual(desk.resolution_sets(conn, {}), (proved, set()))
                self.assertEqual(desk.resolution_sets(conn, {"known": {}}), (proved | {"known"}, {"known"}))
            desk.gaps["static"] = {"id": "static", "refutation": {"status": "verified"}}
            cache = board.BoardCache()
            self.assertEqual(board.desk_resolved_fast(cache, desk), results[slug][0])
            self.assertEqual(board.desk_refuted_fast(cache, desk), negative | {"static"})
        return results

    def test_sqlite_resolution_and_supplied_refutations(self):
        self.read_sets()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_matches_sqlite_in_one_scoped_query_per_desk(self):
        expected = self.read_sets()
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        core_postgres.close_pools()
        self.addCleanup(core_postgres.close_pools)
        self.assertEqual(self.read_sets(postgres=True), expected)
        stats = core_postgres.pool_stats()
        self.assertEqual((stats["limit"], stats["busy"], stats["timeouts"]), (1, 0, 0))
