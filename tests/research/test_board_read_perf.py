"""Deterministic work bounds and public contracts for the board read paths."""
from tests import enable_deploy_imports
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import gzip
import json
from pathlib import Path
import tempfile
from threading import Barrier, Event, local
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

enable_deploy_imports()

from desk import Desk
from web import board


def gap(key, **fields):
    return {
        "id": key, "statement": "statement " + key, "proved": False, "resolved": False,
        "route_id": "algebra", "track": "math", "points": 1, **fields,
    }


def snapshot(gaps, assignments=None):
    return {
        "gaps": gaps, "counts": {"published": len(gaps), "accepted": sum(g["proved"] for g in gaps)},
        "catalogue_revision": "abc", "tracks_revision": "xyz",
        "tracks": [{"title": {"en": "T", "zh": "题"}, "description": {"en": "D", "zh": "述"}}],
        "desk": {"assignments": assignments or {}, "leaderboard": []},
    }


class ReadDesk:
    slug = "test"

    def __init__(self):
        self.gaps = {}
        self.display_counts = Mock(return_value={})
        self.claim_counts = Mock(return_value={})
        self.transaction = nullcontext


class TrackRevisionTests(unittest.TestCase):
    def test_unversioned_local_catalogue_can_publish_dynamic_tracks(self):
        store = Mock()
        store.list_routes.return_value = []
        app = SimpleNamespace(RELEASE_SHA=None, GOLDBACH_CATALOGUE={},
                              CONTROL_PLANE=SimpleNamespace(store=store))
        self.assertEqual(board.goldbach_tracks(app), ([], None))

        store.list_routes.return_value = [{"id": "added"}]
        tracks, revision = board.goldbach_tracks(app)
        self.assertEqual([t["id"] for t in tracks], ["added"])
        self.assertRegex(revision, r"^local-[a-f0-9]{16}$")
        self.assertEqual(board.goldbach_tracks(app), (tracks, revision))

        app.RELEASE_SHA = "a" * 40
        self.assertEqual(board.goldbach_tracks(app), (tracks, "a" * 12 + revision[5:]))
        store.list_routes.return_value = [{"id": "changed"}]
        self.assertNotEqual(board.goldbach_tracks(app)[1].split("-")[1], revision.split("-")[1])


class BoardCacheTests(unittest.TestCase):
    def setUp(self):
        self.cache = board.BoardCache()
        self.desk = ReadDesk()

    def test_cold_get_can_beat_a_queued_prewarm_of_its_own_desk(self):
        cache, desk = self.cache, self.desk
        entered, resume = Event(), Event()
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=snapshot([])))

        @contextmanager
        def pending():
            entered.set()
            self.assertTrue(resume.wait(10))
            yield

        cache.background_build = pending()
        with patch.object(board, "Thread") as thread:
            board.trigger_background_refresh(app, desk)
        with ThreadPoolExecutor(2) as pool:
            refresh = pool.submit(thread.call_args.kwargs["target"])
            try:
                self.assertTrue(entered.wait(10))
                self.assertFalse(cache.desk_lock(desk).locked())
                data, _ = pool.submit(board.board_snapshot_bundle, app, desk).result(10)
                self.assertIs(data, app.research_status.return_value)
            finally:
                resume.set()
            refresh.result(10)
        app.research_status.assert_called_once()
        self.assertNotIn(desk, cache.refreshing)
        stats = cache.cache_stats()
        self.assertEqual(stats["snapshot_builds"], 1)
        self.assertEqual(stats["snapshot_foreground_builds"], 1)
        self.assertEqual(stats["snapshot_refresh_skips"], 1)

    def test_overdue_stale_snapshot_falls_back_when_build_slot_is_busy(self):
        cache, desk = self.cache, self.desk
        cache.foreground_slot_wait_s = 0.05
        old = snapshot([gap("a")])
        meta = board.snapshot_meta(old)
        cache.snapshots[desk] = (time.monotonic() - board.SNAPSHOT_STALE_MAX - 10, old, meta)
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=snapshot([gap("b")])))

        with cache.status_build:
            with patch.object(board, "trigger_background_refresh") as refresh:
                data, got_meta = board.board_snapshot_bundle(app, desk)
        self.assertIs(data, old)
        self.assertIs(got_meta, meta)
        refresh.assert_called_once_with(app, desk)
        app.research_status.assert_not_called()
        stats = cache.cache_stats()
        self.assertEqual(stats["snapshot_stale_hits"], 1)
        self.assertEqual(stats["snapshot_foreground_builds"], 0)

    def test_verdict_invalidation_only_soft_expires_desks_with_cross_desk_dependencies(self):
        cache = self.cache
        source, dependent, unrelated = ReadDesk(), ReadDesk(), ReadDesk()
        source.slug, source.gaps = "bsd", {"L-bsd-1": gap("L-bsd-1")}
        dependent.slug, dependent.gaps = "goldbach", {"L-gb-1": gap("L-gb-1", depends_on=["L-bsd-1"])}
        unrelated.slug, unrelated.gaps = "twin-primes", {"L-tp-1": gap("L-tp-1", depends_on=["L-tp-0"])}
        desks = {"bsd": source, "goldbach": dependent, "twin-primes": unrelated}
        future = time.monotonic() + 30
        for d in desks.values():
            cache.snapshots[d] = (future, snapshot([]), {})

        cache.invalidate(source, verdicts=True, desks=desks, soft=True, dependent_only=True)

        self.assertEqual(cache.gen[source], 1)
        self.assertEqual(cache.gen[dependent], 1)
        self.assertEqual(cache.gen.get(unrelated, 0), 0)
        self.assertLess(cache.snapshots[source][0], time.monotonic())
        self.assertLess(cache.snapshots[dependent][0], time.monotonic())
        self.assertEqual(cache.snapshots[unrelated][0], future)

        # Cross-desk refutation_targets aliases also count as external dependencies.
        ref_alias = ReadDesk()
        ref_alias.slug, ref_alias.gaps = "ref-alias", {"L-ra-1": gap("L-ra-1")}
        ref_alias.refutation_targets = {"L-ra-1": "L-bsd-1"}
        desks_with_ref = {"bsd": source, "ref-alias": ref_alias, "twin-primes": unrelated}
        cache.snapshots[source] = (future, snapshot([]), {})
        cache.snapshots[ref_alias] = (future, snapshot([]), {})
        cache.snapshots[unrelated] = (future, snapshot([]), {})
        cache.invalidate(source, verdicts=True, desks=desks_with_ref, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[ref_alias][0], time.monotonic())
        self.assertEqual(cache.snapshots[unrelated][0], future)

        # After a catalogue swap (stale desk object), dependent_only falls back to broad invalidation.
        swapped = ReadDesk()
        swapped.slug, swapped.gaps = "bsd", {"L-bsd-1": gap("L-bsd-1")}
        desks_swapped = {"bsd": swapped, "twin-primes": unrelated}
        cache.snapshots[swapped] = (future, snapshot([]), {})
        cache.invalidate(source, verdicts=True, desks=desks_swapped, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[swapped][0], time.monotonic())
        self.assertLess(cache.snapshots[unrelated][0], time.monotonic())

    def test_server_invalidate_desk_cache_defaults_to_dependent_only(self):
        import ast
        server_path = Path(__file__).resolve().parents[2] / "deploy" / "server.py"
        tree = ast.parse(server_path.read_text(encoding="utf-8"), filename=str(server_path))
        inv_lambda = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "invalidate_desk_cache":
                        inv_lambda = node.value
                        break
        self.assertIsInstance(inv_lambda, ast.Lambda)
        kw_defaults = {
            arg.arg: default
            for arg, default in zip(inv_lambda.args.kwonlyargs, inv_lambda.args.kw_defaults, strict=True)
        }
        self.assertIn("dependent_only", kw_defaults)
        self.assertIsInstance(kw_defaults["dependent_only"], ast.Constant)
        self.assertIs(kw_defaults["dependent_only"].value, True)
        call = inv_lambda.body
        self.assertIsInstance(call, ast.Call)
        passed = {kw.arg: kw.value for kw in call.keywords}
        self.assertIsInstance(passed.get("dependent_only"), ast.Name)
        self.assertEqual(passed["dependent_only"].id, "dependent_only")

    def test_stale_hit_charges_the_build_only_to_background_work(self):
        cache, desk = self.cache, self.desk
        old, fresh = snapshot([]), snapshot([gap("a")])
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=fresh))
        cache.snapshots[desk] = (time.monotonic() - 1, old, {})
        with patch.object(board, "Thread") as thread:
            self.assertIs(board.board_snapshot(app, desk), old)
        thread.call_args.kwargs["target"]()
        self.assertIs(board.board_snapshot(app, desk), fresh)
        stats = cache.cache_stats()
        self.assertEqual(stats["snapshot_hits"], 2)
        self.assertEqual(stats["snapshot_stale_hits"], 1)
        self.assertEqual(stats["snapshot_builds"], 1)
        self.assertEqual(stats["snapshot_foreground_builds"], 0)
        self.assertEqual(stats["snapshot_foreground_build_ms"], 0)
        self.assertEqual(stats["snapshot_foreground_slot_ms"], 0)

    def test_invalidated_while_waiting_for_build_slot_still_publishes_new_read(self):
        for read in (board.board_snapshot_bundle, board.rebuild_snapshot):
            cache, desk = board.BoardCache(), self.desk

            @contextmanager
            def slot():
                cache.invalidate(desk, verdicts=True)
                yield

            cache.status_build = slot()
            app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=snapshot([])))
            with patch.object(board, "trigger_background_refresh") as refresh:
                data, meta = read(app, desk)
                self.assertGreater(cache.snapshots[desk][0], time.monotonic())
                self.assertIs(board.board_snapshot_bundle(app, desk)[1], meta)
                self.assertIs(cache.snapshots[desk][1], data)
                app.research_status.assert_called_once()
                refresh.assert_not_called()

    def test_claim_readers_wait_only_for_same_cold_desk(self):
        first, other = self.desk, ReadDesk()
        started, release = Event(), Event()

        def blocked(*args):
            started.set()
            self.assertTrue(release.wait(5))
            return {"a": (2, 1)}

        first.claim_counts.side_effect = blocked
        first.external_pending_fn = lambda: {"a": 1}
        with ThreadPoolExecutor(max_workers=4) as workers:
            futures = [workers.submit(board.desk_claim_counts, self.cache, first) for _ in range(3)]
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(workers.submit(board.desk_claim_counts, self.cache, other).result(3), {})
            finally:
                release.set()
            self.assertEqual([f.result(3) for f in futures], [{"a": (2, 2)}] * 3)
        first.claim_counts.assert_called_once()
        other.claim_counts.assert_called_once()

    def test_claim_invalidation_during_read_preserves_only_prior_stale_counts(self):
        cache, desk = self.cache, self.desk
        cache.claim_counts[desk] = (0, {"old": (1, 0)})

        def changing(*args):
            self.assertEqual(board.desk_claim_counts(cache, desk), {"old": (1, 0)})
            cache.invalidate_claim_counts(desk)
            return {"changed": (0, 1)}

        desk.claim_counts.side_effect = changing
        self.assertEqual(board.desk_claim_counts(cache, desk), {"changed": (0, 1)})
        self.assertNotIn(desk, cache.claim_counts)
        self.assertEqual(cache.claim_counts_stale[desk], {"old": (1, 0)})
        desk.claim_counts.side_effect = [ValueError("failed read"), {"new": (1, 1)}]
        with self.assertRaises(ValueError):
            board.desk_claim_counts(cache, desk)
        self.assertEqual(board.desk_claim_counts(cache, desk), {"new": (1, 1)})

    def test_cross_desk_resolution_and_refutations_share_one_read(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        other = Desk(folder / "test.sqlite3", [
            gap("proved"), gap("refuted"), gap("alias"),
            gap("static", refutation={"status": "verified"}),
            gap("pending", refutation={"status": "pending"}),
        ], b"test")
        other.refutation_targets["alias"] = "refuted"
        with other.transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS verdicts(run_id INTEGER, attempt INTEGER, body BLOB)")
            db.execute("INSERT INTO verdicts VALUES(1, 1, ?)",
                       (json.dumps({"lemma_id": "proved", "verdict": "ACCEPTED"}).encode(),))
            db.execute("""INSERT INTO goldbach_leases(token_hash,gap,handle,ip_key,statement_sha256,
                          claimed_at,expires_at,absolute_expires_at,kind,verdict,run_id)
                          VALUES ('h','refuted','a','k','s',1,2,2,'refute','ACCEPTED',2)""")
        desks = {"current": self.desk, "other": other}
        resolved = board.external_resolved_for(self.cache, desks, self.desk)
        refuted = board.external_refuted_for(self.cache, desks, self.desk)
        with patch.object(other, "transaction", wraps=other.transaction) as tx:
            self.assertEqual(resolved(), {"proved", "refuted", "alias"})
            self.assertEqual(refuted(), {"refuted", "static"})
            tx.assert_called_once()
        self.cache.invalidate(other, verdicts=True)
        resolve = other.resolution_sets

        def invalidated(conn):
            pair = resolve(conn)
            self.cache.invalidate(other)
            return pair

        with patch.object(other, "resolution_sets", side_effect=invalidated):
            self.assertIn("alias", resolved())
        self.assertNotIn(other, self.cache.resolved_cache)
        self.assertNotIn(other, self.cache.refuted_cache)

    def test_board_enriches_fresh_descriptors_without_copying_the_desk_twice(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desk = Desk(folder / "local.sqlite3", [gap("a"), gap("b")], b"test")
        app = SimpleNamespace(DESK=None, DESKS={}, ZHIHU=SimpleNamespace(public_profiles=lambda names: {}),
                              BOARD_CACHE=self.cache, RELEASE_SHA="abc", TASK_ROUTE={"a": "first"})
        original = {key: dict(row) for key, row in desk.gaps.items()}
        descriptors = []
        research_gaps = desk.research_gaps

        def capture(*args, **kwargs):
            for row in research_gaps(*args, **kwargs):
                descriptors.append(row)
                yield row

        with patch.object(desk, "research_gaps", capture):
            rows = board.research_status(app, desk, board=True, index=True)["gaps"]
        self.assertEqual([row["id"] for row in rows], ["a", "b"])
        self.assertEqual([row["route_id"] for row in rows], ["first", "unclassified"])
        for row, descriptor in zip(rows, descriptors, strict=True):
            self.assertIs(row, descriptor)
            self.assertIsNot(row, desk.gaps[row["id"]])
        self.assertEqual(desk.gaps, original)

    def test_prefetch_precedes_local_read_and_profiles_are_batched(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desk = Desk(folder / "local.sqlite3", [gap("a")], b"test")
        with desk.transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS verdicts(run_id INTEGER, attempt INTEGER, body BLOB)")
            db.execute("INSERT INTO verdicts VALUES(1, 1, ?)",
                       (json.dumps({"lemma_id": "a", "verdict": "ACCEPTED"}).encode(),))
        profiles = Mock(return_value={"alice": {"name": "a"}, "bob": {"name": "b"}})
        app = SimpleNamespace(DESK=None, DESKS={}, ZHIHU=SimpleNamespace(public_profiles=profiles),
                              BOARD_CACHE=self.cache, RELEASE_SHA="abc", TASK_ROUTE={})
        status = desk.public_status()
        status["rankings"].update(all_time=[{"handle": "Alice"}], hour=[{"handle": "Bob"}])
        desk.public_status = lambda: status
        with patch.object(board.sqlite3, "connect", wraps=board.sqlite3.connect) as connect:
            def external():
                connect.assert_not_called()
                self.cache.invalidate(desk, verdicts=True)
                return set()

            desk.external_resolved_fn = external
            data = board.research_status(app, desk, board=True, index=True)
        profiles.assert_called_once_with(["alice", "bob"])
        self.assertEqual(data["desk"]["rankings"]["all_time"][0]["zhihu"]["name"], "a")
        self.assertEqual(data["desk"]["rankings"]["hour"][0]["zhihu"]["name"], "b")
        self.assertNotIn("zhihu", status["rankings"]["all_time"][0])
        self.assertEqual(data["counts"]["accepted"], 1)
        self.assertNotIn(desk, self.cache.verdict_cache)
        self.assertNotIn(desk, self.cache.rankings_snapshots)
        self.assertNotIn(desk, self.cache.resolved_cache)


class BoardResponseTests(unittest.TestCase):
    def setUp(self):
        self.cache = board.BoardCache()
        self.desk = ReadDesk()
        self.app = SimpleNamespace(BOARD_CACHE=self.cache)

    def install(self, gaps, assignments=None):
        data = snapshot(gaps, assignments)
        self.cache.snapshots[self.desk] = (time.monotonic() + 30, data, board.snapshot_meta(data))
        return data

    def test_available_order_tracks_live_load_statement_and_expiry(self):
        desk = self.desk
        self.install([
            gap("A", points=20, parallel=True), gap("B", points=30),
            gap("C", readiness="awaiting_premises"), gap("D", readiness="deps_incomplete"),
            gap("E", challenge_only=True), gap("F", claims_closed=True),
            gap("G", proved=True, resolved=True, reward_pool={"points": 99, "closes_at": 101}),
            gap("H", points=5, near_assembly_score=2),
        ])
        desk.claim_counts.return_value = {"A": (1, 1), "H": (0, 1)}
        digest = board.reductions.digest
        desk.display_counts.return_value = {("B", "old"): 7, ("B", digest("statement B")): 3, ("gone", "x"): 1}
        with patch.object(board.time, "time", return_value=100), patch.object(
            board.reductions, "digest", wraps=digest
        ) as hash_statement:
            first = board.available_tasks_cached(self.app, desk, 10)
            hash_statement.assert_called_once_with("statement B")
        self.assertEqual([row["id"] for row in first["tasks"]], ["G", "D", "A", "B", "C"])
        self.assertEqual(first["tasks"][0]["points"], 99)
        self.assertEqual(first["tasks"][3]["reported_users"], 3)
        self.cache.invalidate_claim_counts(desk)
        desk.claim_counts.return_value = {}
        desk.display_counts.return_value = {("B", "old"): 7}
        with patch.object(board.time, "time", return_value=101):
            page = board.available_tasks_cached(
                self.app, desk, 2, 1, ready_only=True, include_challenges=True, full_statement=True,
            )
        self.assertEqual(page["available"], 4)
        self.assertEqual([row["statement"] for row in page["tasks"]], ["statement B", "statement A"])
        self.assertEqual(page["tasks"][0]["reported_users"], 0)

    def test_busy_listing_skips_only_a_bounded_prefix_and_keeps_exact_totals(self):
        rows = [gap(f"{i:03d}", parallel=i == 1) for i in range(120)]
        self.install(rows + [
            gap("challenge", challenge_only=True), gap("settled", proved=True, resolved=True),
            gap("waiting", readiness="deps_incomplete"),
        ])
        desk = self.desk
        desk.claim_counts.return_value = {key: (1, 0) for key in (
            "000", "001", "challenge", "settled", "waiting", "unknown",
        )}

        def read(offset):
            data = board.available_tasks_cached(self.app, desk, 4, offset, ready_only=True)
            self.assertEqual(data["available"], 119)
            return [g["id"] for g in data["tasks"]]

        digest = board.reductions.digest
        desk.display_counts.return_value = {("002", digest("statement 002")): 2}
        self.assertEqual(read(1), ["004", "005", "006", "007"])
        desk.display_counts.return_value = {("003", digest("statement 003")): 2, ("002", "old"): 3}
        with patch.object(board, "_awaiting_inputs", wraps=board._awaiting_inputs) as check:
            self.assertEqual(read(0), ["002", "004", "005", "006"])
            self.assertLessEqual(check.call_count, 1)
        self.assertEqual(read(117), ["001", "003"])
        self.assertEqual(read(99999), [])
        # Neither the sorted order nor filtered membership holds live data.
        desk.claim_counts.return_value = {}
        desk.display_counts.return_value = {}
        self.cache.invalidate_claim_counts(desk)
        data = board.available_tasks_cached(self.app, desk, 2, ready_only=True)
        self.assertEqual(data["available"], 120)
        self.assertEqual([g["id"] for g in data["tasks"]], ["000", "001"])

    def test_busy_tasks_stay_ahead_of_awaiting_inputs_across_reward_expiry(self):
        self.install([
            gap("busy", parallel=True), gap("free"),
            gap("reward", proved=True, resolved=True, reward_pool={"points": 10, "closes_at": 100}),
            gap("pending", readiness="awaiting_premises"), gap("blocked", readiness="blocked_refuted"),
            gap("late", readiness="blocked_refuted"), gap("last", readiness="blocked_refuted"),
        ])
        self.desk.claim_counts.return_value = {"busy": (1, 1)}
        for now, expected, total in ((99, ["reward", "free", "busy"], 7), (100, ["free", "busy", "pending"], 6)):
            with patch.object(board.time, "time", return_value=now):
                data = board.available_tasks_cached(self.app, self.desk, 3)
            self.assertEqual([g["id"] for g in data["tasks"]], expected)
            self.assertEqual(data["available"], total)

    def test_concurrent_task_lists_share_static_work_only(self):
        self.install([gap("a"), gap("b"), gap("c")])
        gate, reader = Barrier(12), local()
        self.desk.display_counts.side_effect = lambda now: reader.counts

        def read(index):
            busy = "abc"[index % 3]
            reader.counts = {(busy, board.reductions.digest("statement " + busy)): index + 1}
            gate.wait(5)
            rows = board.available_tasks_cached(self.app, self.desk, 10)["tasks"]
            self.assertEqual("".join(row["id"] for row in rows), "abc".replace(busy, "") + busy)
            self.assertEqual([row["reported_users"] for row in rows], [0, 0, index + 1])

        with patch.object(board, "_listing_candidates", wraps=board._listing_candidates) as build:
            with ThreadPoolExecutor(max_workers=12) as workers:
                list(workers.map(read, range(12)))
            build.assert_called_once()
        self.desk.claim_counts.assert_called_once()

    def test_overview_reuses_static_counts_but_rechecks_deadline_and_language(self):
        desk, cache = self.desk, self.cache
        data = self.install([
            gap("a", role="target"), gap("b", reward_pool={"closes_at": 10}, proved=True, resolved=True),
            gap("c", claims_closed=True, reward_pool={"closes_at": 100}), gap("d"),
        ], {"d": "active"})
        with patch.object(board.time, "time", return_value=9):
            first = board.board_overview(desk, desk, data, "en", cache=cache)
        self.assertEqual(first["available"], 2)
        self.assertEqual(first["tracks"][0]["title"], {"en": "T"})
        self.assertNotIn("leaderboard", first["desk"])
        first["panel_counts"]["algebra"]["proved"] = 99
        cache.invalidate(desk, soft=True)
        with patch.object(board.time, "time", return_value=10):
            with patch.object(board, "task_state", side_effect=AssertionError("recomputed counts")):
                second = board.board_overview(desk, desk, data, "zh", "xyz", cache=cache)
            self.assertEqual(second["available"], 1)
            self.assertNotIn("tracks", second)
            self.assertEqual(second, board.board_overview(desk, desk, data, "zh", "xyz"))
            self.assertIn("program-algebra", board.board_overview(None, desk, data, cache=cache)["route_counts"])

    def test_catalogue_preserves_manifest_order_membership_and_snapshot_identity(self):
        desk, cache = self.desk, self.cache
        data = self.install([gap("a"), gap("cut", proved=True)])
        desk.gaps["a"] = data["gaps"][0]
        first = board.catalogue_status(desk, data, {"view": "compact"}, cache=cache)
        self.assertTrue(first["manifest"][1][1])
        query = {"view": "compact", "known_manifest": first["manifest_sha256"]}
        first["manifest"][0][0] = "changed"
        first["proved"].clear()
        with patch.object(board.reductions, "digest", side_effect=AssertionError("rehashed")):
            second = board.catalogue_status(desk, data, query, cache=cache)
            self.assertEqual(board.catalogue_status(desk, data, {}, cache=cache)["gaps"][0]["id"], "a")
        self.assertNotIn("manifest", second)
        self.assertEqual(second["proved"], [1])
        desk.gaps["cut"] = data["gaps"][1]
        third = board.catalogue_status(desk, data, query, cache=cache)
        self.assertFalse(third["manifest"][1][1])
        self.assertNotEqual(third["manifest_sha256"], first["manifest_sha256"])
        cache.invalidate(desk, verdicts=True)
        new = self.install([gap("a", statement="new")])
        for payload in (new, data, new):
            self.assertEqual(board.catalogue_status(desk, payload, query, cache=cache),
                             board.catalogue_status(desk, payload, query))

    def test_catalogue_settlement_changes_without_a_new_manifest(self):
        desk, cache = self.desk, self.cache
        rows = [gap("proved", proved=True, resolved=True), gap("contrary", resolved=True),
                gap("cut", claims_closed=True), gap("pending", refutation={"status": "pending"})]
        desk.gaps = {g["id"]: g for g in rows if g["id"] != "cut"}
        closed = rows[:3] + [gap("pending", resolved=True, claims_closed=True, refutation={"status": "verified"})]
        initial = {"proved": [0], "resolved": [0, 1], "refuted": [], "claims_closed": [2]}
        settled = {**initial, "resolved": [0, 1, 3], "refuted": [3], "claims_closed": [2, 3]}
        query = {"view": "compact"}
        for gaps, expected in ((rows, initial), (closed, settled), (rows, initial)):
            cache.invalidate(desk, verdicts=True)
            data = self.install(gaps)
            compact = board.catalogue_status(desk, data, query, cache=cache)
            full = board.catalogue_status(desk, data, {}, cache=cache, for_json=True)["gaps"]
            self.assertTrue(full[2]["generated"])
            for field, indexes in expected.items():
                self.assertEqual(compact[field], indexes)
                for i, item in enumerate(full):
                    self.assertIs(item[field], i in indexes)
                compact[field].append(99)

            # A Python caller must not corrupt the snapshot used by the HTTP serializer.
            query.setdefault("known_manifest", compact["manifest_sha256"])
            warm = board.catalogue_status(desk, data, query, cache=cache, for_json=True)
            self.assertEqual(warm["manifest_sha256"], query["known_manifest"])
            self.assertNotIn("manifest", warm)
            self.assertEqual({key: warm[key] for key in expected}, expected)

    def test_catalogue_etags_track_refutation_only_changes(self):
        from web.handler_get import _encoded_board

        desk, cache = self.desk, self.cache
        row = gap("a", resolved=True, claims_closed=True)
        desk.gaps["a"] = row
        query = {"view": "compact"}
        initial = board.catalogue_status(desk, self.install([row]), query, cache=cache)
        query["known_manifest"] = initial["manifest_sha256"]
        initial.pop("manifest")

        def etags(status, refuted):
            data = self.install([{**row, "refutation": {"status": status}}])
            payload = board.catalogue_status(desk, data, query, cache=cache, for_json=True)
            meta = cache.snapshots[desk][2]
            plain, plain_tag = _encoded_board(meta, "/api/catalogue-status", None, payload, compress=False)
            zipped, gzip_tag = _encoded_board(meta, "/api/catalogue-status", None, payload, compress=True)
            self.assertEqual(gzip.decompress(zipped), plain)
            self.assertNotEqual(plain_tag, gzip_tag)
            self.assertEqual(json.loads(plain), {**initial, "refuted": refuted})
            return plain_tag, gzip_tag

        pending = etags("pending", [])
        verified = etags("verified", [0])
        self.assertNotEqual(verified[0], pending[0])
        self.assertNotEqual(verified[1], pending[1])
        self.assertEqual(etags("pending", []), pending)

    def test_slow_manifest_build_cannot_block_or_overwrite_replacement_snapshot(self):
        desk, cache = self.desk, self.cache
        old = self.install([gap("a")])
        query = {"view": "compact"}
        entered, release = Event(), Event()
        build = board._catalogue_manifest

        def slow_build(owner, payload):
            if payload is old:
                entered.set()
                self.assertTrue(release.wait(5))
            return build(owner, payload)

        with patch.object(board, "_catalogue_manifest", side_effect=slow_build), ThreadPoolExecutor(2) as workers:
            before = workers.submit(board.catalogue_status, desk, old, query, cache=cache)
            try:
                self.assertTrue(entered.wait(3))
                cache.invalidate(desk, verdicts=True)
                new = self.install([gap("a", statement="changed", proved=True)])
                after = workers.submit(board.catalogue_status, desk, new, query, cache=cache).result(3)
            finally:
                release.set()
            self.assertNotEqual(before.result(3)["manifest_sha256"], after["manifest_sha256"])
        self.assertEqual(after["proved"], [0])
        self.assertEqual(board.catalogue_status(desk, new, query, cache=cache), after)

    def test_reverse_edges_deduplicate_dependencies_live_cuts_and_static_inputs(self):
        gaps = [gap(k, depends_on=["base", "base"], cuts=[
            {"children": ["base", "new"], "status": "live"},
            {"children": ["base"], "status": "completed"},
            {"children": ["retired"], "status": "inactive"},
        ], static_reductions=[{"inputs": ["base", "new"]}]) for k in ("x", "b", "y")]
        self.desk.gaps = {g["id"]: g for g in gaps}
        self.assertEqual(board.snapshot_meta(snapshot(gaps))["dependents"],
                         {"base": ["x", "b", "y"], "new": ["x", "b", "y"]})
        self.assertEqual(board.global_graph_snapshot(self.cache, {"test": self.desk})[1],
                         {"base": ["x", "b", "y"]})

    def test_dependencies_read_each_owner_once_and_follow_cross_desk_invalidation(self):
        desk, cache, other = self.desk, self.cache, ReadDesk()
        other.slug = "other"
        desks = {d.slug: d for d in (desk, other)}
        self.install([gap("local")])
        self.app.gap_desk = lambda gid: None if gid == "unknown" else other

        def publish(gaps):
            other.gaps = {g["id"]: g for g in gaps}
            data = snapshot(gaps)
            cache.snapshots[other] = (time.monotonic() + 30, data, board.snapshot_meta(data))

        def read():
            prior_hits = cache.snapshot_hits
            result = board._dependency_nodes(self.app, ["local", "one", "two", "unknown"],
                                             desk, cache.snapshots[desk][2]["by_id"])
            self.assertEqual(cache.snapshot_hits - prior_hits, 1)
            self.assertIsNone(result["unknown"]["problem"])
            self.assertEqual(result["local"]["problem"], "test")
            return result

        publish([gap("one", depends_on=["local"]), gap("two", refutation={"status": "verified"})])
        self.assertTrue(read()["two"]["refuted"])
        self.assertEqual(board.global_graph_snapshot(cache, desks)[1]["local"], ["one"])
        cache.invalidate(other, verdicts=True, desks=desks)
        publish([gap("two", depends_on=["local"], proved=True)])
        self.assertLess(cache.snapshots[desk][0], time.monotonic())
        self.assertEqual(board.global_graph_snapshot(cache, desks)[1]["local"], ["two"])
        updated = read()
        self.assertTrue(updated["two"]["proved"])
        self.assertFalse(updated["two"]["refuted"])
        self.assertEqual(updated["one"]["problem"], "other")
        self.assertNotIn("route_id", updated["one"])

    def test_route_readers_share_depths_but_recheck_heartbeats_and_expiry(self):
        desk, cache = self.desk, self.cache
        data = self.install([
            gap("a", reward_pool={"closes_at": 100}), gap("b", depends_on=["a"]), gap("c", track="other"),
        ])
        gate, reader = Barrier(8), local()
        desk.display_counts.side_effect = lambda now: reader.counts

        def read(index):
            key = "ab"[index % 2]
            reader.counts = {(key, board.reductions.digest("statement " + key)): index + 1}
            gate.wait(5)
            query = {"route": "math", "state": "chain", "focus": key, "limit": "1"}
            result = board.task_page(desk, desk, data, query, cache=cache)
            self.assertEqual((result["total"], result["page"]), (2, 2 if key == "a" else 1))
            self.assertEqual([(g["id"], g["reported_users"]) for g in result["gaps"]], [(key, index + 1)])

        with patch.object(board, "_route_depths", wraps=board._route_depths) as depths:
            with ThreadPoolExecutor(max_workers=8) as workers:
                list(workers.map(read, range(8)))
            cache.invalidate(desk, soft=True)
            reader.counts = {("b", "old"): 5}
            for now, expected in ((99, ["b", "a"]), (100, ["b"])):
                with patch.object(board.time, "time", return_value=now):
                    query = {"route": "math", "state": "available"}
                    rows = board.task_page(desk, desk, data, query, cache=cache)["gaps"]
                self.assertEqual([g["id"] for g in rows], expected)
                self.assertEqual(rows[0]["reported_users"], 0)
            depths.assert_called_once()

    def test_route_depths_respect_filters_primary_desk_and_exact_snapshot(self):
        desk, cache = self.desk, self.cache
        old = self.install([
            gap("a"), gap("b", route_id="geometry"), gap("z", depends_on=["b"]),
            gap("outside", track="program-algebra", route_id="geometry"),
        ])

        def read(data, route="math", primary=desk, **filters):
            result = board.task_page(primary, desk, data, {"route": route, **filters}, cache=cache)
            return [g["id"] for g in result["gaps"]], result["has_edges"]

        self.assertEqual(read(old), (["z", "a", "b"], True))
        meta = cache.snapshots[desk][2]
        keys = set(meta)
        for i in range(30):
            self.assertEqual(read(old, route=f"missing-{i}"), ([], False))
        for filters in ({"panel": "algebra"}, {"program": "algebra"}):
            self.assertEqual(read(old, **filters), (["a", "z"], False))
        self.assertEqual(set(meta), keys)
        self.assertEqual(set(meta[("route_groups", True)]), {"math", "program-algebra"})
        self.assertEqual(read(old, route="program-algebra"), (["outside"], False))
        self.assertEqual(read(old, primary=ReadDesk(), route="program-algebra"), (["a", "z"], False))
        cache.invalidate(desk, verdicts=True)
        new = self.install([gap("new")])
        self.assertEqual(read(new), (["new"], False))
        self.assertEqual(read(old), (["z", "a", "b"], True))
        self.assertEqual(read(new), (["new"], False))

    def test_deep_route_and_cycles_preserve_focus_paging_and_boundary_parents(self):
        desk = self.desk
        data = snapshot([gap(str(n), depends_on=[str(n-1)]) for n in reversed(range(1600))])
        query = {"route": "math", "state": "chain", "focus": "800", "limit": "4"}
        result = board.task_page(desk, desk, data, query)
        self.assertEqual((result["total"], result["page"]), (1600, 200))
        self.assertEqual([g["id"] for g in result["gaps"]], ["803", "802", "801", "800"])
        data = snapshot([gap("a", depends_on=["b"]), gap("b", depends_on=["a", "outside"]),
                         gap("related", depends_on=["outside"]), gap("unrelated")])
        result = board.task_page(desk, desk, data, {**query, "focus": "outside"})
        self.assertEqual([g["id"] for g in result["gaps"]], ["a", "b", "related"])
        result = board.task_page(desk, desk, data, {**query, "focus": "a"})
        self.assertEqual([g["id"] for g in result["gaps"]], ["a", "b"])


class BoardCacheAuditRegressionTests(unittest.TestCase):
    def test_overdue_stale_fallback_grace_window_avoids_serial_convoy(self):
        cache = board.BoardCache()
        desk = ReadDesk()
        cache.foreground_slot_wait_s = 0.08
        old = snapshot([gap("a")])
        meta = board.snapshot_meta(old)
        cache.snapshots[desk] = (time.monotonic() - board.SNAPSHOT_STALE_MAX - 10, old, meta)
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=snapshot([gap("b")])))

        started = time.monotonic()
        with cache.status_build:
            with patch.object(board, "trigger_background_refresh") as refresh:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = [f.result(5) for f in [pool.submit(board.board_snapshot_bundle, app, desk) for _ in range(4)]]
        elapsed = time.monotonic() - started
        self.assertTrue(all(d is old and m is meta for d, m in results))
        # First reader pays foreground_slot_wait_s once; queued readers must NOT wait serially (4 * 0.08 = 0.32s).
        self.assertLess(elapsed, 0.25)
        self.assertGreaterEqual(refresh.call_count, 1)
        app.research_status.assert_not_called()

    def test_board_cache_swap_mid_build_and_refresh_does_not_leak_retired_desk(self):
        old_cache = board.BoardCache()
        new_cache = board.BoardCache()
        old_desk = ReadDesk()
        old_desk.slug = "retired"
        app = SimpleNamespace(BOARD_CACHE=old_cache)

        def build_and_swap(desk, **kwargs):
            app.BOARD_CACHE = new_cache
            return snapshot([gap("r")])

        app.research_status = build_and_swap
        old_cache.snapshots[old_desk] = (time.monotonic() - 5, snapshot([]), {})
        with patch.object(board, "Thread") as thread:
            board.trigger_background_refresh(app, old_desk)
        thread.call_args.kwargs["target"]()
        self.assertNotIn(old_desk, new_cache.snapshots)
        self.assertNotIn(old_desk, old_cache.refreshing)

    def test_dependent_scopes_transitive_co_inputs_hub_isolation_and_ref_invalidation(self):
        cache = board.BoardCache()
        desk_a, desk_b, desk_c, desk_hub, desk_y, desk_iso = (
            ReadDesk(), ReadDesk(), ReadDesk(), ReadDesk(), ReadDesk(), ReadDesk()
        )
        desk_a.slug, desk_a.gaps = "a", {"L-a-1": gap("L-a-1", depends_on=["L-b-1"])}
        desk_b.slug, desk_b.gaps = "b", {"L-b-1": gap("L-b-1", depends_on=["L-c-1"])}
        desk_c.slug, desk_c.gaps = "c", {"L-c-1": gap("L-c-1")}
        desk_hub.slug, desk_hub.gaps = "hub", {"L-hub-1": gap("L-hub-1")}
        # desk_y also depends on hub, while desk_iso is unrelated
        desk_y.slug, desk_y.gaps = "y", {"L-y-1": gap("L-y-1", depends_on=["L-hub-1"])}
        desk_iso.slug, desk_iso.gaps = "iso", {"L-iso-1": gap("L-iso-1")}
        desks = {d.slug: d for d in (desk_a, desk_b, desk_c, desk_hub, desk_y, desk_iso)}
        future = time.monotonic() + 60
        for d in desks.values():
            cache.snapshots[d] = (future, snapshot([]), {})

        # Multi-hop reverse supersession: proving A must transitively soft-expire B and C.
        cache.invalidate(desk_a, verdicts=True, desks=desks, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[desk_a][0], time.monotonic())
        self.assertLess(cache.snapshots[desk_b][0], time.monotonic())
        self.assertLess(cache.snapshots[desk_c][0], time.monotonic())
        self.assertEqual(cache.snapshots[desk_iso][0], future)

        # Hub isolation: X depends on hub and Y depends on hub (no shared static_reduction) -> X does not expire Y.
        desk_x = ReadDesk()
        desk_x.slug, desk_x.gaps = "x", {"L-x-1": gap("L-x-1", depends_on=["L-hub-1"])}
        desks2 = {"x": desk_x, "y": desk_y, "hub": desk_hub}
        for d in desks2.values():
            cache.snapshots[d] = (future, snapshot([]), {})
        cache.invalidate(desk_x, verdicts=True, desks=desks2, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[desk_x][0], time.monotonic())
        self.assertLess(cache.snapshots[desk_hub][0], time.monotonic())
        self.assertEqual(cache.snapshots[desk_y][0], future)

        # Co-input static_reduction: M reduces [L-p-1, L-q-1] -> proving P also invalidates Q (and M).
        desk_p, desk_q, desk_m = ReadDesk(), ReadDesk(), ReadDesk()
        desk_p.slug, desk_p.gaps = "p", {"L-p-1": gap("L-p-1")}
        desk_q.slug, desk_q.gaps = "q", {"L-q-1": gap("L-q-1")}
        desk_m.slug, desk_m.gaps = "m", {
            "L-m-1": gap("L-m-1", static_reductions=[{"inputs": ["L-p-1", "L-q-1"]}]),
        }
        desks3 = {"p": desk_p, "q": desk_q, "m": desk_m, "iso": desk_iso}
        for d in desks3.values():
            cache.snapshots[d] = (future, snapshot([]), {})
        cache.invalidate(desk_p, verdicts=True, desks=desks3, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[desk_p][0], time.monotonic())
        self.assertLess(cache.snapshots[desk_m][0], time.monotonic())
        self.assertLess(cache.snapshots[desk_q][0], time.monotonic())
        self.assertEqual(cache.snapshots[desk_iso][0], future)

        # In-place gap edge mutation + invalidate_scope_refs invalidates stale _scope_refs_cache.
        desk_iso.gaps["L-iso-1"] = gap("L-iso-1", depends_on=["L-p-1"])
        cache.invalidate_scope_refs(desk_iso)
        for d in desks3.values():
            cache.snapshots[d] = (future, snapshot([]), {})
        cache.invalidate(desk_p, verdicts=True, desks=desks3, soft=True, dependent_only=True)
        self.assertLess(cache.snapshots[desk_iso][0], time.monotonic())

    def test_invalidate_rejection_preserves_resolved_refuted_rankings_and_accepted_gen(self):
        cache = board.BoardCache()
        desk = ReadDesk()
        desk.slug = "goldbach"
        desks = {"goldbach": desk}
        future = time.monotonic() + 60
        cache.snapshots[desk] = (future, snapshot([]), {})
        cache.resolved_cache[desk] = (future, {"L-1"})
        cache.refuted_cache[desk] = (future, {"L-2"})
        cache.rankings_snapshots[desk] = (future, ({"all_time": [], "hour": []}, {}))
        cache.verdict_cache[desk] = (("k",), ([], {}, 0))

        cache.invalidate_rejection(desk, desks)
        self.assertEqual(cache.verdict_gen[desk], 1)
        self.assertEqual(cache.rejection_gen[desk], 1)
        self.assertNotIn(desk, cache.verdict_cache)
        self.assertIn(desk, cache.resolved_cache)
        self.assertIn(desk, cache.refuted_cache)
        self.assertIn(desk, cache.rankings_snapshots)

    def test_get_api_task_and_rankings_survive_board_cache_swap(self):
        from urllib.parse import urlsplit
        from web.handler_get import GetRoutesMixin

        old_cache = board.BoardCache()
        new_cache = board.BoardCache()
        desk = ReadDesk()
        desk.slug = "goldbach"
        desk.gaps = {"L-goldbach-1": gap("L-goldbach-1")}
        desk.three_db_lifecycle = object()
        replied = []
        rankings_calls = []

        class FakeHandler(GetRoutesMixin):
            def __init__(self, app):
                self.APP = app

            def reply(self, status, body, **kw):
                replied.append((status, body))
                return status

            def public_json(self, payload, **kw):
                replied.append((200, payload))
                return 200

        def task_detail_and_swap(d, gid):
            app.BOARD_CACHE = new_cache
            return {"id": gid}

        def rankings_page_spy(d, mode, offset, limit, *, cache=None):
            rankings_calls.append((d, cache))
            app.BOARD_CACHE = new_cache
            return {"rows": []}

        app = SimpleNamespace(
            BOARD_CACHE=old_cache,
            METRICS=SimpleNamespace(record_sqlite_error=lambda: None),
            task_detail_cached=task_detail_and_swap,
            rankings_page=rankings_page_spy,
        )
        handler = FakeHandler(app)
        status = handler._get_api_task(desk, "goldbach", urlsplit("/api/task?lemma=L-goldbach-1"))
        self.assertEqual(status, 200)
        # Releasing old_cache.detail_slots must not touch new_cache.detail_slots or raise ValueError
        self.assertEqual(old_cache.detail_slots._value, 16)
        self.assertEqual(new_cache.detail_slots._value, 16)

        # Now test _get_api_rankings(scope=site) when BOARD_CACHE swaps mid-request
        app.BOARD_CACHE = old_cache
        status2 = handler._get_api_rankings(
            desk,
            urlsplit("/api/rankings?scope=site&mode=all_time&offset=0&limit=10"),
        )
        self.assertEqual(status2, 200)
        self.assertEqual(len(rankings_calls), 1)
        self.assertIs(rankings_calls[0][1], old_cache)
        self.assertIs(rankings_calls[0][0], old_cache.site_rankings)

    def test_background_refresh_tuning_and_skips_when_fresh_after_coalesce_sleep(self):
        self.assertGreaterEqual(board.SNAPSHOT_TTL, 60)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_S, 3.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_MAX_S, 25.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_BUILD_MULT, 6.0)

        cache = board.BoardCache()
        desk = ReadDesk()
        desk.slug = "goldbach"
        old = snapshot([gap("a")])
        fresh = snapshot([gap("b")])
        cache.snapshots[desk] = (time.monotonic() - 1, old, board.snapshot_meta(old))
        cache.last_refresh_finished[desk] = time.monotonic()
        cache.last_build_duration_s[desk] = 2.0
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=Mock(return_value=fresh))

        def sleep_and_install_fresh(_delay):
            cache.snapshots[desk] = (time.monotonic() + board.SNAPSHOT_TTL, fresh, board.snapshot_meta(fresh))

        with (
            patch.object(board, "Thread") as thread,
            patch.object(board.time, "sleep", side_effect=sleep_and_install_fresh) as sleep_mock,
            patch.object(cache, "desk_lock", side_effect=AssertionError("should not acquire desk_lock")),
        ):
            board.trigger_background_refresh(app, desk)
            thread.call_args.kwargs["target"]()

        sleep_mock.assert_called_once()
        app.research_status.assert_not_called()
        stats = cache.cache_stats()
        self.assertEqual(stats["snapshot_refresh_coalesced"], 1)
        self.assertEqual(stats["snapshot_refresh_skips"], 1)
        self.assertEqual(stats["snapshot_builds"], 0)
        self.assertNotIn(desk, cache.refreshing)
