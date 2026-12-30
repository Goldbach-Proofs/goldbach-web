"""Batch 4 P0-C regression tests: share/my-proofs batching and /api/records batching + ETag."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "deploy"))

from deploy import reductions
from deploy.desk import Desk
from deploy.web import board, core_postgres, share
from deploy.web.control_plane.store import PlatformStore
from deploy.web.handler_get import GetRoutesMixin
from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, database, raw_copy


def _make_three_db_work(parent: Path, seed_fn=None) -> Path:
    work = parent / "work"
    work.mkdir()
    raw_copy(work)
    if seed_fn is not None:
        with database(work / "goldbach.sqlite3") as core:
            seed_fn(core)
    (work / "workspace.json").write_text(json.dumps(bootstrap(work)), encoding="utf-8")
    return work


class Batch4P0CShareBatchingTests(unittest.TestCase):
    def test_three_db_share_credited_gaps_and_top_lemmas_batch_across_desks(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            now = int(time.time())
            g1 = {"id": "g", "statement": "theorem g1 : True := by trivial", "module": "M.G1",
                  "brief": {"zh": "金牌引理", "en": "Gold lemma"}}
            g2 = {"id": "h", "statement": "theorem e1 : True := by trivial", "module": "M.E1",
                  "brief": {"zh": "埃尔德什引理", "en": "Erdos lemma"}}
            sha1 = reductions.digest(g1["statement"])
            sha2 = reductions.digest(g2["statement"])

            def seed(core):
                core.execute("UPDATE tasks SET module=?, statement=?, statement_sha256=? WHERE id='g'",
                             ("M.G1", g1["statement"], sha1))
                core.execute("UPDATE tasks SET module=?, statement=?, statement_sha256=? WHERE id='h'",
                             ("M.E1", g2["statement"], sha2))
                core.execute("DELETE FROM goldbach_leases")
                core.execute(
                    """
                    INSERT INTO goldbach_leases(
                        desk, lease_seq, token_hash, gap, handle, github_uid, ip_key,
                        claimed_at, expires_at, absolute_expires_at,
                        pr, head, kind, statement_sha256, target_module,
                        model, harness, harness_version, agent_reported,
                        points, run_id, received_at, submitted_at, finished_at, verdict
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    ("goldbach", 1, "tok1", "g", "Alice", 101, "ip",
                     now - 20, now + 60, now + 600,
                     1, "a" * 40, "prove", sha1, "M.G1",
                     "claude", "cli", "1", 1,
                     25, 1001, now - 10, now - 10, now - 5, "ACCEPTED"),
                )
                core.execute(
                    """
                    INSERT INTO goldbach_leases(
                        desk, lease_seq, token_hash, gap, handle, github_uid, ip_key,
                        claimed_at, expires_at, absolute_expires_at,
                        pr, head, kind, statement_sha256, target_module,
                        model, harness, harness_version, agent_reported,
                        points, run_id, received_at, submitted_at, finished_at, verdict
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    ("erdos", 2, "tok2", "h", "alice", 101, "ip",
                     now - 20, now + 60, now + 600,
                     2, "b" * 40, "prove", sha2, "M.E1",
                     "gpt", "cli", "1", 1,
                     40, 2001, now - 10, now - 10, now - 5, "ACCEPTED"),
                )

            work = _make_three_db_work(parent, seed)
            store = PlatformStore(parent / "cp", three_db_dir=work)
            try:
                desk_g = Desk.from_three_db(work, [g1], b"secret", slug="goldbach")
                desk_e = Desk.from_three_db(work, [g2], b"secret", slug="erdos")

                batched_gaps = share.three_db_share_credited_gaps(store, [desk_g, desk_e], "Alice")
                self.assertEqual(batched_gaps["goldbach"][0], ["g"])
                self.assertEqual(batched_gaps["erdos"][0], ["h"])

                batched_top = share.three_db_share_top_lemmas(store, [desk_g, desk_e], "Alice", "en", limit=3)
                self.assertEqual(batched_top["goldbach"][0]["id"], "g")
                self.assertEqual(batched_top["goldbach"][0]["brief"], "Gold lemma")
                self.assertEqual(batched_top["erdos"][0]["id"], "h")
                self.assertEqual(batched_top["erdos"][0]["points"], 40)

                # handle_card_ratings must use batched credited_gaps instead of calling per-desk share_credited_gaps.
                cache = board.BoardCache()
                public = [(desk_g, "Goldbach"), (desk_e, "Erdos")]
                with patch.object(share, "share_credited_gaps", side_effect=AssertionError("per-desk call")):
                    res = share.handle_card_ratings(
                        cache,
                        public,
                        lambda _d: {},
                        "Alice",
                        overview_counts=lambda pubs: {"published": 2, "accepted": 2},
                        site_rankings=lambda pubs: share.three_db_share_rankings(store, pubs),
                        credited_gaps=lambda ds, h: share.three_db_share_credited_gaps(store, ds, h),
                    )
                self.assertEqual(res["credited"], {"goldbach": {"g"}, "erdos": {"h"}})
                self.assertEqual(res["desk_counts"], {"goldbach": 1, "erdos": 1})

                # share_card_payload must also use batched credited_gaps & top_lemmas without per-desk calls.
                ident = {"handle": "Alice", "name": "Alice", "avatar_url": "", "github_id": 101}
                with (
                    patch.object(share, "share_credited_gaps", side_effect=AssertionError("per-desk credited")),
                    patch.object(share, "share_top_lemmas", side_effect=AssertionError("per-desk top")),
                ):
                    card = share.share_card_payload(
                        cache,
                        public,
                        lambda _d: {},
                        ident,
                        "en",
                        overview_counts=lambda pubs: {"published": 2, "accepted": 2},
                        site_rankings=lambda pubs: share.three_db_share_rankings(store, pubs),
                        credited_gaps=lambda ds, h: share.three_db_share_credited_gaps(store, ds, h),
                        top_lemmas=lambda ds, h, lng: share.three_db_share_top_lemmas(store, ds, h, lng),
                    )
                self.assertEqual([item["id"] for item in card["lemmas"]], ["h", "g"])
            finally:
                store.close()

    def test_cached_lightweight_desk_topology_reuses_result(self):
        cache = board.BoardCache()

        class _Desk:
            slug = "goldbach"
            gaps = {"L-1": {"id": "L-1", "route_id": "r1"}, "L-2": {"id": "L-2", "depends_on": ["L-1"]}}

        desk = _Desk()
        calls = 0
        orig = share._lightweight_desk_topology

        def counting(d):
            nonlocal calls
            calls += 1
            return orig(d)

        with patch.object(share, "_lightweight_desk_topology", side_effect=counting):
            t1 = share._cached_lightweight_desk_topology(cache, desk)
            t2 = share._cached_lightweight_desk_topology(cache, desk)
        self.assertEqual(calls, 1)
        self.assertEqual(t1, t2)


class Batch4P0CRecordsBatchingTests(unittest.TestCase):
    def test_records_batches_certificates_annotations_caches_count_and_uses_public_json(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            gap = {"id": "g", "statement": "theorem c : True := by trivial", "module": "M.Cert"}
            now = int(time.time())
            head = "c" * 40
            sha = reductions.digest(gap["statement"])

            def seed(core):
                core.execute("UPDATE tasks SET module=?, statement=?, statement_sha256=? WHERE id='g'",
                             ("M.Cert", gap["statement"], sha))
                core.execute("DELETE FROM goldbach_leases")
                core.execute(
                    """
                    INSERT INTO goldbach_leases(
                        desk, lease_seq, token_hash, gap, handle, github_uid, ip_key,
                        claimed_at, expires_at, absolute_expires_at,
                        pr, head, kind, statement_sha256, target_module,
                        model, harness, harness_version, agent_reported,
                        points, run_id, received_at, submitted_at, finished_at, verdict
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    ("goldbach", 1, "tok-c", "g", "Bob", 202, "ip",
                     now - 30, now + 60, now + 600,
                     5, head, "prove", sha, "M.Cert",
                     "gemini", "agy", "2.0", 1,
                     10, 500, now - 20, now - 20, now - 10, "ACCEPTED"),
                )

            work = _make_three_db_work(parent, seed)
            desk = Desk.from_three_db(work, [gap], b"secret", slug="goldbach")
            with desk.transaction(write=True) as conn:
                v_ok = {
                    "lemma_id": "g",
                    "kind": "prove",
                    "verdict": "ACCEPTED",
                    "run_id": 500,
                    "run_attempt": 1,
                    "head_sha": head,
                    "manifest": {"rests_on": [{"module": "M.Cert"}], "defs": []},
                }
                v_rej = {
                    "lemma_id": "g",
                    "kind": "prove",
                    "verdict": "REJECTED",
                    "run_id": 501,
                    "run_attempt": 1,
                    "head_sha": head,
                }
                conn.execute("INSERT INTO verdicts VALUES(500, 1, ?)", (json.dumps(v_ok).encode(),))
                conn.execute("INSERT INTO verdicts VALUES(501, 1, ?)", (json.dumps(v_rej).encode(),))

            cache = board.BoardCache()
            captured = []

            def fake_public_json(payload, cache="public, max-age=10"):
                captured.append((payload, cache))
                return (200, payload, cache)

            handler = SimpleNamespace(
                APP=SimpleNamespace(BOARD_CACHE=cache),
                headers={},
                public_json=fake_public_json,
                reply=lambda code, body, **kw: (code, json.loads(body), kw),
            )
            url = urlsplit("/api/records?view=summary&page=1&limit=12")
            with patch.object(desk, "certificate_record", side_effect=AssertionError("must use batch eligibility")):
                status, payload, cc = GetRoutesMixin._get_api_records(handler, desk, url)
            self.assertEqual(status, 200)
            self.assertEqual(cc, "public, max-age=10")
            self.assertEqual(payload["total"], 2)
            by_run = {r["run_id"]: r for r in payload["results"]}
            self.assertIs(by_run[500]["certificate"], True)
            self.assertIs(by_run[501]["certificate"], False)
            self.assertEqual(by_run[500]["agent"]["model"], "gemini")
            self.assertEqual(by_run[500]["agent"]["source"], "self_reported")

            # Second call with unchanged verdict_gen hits cached total without running COUNT(*).
            self.assertTrue(getattr(cache, "_records_total_cache", None))
            status2, payload2, _ = GetRoutesMixin._get_api_records(handler, desk, url)
            self.assertEqual(status2, 200)
            self.assertEqual(payload2["total"], 2)

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_share_and_records_batching(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        parent = self.parent
        now = int(time.time())
        g1 = {"id": "g", "statement": "theorem g1 : True := by trivial", "module": "M.G1",
              "brief": {"zh": "金牌引理", "en": "Gold lemma"}}
        g2 = {"id": "h", "statement": "theorem e1 : True := by trivial", "module": "M.E1",
              "brief": {"zh": "埃尔德什引理", "en": "Erdos lemma"}}
        sha1 = reductions.digest(g1["statement"])
        sha2 = reductions.digest(g2["statement"])
        head1 = "a" * 40
        head2 = "b" * 40

        def seed(core):
            core.execute("UPDATE tasks SET module=?, statement=?, statement_sha256=? WHERE id='g'",
                         ("M.G1", g1["statement"], sha1))
            core.execute("UPDATE tasks SET module=?, statement=?, statement_sha256=? WHERE id='h'",
                         ("M.E1", g2["statement"], sha2))
            core.execute("DELETE FROM goldbach_leases")
            core.execute(
                """
                INSERT INTO goldbach_leases(
                    desk, lease_seq, token_hash, gap, handle, github_uid, ip_key,
                    claimed_at, expires_at, absolute_expires_at,
                    pr, head, kind, statement_sha256, target_module,
                    model, harness, harness_version, agent_reported,
                    points, run_id, received_at, submitted_at, finished_at, verdict
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("goldbach", 1, "tok1", "g", "Alice", 101, "ip",
                 now - 20, now + 60, now + 600,
                 1, head1, "prove", sha1, "M.G1",
                 "claude", "cli", "1", 1,
                 25, 1001, now - 10, now - 10, now - 5, "ACCEPTED"),
            )
            core.execute(
                """
                INSERT INTO goldbach_leases(
                    desk, lease_seq, token_hash, gap, handle, github_uid, ip_key,
                    claimed_at, expires_at, absolute_expires_at,
                    pr, head, kind, statement_sha256, target_module,
                    model, harness, harness_version, agent_reported,
                    points, run_id, received_at, submitted_at, finished_at, verdict
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("erdos", 2, "tok2", "h", "alice", 101, "ip",
                 now - 20, now + 60, now + 600,
                 2, head2, "prove", sha2, "M.E1",
                 "gpt", "cli", "1", 1,
                 40, 2001, now - 10, now - 10, now - 5, "ACCEPTED"),
            )
            v_ok = {
                "lemma_id": "g", "kind": "prove", "verdict": "ACCEPTED",
                "run_id": 1001, "run_attempt": 1, "head_sha": head1,
                "manifest": {"rests_on": [{"module": "M.G1"}], "defs": []},
            }
            core.execute("INSERT INTO verdicts VALUES('goldbach', 1001, 1, ?)", (json.dumps(v_ok).encode(),))

        self.work = _make_three_db_work(parent, seed)
        creds = parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)

        store = PlatformStore(parent / "cp", three_db_dir=self.work)
        self.addCleanup(store.close)
        desk_g = Desk.from_three_db(self.work, [g1], b"secret", slug="goldbach")
        desk_e = Desk.from_three_db(self.work, [g2], b"secret", slug="erdos")

        batched_gaps = share.three_db_share_credited_gaps(store, [desk_g, desk_e], "Alice")
        self.assertEqual(batched_gaps["goldbach"][0], ["g"])
        self.assertEqual(batched_gaps["erdos"][0], ["h"])

        batched_top = share.three_db_share_top_lemmas(store, [desk_g, desk_e], "Alice", "en", limit=3)
        self.assertEqual(batched_top["goldbach"][0]["id"], "g")
        self.assertEqual(batched_top["erdos"][0]["id"], "h")

        cache = board.BoardCache()
        handler = SimpleNamespace(
            APP=SimpleNamespace(BOARD_CACHE=cache),
            headers={},
            public_json=lambda payload, cache="public, max-age=10": (200, payload, cache),
            reply=lambda code, body, **kw: (code, json.loads(body), kw),
        )
        status, payload, _ = GetRoutesMixin._get_api_records(
            handler, desk_g, urlsplit("/api/records?view=summary&page=1&limit=12"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 1)
        self.assertIs(payload["results"][0]["certificate"], True)
        self.assertEqual(payload["results"][0]["agent"]["model"], "claude")


if __name__ == "__main__":
    unittest.main()
