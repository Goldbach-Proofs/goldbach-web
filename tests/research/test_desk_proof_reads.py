"""Board dependencies use the desk's live proofs, including non-public history."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import board, core_postgres

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


def result(lemma, verdict="ACCEPTED", **values):
    return json.dumps(dict(lemma_id=lemma, verdict=verdict, **values)).encode()


class BoardProofReadTests(unittest.TestCase):
    def test_legacy_desk_without_verdicts_then_restored_history(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        desk = Desk(root / "legacy.sqlite3", [], b"test")
        with desk.transaction(write=True) as db:
            self.assertEqual(desk.resolution_sets(db, {"known"}), ({"known"}, {"known"}))
            db.execute("CREATE TABLE verdicts(run_id INTEGER, attempt INTEGER, body BLOB)")
            db.execute("INSERT INTO verdicts VALUES(1,1,?)", (result("restored"),))
            self.assertEqual(desk.resolution_sets(db, {}), ({"restored"}, set()))

    def exercise(self, *, postgres=False):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,visibility,
                          opened_at,created_at,updated_at)
                          VALUES('private','goldbach','p','p','p','sha-p','reserve',0,0,0)""")
            db.execute("INSERT INTO goldbach_task_openings VALUES('goldbach','follow',1)")
            db.execute("INSERT INTO assembled_proofs VALUES('goldbach','assembled',5,'{}')")
            db.execute("INSERT INTO goldbach_resolution_targets VALUES('goldbach','alias','retired')")
            db.executemany("INSERT INTO verdicts VALUES('goldbach',?,?,?)", [
                (1, 1, result("g")), (1, 2, result("g", "REJECTED")),
                (2, 1, result("private", head_sha="private-head")),
                (3, 1, result("h", head_sha="moved-head")),
                (4, 1, result(None)), (5, 1, None), (6, 1, result("cut", kind="cut")),
                (7, 1, result("refute", kind="refute")), (8, 1, result("retired", kind=None)),
            ])
            db.execute("INSERT INTO verdicts VALUES('erdos',1,1,?)", (result("g"),))
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        if postgres:
            creds = self.parent / "creds"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
            pg.PostgresFixture.configure_core(self, creds)
            core_postgres.close_pools()
            self.addCleanup(core_postgres.close_pools)
        desk = Desk.from_three_db(self.work, [
            {"id": "g", "statement": "g"}, {"id": "follow", "statement": "follow", "depends_on": ["g"]},
        ], b"test")
        app = SimpleNamespace(DESK=None, DESKS={"goldbach": desk}, TASK_ROUTE={}, RELEASE_SHA="local",
                              BOARD_CACHE=board.BoardCache(), ZHIHU=SimpleNamespace(public_profiles=lambda _: {}))
        cache = app.BOARD_CACHE

        def check(proved, *, refreshed=True):
            with desk.transaction() as conn:
                previous = desk.proved_gaps(conn)
                self.assertEqual(previous, {None, "assembled", "private", "h", "retired"} | proved)
                with patch.object(conn, "execute", wraps=conn.execute) as query:
                    resolved, refuted = desk.resolution_sets(conn, {"known": {}})
                    if postgres:
                        query.assert_called_once()
                self.assertEqual(refuted, {"known"})
                self.assertEqual(resolved, previous | {"alias", "known"})
            data = board.research_status(app, desk, board=True, index=True, compact=True)
            self.assertEqual(data["counts"]["attempts"], 7)
            self.assertEqual(data["results"][0]["lemma_id"], "retired")
            public = json.dumps([data, cache.verdict_cache[desk][1]])
            for marker in ('"private"', '"h"', "private-head", "moved-head"):
                self.assertNotIn(marker, public)
            if refreshed:
                current = next(g for g in data["gaps"] if g["id"] == "g")
                self.assertEqual(current["proved"], "g" in proved)
                self.assertEqual(current["latest"]["verdict"], "REJECTED")
            follow = next(g for g in data["gaps"] if g["id"] == "follow")
            self.assertEqual(follow.get("unproved_deps", []), [] if "g" in proved else ["g"])

        check({"g"})
        # Both changes keep count/max(run)/max(attempt) and the hidden IDs.
        # A public index hit must never decide internal dependency readiness.
        with desk.transaction(write=True) as conn:
            conn.execute("UPDATE verdicts SET body=? WHERE run_id=1 AND attempt=1", (result("g", "REJECTED"),))
        check(set(), refreshed=False)
        cache.invalidate(desk, verdicts=True)
        check(set())
        with desk.transaction(write=True) as conn:
            conn.execute("DELETE FROM verdicts WHERE run_id=1 AND attempt=1")
            conn.execute("INSERT INTO verdicts VALUES(1,1,?)", (result("g"),))
        check({"g"}, refreshed=False)
        cache.invalidate(desk, verdicts=True)
        check({"g"})
        other = Desk.from_three_db(self.work, [], b"test", slug="erdos")
        with other.transaction() as db:
            self.assertEqual(other.resolution_sets(db), ({"g"}, set()))

    def test_sqlite_history(self):
        self.exercise()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_history(self):
        self.exercise(postgres=True)

    def test_prepare_task_prefetches_external_state_before_transaction(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        desk = Desk(
            root / "legacy.sqlite3",
            [{"id": "L1", "statement": "theorem L1 : True := trivial", "module": "Goldbach.L1", "role": "lemma"}],
            b"test",
        )
        in_tx = False
        nested_calls = []
        orig_tx = desk.transaction

        def tracked_tx(write=False):
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                nonlocal in_tx
                in_tx = True
                try:
                    with orig_tx(write=write) as conn:
                        yield conn
                finally:
                    in_tx = False

            return _cm()

        desk.transaction = tracked_tx
        desk.external_resolved_fn = lambda: (nested_calls.append(in_tx), set())[1]
        desk.external_refuted_fn = lambda: (nested_calls.append(in_tx), set())[1]
        status, body = desk.dispatch("/api/desk/prepare-task", {"gap": "L1", "kind": "prove"}, {}, "127.0.0.1", b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(body["gap"]["id"], "L1")
        self.assertEqual(nested_calls, [False, False])

    def test_research_status_non_board_does_not_mutate_cached_rankings(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        desk = Desk(root / "legacy.sqlite3", [{"id": "g", "statement": "g"}], b"test")
        raw_rankings = {"all_time": [{"handle": "alice", "points": 10}], "hour": [{"handle": "bob", "points": 5}]}
        desk.public_status = lambda: {
            "rankings": raw_rankings,
            "agent_rankings": {"providers": [], "models": [], "harnesses": []},
            "activities": [],
            "assignments": {},
        }
        zhihu = SimpleNamespace(public_profiles=lambda handles: {"alice": {"name": "Alice"}})
        app = SimpleNamespace(
            DESK=None,
            DESKS={"goldbach": desk},
            TASK_ROUTE={},
            RELEASE_SHA="local",
            BOARD_CACHE=board.BoardCache(),
            ZHIHU=zhihu,
        )
        data = board.research_status(app, desk, board=False, index=False, compact=False)
        self.assertEqual(data["desk"]["rankings"]["all_time"][0]["zhihu"], {"name": "Alice"})
        cached_rankings = app.BOARD_CACHE.rankings_snapshots[desk][1][0]
        self.assertNotIn("zhihu", cached_rankings["all_time"][0])
