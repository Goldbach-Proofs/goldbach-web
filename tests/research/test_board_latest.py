"""The latest board summary must agree with the visible SQL history."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from deploy.desk import Desk
from deploy.web import board, core_postgres
from deploy.web.desk.postgres_scope import PostgresDesk
from deploy.web.desk.three_db import DeskConnection
from deploy.web.handler_get import GetRoutesMixin

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


class LatestBoardTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id='h'")
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")

    def check_history(self, *, postgres=False):
        desk = Desk.from_three_db(self.work, [{"id": "g", "statement": "g"}], b"test")
        app = SimpleNamespace(DESK=None, DESKS={"goldbach": desk}, RELEASE_SHA="local", TASK_ROUTE={},
                              BOARD_CACHE=board.BoardCache(), ZHIHU=SimpleNamespace(public_profiles=lambda _: {}))

        def insert(run, attempt, lemma, check_id, verdict="REJECTED"):
            # Embedded IDs deliberately disagree with the authoritative numeric SQL keys.
            body = dict(lemma_id=lemma, run_id=1000 - run, run_attempt=10 - attempt,
                        verdict=verdict, check_id=check_id, manifest={"note": "heavy"})
            with desk.transaction(write=True) as conn:
                conn.execute("INSERT INTO verdicts VALUES(?,?,?)", (run, attempt, json.dumps(body).encode()))

        def latest():
            return board.research_status(app, desk, compact=True, board=True, index=True)

        def ordered_summary():
            with desk.transaction() as conn:
                source, params = board.public_verdicts(conn)
                return [json.loads(body) for (body,) in conn.execute(
                    f"SELECT {board.verdict_summary()} FROM {source} ORDER BY run_id DESC, attempt DESC LIMIT ?",
                    (*params, 1),
                )]

        self.assertEqual(latest()["results"], [])
        insert(101, 1, "h", "hidden", "ACCEPTED")
        self.assertEqual(latest()["results"], [])
        insert(9, 9, "g", 123, "ACCEPTED")
        insert(10, 1, "retired", "007")
        insert(10, 2, "g", {"nested": [1]})
        queries = []
        execute = PostgresDesk.execute

        def trace(conn, sql, *args):
            queries.append(" ".join(sql.split()))
            return execute(conn, sql, *args)

        with patch.object(PostgresDesk, "execute", trace):
            data = latest()
        if postgres:
            self.assertTrue(any("FROM ranked WHERE position = 1" in q for q in queries))
            self.assertFalse(any("ORDER BY run_id DESC, attempt DESC LIMIT" in q for q in queries))
        self.assertEqual(data["results"], ordered_summary())
        self.assertEqual(data["counts"]["attempts"], 3)
        result, = data["results"]
        self.assertEqual((result["run_id"], result["run_attempt"], result["kind"]), (10, 2, "prove"))
        self.assertNotIn("manifest", result)
        gap = next(g for g in data["gaps"] if g["id"] == "g")
        self.assertTrue(gap["proved"])
        self.assertEqual(gap["latest"], result)
        result["check_id"]["nested"].append(2)
        self.assertEqual(gap["latest"]["check_id"], {"nested": [1]})
        history = board.research_status(app, desk, index=True)["results"]
        self.assertEqual([r["lemma_id"] for r in history], ["g", "retired", "g"])
        self.assertTrue(all("manifest" in r for r in history))
        for run, lemma, check_id in ((11, None, "007"), (12, 7, 123), (13, "7", None)):
            insert(run, 1, lemma, check_id)
            result, = latest()["results"]
            self.assertEqual((result["run_id"], result["check_id"]), (run, check_id))
            self.assertEqual([result], ordered_summary())

    def configure_postgres(self):
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)

    def check_manifest(self, *, postgres=False):
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            db.execute("UPDATE tasks SET visibility='public' WHERE id='h'")
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,visibility,
                          opened_at,created_at,updated_at)
                          VALUES('private','goldbach','p','p','p','sha-p','reserve',0,0,0)""")
            for slug, attempt, lemma, value in (
                ("goldbach", 1, "g", "current"), ("goldbach", 2, "private", "hidden"),
                ("goldbach", 3, "h", "moved"), ("goldbach", 4, "retired", "old"),
                ("goldbach", 5, "g", None), ("erdos", 1, "g", "other"),
                ("erdos", 6, "g", "other"),
            ):
                body = dict(lemma_id=lemma, manifest={"note": value} if value else None)
                db.execute("INSERT INTO verdicts VALUES(?,11,?,?)", (slug, attempt, json.dumps(body).encode()))
        if postgres:
            self.configure_postgres()
        desk = Desk.from_three_db(self.work, [dict(id="g", statement="g")], b"test")
        handler = SimpleNamespace(reply=lambda code, body: (code, json.loads(body)),
                                  public_json=lambda obj, **kw: (200, obj))

        def get(attempt):
            url = urlsplit(f"/api/record-manifest?run=11&attempt={attempt}")
            return GetRoutesMixin._get_api_record_manifest(handler, desk, url)

        with patch.object(DeskConnection, "hidden_task_ids", side_effect=AssertionError("full task scan")):
            self.assertEqual(get(1), (200, {"manifest": {"note": "current"}}))
            self.assertEqual(get(4), (200, {"manifest": {"note": "old"}}))
            for attempt in (2, 3, 5, 6, 7):
                self.assertEqual(get(attempt), (404, {"error": "manifest not found"}))
            self.assertEqual(get("1&run=12")[0], 400)

    def test_sqlite_reads_one_public_manifest(self):
        self.check_manifest()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_reads_one_public_manifest(self):
        self.check_manifest(postgres=True)

    def check_visibility(self, *, postgres=False):
        with database(self.work / "goldbach.sqlite3") as db:
            owners = ["a", "aa", "middle", "z"]
            if not postgres:
                # Simulate a legacy copy containing an orphaned task.
                db.execute("PRAGMA foreign_keys=OFF")
                owners.append("missing")
            db.executemany("INSERT INTO desks(slug,title_zh,title_en,created_at,visibility) VALUES(?,'','',0,?)",
                           [("a", "reserve"), ("aa", "public"), ("middle", "reserve"),
                            ("unused", "public"), ("z", "reserve")])
            for owner in owners:
                for visibility in ("hidden", "public", "reserve"):
                    tid = f"{owner}-{visibility}"
                    db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,visibility,
                                  opened_at,created_at,updated_at) VALUES(?,?,?,?,'','',?,0,0,0)""",
                               (tid, owner, tid, tid, visibility))
        if postgres:
            self.configure_postgres()
        desk = Desk.from_three_db(self.work, [dict(id="g", statement="g")], b"test")
        with desk.transaction() as conn:
            original = conn._db.execute("""
                SELECT t.id FROM main.tasks t LEFT JOIN main.desks d ON d.slug=t.desk
                WHERE t.visibility IS NOT 'public' OR d.visibility IS NOT 'public'
            """)
            hidden = conn.hidden_task_ids()
            self.assertEqual(hidden, frozenset(row[0] for row in original))
            self.assertNotIn("aa-public", hidden)
            self.assertIn("a-public", hidden)
            self.assertIn("z-public", hidden)
            if not postgres:
                self.assertIn("missing-public", hidden)

    def test_sqlite_global_visibility(self):
        self.check_visibility()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_global_visibility(self):
        self.check_visibility(postgres=True)

    def check_large_history(self):
        desk = Desk.from_three_db(self.work, [dict(id="g", statement="g")], b"test")
        app = SimpleNamespace(DESK=None, DESKS={"goldbach": desk}, RELEASE_SHA="local", TASK_ROUTE={},
                              BOARD_CACHE=board.BoardCache(), ZHIHU=SimpleNamespace(public_profiles=lambda _: {}))
        special = 'L-中文-"quoted"-\\path'
        with desk.transaction(write=True) as conn:
            for run, lemma in enumerate(("g", None, special, "retired", "h"), 1):
                body = dict(lemma_id=lemma, verdict="ACCEPTED", run_id=run, run_attempt=1)
                conn.execute("INSERT INTO verdicts VALUES(?,1,?)", (run, json.dumps(body).encode()))
        handler = SimpleNamespace(headers={}, reply=lambda code, body: (code, json.loads(body)))

        def page(query):
            url = urlsplit("/api/records?" + query)
            status, result = GetRoutesMixin._get_api_records(handler, desk, url)
            self.assertEqual(status, 200)
            self.assertEqual(result["total"], 3)
            return result

        # Exercise both sides of the cutoff and exceed both drivers' bind limits.
        for size in (512, 513, 70_000):
            hidden = frozenset({"h", special} | {f"reserved-{i}" for i in range(size-2)})
            with self.subTest(size=size), patch.object(DeskConnection, "hidden_task_ids", return_value=hidden):
                first = page("view=summary&page=1&limit=1")
                self.assertEqual(first["results"][0]["lemma_id"], "retired")
                self.assertEqual((first["pages"], first["next"]), (3, "4-1"))
                rest = page("before=" + first["next"])
                self.assertEqual([v["lemma_id"] for v in rest["results"]], [None, "g"])
                history = board.research_status(app, desk, compact=True, board=True, index=True)
                self.assertEqual(history["counts"]["attempts"], 3)
                self.assertEqual(history["results"][0]["lemma_id"], "retired")
            # Same cardinality, different visibility. A cached board must
            # never return an item that has just been removed from public view.
            changed = hidden.difference({"h"}).union({"retired"})
            with self.subTest(swapped=size), patch.object(DeskConnection, "hidden_task_ids", return_value=changed):
                history = board.research_status(app, desk, compact=True, board=True, index=True)
                self.assertEqual(history["counts"]["attempts"], 3)
                self.assertEqual(history["results"][0]["lemma_id"], "h")

    def test_sqlite_bounded_visibility_parameters(self):
        self.check_large_history()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_bounded_visibility_parameters(self):
        self.configure_postgres()
        self.check_large_history()

    def test_sqlite_keeps_ordered_query(self):
        self.check_history()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_reuses_newest_visible_index_row(self):
        self.configure_postgres()
        self.check_history(postgres=True)
