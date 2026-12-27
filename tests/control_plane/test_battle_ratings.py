"""Unit and integration tests for five-dimensional battle ratings, card tiers, task filtering, and share cards."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import enable_deploy_imports

enable_deploy_imports()

from deploy.desk import Desk
from deploy.web import battle_ratings, board, share
from deploy.web.control_plane import errors as cp_errors, store as cp_store, task_ratings


class BattleRatingEngineTests(unittest.TestCase):
    def test_rarity_thresholds_match_v1_1_rubric(self):
        self.assertEqual(battle_ratings.rarity_for_power(67), "UR")
        self.assertEqual(battle_ratings.rarity_for_power(74), "UR")
        self.assertEqual(battle_ratings.rarity_for_power(66), "SSR")
        self.assertEqual(battle_ratings.rarity_for_power(61), "SSR")
        self.assertEqual(battle_ratings.rarity_for_power(60), "SR")
        self.assertEqual(battle_ratings.rarity_for_power(53), "SR")
        self.assertEqual(battle_ratings.rarity_for_power(52), "R")
        self.assertEqual(battle_ratings.rarity_for_power(42), "R")
        self.assertEqual(battle_ratings.rarity_for_power(41), "N")
        self.assertEqual(battle_ratings.rarity_for_power(0), "N")

    def test_open_projected_card_matches_proved_card_exactly(self):
        base_task = {
            "id": "L-goldbach-buchstab-sample",
            "desk": "goldbach",
            "route_id": "explicit-sieve-analytic-inputs",
            "track": "explicit-sieve-analytic-inputs",
            "program": "sieve",
            "role": "lemma",
            "plain_statement": {
                "zh": (
                    "固定 (κ₁,κ₂,σ)=(2/25,5/32,13/50)。对任意偶整数 n ≥ 4 与零起编号 i ∈ {0,…,15}，"
                    "证明在加权素数筛上界下，存在显式常数 C > 0 使得 ∑_{p≤X} log(p)/(p-1) ≤ C·log(X) "
                    "并且满足双线性误差控制 |R(X,q)| ≤ X/(log X)^A，涵盖主弧与次弧截断界。"
                )
            },
            "challenge_only": False,
            "hard_flag": {"status": "approved"},
        }
        open_rating = battle_ratings.rate_task(
            {**base_task, "status": "open"},
            desk_slug="goldbach",
            route_degree=3,
        )
        proved_rating = battle_ratings.rate_task(
            {**base_task, "status": "proved"},
            desk_slug="goldbach",
            route_degree=3,
        )
        self.assertTrue(open_rating["projected"])
        self.assertFalse(proved_rating["projected"])
        self.assertEqual(open_rating["rarity"], proved_rating["rarity"])
        self.assertEqual(open_rating["power"], proved_rating["power"])
        self.assertEqual(open_rating["dims"]["E"], 20)
        self.assertEqual(proved_rating["dims"]["E"], 100)
        self.assertLess(open_rating["live_power"], open_rating["power"])
        self.assertEqual(proved_rating["live_power"], proved_rating["power"])
        self.assertEqual(proved_rating["live_rarity"], proved_rating["rarity"])

    def test_pending_hard_flag_does_not_inflate_tier_while_approved_does(self):
        task = {
            "id": "L-goldbach-hard-check",
            "desk": "goldbach",
            "route_id": "representations",
            "track": "representations",
            "status": "open",
            "plain_statement": {"zh": "验证固定短窗上素数对加权卷积的下界。"},
        }
        plain = battle_ratings.rate_task(task, desk_slug="goldbach")
        pending = battle_ratings.rate_task(
            {**task, "hard_flag": {"status": "pending_review", "pending_review": True}},
            desk_slug="goldbach",
        )
        approved = battle_ratings.rate_task(
            {**task, "hard_flag": {"status": "approved", "pending_review": False}},
            desk_slug="goldbach",
        )
        self.assertEqual(plain["dims"], pending["dims"])
        self.assertEqual(plain["power"], pending["power"])
        self.assertEqual(approved["dims"]["L"], plain["dims"]["L"] + 15)

    def test_t_tractability_penalty_caps_at_25_when_hard_and_challenge(self):
        task = {
            "id": "L-goldbach-both-flags",
            "desk": "goldbach",
            "route_id": "default",
            "track": "default",
            "status": "open",
            "plain_statement": {"zh": "设 f(x) = ∑_{n≤x} Λ(n) ≤ C·x·log(x) + O(√x) 对任意 x ≥ 2 成立。"},
            "hard_flag": {"status": "approved"},
            "challenge_only": True,
        }
        res = battle_ratings.rate_task(task, desk_slug="goldbach")
        m, l = res["dims"]["M"], res["dims"]["L"]
        expected_t = max(0, min(100, round(105.0 - 0.55 * m - 0.25 * l - 25)))
        self.assertEqual(res["dims"]["T"], expected_t)

    def test_attach_desk_battle_ratings_handles_goldbach_core_goal_and_cross_route_edges(self):
        gaps = [
            {
                "id": battle_ratings.ENDPOINT,
                "route_id": "default",
                "track": "",
                "plain_statement": {"zh": "对每个不小于 4 的偶数证明二元卷积为正。"},
                "proved": False,
                "resolved": False,
                "claims_closed": True,
            },
            {
                "id": "L-goldbach-circle-coefficient",
                "route_id": "default",
                "track": "",
                "plain_statement": {"zh": "圆法系数分解恒等式。"},
                "proved": True,
                "resolved": True,
            },
            {
                "id": "L-goldbach-frontier-alpha",
                "route_id": "frontier-medium-arc-scales",
                "track": "frontier-medium-arc-scales",
                "plain_statement": {"zh": "前沿中弧模数估计。"},
                "proved": True,
                "resolved": True,
                "depends_on": ["L-goldbach-aux-a"],
            },
            {
                "id": "L-goldbach-aux-a",
                "route_id": "route-a",
                "track": "route-a",
                "plain_statement": {"zh": "辅助引理 A。"},
                "proved": True,
                "resolved": True,
            },
        ]
        tracks = [
            {"id": "frontier-medium-arc-scales", "feeds": ["route-b", "route-c"], "upstream": ["route-d"]},
        ]
        battle_ratings.attach_desk_battle_ratings(gaps, desk_slug="goldbach", tracks=tracks)
        by_id = {g["id"]: g["battle_rating"] for g in gaps}
        self.assertEqual(by_id[battle_ratings.ENDPOINT]["dims"]["I"], 90)
        self.assertEqual(by_id["L-goldbach-circle-coefficient"]["dims"]["I"], 95)
        # Frontier (+5) + 4 connected routes (route-a, route-b, route-c, route-d => +12) => 82
        self.assertEqual(by_id["L-goldbach-frontier-alpha"]["dims"]["I"], 82)
        # route-a connects to frontier-medium-arc-scales (+3) => 68
        self.assertEqual(by_id["L-goldbach-aux-a"]["dims"]["I"], 68)

    def test_lightweight_topology_uses_static_reduction_and_cut_edges(self):
        gaps = {
            "a": {
                "id": "a", "route_id": "r1", "track": "r1",
                "depends_on": ["d"], "static_reductions": [{"inputs": ["b"]}],
                "cuts": [{"status": "live", "children": ["c"]}],
            },
            "b": {"id": "b", "route_id": "r2", "track": "r2"},
            "c": {"id": "c", "route_id": "r3", "track": "r3"},
            "d": {"id": "d", "route_id": "r4", "track": "r4"},
        }
        degrees, _rev = share._lightweight_desk_topology(SimpleNamespace(gaps=gaps))
        self.assertEqual(degrees.get("r1"), 3)

    def test_summarize_cards_counts_and_highest(self):
        summary = battle_ratings.summarize_cards([
            {"rarity": "R", "power": 49},
            {"rarity": "SSR", "power": 64},
            {"rarity": "SR", "power": 57},
            {"rarity": "SSR", "power": 62},
            {"rarity": "UR", "power": 69},
        ])
        self.assertEqual(summary["counts"], {"UR": 1, "SSR": 2, "SR": 1, "R": 1, "N": 0})
        self.assertEqual(summary["total"], 5)
        self.assertEqual(summary["highest_rarity"], "UR")
        self.assertEqual(summary["highest_power"], 69)
        empty = battle_ratings.summarize_cards([])
        self.assertEqual(empty["total"], 0)
        self.assertIsNone(empty["highest_rarity"])
        self.assertIsNone(empty["highest_power"])

    def test_edge_cases_empty_hard_flag_malformed_inputs_and_to_proved_consistency(self):
        # Empty dict hard_flag must NOT inflate L or penalize T
        base = {"id": "L-edge", "desk": "goldbach", "route_id": "r1", "track": "r1", "status": "open", "plain_zh": "短命题"}
        plain = battle_ratings.rate_task(base, desk_slug="goldbach")
        empty_hf = battle_ratings.rate_task({**base, "hard_flag": {}}, desk_slug="goldbach")
        self.assertEqual(plain, empty_hf)

        # Hybrid status="open" with resolved=True must be non-projected with E=100
        hybrid = battle_ratings.rate_task({**base, "resolved": True}, desk_slug="goldbach")
        self.assertFalse(hybrid["projected"])
        self.assertEqual(hybrid["dims"]["E"], 100)
        self.assertEqual(hybrid["power"], hybrid["live_power"])

        # to_proved_rating keeps dims consistent with exact P formula
        proj = battle_ratings.rate_task(
            {
                **base,
                "plain_zh": "设 f(x) = ∑_{n≤x} Λ(n) ≤ C·x·log(x) + O(√x) 且满足双线性界与主弧误差控制。",
                "hard_flag": {"status": "approved"},
            },
            desk_slug="goldbach",
            route_degree=3,
        )
        self.assertTrue(proj["projected"])
        proved = battle_ratings.to_proved_rating(proj, {"hard_flag": {"status": "approved"}})
        d = proved["dims"]
        recomputed = round(0.24 * d["M"] + 0.22 * d["L"] + 0.20 * d["I"] + 0.18 * d["T"] + 0.16 * d["E"])
        self.assertFalse(proved["projected"])
        self.assertEqual(d["E"], 100)
        self.assertEqual(proved["power"], recomputed)
        self.assertEqual(proved["power"], proj["power"])

        # Malformed blocking_count / route_degree / depends_on / float('inf') power do not raise
        safe = battle_ratings.rate_task(
            {**base, "blocking_count": "not-an-int"},
            desk_slug="goldbach",
            route_degree=None,  # type: ignore[arg-type]
        )
        self.assertIn(safe["rarity"], battle_ratings.VALID_RARITIES)
        gaps = [{**base, "depends_on": "not-a-list"}, {**base, "id": "L-edge-2", "depends_on": [{"bad": 1}]}]
        battle_ratings.attach_desk_battle_ratings(gaps, desk_slug="goldbach")
        self.assertEqual(len(gaps), 2)
        summary = battle_ratings.summarize_cards([{"rarity": "SR", "power": float("inf")}])
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["highest_power"], 0)


class BattleRatingIntegrationTests(unittest.TestCase):
    def test_task_page_filters_by_rarity(self):
        gaps = [
            {
                "id": "L-goldbach-short",
                "route_id": "default",
                "track": "default",
                "plain_statement": {"zh": "简短引理"},
                "statement": "theorem s : True := by trivial",
                "proved": True,
                "resolved": True,
                "points": None,
            },
            {
                "id": "L-goldbach-epic",
                "route_id": "frontier-medium-arc-scales",
                "track": "frontier-medium-arc-scales",
                "plain_statement": {
                    "zh": (
                        "形式化手稿 19 §1.1 乘积空间 (P^1)^m 的算术输入化归链：(1) 对 m ≥ 1 对互素整数坐标 "
                        "(u_i, v_i) ∈ ℤ²（gcd(u_i, v_i) = 1），定义 Segre 张量坐标 S(ε) = ∏_{i<m} u_i，"
                        "证明对任意素数 p 均存在 ε 使 p ∤ S(ε)，且 log(max_ε |S(ε)|) = ∑_{i<m} log(max(|u_i|, |v_i|))；"
                        "(2) 对扩域次数 d_E = r·d_F 及接触素位集 V 上的局部扩张纤维 W(v)（满足 e(v,w) ≥ 1、f(v,w) ≥ 1、"
                        "δ(v,w) ≥ e(v,w) - 1 且 ∑_{w∈W(v)} e(v,w)f(v,w) = r），证明截断接触计数损失完全被相对不同理想覆盖："
                        "(1/d_F)∑_v log q(v) - (1/d_E)∑_{v,w} f(v,w) log q(v) ≤ (1/d_E)∑_{v,w} δ(v,w)f(v,w) log q(v)。"
                    )
                },
                "statement": "theorem epic : True := by trivial",
                "proved": True,
                "resolved": True,
                "points": None,
                "hard_flag": {"status": "approved"},
            },
        ]
        battle_ratings.attach_desk_battle_ratings(gaps, desk_slug="goldbach")
        epic_rarity = gaps[1]["battle_rating"]["rarity"]
        short_rarity = gaps[0]["battle_rating"]["rarity"]
        self.assertIn(epic_rarity, ("UR", "SSR"))
        self.assertEqual(short_rarity, "R")

        class _FakeDesk:
            slug = "goldbach"

            def display_counts(self, now):
                return {}

        fake_desk = _FakeDesk()
        data = {"gaps": gaps, "desk": {"assignments": {}}}
        filtered = board.task_page(fake_desk, fake_desk, data, {"rarity": epic_rarity, "lang": "zh"})
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["gaps"][0]["id"], "L-goldbach-epic")
        self.assertEqual(filtered["gaps"][0]["battle_rating"]["rarity"], epic_rarity)

    def test_share_card_payload_collects_full_card_summary_beyond_top_three(self):
        now = int(time.time())
        heavy_zh = (
            "形式化固定 q = 3 掩码 Hankel 第四矩（T_4）无条件冲破 K < (3/5)h 壁垒直达 K < (9/14)h 的核心定理："
            "对任意 n ∈ ℕ、任意有限群 G 与子群 U ≤ G，令 S(ε) = ∑_{a,b≤X} Λ(a)Λ(b)·exp(2πiα(a+b))，"
            "证明在主弧 Q ≤ X^{1/3} 与次弧截断界下满足 ∫_0^1 |S(α)|^4 dα ≤ C·X^2·(log X)^4，"
            "且对所有偶数 4 ≤ n ≤ X 给出显式常数控制 |R_2(n) - 𝔖(n)n/(log n)^2| ≤ c·n/(log n)^3。"
        )
        gaps = [
            {
                "id": f"L-goldbach-card-{i}",
                "route_id": "frontier-medium-arc-scales" if i == 4 else "default",
                "track": "frontier-medium-arc-scales" if i == 4 else "default",
                "brief": {"zh": f"证明卡片 {i}", "en": f"Proof card {i}"},
                "plain_statement": {"zh": heavy_zh if i == 4 else f"简短证明 {i}"},
                "statement": f"theorem c{i} : True := by trivial",
            }
            for i in range(1, 5)
        ]
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desk = Desk(folder / "verdicts.sqlite3", gaps, b"test-secret")
        desk.slug = "goldbach"
        with desk.transaction(write=True) as conn:
            # 4 credited lemmas; card-4 has lowest points so it is NOT in top 3,
            # but its high rarity MUST still appear in card_summary!
            for idx, (gid, pts) in enumerate([
                ("L-goldbach-card-1", 300),
                ("L-goldbach-card-2", 200),
                ("L-goldbach-card-3", 100),
                ("L-goldbach-card-4", 10),
            ], start=1):
                conn.execute(
                    """
                    INSERT INTO goldbach_leases (token_hash, gap, statement_sha256, handle, ip_key,
                        claimed_at, expires_at, absolute_expires_at, run_id, finished_at, verdict, points)
                    VALUES (?, ?, 'hash', 'alice', 'net', 0, 0, 0, ?, ?, 'ACCEPTED', ?)
                    """,
                    (f"tok-{idx}", gid, idx, now - 60 + idx, pts),
                )

        snap_gaps = [dict(g, proved=True, resolved=True) for g in gaps]
        battle_ratings.attach_desk_battle_ratings(snap_gaps, desk_slug="goldbach")
        card4_rarity = snap_gaps[3]["battle_rating"]["rarity"]
        self.assertIn(card4_rarity, ("UR", "SSR", "SR"))

        identity = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 42}
        rankings_fn = lambda _cache, _desk: (
            {"all_time": [{"handle": "alice", "accepted": 4, "points": 610, "latest_accepted_at": now}]},
            {},
        )
        with patch.object(share, "rankings_snapshot", rankings_fn):
            payload = share.share_card_payload(
                None,
                [(desk, "强哥德巴赫猜想")],
                lambda _d: {"counts": {"published": 4, "accepted": 4}, "gaps": snap_gaps},
                identity,
                "zh",
            )
        self.assertEqual(len(payload["lemmas"]), 3)
        self.assertEqual([item["id"] for item in payload["lemmas"]], [
            "L-goldbach-card-1", "L-goldbach-card-2", "L-goldbach-card-3",
        ])
        for item in payload["lemmas"]:
            self.assertIn(item["rarity"], battle_ratings.VALID_RARITIES)
            self.assertIsInstance(item["power"], int)
            self.assertIn("battle_rating", item)
        self.assertEqual(payload["card_summary"]["total"], 4)
        self.assertGreaterEqual(payload["card_summary"]["counts"][card4_rarity], 1)
        self.assertEqual(payload["card_summary"]["highest_rarity"], card4_rarity)
        share_stats = share.handle_card_ratings(
            None, [(desk, "强哥德巴赫猜想")],
            lambda _d: {"counts": {"published": 4, "accepted": 4}, "gaps": snap_gaps},
            "alice",
            overview_counts=lambda _p: {"published": 4, "accepted": 4},
            site_rankings=lambda _p: (
                {"alice": {"points": 610, "accepted": 4, "latest": now, "desks": 1}},
                {"alice": (desk,)},
            ),
        )
        self.assertEqual(share_stats["totals"], {"accepted": 4, "desks": 1, "points": 610})
        self.assertEqual(share_stats["grades"], {
            key: count for key, count in payload["card_summary"]["counts"].items() if count
        })
        self.assertEqual(share_stats["highest"], card4_rarity)
        self.assertEqual(share_stats["desk_counts"], {"goldbach": 4})
        self.assertEqual(set(share_stats["credited"]["goldbach"]), {g["id"] for g in gaps})
        self.assertEqual(len(share_stats["ratings"]["goldbach"]), 4)

    def test_control_plane_tasks_and_rating_board_include_battle_rating_and_rarity_filter(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = cp_store.PlatformStore(folder)
        self.addCleanup(store.close)
        now = int(time.time())
        with store._tx():
            store._conn.execute(
                """
                INSERT OR IGNORE INTO desks(slug, title_zh, title_en, visibility, created_at, updated_at)
                VALUES ('goldbach', '强哥德巴赫猜想', 'Strong Goldbach', 'public', ?, ?)
                """,
                (now, now),
            )
            store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, parent_id, depth, status, visibility, closed_reason,
                    points_base, opened_at, depends_on_json, imports_json, metadata_json,
                    author_handle, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "L-goldbach-cp-short",
                    "goldbach",
                    "default",
                    "Conjectures.TaskShort",
                    "Conjectures/TaskShort.lean",
                    "theorem t_short : True := by trivial",
                    "sha-short",
                    "dynamic",
                    "",
                    0,
                    "open",
                    "public",
                    "",
                    10,
                    now,
                    "[]",
                    "[]",
                    json.dumps({"plain_statement": {"zh": "简单引理", "en": "Short lemma"}, "role": "lemma"}),
                    "alice",
                    now,
                    now,
                ),
            )
            store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, parent_id, depth, status, visibility, closed_reason,
                    points_base, opened_at, depends_on_json, imports_json, metadata_json,
                    author_handle, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "L-goldbach-cp-hard",
                    "goldbach",
                    "frontier-type2-dyadic-matrix",
                    "Conjectures.TaskHard",
                    "Conjectures/TaskHard.lean",
                    "theorem t_hard : True := by trivial",
                    "sha-hard",
                    "dynamic",
                    "",
                    0,
                    "open",
                    "public",
                    "",
                    200,
                    now,
                    json.dumps(["L-goldbach-cp-short"]),
                    "[]",
                    json.dumps({
                        "plain_statement": {
                            "zh": (
                                "设 k, N, M ≥ 1，整系数多项式族 P : Fin(k+1) → ℤ[y] 满足 P_0 = 0。"
                                "在矩形 [1, N] × [1, M] 上证明 ∑_{q≤Q} max_{(a,q)=1} |ψ(x;q,a) - x/φ(q)| "
                                "≤ C·x/(log x)^A 且满足对数密度与双线性矩阵谱界 ‖T_2‖_{2→2} ≤ N^{1/2-δ}·(log N)^B。"
                            ),
                            "en": "Analytic bilinear dyadic matrix bound.",
                        },
                        "role": "target",
                        "challenge_only": True,
                    }),
                    "alice",
                    now,
                    now,
                ),
            )

        task = store.get_task("L-goldbach-cp-hard")
        self.assertIn("battle_rating", task)
        hard_rarity = task["battle_rating"]["rarity"]
        self.assertIn(hard_rarity, ("UR", "SSR", "SR"))
        self.assertTrue(task["battle_rating"]["projected"])

        board_all = task_ratings.list_rating_board(store, sort="power_desc")
        self.assertEqual(board_all["total"], 2)
        self.assertEqual(board_all["items"][0]["task_id"], "L-goldbach-cp-hard")
        board_hard_rarity = board_all["items"][0]["battle_rating"]["rarity"]
        self.assertIn(board_hard_rarity, ("UR", "SSR", "SR"))
        self.assertGreaterEqual(
            board_all["items"][0]["battle_rating"]["power"],
            board_all["items"][1]["battle_rating"]["power"],
        )
        self.assertEqual(sum(board_all["stats"]["rarity_counts"].values()), 2)

        board_filtered = task_ratings.list_rating_board(store, rarity=board_hard_rarity)
        self.assertEqual([it["task_id"] for it in board_filtered["items"]], ["L-goldbach-cp-hard"])

        with self.assertRaises(cp_errors.StoreError) as ctx:
            task_ratings.list_rating_board(store, rarity="INVALID")
        self.assertEqual(ctx.exception.status, 400)

        # A dynamic default route gets one public cross-route edge, not the core bonus.
        short_task = store.get_task("L-goldbach-cp-short")
        self.assertEqual(short_task["battle_rating"]["dims"]["I"], 68)
        self.assertEqual(short_task["battle_rating"], board_all["items"][1]["battle_rating"])

        # Status filter MUST keep battle_rating invariant even when dependency is in another status!
        with store._tx():
            store._conn.execute(
                "UPDATE tasks SET status = 'proved' WHERE id = 'L-goldbach-cp-short'"
            )
        all_after = task_ratings.list_rating_board(store, status="all")
        open_only = task_ratings.list_rating_board(store, status="open")
        hard_all = next(it for it in all_after["items"] if it["task_id"] == "L-goldbach-cp-hard")
        hard_open = next(it for it in open_only["items"] if it["task_id"] == "L-goldbach-cp-hard")
        self.assertEqual(hard_all["battle_rating"], hard_open["battle_rating"])

    def test_rating_parity_uses_public_desk_before_paging_or_filtering(self):
        store = cp_store.PlatformStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(store.close)
        a, b = "L-goldbach-alpha", "L-goldbach-beta"
        with store._tx():
            for tid, route, deps, visibility in ((a, "alpha", [], "public"), (b, "beta", [a], "reserve")):
                store._conn.execute(
                    """INSERT INTO tasks(id, desk, route_id, module, file, statement, statement_sha256,
                              visibility, opened_at, depends_on_json, metadata_json, created_at, updated_at)
                       VALUES(?, 'goldbach', ?, ?, ?, 'True', ?, ?, 1, ?, ?, 1, 1)""",
                    (tid, route, f"Conjectures.{route}", f"{route}.lean", route, visibility,
                     json.dumps(deps), json.dumps({"plain_statement": {"en": "x" * 234}})),
                )

        def check(impact, power, rarity, maturity=20):
            detail = store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual((detail["dims"]["I"], detail["power"], detail["rarity"]),
                             (impact, power, rarity))
            self.assertEqual(detail["dims"]["E"], maturity)
            self.assertEqual(store.prepare_task_target(a)["task"]["battle_rating"], detail)
            for options in ({"limit": 1}, {"query": a}, {"visibility": "all", "can_view_reserve": True}):
                page = store.list_tasks(**options)
                self.assertEqual(next(t for t in page["tasks"] if t["id"] == a)["battle_rating"], detail)
            board_page = task_ratings.list_rating_board(store, status="open", q=a, rarity=rarity, limit=1)
            self.assertEqual(board_page["items"][0]["battle_rating"], detail)

        check(65, 52, "R")
        with store._tx():
            store._conn.execute("UPDATE tasks SET visibility='public' WHERE id=?", (b,))
        check(68, 53, "SR")
        with store._tx():
            store._conn.execute("UPDATE tasks SET status='proved' WHERE id=?", (b,))
            store._conn.execute(
                """INSERT INTO routes(desk,id,title_zh,title_en,feeds_json,created_at,status)
                   VALUES('goldbach','extra','','',?,1,'pending')""", (json.dumps(["alpha"]),),
            )
        check(68, 53, "SR")
        with store._tx():
            store._conn.execute("UPDATE routes SET status='approved' WHERE id='extra'")
        check(71, 53, "SR")
        task_ratings.upsert_rating(store, task_id=a, stars=5, rater_type="ai", identity_key="actor:1",
                                   model="test", source_channel="cli", feedback="private")
        check(71, 53, "SR", maturity=35)
        with store._tx():
            store._conn.execute("UPDATE task_ratings SET deleted_at=1 WHERE task_id=?", (a,))
            store._conn.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (b,))
        check(68, 53, "SR")

    def test_share_card_deduplicates_case_variant_handles_and_handles_mock_gap_map(self):
        # Case-variant handles in rankings["all_time"] must not double-count unlocked cards
        now = int(time.time())
        gaps = [
            {
                "id": "L-goldbach-case-1",
                "route_id": "default",
                "track": "default",
                "brief": {"zh": "唯一引理", "en": "Only lemma"},
                "plain_statement": {"zh": "唯一引理"},
                "statement": "theorem c1 : True := by trivial",
            }
        ]
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desk = Desk(folder / "verdicts.sqlite3", gaps, b"test-secret")
        desk.slug = "goldbach"
        with desk.transaction(write=True) as conn:
            conn.execute(
                """
                INSERT INTO goldbach_leases (token_hash, gap, statement_sha256, handle, ip_key,
                    claimed_at, expires_at, absolute_expires_at, run_id, finished_at, verdict, points)
                VALUES ('tok-1', 'L-goldbach-case-1', 'hash', 'Alice', 'net', 0, 0, 0, 1, ?, 'ACCEPTED', 50)
                """,
                (now - 60,),
            )
        rankings_fn = lambda _cache, _desk: (
            {
                "all_time": [
                    {"handle": "Alice", "accepted": 1, "points": 50, "latest_accepted_at": now},
                    {"handle": "alice", "accepted": 1, "points": 10, "latest_accepted_at": now - 10},
                ]
            },
            {},
        )
        identity = {"handle": "alice", "name": "Alice", "avatar_url": "", "github_id": 42}
        with patch.object(share, "rankings_snapshot", rankings_fn):
            payload = share.share_card_payload(
                None,
                [(desk, "强哥德巴赫猜想")],
                lambda _d: {"counts": {"published": 1, "accepted": 1}, "gaps": []},
                identity,
                "zh",
            )
        self.assertEqual(payload["card_summary"]["total"], 1)
        self.assertEqual(len(payload["lemmas"]), 1)

        # Mocked desk with gap_map populates card_summary cleanly
        mock_top = lambda _desk, _handle, _lang: [{"id": "G-mock", "points": 80, "finished_at": now}]
        mock_rankings = lambda _cache, _desk: (
            {"all_time": [{"handle": "alice", "accepted": 1, "points": 80, "latest_accepted_at": now}]},
            {},
        )
        with patch.object(share, "rankings_snapshot", mock_rankings), patch.object(share, "share_top_lemmas", mock_top):
            mock_payload = share.share_card_payload(
                None,
                [(1, "MockDesk")],
                lambda _d: {
                    "counts": {"published": 1, "accepted": 1},
                    "gaps": [{"id": "G-mock", "battle_rating": {"rarity": "SSR", "power": 63, "projected": False}}],
                },
                identity,
                "en",
            )
        self.assertEqual(mock_payload["card_summary"]["total"], 1)
        self.assertEqual(mock_payload["card_summary"]["counts"]["SSR"], 1)
        self.assertEqual(mock_payload["lemmas"][0]["rarity"], "SSR")


if __name__ == "__main__":
    unittest.main()
