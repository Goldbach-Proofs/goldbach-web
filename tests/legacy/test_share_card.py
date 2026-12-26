"""Share card identity gating and payload. Run with python -B -m unittest tests.legacy.test_share_card."""

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tests import DEPLOY, ROOT, enable_deploy_imports

enable_deploy_imports()
import zhihu_oauth as oauth  # noqa: E402

HOST = {"Host": "www.goldbach.tech"}


class ShareIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "identity.sqlite3"
        self.config = {"app_id": "1043", "app_key": "dummy-test-secret"}
        self.app = oauth.ZhihuOAuth(self.db, self.config)

    def session(self, subject=None, lifetime=600):
        token = "session-token-" + secrets.token_urlsafe(16)
        profile = json.dumps({"subject": subject, "name": "测试昵称", "avatar_url": "", "profile_url": ""}) if subject else None
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO sessions(sid,csrf,lang,expires,subject,profile) VALUES(?,?,?,?,?,?)",
                       (oauth.digest(token), "csrf", "zh", int(time.time()) + lifetime, subject, profile))
        return f"{oauth.COOKIE}={token}"

    def link(self, subject="123", handle="alice"):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO links VALUES(?,?,?,?,?,?)", (subject, 77, handle, "测试昵称", "", ""))

    def test_states_follow_the_zhihu_session_and_github_link(self):
        self.assertEqual(self.app.share_identity(HOST), ("login", None))
        self.assertEqual(self.app.share_identity({**HOST, "Cookie": self.session()}), ("login", None))
        self.assertEqual(self.app.share_identity({**HOST, "Cookie": self.session("123")}), ("link", None))
        self.link()
        state, identity = self.app.share_identity({**HOST, "Cookie": self.session("123")})
        self.assertEqual(state, "ready")
        self.assertEqual(identity, {"handle": "alice", "name": "测试昵称", "avatar_url": "", "profile_url": "",
                                     "github_id": 77})

    def test_expired_other_host_and_unconfigured_states(self):
        self.link()
        self.assertEqual(self.app.share_identity({**HOST, "Cookie": self.session("123", lifetime=-1)}), ("login", None))
        self.assertEqual(self.app.share_identity({"Host": "www.movan.tech", "Cookie": self.session("123")}),
                         ("canonical", None))
        bare = oauth.ZhihuOAuth(self.db, None)
        self.assertEqual(bare.share_identity(HOST), ("unavailable", None))

    def test_card_next_step_returns_to_the_share_card(self):
        status, headers, body = self.app.handle("GET", oauth.BASE, {"lang": "zh", "next": "card"}, HOST)
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        csrf = re.search(r'name="csrf" value="([^"]+)"', body.decode())[1]
        self.assertIn('name="next" value="card"', body.decode())
        status, headers, _ = self.app.handle("POST", oauth.BASE + "/start", {"csrf": csrf, "next": "card"},
                                             {**HOST, "Cookie": cookie, "Origin": oauth.ORIGIN}, network="fixture")
        self.assertEqual(status, 303)
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        with patch.object(oauth, "exchange_profile", return_value={
                "subject": "123", "name": "测试昵称", "avatar_url": "", "profile_url": ""}):
            status, headers, _ = self.app.handle("GET", oauth.BASE + "/callback",
                                                 {"state": state, "authorization_code": "code"},
                                                 {**HOST, "Cookie": cookie})
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?lang=zh#share-card")
        self.assertEqual(oauth.ZhihuOAuth.destination("card", "en"), "/?lang=en#share-card")
        self.assertEqual(oauth.ZhihuOAuth.destination("sponsors", "zh"), "/auth/zhihu?lang=zh")


class SharePayloadTests(unittest.TestCase):
    FILES = ("server.py", "desk.py", "reductions.py", "landau.py", "presence.py", "zhihu_oauth.py",
             "github_identity.py", "sponsors.py", "participant_billing.py", "donations.py", "donations.css", "qr.py", "site.js", "site.css",
             "share-card.js", "share-card.css", "agent-icons.svg", "model-aliases.json", "join.txt", "join-zh.txt",
             "zh.html", "en.html")
    SCRIPT = """
import json, time
from server import DESK, share_card_payload
now = int(time.time())
gap = next(iter(DESK.gaps))
with DESK.transaction(write=True) as conn:
    for token, handle, run, points in (("t1", "Alice", 1, 7), ("t2", "bob", 2, 3)):
        conn.execute('''INSERT INTO goldbach_leases (token_hash, gap, statement_sha256, handle, ip_key,
                       claimed_at, expires_at, absolute_expires_at, run_id, finished_at, verdict, points)
                       VALUES (?, ?, 'hash', ?, 'net', 0, 0, 0, ?, ?, 'ACCEPTED', ?)''',
                     (token, gap, handle, run, now - 60, points))
identity = {"handle": "alice", "name": "爱丽丝", "avatar_url": "https://picx.zhimg.com/avatar.jpg",
            "profile_url": "", "github_id": 77}
stranger = {"handle": "carol", "name": "卡罗尔", "avatar_url": "", "profile_url": "", "github_id": 78}
print(json.dumps({"gap": gap, "zh": share_card_payload(DESK, identity, "zh"),
                  "en": share_card_payload(DESK, identity, "en"),
                  "none": share_card_payload(DESK, stranger, "zh")}, ensure_ascii=False))
"""

    def test_public_desk_totals_and_top_proofs(self):
        from deploy.web import share

        def rankings(cache, desk):
            rows = [{"handle": "Alice" if desk == 1 else "alice", "accepted": 2,
                     "points": 3 * desk, "latest_accepted_at": desk}]
            if desk == 1:
                rows.append({"handle": "bob", "accepted": 1, "points": 8, "latest_accepted_at": 4})
            return {"all_time": rows}, {}

        def top(desk, handle, lang):
            if desk == 1:
                return [
                    {"id": "A-big", "points": 120, "finished_at": 10},
                    {"id": "A-tie", "points": 40, "finished_at": 50},
                ]
            return [
                {"id": "B-tie", "points": 40, "finished_at": 90},
                {"id": "B-new-small", "points": 5, "finished_at": 999},
            ]

        identity = {"handle": "ALICE", "name": "Alice", "avatar_url": "", "github_id": 77}
        with patch.object(share, "rankings_snapshot", rankings), patch.object(share, "share_top_lemmas", top):
            card = share.share_card_payload(None, [(1, "A"), (2, "B")],
                                            lambda d: {"counts": {"published": d + 2, "accepted": d}},
                                            identity, "en")
        self.assertEqual([cell["value"] for cell in card["stats"]], ["1", "9", "4"])
        self.assertEqual(card["desk_count"], 2)
        self.assertEqual(card["overview"], {"desks": 2, "published": 7, "accepted": 3})
        self.assertEqual(
            [(item["desk"], item["id"], item["points"]) for item in card["lemmas"]],
            [("A", "A-big", 120), ("B", "B-tie", 40), ("A", "A-tie", 40)],
        )

    def test_share_card_skips_cold_snapshots_when_overview_counts_provided_and_caches_summary(self):
        from deploy.web import board, share

        cache = board.BoardCache()
        # Desk 1 already has a cached snapshot with meta["by_id"]; desks 2 and 3 are cold.
        cache.snapshots[1] = (
            time.monotonic() + 60,
            {"counts": {"published": 10, "accepted": 5}, "gaps": []},
            {"by_id": {"G-1": {"id": "G-1", "battle_rating": {"rarity": "SSR", "power": 64, "projected": False}}}},
        )
        ranking_calls = []
        snapshot_calls = []
        overview_calls = []
        overview_state = {"published": 500, "accepted": 300}

        def rankings(_cache, desk):
            ranking_calls.append(desk)
            if desk in (1, 2):
                return {"all_time": [{"handle": "alice", "accepted": 1, "points": 10 * desk, "latest_accepted_at": desk}]}, {}
            return {"all_time": [{"handle": "bob", "accepted": 2, "points": 50, "latest_accepted_at": 9}]}, {}

        def snap(desk):
            snapshot_calls.append(desk)
            return {
                "counts": {"published": 999, "accepted": 999},
                "gaps": [{"id": f"G-{desk}", "battle_rating": {"rarity": "SR", "power": 56, "projected": False}}],
            }

        def top(desk, handle, lang):
            return [{"id": f"G-{desk}", "points": 10 * desk, "finished_at": desk}]

        def counts(public):
            overview_calls.append(len(public))
            return dict(overview_state)

        alice = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 77}
        carol = {"handle": "carol", "name": "Carol", "avatar_url": "", "github_id": 78}
        zh_public = [(1, "甲"), (2, "乙"), (3, "丙")]
        en_public = [(1, "Alpha"), (2, "Beta"), (3, "Gamma")]

        with patch.object(share, "rankings_snapshot", rankings), patch.object(share, "share_top_lemmas", top):
            zh_card = share.share_card_payload(cache, zh_public, snap, alice, "zh", overview_counts=counts)
            # Desk 3 (no accepted proofs for alice) and desk 1 (already in cache.snapshots) must not call snap().
            self.assertEqual(snapshot_calls, [2])
            self.assertEqual(overview_calls, [3])
            self.assertEqual(ranking_calls, [1, 2, 3])
            self.assertEqual(zh_card["overview"], {"desks": 3, "published": 500, "accepted": 300})
            self.assertEqual([item["desk"] for item in zh_card["lemmas"]], ["乙", "甲"])
            self.assertEqual(zh_card["card_summary"]["counts"]["SSR"], 1)
            self.assertEqual(zh_card["card_summary"]["counts"]["SR"], 1)

            # Second request in English hits cached summary while keeping English desk titles.
            en_card = share.share_card_payload(cache, en_public, snap, alice, "en", overview_counts=counts)
            self.assertEqual(overview_calls, [3])
            self.assertEqual(ranking_calls, [1, 2, 3])
            self.assertEqual([item["desk"] for item in en_card["lemmas"]], ["Beta", "Alpha"])

            # Unranked contributor with 0 accepted proofs triggers zero snapshots and zero ranking rebuilds.
            carol_card = share.share_card_payload(cache, zh_public, snap, carol, "zh", overview_counts=counts)
            self.assertEqual(carol_card["lemmas"], [])
            self.assertEqual(carol_card["overview"], {"desks": 3, "published": 500, "accepted": 300})
            self.assertEqual(overview_calls, [3])
            self.assertEqual(ranking_calls, [1, 2, 3])
            self.assertEqual(snapshot_calls, [2, 2])

            # Verdict invalidation on any public desk refreshes summary immediately.
            cache.verdict_gen[2] = 1
            overview_state["accepted"] = 301
            refreshed = share.share_card_payload(cache, zh_public, snap, carol, "zh", overview_counts=counts)
            self.assertEqual(overview_calls, [3, 3])
            self.assertEqual(refreshed["overview"]["accepted"], 301)

    def test_share_card_uses_site_rankings_callback_without_calling_per_desk_rankings(self):
        from deploy.web import board, share

        cache = board.BoardCache()
        site_calls = []

        def fail_rankings(_cache, desk):
            raise AssertionError(f"per-desk rankings_snapshot should not be called for desk {desk}")

        def site_rankings(public):
            site_calls.append(len(public))
            return (
                {
                    "alice": {"points": 120, "accepted": 3, "latest": 50, "desks": 1},
                    "bob": {"points": 200, "accepted": 4, "latest": 40, "desks": 2},
                },
                {"alice": (1,)},
            )

        def snap(desk):
            return {
                "counts": {"published": 1, "accepted": 1},
                "gaps": [{"id": f"G-{desk}", "battle_rating": {"rarity": "SSR", "power": 64, "projected": False}}],
            }

        def top(desk, handle, lang):
            return [{"id": f"G-{desk}", "points": 120, "finished_at": 50}]

        alice = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 77}
        with patch.object(share, "rankings_snapshot", fail_rankings), patch.object(share, "share_top_lemmas", top):
            card = share.share_card_payload(
                cache,
                [(1, "Alpha"), (2, "Beta")],
                snap,
                alice,
                "en",
                overview_counts=lambda _pub: {"published": 20, "accepted": 10},
                site_rankings=site_rankings,
            )
            card2 = share.share_card_payload(
                cache,
                [(1, "甲"), (2, "乙")],
                snap,
                alice,
                "zh",
                overview_counts=lambda _pub: {"published": 20, "accepted": 10},
                site_rankings=site_rankings,
            )
        self.assertEqual(site_calls, [2])
        self.assertEqual([cell["value"] for cell in card["stats"]], ["2", "120", "3"])
        self.assertEqual(card["lemmas"][0]["desk"], "Alpha")
        self.assertEqual(card2["lemmas"][0]["desk"], "甲")

    def test_share_top_lemmas_orders_by_points_then_finished_at(self):
        from deploy.desk import Desk
        from deploy.web.share import share_top_lemmas

        now = int(time.time())
        gaps = [
            {"id": f"G-{i}", "brief": {"zh": f"引理 {i}", "en": f"Lemma {i}"},
             "statement": f"theorem t{i} : True := by trivial"}
            for i in range(1, 5)
        ]
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desk = Desk(folder / "verdicts.sqlite3", gaps, b"test-secret")
        with desk.transaction(write=True) as conn:
            for idx, (gid, points, finished) in enumerate([
                ("G-1", 10, now - 10),    # newest but lowest points -> excluded from top 3
                ("G-2", 250, now - 500),  # oldest but highest points -> #1
                ("G-3", 80, now - 300),   # tied #2/#3 older -> #3
                ("G-4", 80, now - 100),   # tied #2/#3 newer -> #2
            ], start=1):
                conn.execute("""
                    INSERT INTO goldbach_leases (token_hash, gap, statement_sha256, handle, ip_key,
                        claimed_at, expires_at, absolute_expires_at, run_id, finished_at, verdict, points)
                    VALUES (?, ?, 'hash', 'alice', 'net', 0, 0, 0, ?, ?, 'ACCEPTED', ?)
                """, (f"t{idx}", gid, idx, finished, points))
        lemmas = share_top_lemmas(desk, "alice", "zh", limit=3)
        self.assertEqual([(item["id"], item["points"]) for item in lemmas], [("G-2", 250), ("G-4", 80), ("G-3", 80)])

    def payload(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in self.FILES:
            shutil.copy(DEPLOY / name, folder / name)
        shutil.copytree(DEPLOY / "web", folder / "web")
        for name in ("gaps.json", "problems.json"):
            shutil.copy(ROOT / "tests/fixtures" / name, folder / name)
        (folder / "china-apnic.txt").write_bytes(b"")
        (folder / "webhook").write_bytes(b"test-secret")
        result = subprocess.run([sys.executable, "-B", "-c", self.SCRIPT], cwd=folder,
                                env={**os.environ, "CREDENTIALS_DIRECTORY": str(folder), "STATE_DIRECTORY": str(folder)},
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_payload_reports_the_signed_in_contributor_only(self):
        data = self.payload()
        zh, en, none = data["zh"], data["en"], data["none"]
        self.assertEqual(zh["state"], "ready")
        self.assertEqual(zh["profile"]["name"], "爱丽丝")
        self.assertEqual(zh["profile"]["handle"], "alice")
        self.assertEqual((zh["profile"]["avatar_url"], zh["profile"]["github_id"]),
                         ("https://picx.zhimg.com/avatar.jpg", 77))
        self.assertEqual((none["profile"]["avatar_url"], none["profile"]["github_id"]), (None, 78))
        for card in (zh, en):
            self.assertEqual(len(card["achievements"]), 2)
            self.assertGreaterEqual(card["achievements"][0]["date"], card["achievements"][1]["date"])
            self.assertTrue(card["achievements"][0]["title"])
        self.assertEqual(zh["desk_count"], 1)
        self.assertEqual(none["desk_count"], 0)
        self.assertGreater(zh["overview"]["published"], 0)
        self.assertEqual([cell["value"] for cell in zh["stats"]], ["1", "7", "1"])
        self.assertEqual([cell["value"] for cell in en["stats"]], ["1", "7", "1"])
        self.assertEqual([cell["value"] for cell in none["stats"]], ["尚未上榜", "0", "0"])
        first_gap = json.loads((ROOT / "tests/fixtures/gaps.json").read_text(encoding="utf-8"))["gaps"][0]["id"]
        self.assertEqual(data["gap"], first_gap)
        self.assertEqual([lemma["id"] for lemma in zh["lemmas"]], [first_gap])
        self.assertEqual(zh["lemmas"][0]["points"], 7)
        self.assertTrue(zh["lemmas"][0]["brief"])
        self.assertEqual(zh["lemmas"][0]["desk"], "强哥德巴赫猜想")
        self.assertEqual(none["lemmas"], [])
        self.assertEqual((zh["locale"], en["locale"]), ("zh-CN", "en-GB"))
        self.assertEqual(zh["invite"]["url"], "https://www.goldbach.tech/join-zh.txt")
        self.assertEqual(en["invite"]["url"], "https://www.goldbach.tech/join.txt")
        self.assertEqual([site["url"] for site in zh["sites"]],
                         ["https://www.goldbach.tech/", "https://our-proof.com/goldbach"])
        sys.path.insert(0, str(ROOT))
        from deploy import qr
        for site in zh["sites"]:
            self.assertEqual(site["size"], len(qr.encode(site["url"])))
            self.assertEqual(site["matrix"], qr.matrix_payload(site["url"])[0])

    def test_three_db_share_overview_counts_includes_cut_tasks_assemblies_and_verdicts(self):
        import sqlite3
        from contextlib import contextmanager
        from types import SimpleNamespace
        from deploy.web import share

        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE desks (slug TEXT PRIMARY KEY, visibility TEXT NOT NULL);
            CREATE TABLE tasks (
                desk TEXT NOT NULL, id TEXT NOT NULL, status TEXT NOT NULL, visibility TEXT NOT NULL,
                PRIMARY KEY (desk, id)
            );
            CREATE TABLE cut_tasks (desk TEXT NOT NULL, id TEXT NOT NULL, descriptor TEXT NOT NULL, PRIMARY KEY (desk, id));
            CREATE TABLE assembled_proofs (desk TEXT NOT NULL, gap TEXT NOT NULL, PRIMARY KEY (desk, gap));
            CREATE TABLE verdicts (desk TEXT NOT NULL, run_id INTEGER, attempt INTEGER, body BLOB);
        """)
        conn.execute("INSERT INTO desks VALUES ('goldbach', 'public'), ('hidden', 'reserve')")
        conn.executemany(
            "INSERT INTO tasks VALUES (?, ?, ?, ?)",
            [
                ("goldbach", "L-1", "proved", "public"),      # counted via tasks.status='proved'
                ("goldbach", "L-2", "open", "public"),        # proved via verdicts
                ("goldbach", "L-3", "open", "public"),        # proved via assembled_proofs
                ("goldbach", "L-4", "open", "public"),        # still open (only rejected/refute verdicts)
                ("goldbach", "L-5", "proved", "reserve"),     # hidden task excluded
                ("goldbach", "L-cut-promoted", "open", "public"),  # also in cut_tasks -> no double count
                ("hidden", "L-h1", "proved", "public"),       # hidden desk excluded
            ],
        )
        conn.executemany(
            "INSERT INTO cut_tasks VALUES (?, ?, '{}')",
            [
                ("goldbach", "L-cut-open"),       # unpromoted open cut -> published +1
                ("goldbach", "L-cut-verdict"),    # unpromoted cut proved in verdicts -> published +1, accepted +1
                ("goldbach", "L-cut-promoted"),   # already in tasks -> must NOT double-count
                ("hidden", "L-cut-hidden"),       # hidden desk excluded
            ],
        )
        conn.execute("INSERT INTO assembled_proofs VALUES ('goldbach', 'L-3')")
        conn.executemany(
            "INSERT INTO verdicts VALUES (?, ?, 1, ?)",
            [
                ("goldbach", 1, json.dumps({"lemma_id": "L-2", "verdict": "ACCEPTED", "kind": "prove"}).encode()),
                ("goldbach", 2, json.dumps({"lemma_id": "L-cut-verdict", "verdict": "ACCEPTED"}).encode()),
                ("goldbach", 3, json.dumps({"lemma_id": "L-4", "verdict": "REJECTED", "kind": "prove"}).encode()),
                ("goldbach", 4, json.dumps({"lemma_id": "L-4", "verdict": "ACCEPTED", "kind": "refute"}).encode()),
            ],
        )

        class _Store:
            @contextmanager
            def _read_core(self, short=True):
                yield conn

        counts = share.three_db_share_overview_counts(
            _Store(),
            [(SimpleNamespace(slug="goldbach"), "Goldbach"), (SimpleNamespace(slug="hidden"), "Hidden")],
        )
        # Published in goldbach: L-1, L-2, L-3, L-4, L-cut-promoted (5 tasks) + L-cut-open, L-cut-verdict (2 cuts) = 7
        # Accepted in goldbach: L-1 (cp), L-2 (verdict), L-3 (assembled), L-cut-verdict (verdict) = 4
        self.assertEqual(counts, {"published": 7, "accepted": 4})

    def test_share_summary_ignores_rejections_and_preserves_mid_flight_build_for_swr(self):
        from types import SimpleNamespace
        from deploy.web import board, share

        class _StubDesk:
            def __init__(self, slug, gaps, three_db_lifecycle=None):
                self.slug = slug
                self.gaps = gaps
                self.three_db_lifecycle = three_db_lifecycle

        cache = board.BoardCache()
        desk = _StubDesk("goldbach", {"L-1": {"id": "L-1"}})
        desks = {"goldbach": desk}
        public = [(desk, "Goldbach")]
        overview_calls = 0

        def counts(_pub):
            nonlocal overview_calls
            overview_calls += 1
            if overview_calls == 2:
                # Accepted verdict arrives mid-build!
                cache.invalidate(desk, verdicts=True, desks=desks, soft=True, dependent_only=True)
            return {"published": 10, "accepted": overview_calls}

        def site_rankings(_pub):
            return ({"alice": {"points": 50, "accepted": 1, "latest": 10, "desks": 1}}, {})

        alice = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 77}
        card1 = share.share_card_payload(
            cache, public, lambda _d: {}, alice, "en",
            overview_counts=counts, site_rankings=site_rankings,
        )
        self.assertEqual(overview_calls, 1)
        self.assertEqual(card1["overview"]["accepted"], 1)

        # Rejections must NOT invalidate share summary cache.
        cache.invalidate_rejection(desk, desks)
        cache.invalidate_rejection(desk, desks)
        card2 = share.share_card_payload(
            cache, public, lambda _d: {}, alice, "en",
            overview_counts=counts, site_rankings=site_rankings,
        )
        self.assertEqual(overview_calls, 1)
        self.assertEqual(card2["overview"]["accepted"], 1)

        # Accepted verdict triggers build #2, during which ANOTHER accepted verdict lands mid-flight.
        cache.invalidate(desk, verdicts=True, desks=desks, soft=True, dependent_only=True)
        card3 = share.share_card_payload(
            cache, public, lambda _d: {}, alice, "en",
            overview_counts=counts, site_rankings=site_rankings,
        )
        self.assertEqual(overview_calls, 2)
        self.assertEqual(card3["overview"]["accepted"], 2)

        # Next caller must hit SWR (soft-expired entry preserved instead of discarded) with zero sync rebuild!
        with patch.object(share, "_trigger_share_summary_refresh") as bg_refresh:
            card4 = share.share_card_payload(
                cache, public, lambda _d: {}, alice, "en",
                overview_counts=counts, site_rankings=site_rankings,
            )
        self.assertEqual(overview_calls, 2)
        self.assertEqual(card4["overview"]["accepted"], 2)
        bg_refresh.assert_called_once()

    def test_three_db_cold_desk_share_card_avoids_synchronous_board_snapshot(self):
        from types import SimpleNamespace
        from deploy.web import board, share

        class _StubDesk:
            def __init__(self, slug, gaps, three_db_lifecycle=None):
                self.slug = slug
                self.gaps = gaps
                self.three_db_lifecycle = three_db_lifecycle

        cache = board.BoardCache()
        cold_desk = _StubDesk(
            "bsd",
            {
                "L-bsd-1": {"id": "L-bsd-1", "statement": "theorem b1 : True := by trivial", "route_id": "r1"},
                "L-bsd-2": {"id": "L-bsd-2", "statement": "theorem b2 : True := by trivial", "route_id": "r2", "depends_on": ["L-bsd-1"]},
            },
            three_db_lifecycle=object(),
        )
        snap_calls = []

        def fail_snap(d):
            snap_calls.append(d)
            raise AssertionError("cold three-DB desk must not invoke board_snapshot synchronously")

        alice = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 77}
        with patch.object(share, "share_top_lemmas", return_value=[{"id": "L-bsd-1", "points": 20, "finished_at": 5}]):
            card = share.share_card_payload(
                cache,
                [(cold_desk, "BSD")],
                fail_snap,
                alice,
                "en",
                overview_counts=lambda _pub: {"published": 2, "accepted": 1},
                site_rankings=lambda _pub: (
                    {"alice": {"points": 20, "accepted": 1, "latest": 5, "desks": 1}},
                    {"alice": (cold_desk,)},
                ),
            )
        self.assertEqual(snap_calls, [])
        self.assertEqual(len(card["lemmas"]), 1)
        self.assertIn("battle_rating", card["lemmas"][0])


if __name__ == "__main__":
    unittest.main()
