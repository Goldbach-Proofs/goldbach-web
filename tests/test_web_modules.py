import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from deploy import _legacy_cli_fixture as legacy_cli
from web.board import BoardCache, accepts_gzip, catalogue_status, verdict_summary
from web.graph import build_fact_graph_db, query_graph_summary, query_subgraph
from web.handler_auth import AuthAndSponsorMixin
from web.handler_get import GetRoutesMixin
from web.handler_post import PostRoutesMixin
from web.pages import problem_formula
from web.registry import build_registry_payload, summarize_lean_toolkits
from web.share import RANKINGS_PAGE_SIZE, SHARE_SITES


class WebModulesTests(unittest.TestCase):
    def test_catalogue_status_preserves_closures_with_cached_manifest(self):
        snapshot = {
            "catalogue_revision": "test-revision",
            "desk": {"assignments": {}},
            "gaps": [
                {"id": "open", "statement": "True", "proved": False, "resolved": False},
                {"id": "proved", "statement": "True", "proved": True, "resolved": True},
                {"id": "contrary", "statement": "False", "proved": False, "resolved": True},
                {"id": "inactive", "statement": "True", "proved": False, "resolved": False, "claims_closed": True},
                {"id": "cut", "statement": "False", "proved": False, "resolved": False,
                 "refutation": {"status": "pending"}},
            ],
        }
        desk = SimpleNamespace(gaps={g["id"]: g for g in snapshot["gaps"][:-1]})

        start = catalogue_status(desk, snapshot, {"view": "compact"})
        self.assertEqual(start["proved"], [1])
        self.assertEqual(start["resolved"], [1, 2])
        self.assertEqual(start["refuted"], [])
        self.assertEqual(start["claims_closed"], [3])

        def load_response(_opener, url):
            return catalogue_status(desk, snapshot, dict(parse_qsl(urlsplit(url).query)))

        with tempfile.TemporaryDirectory() as folder, patch.object(legacy_cli, "load_public_json", load_response):
            cache = Path(folder)
            self.assertEqual(legacy_cli.catalogue_status("goldbach", cache), catalogue_status(desk, snapshot, {}))

            snapshot["gaps"][-1].update(resolved=True, refutation={"status": "verified"}, claims_closed=True)
            warm = catalogue_status(desk, snapshot, {"view": "compact", "known_manifest": start["manifest_sha256"]})
            self.assertNotIn("manifest", warm)
            self.assertEqual(warm["resolved"], [1, 2, 4])
            self.assertEqual(warm["refuted"], [4])
            self.assertEqual(warm["claims_closed"], [3, 4])
            full = catalogue_status(desk, snapshot, {})
            self.assertEqual(
                {field: full["gaps"][-1][field] for field in ("proved", "resolved", "refuted", "claims_closed", "generated")},
                {"proved": False, "resolved": True, "refuted": True, "claims_closed": True, "generated": True},
            )
            self.assertEqual(legacy_cli.catalogue_status("goldbach", cache), full)

    def test_fact_graph_build_summary_and_subgraph_with_live_overlay(self):
        gaps_doc = {
            "gaps": [
                {
                    "id": "L-goldbach-root",
                    "role": "endpoint",
                    "track": "circle",
                    "depends_on": ["L-goldbach-mid"],
                    "plain_statement": {"zh": "强哥德巴赫总目标", "en": "Strong Goldbach endpoint"},
                },
                {
                    "id": "L-goldbach-mid",
                    "role": "target",
                    "track": "circle",
                    "depends_on": ["L-goldbach-leaf"],
                    "cuts": [{"status": "live", "children": ["L-goldbach-cut-1"]}],
                    "plain_statement": {"zh": "中间引理", "en": "Intermediate lemma"},
                },
                {
                    "id": "L-goldbach-leaf",
                    "role": "target",
                    "proved": True,
                    "plain_statement": {"zh": "基础引理", "en": "Base lemma"},
                },
                {
                    "id": "L-goldbach-cut-1",
                    "role": "target",
                    "plain_statement": {"zh": "子拆解引理", "en": "Cut child"},
                },
                {
                    "id": "L-goldbach-isolated",
                    "role": "target",
                    "plain_statement": {"zh": "孤立题", "en": "Isolated task"},
                },
            ]
        }
        problems_doc = {
            "erdos": {
                "gaps": [
                    {"id": "L-erdos-p1", "depends_on": [], "plain_statement": {"zh": "E1", "en": "E1"}},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "fact-graph.sqlite"
            meta = build_fact_graph_db(
                db,
                gaps_doc,
                problems_doc,
                verified_imports={"Conjectures.Goldbach.A": "0" * 64, "ResearchSupport.Defs": "1" * 64},
            )
            self.assertEqual(meta["node_count"], "6")
            self.assertEqual(meta["edge_count"], "3")
            self.assertEqual(meta["connected_nodes"], "4")
            self.assertEqual(meta["isolated_nodes"], "2")

            summary = query_graph_summary(db, desk="goldbach", limit=10)
            self.assertEqual(summary["stats"]["node_count"], 5)
            self.assertEqual(summary["stats"]["connected_nodes"], 4)
            self.assertEqual(summary["stats"]["isolated_nodes"], 1)

            overlay = lambda tid, desk: {"active_claims": 3} if tid == "L-goldbach-mid" else {"active_claims": 0}
            sub = query_subgraph(db, "L-goldbach-mid", depth=1, limit=50, live_overlay=overlay)
            self.assertIsNotNone(sub)
            ids = {n["id"] for n in sub["nodes"]}
            self.assertEqual(ids, {"L-goldbach-root", "L-goldbach-mid", "L-goldbach-leaf", "L-goldbach-cut-1"})
            mid = next(n for n in sub["nodes"] if n["id"] == "L-goldbach-mid")
            self.assertEqual(mid["active_claims"], 3)
            self.assertEqual(mid["hop"], 0)
            kinds = {(e["src"], e["dst"], e["kind"]) for e in sub["edges"]}
            self.assertIn(("L-goldbach-leaf", "L-goldbach-mid", "depends_on"), kinds)
            self.assertIn(("L-goldbach-cut-1", "L-goldbach-mid", "cut"), kinds)
            self.assertIsNone(query_subgraph(db, "L-nonexistent"))

    def test_fact_graph_drops_dangling_edges_after_task_deletion(self):
        gaps_doc = {
            "gaps": [
                {
                    "id": "L-goldbach-consumer",
                    "role": "lemma",
                    "depends_on": ["L-goldbach-deleted", "L-goldbach-present"],
                    "static_reductions": [{"inputs": ["L-goldbach-deleted"], "bridge": "L-goldbach-present"}],
                    "plain_statement": {"zh": "消费者", "en": "Consumer"},
                },
                {
                    "id": "L-goldbach-present",
                    "role": "lemma",
                    "depends_on": [],
                    "plain_statement": {"zh": "存在前置", "en": "Present prereq"},
                },
            ]
        }
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "fact-graph.sqlite"
            meta = build_fact_graph_db(db, gaps_doc, {})
            self.assertEqual(meta["node_count"], "2")
            self.assertEqual(meta["edge_count"], "2")
            sub = query_subgraph(db, "L-goldbach-consumer", depth=1, limit=50)
            node_ids = {n["id"] for n in sub["nodes"]}
            self.assertEqual(node_ids, {"L-goldbach-consumer", "L-goldbach-present"})
            self.assertTrue(all(e["src"] in node_ids and e["dst"] in node_ids for e in sub["edges"]))
            self.assertNotIn("L-goldbach-deleted", {e["src"] for e in sub["edges"]})

    def test_toolkit_and_skill_registry_with_manifest_override(self):
        verified = {
            "Conjectures.Goldbach.A": "0" * 64,
            "Conjectures.Goldbach.B": "1" * 64,
            "Conjectures.Erdos.P1": "2" * 64,
            "ResearchSupport.Defs": "3" * 64,
        }
        ns = summarize_lean_toolkits(verified)
        self.assertEqual(ns["total_modules"], 4)
        self.assertEqual(ns["namespaces"][0], {"namespace": "Conjectures.Goldbach", "modules": 2})

        with tempfile.TemporaryDirectory() as folder:
            snap = Path(folder)
            payload = build_registry_payload(
                origin="https://staging.goldbach.tech/",
                cli_path=None,
                snapshot_dir=snap,
                verified_imports=verified,
            )
            self.assertEqual(payload["schema"], "goldbach-tools-registry/v1")
            self.assertTrue(payload["cli"]["sha256"])
            self.assertEqual(payload["cli"]["name"], "goldbach-proofs-cli")
            self.assertEqual(payload["cli"]["repo_url"], "https://github.com/Goldbach-Proofs/goldbach-proofs-cli")
            self.assertEqual(payload["cli"]["download_url"], "https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest")
            self.assertEqual(payload["cli"]["legacy_shim_url"], "https://staging.goldbach.tech/downloads/goldbach-cli/goldbach.py")
            self.assertGreaterEqual(len(payload["skills"]), 4)
            self.assertEqual(payload["lean_toolkits"]["total_modules"], 4)

            (snap / "tools-manifest.json").write_text(json.dumps({
                "skills": [{"id": "custom-skill", "name": "Custom"}],
                "toolkits": [{"id": "grh-toolkit", "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit"}],
            }), encoding="utf-8")
            overridden = build_registry_payload(
                origin="https://staging.goldbach.tech",
                cli_path=None,
                snapshot_dir=snap,
                verified_imports=verified,
            )
            self.assertEqual(overridden["skills"], [{"id": "custom-skill", "name": "Custom"}])
            self.assertEqual(len(overridden["lean_toolkits"]["external"]), 1)

    def test_board_cache_isolation_and_server_line_budget(self):
        cache_a = BoardCache()
        cache_b = BoardCache()
        sentinel = object()
        cache_a.snapshots[sentinel] = (999999.0, {"gaps": []}, {})
        cache_a.claim_counts[sentinel] = (999999.0, {"L-1": (1, 0)})
        cache_a.rankings_snapshots[sentinel] = (999999.0, ({}, {}))
        cache_a.verdict_cache[sentinel] = (("k",), ([], {}, 0))

        self.assertNotIn(sentinel, cache_b.snapshots)
        lock1 = cache_a.desk_lock(sentinel)
        self.assertIs(lock1, cache_a.desk_lock(sentinel))

        cache_a.invalidate_claim_counts(sentinel)
        self.assertNotIn(sentinel, cache_a.claim_counts)
        self.assertIn(sentinel, cache_a.snapshots)

        cache_a.invalidate(sentinel, verdicts=True)
        self.assertNotIn(sentinel, cache_a.snapshots)
        self.assertNotIn(sentinel, cache_a.rankings_snapshots)
        self.assertNotIn(sentinel, cache_a.verdict_cache)
        self.assertEqual(cache_a.gen[sentinel], 1)
        self.assertEqual(cache_a.verdict_gen[sentinel], 1)

        self.assertTrue(accepts_gzip("br, gzip;q=0.8"))
        self.assertFalse(accepts_gzip("gzip;q=0"))
        self.assertIn("has_manifest", verdict_summary(manifest=True))
        self.assertIn("<math>", problem_formula({"formula": "c < K_ε rad(abc)^(1+ε)"}))
        self.assertEqual(RANKINGS_PAGE_SIZE, 12)
        self.assertGreaterEqual(len(SHARE_SITES), 2)
        self.assertTrue(hasattr(AuthAndSponsorMixin, "zhihu_request"))
        self.assertTrue(hasattr(GetRoutesMixin, "do_GET"))
        self.assertTrue(hasattr(PostRoutesMixin, "do_POST"))

        server_lines = (ROOT / "deploy/server.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(server_lines), 1200, f"deploy/server.py grew to {len(server_lines)} lines")

    def _snapshot_app(self, cache, research_status):
        from types import SimpleNamespace

        return SimpleNamespace(BOARD_CACHE=cache, research_status=research_status)

    @staticmethod
    def _snapshot_payload(marker):
        return {"gaps": [], "counts": {"accepted": 0, "published": 0}, "marker": marker}

    @staticmethod
    def _soft_invalidate(cache, desk):
        """Invalidate like PR #56 does for non-current desks: gen moves, but the entry stays
        in cache.snapshots with an already-past expiry instead of being popped."""
        import inspect
        import time

        if "soft" in inspect.signature(cache.invalidate).parameters:
            cache.invalidate(desk, soft=True)
            return
        entry = cache.snapshots.get(desk)
        cache.invalidate(desk)
        if entry is not None:
            with cache.refresh_lock:
                cache.snapshots[desk] = (time.monotonic() - 0.001, entry[1], entry[2])

    def test_board_snapshot_stores_fresh_snapshot_when_generation_is_unchanged(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []

        def research_status(_desk, **_kwargs):
            calls.append(len(calls))
            return self._snapshot_payload("fresh")

        with patch.object(board_mod, "trigger_background_refresh") as refresh:
            data, _ = board_mod.board_snapshot_bundle(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(len(calls), 1)
        expires, stored_data, _ = cache.snapshots[desk]
        self.assertIs(stored_data, data)
        self.assertGreater(expires, time.monotonic() + board_mod.SNAPSHOT_TTL - 1)
        refresh.assert_not_called()

    def test_board_snapshot_rebuilds_after_a_hard_invalidation(self):
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        cache.snapshots[desk] = (999999.0, self._snapshot_payload("stale"), {})

        def research_status(_desk, **_kwargs):
            calls.append(len(calls))
            return self._snapshot_payload("fresh")

        cache.invalidate(desk)
        with patch.object(board_mod, "trigger_background_refresh") as refresh:
            data, _ = board_mod.board_snapshot_bundle(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(data["marker"], "fresh")
        self.assertEqual(len(calls), 1)
        refresh.assert_not_called()

    def test_board_snapshot_stores_expired_snapshot_when_generation_changes_mid_build(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []

        def research_status(_desk, **_kwargs):
            calls.append(len(calls))
            if len(calls) == 1:
                cache.invalidate(desk)
            return self._snapshot_payload(f"build-{len(calls)}")

        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            data, _ = board_mod.board_snapshot_bundle(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(len(calls), 1)
        self.assertEqual(data["marker"], "build-1")
        expires, stored_data, _ = cache.snapshots[desk]
        self.assertIs(stored_data, data)
        now = time.monotonic()
        self.assertLess(expires, now)
        self.assertLessEqual(now - expires, board_mod.SNAPSHOT_STALE_MAX)
        self.assertEqual(refreshes, [desk])

    def test_board_snapshot_overwrites_expired_snapshot_when_generation_changes_mid_build(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []
        existing = (time.monotonic() - board_mod.SNAPSHOT_STALE_MAX - 1, self._snapshot_payload("existing"), {})

        def research_status(_desk, **_kwargs):
            calls.append(len(calls) + 1)
            self._soft_invalidate(cache, desk)
            return self._snapshot_payload(f"build-{len(calls)}")

        cache.snapshots[desk] = existing
        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            data, _ = board_mod.board_snapshot_bundle(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(len(calls), 1)
        self.assertEqual(data["marker"], "build-1")
        expires, stored_data, _ = cache.snapshots[desk]
        self.assertIs(stored_data, data)
        self.assertLess(expires, time.monotonic())
        self.assertEqual(refreshes, [desk])

    def test_rebuild_snapshot_stores_expired_snapshot_and_refreshes_once(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []

        def research_status(_desk, **_kwargs):
            calls.append(len(calls))
            if len(calls) == 1:
                cache.invalidate(desk)
            return self._snapshot_payload(f"build-{len(calls)}")

        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            data, _ = board_mod.rebuild_snapshot(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(len(calls), 1)
        self.assertEqual(data["marker"], "build-1")
        expires, stored_data, _ = cache.snapshots[desk]
        self.assertIs(stored_data, data)
        self.assertLess(expires, time.monotonic())
        self.assertEqual(refreshes, [desk])

    def test_queued_reader_serves_soft_expired_snapshot_instead_of_rebuilding(self):
        import time
        from threading import Event, Thread
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []
        stale_data = self._snapshot_payload("stale")
        stale_meta = {"marker": "stale"}
        started = Event()
        result = {}

        def research_status(_desk, **_kwargs):
            calls.append(len(calls))
            return self._snapshot_payload("fresh")

        def read():
            started.set()
            data, meta = board_mod.board_snapshot_bundle(self._snapshot_app(cache, research_status), desk)
            result["data"], result["meta"] = data, meta

        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            with cache.desk_lock(desk):
                reader = Thread(target=read, daemon=True)
                reader.start()
                self.assertTrue(started.wait(5))
                time.sleep(0.3)
                self.assertTrue(reader.is_alive(), "reader should be queued on desk_lock")
                cache.snapshots[desk] = (time.monotonic() - 0.001, stale_data, stale_meta)
            reader.join(10)

        self.assertFalse(reader.is_alive())
        self.assertIs(result["data"], stale_data)
        self.assertIs(result["meta"], stale_meta)
        self.assertEqual(calls, [])
        self.assertEqual(refreshes, [desk])
        self.assertEqual(cache.snapshot_hits, 1)
        self.assertEqual(cache.snapshot_misses, 0)

    def test_sustained_soft_invalidation_does_not_freeze_the_board(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []
        cache.snapshots[desk] = (time.monotonic() - 0.001, self._snapshot_payload("build-0"), {})

        def research_status(_desk, **_kwargs):
            calls.append(len(calls) + 1)
            # An invalidation lands during every build, as when /api/desk/check-failed and
            # display-renew heartbeats arrive at least as often as a render takes.
            self._soft_invalidate(cache, desk)
            return self._snapshot_payload(f"build-{len(calls)}")

        app = self._snapshot_app(cache, research_status)
        observed = []
        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            for _ in range(3):
                # A background refresh rebuilds; the next reader then serves whatever is cached.
                board_mod.rebuild_snapshot(app, desk)
                data, _ = board_mod.board_snapshot_bundle(app, desk)
                observed.append(data["marker"])

        self.assertEqual(len(calls), 3)
        self.assertEqual(observed, ["build-1", "build-2", "build-3"])
        self.assertEqual(cache.snapshots[desk][1]["marker"], "build-3")

    def test_rebuild_snapshot_overwrites_soft_expired_snapshot_when_generation_changes_mid_build(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []
        soft_expired = (time.monotonic() - 0.001, self._snapshot_payload("soft-expired"), {})

        def research_status(_desk, **_kwargs):
            calls.append(len(calls) + 1)
            self._soft_invalidate(cache, desk)
            return self._snapshot_payload(f"build-{len(calls)}")

        cache.snapshots[desk] = soft_expired
        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            data, _ = board_mod.rebuild_snapshot(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(data["marker"], "build-1")
        expires, stored_data, _ = cache.snapshots[desk]
        self.assertIs(stored_data, data)
        self.assertLess(expires, time.monotonic())
        self.assertEqual(refreshes, [desk])

    def test_rebuild_snapshot_keeps_fresh_snapshot_when_generation_changes_mid_build(self):
        import time
        from web import board as board_mod

        desk = object()
        cache = BoardCache()
        calls = []
        refreshes = []
        fresh = (time.monotonic() + board_mod.SNAPSHOT_TTL, self._snapshot_payload("fresh"), {})

        def research_status(_desk, **_kwargs):
            calls.append(len(calls) + 1)
            # Only a direct gen bump can leave a still-fresh entry behind; invalidate() always
            # pops or soft-expires, so this state is unreachable through the real API.
            with cache.refresh_lock:
                cache.gen[desk] = cache.gen.get(desk, 0) + 1
            return self._snapshot_payload(f"build-{len(calls)}")

        cache.snapshots[desk] = fresh
        with patch.object(
            board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
        ):
            data, _ = board_mod.rebuild_snapshot(self._snapshot_app(cache, research_status), desk)

        self.assertEqual(data["marker"], "build-1")
        self.assertIs(cache.snapshots[desk], fresh)
        self.assertEqual(refreshes, [])

    def test_snapshot_is_not_stored_when_verdict_generation_changes_mid_build(self):
        from web import board as board_mod

        for rebuild in (False, True):
            desk = object()
            cache = BoardCache()
            refreshes = []

            def research_status(_desk, **_kwargs):
                cache.invalidate(desk, verdicts=True)
                return self._snapshot_payload("pre-verdict")

            app = self._snapshot_app(cache, research_status)
            with patch.object(
                board_mod, "trigger_background_refresh", side_effect=lambda _app, target: refreshes.append(target)
            ):
                if rebuild:
                    data, _ = board_mod.rebuild_snapshot(app, desk)
                else:
                    data, _ = board_mod.board_snapshot_bundle(app, desk)

            self.assertEqual(data["marker"], "pre-verdict")
            self.assertNotIn(desk, cache.snapshots)
            self.assertEqual(refreshes, [])

    def test_post_routes_supersede_routes_by_gap_and_invalidates_cache_on_release(self):
        import io
        from types import SimpleNamespace

        class _DummyDesk:
            def __init__(self, name):
                self.name = name
                self.dispatch = None

        cache = BoardCache()
        goldbach_desk = _DummyDesk("goldbach")
        erdos_desk = _DummyDesk("erdos")
        invalidated = []
        dispatched = []

        def dispatch_fn(target_desk, released):
            def _dispatch(path, body, headers, client_ip, raw):
                dispatched.append((target_desk.name, path, body.get("gap")))
                return 200, {"stored": True, "released": released, "protected": False}
            return _dispatch

        app = SimpleNamespace(
            DESK=goldbach_desk,
            BOARD_CACHE=cache,
            gap_desk=lambda gap: erdos_desk if gap == "L-erdos-p1" else None,
            invalidate_desk_cache=lambda d, verdicts=False: (invalidated.append((d.name, verdicts)), cache.invalidate(d, verdicts=verdicts)),
        )

        class DummyHandler(PostRoutesMixin):
            APP = app
            connection = SimpleNamespace(settimeout=lambda _t: None)

            def __init__(self, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw)), "X-Goldbach-Signature": "sha256=test"}
                self.response = None

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body):
                self.response = (status, json.loads(body.decode("utf-8")))
                return self.response

        # 1) When released == 0, multi-desk routing selects erdos_desk without invalidating caches.
        erdos_desk.dispatch = dispatch_fn(erdos_desk, released=0)
        cache.claim_counts[erdos_desk] = (999999.0, {"L-erdos-p1": (1, 1)})
        h0 = DummyHandler({"pr": 0, "gap": "L-erdos-p1"})
        h0.desk_post(goldbach_desk, "/api/desk/supersede", "goldbach")
        self.assertEqual(h0.response, (200, {"stored": True, "released": 0, "protected": False}))
        self.assertEqual(dispatched[-1], ("erdos", "/api/desk/supersede", "L-erdos-p1"))
        self.assertEqual(invalidated, [])
        self.assertIn(erdos_desk, cache.claim_counts)

        # 2) When released > 0, both desk snapshot cache and claim_counts cache are invalidated for erdos_desk.
        erdos_desk.dispatch = dispatch_fn(erdos_desk, released=1)
        h1 = DummyHandler({"pr": 0, "gap": "L-erdos-p1"})
        h1.desk_post(goldbach_desk, "/api/desk/supersede", "goldbach")
        self.assertEqual(h1.response, (200, {"stored": True, "released": 1, "protected": False}))
        self.assertEqual(invalidated, [("erdos", False)])
        self.assertNotIn(erdos_desk, cache.claim_counts)

    def test_desk_decomposition_and_asset_bundles(self):
        import desk as desk_mod
        from web.desk import (
            auth_recover,
            claim,
            display,
            models,
            moderation,
            protocol,
            rewards,
            schema,
            scoring,
            submissions,
            verdicts,
        )
        import importlib.util

        desk_lines = (ROOT / "deploy/desk.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(desk_lines), 1200, f"deploy/desk.py grew to {len(desk_lines)} lines")
        self.assertFalse((ROOT / "deploy/web/desk/leases.py").exists(), "legacy leases.py should stay split")
        for mod in (auth_recover, claim, display, models, moderation, protocol, rewards, schema, scoring, submissions, verdicts):
            self.assertIsNotNone(mod)
        for mixin in (
            moderation.ModerationMixin,
            rewards.RewardsMixin,
            display.DisplayMixin,
            auth_recover.AuthRecoverMixin,
            claim.ClaimMixin,
            submissions.SubmissionsMixin,
            verdicts.VerdictsMixin,
            scoring.ScoringMixin,
        ):
            self.assertTrue(issubclass(desk_mod.Desk, mixin))
        for fname, limit in (
            ("auth_recover.py", 1200),
            ("claim.py", 1200),
            ("display.py", 1200),
            ("rewards.py", 1200),
            ("submissions.py", 1200),
            ("moderation.py", 1200),
            ("protocol.py", 1200),
            ("schema.py", 1200),
            ("scoring.py", 1200),
            ("verdicts.py", 1200),
        ):
            nlines = len((ROOT / "deploy/web/desk" / fname).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(nlines, limit, f"deploy/web/desk/{fname} grew to {nlines} lines")

        # Verify sync_models.py points to the extracted models catalog with intact markers.
        models_text = (ROOT / "deploy/web/desk/models.py").read_text(encoding="utf-8")
        self.assertIn("# BEGIN MODEL_CATALOG", models_text)
        self.assertIn("# END MODEL_CATALOG", models_text)
        sync_text = (ROOT / "tools/sync_models.py").read_text(encoding="utf-8")
        self.assertIn('"web" / "desk" / "models.py"', sync_text)

        # Verify assembled site.js, site.css, and standalone tools/goldbach.py match modular sources.
        spec = importlib.util.spec_from_file_location("build_assets", ROOT / "tools/build_assets.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        self.assertEqual(builder.main(["--check"]), 0)
        for rel_src, module_names, _, _ in builder.BUNDLES:
            self.assertGreaterEqual(len(module_names), 9)
            for mod_name in module_names:
                part = ROOT / rel_src / mod_name
                self.assertTrue(part.is_file(), f"Missing modular source {part}")
                nlines = len(part.read_text(encoding="utf-8").splitlines())
                self.assertLessEqual(nlines, 1200, f"Modular source {part.name} grew to {nlines} lines")

    def test_cli_deprecation_shim_is_valid_python_and_points_to_official_repo(self):
        import ast
        import subprocess
        import sys as _sys
        from web.registry import render_cli_bytes

        shim_bytes = render_cli_bytes(None, "https://www.goldbach.tech/")
        shim_text = shim_bytes.decode("utf-8")
        ast.parse(shim_text, filename="goldbach.py")
        self.assertIn("https://github.com/Goldbach-Proofs/goldbach-proofs-cli", shim_text)
        self.assertIn("goldbach_cli.py", shim_text)

        with tempfile.TemporaryDirectory() as folder:
            shim_file = Path(folder) / "goldbach.py"
            shim_file.write_bytes(shim_bytes)
            res = subprocess.run(
                [_sys.executable, "-I", str(shim_file), "--help"],
                cwd=folder,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("https://github.com/Goldbach-Proofs/goldbach-proofs-cli", res.stderr)

    def test_css_layers_single_light_root_and_tokens(self):
        import re

        css = (ROOT / "deploy/site.css").read_text(encoding="utf-8")
        no_comments = re.sub(r"/\*[\s\S]*?\*/", "", css)
        light_roots = re.findall(r"(?<![A-Za-z0-9_-]):root\s*\{", no_comments)
        self.assertEqual(len(light_roots), 1, f"Expected 1 consolidated light :root block, found {len(light_roots)}")
        for required_token in ("--paper:", "--ink:", "--gutter:", "--col-gap:", "--rhythm:", "interpolate-size:"):
            self.assertIn(required_token, no_comments)
        # Ensure all JS source files are genuine ES Modules with explicit exports.
        js_sources = sorted((ROOT / "deploy/src/js").glob("*.mjs"))
        self.assertEqual(len(js_sources), 14)
        for js_file in js_sources:
            self.assertIn("export ", js_file.read_text(encoding="utf-8"), f"{js_file.name} missing ES Module export")

    def test_sync_public_logos_mirrors_wall_and_caches(self):
        import http.server
        import threading
        import importlib.util

        spec = importlib.util.spec_from_file_location("sync_public_logos", ROOT / "ops/snapshots/sync_public_logos.py")
        sync_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync_mod)
        import sponsors as sp

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        html_body = (
            '<section class="shell sponsor-wall sponsor-wall-participant" id="supporting-orgs">'
            '<div class="sponsor-grid"><figure><img src="sponsors/logo/6-1.png" alt="">'
            '<figcaption>Lab Alpha</figcaption></figure></div></section>'
            '<section class="shell sponsor-wall sponsor-wall-sponsor" id="sponsor-orgs">'
            '<div class="sponsor-grid"><figure><a href="https://example.org">'
            '<img src="https://static.goldbach.tech/uploads/sponsors/3-0.png" alt="知乎科学"></a>'
            '<figcaption>知乎科学</figcaption></figure></div></section>'
        ).encode("utf-8")

        for prefix in ("/", "../../", "/goldbach/", "https://www.movan.tech/goldbach/"):
            alternate = html_body.decode().replace('src="sponsors/logo/', f'src="{prefix}sponsors/logo/')
            self.assertEqual([item["id"] for item in sync_mod.parse_public_wall(alternate)], [6, 3])

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                if self.path == "/?lang=zh":
                    body, ctype = html_body, "text/html"
                elif self.path in ("/sponsors/logo/6-1.png", "/sponsors/logo/3-0.png"):
                    body, ctype = png_bytes, "image/png"
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            with tempfile.TemporaryDirectory() as folder:
                db_path = Path(folder) / "contributor-links.sqlite3"
                total1, dl1 = sync_mod.sync_from_origin(origin, db_path)
                self.assertEqual((total1, dl1), (2, 2))
                total2, dl2 = sync_mod.sync_from_origin(origin, db_path)
                self.assertEqual((total2, dl2), (2, 0))
                wall_html = sp.wall(db_path, "zh", "")
                self.assertIn("sponsors/logo/6-1.png", wall_html)
                self.assertIn("sponsors/logo/3-0.png", wall_html)
                self.assertIn("sponsors/logo/3-0.png", sp.coinitiator_lockup(db_path, "zh", ""))
                self.assertEqual(sp.public_logo_record(db_path, "6", "1")[0], png_bytes)
                with patch.dict(os.environ, WEB_ENV="staging", GOLDBACH_IMAGE_CDN="1"), \
                        patch.object(sp.image_cdn, "publication", return_value=("", {}, frozenset())):
                    cdn_logo = "https://static.goldbach.tech/uploads/sponsors/3-0.png"
                    self.assertIn(cdn_logo, sp.wall(db_path, "zh", ""))
                    self.assertIn(cdn_logo, sp.coinitiator_lockup(db_path, "zh", ""))
                    self.assertIn('src="sponsors/logo/6-1.png"', sp.wall(db_path, "zh", ""))
                    # Independent staging submissions can have the same ID and revision.
                    with sqlite3.connect(db_path) as db:
                        db.execute("UPDATE sponsor_logos SET owner='local-user' WHERE id=3")
                    self.assertIn('src="sponsors/logo/3-0.png"', sp.wall(db_path, "zh", ""))
                    self.assertNotIn(cdn_logo, sp.coinitiator_lockup(db_path, "zh", ""))
        finally:
            server.shutdown()
            server.server_close()

    def test_board_dag_sorting_cross_desk_detail_and_pr23_points_preservation(self):
        from types import SimpleNamespace
        from deploy import reductions as red_mod
        from deploy.desk import Desk
        from web import board as board_mod

        stalled_cut = next(iter(red_mod.STALLED_CUT_CLAIMS_CLOSED))
        secret = b"test-secret"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            g_gaps = [
                {
                    "id": "L-goldbach-ready-busy",
                    "statement": "∀ n : ℕ, n = n",
                    "role": "lemma",
                    "plain_statement": {"zh": "繁忙就绪题", "en": "Busy ready"},
                    "brief": {"zh": "简述1", "en": "Brief 1"},
                },
                {
                    "id": "L-goldbach-ready-free",
                    "statement": "∀ m : ℕ, m = m",
                    "role": "lemma",
                    "plain_statement": {"zh": "空闲就绪题", "en": "Free ready"},
                },
                {
                    "id": "L-goldbach-blocked",
                    "statement": "∀ k : ℕ, k = k",
                    "role": "lemma",
                    "depends_on": ["L-twin-primes-base"],
                    "plain_statement": {"zh": "跨台依赖题", "en": "Cross-desk dep"},
                },
                {
                    "id": "L-goldbach-challenge",
                    "statement": "∀ c : ℕ, c = c",
                    "role": "target",
                    "challenge_only": True,
                    "plain_statement": {"zh": "挑战题", "en": "Challenge"},
                },
                {
                    "id": "L-goldbach-aux-retire",
                    "statement": "∀ a : ℕ, a = a",
                    "role": "lemma",
                    "plain_statement": {"zh": "待退役辅助", "en": "Aux retire"},
                },
                {
                    "id": "L-goldbach-parent-done",
                    "statement": "∀ p : ℕ, p = p",
                    "role": "target",
                    "depends_on": ["L-goldbach-aux-retire"],
                    "plain_statement": {"zh": "已完成母题", "en": "Done parent"},
                },
            ]
            t_gaps = [
                {
                    "id": "L-twin-primes-base",
                    "statement": "True",
                    "role": "lemma",
                    "plain_statement": {"zh": "孪生素数前置", "en": "Twin primes base"},
                }
            ]
            g_desk = Desk(root / "verdicts.sqlite3", g_gaps, secret, slug="goldbach")
            t_desk = Desk(root / "twin-primes.sqlite3", t_gaps, secret, slug="twin-primes")
            desks = {"goldbach": g_desk, "twin-primes": t_desk}
            cache = BoardCache()
            for d in desks.values():
                d.external_resolved_fn = board_mod.external_resolved_for(cache, desks, d)
                d.global_graph_fn = lambda: board_mod.global_graph_snapshot(cache, desks)

            # Mark L-goldbach-parent-done proved and insert a PR #23 closed cut task on g_desk.
            cut_desc = json.dumps({
                "id": stalled_cut,
                "statement": "True ∧ True",
                "module": "Conjectures.Cuts.Task" + stalled_cut.removeprefix("L-goldbach-cut-"),
                "file": "lean/Conjectures/Cuts/Task" + stalled_cut.removeprefix("L-goldbach-cut-") + ".lean",
                "imports": [],
                "plain_statement": {"zh": "停滞拆题", "en": "Stalled cut"},
            })
            with g_desk.transaction(write=True) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB)")
                conn.execute(
                    "INSERT INTO verdicts VALUES (1, 1, ?)",
                    (json.dumps({"lemma_id": "L-goldbach-parent-done", "verdict": "ACCEPTED", "kind": "prove"}).encode(),),
                )
                conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (stalled_cut, cut_desc))
                conn.execute("INSERT INTO reductions VALUES (50, 'L-goldbach-ready-free', 'Conjectures.Cuts.Cut50', 'live', NULL)")
                conn.execute("INSERT INTO cut_premises VALUES (50, 1, ?)", (stalled_cut,))
                conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (stalled_cut, 1000))

            # Simulate 3 reported_users working on L-goldbach-ready-busy via heartbeat display DB.
            import time as _time
            now = int(_time.time())
            busy_sha = red_mod.digest("∀ n : ℕ, n = n")
            from contextlib import closing as _closing
            import sqlite3 as _sqlite3
            with _closing(_sqlite3.connect(g_desk.display_db)) as dconn, dconn:
                for uid in (1, 2, 3):
                    dconn.execute(
                        "INSERT INTO task_display_leases(github_uid, desk, gap, statement_sha256, created_at, renewed_at, expires_at, handle, credited_hours) "
                        "VALUES (?, 'goldbach', 'L-goldbach-ready-busy', ?, ?, ?, ?, ?, 0)",
                        (uid, busy_sha, now, now, now + 180, f"user{uid}"),
                    )

            app = SimpleNamespace(
                DESK=g_desk,
                DESKS=desks,
                BOARD_CACHE=cache,
                RELEASE_SHA="a" * 40,
                GOLDBACH_CATALOGUE={"tracks": [], "gaps": g_gaps},
                TASK_ROUTE={},
                ZHIHU=SimpleNamespace(public_profiles=lambda handles: {}),
                gap_desk=lambda gid: g_desk if gid in g_desk.gaps else (t_desk if gid in t_desk.gaps else None),
            )
            app.research_status = lambda desk, **kw: board_mod.research_status(app, desk, **kw)

            # 1) available_tasks_cached excludes challenge_only by default, ranks reported_users load, and returns metadata.
            listing = board_mod.available_tasks_cached(app, g_desk, 20)
            ids = [t["id"] for t in listing["tasks"]]
            self.assertNotIn("L-goldbach-challenge", ids)
            self.assertNotIn("L-goldbach-aux-retire", ids)
            self.assertEqual(ids[0], "L-goldbach-ready-free")
            self.assertLess(ids.index("L-goldbach-ready-free"), ids.index("L-goldbach-ready-busy"))
            self.assertNotIn("statement", listing["tasks"][0])
            self.assertIn("statement_preview", listing["tasks"][0])

            # 2) ready_only / include_challenges / full_statement flags work accurately.
            ready_list = board_mod.available_tasks_cached(app, g_desk, 20, ready_only=True, full_statement=True)
            self.assertNotIn("L-goldbach-blocked", [t["id"] for t in ready_list["tasks"]])
            self.assertIn("statement", ready_list["tasks"][0])
            with_ch = board_mod.available_tasks_cached(app, g_desk, 20, include_challenges=True)
            self.assertIn("L-goldbach-challenge", [t["id"] for t in with_ch["tasks"]])

            # 3) Points frozen on superseded_by_parent, NOT frozen on PR #23 closed cut!
            status_data = board_mod.board_snapshot(app, g_desk)
            by_id = {g["id"]: g for g in status_data["gaps"]}
            self.assertIsNone(by_id["L-goldbach-aux-retire"]["points"])
            self.assertIsNotNone(by_id[stalled_cut]["points"])

            # 4) Cross-desk dependents and dependency_nodes populated on task_detail_cached.
            detail_t = board_mod.task_detail_cached(app, t_desk, "L-twin-primes-base")
            self.assertIn("L-goldbach-blocked", detail_t["dependents"])
            self.assertEqual(detail_t["dependency_nodes"]["L-goldbach-blocked"]["problem"], "goldbach")

            # 5) BoardCache.invalidate(..., verdicts=False) clears global_graph cache.
            self.assertIsNotNone(cache.global_graph)
            cache.invalidate(g_desk, verdicts=False, desks=desks)
            self.assertIsNone(cache.global_graph)
