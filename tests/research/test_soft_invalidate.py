import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests import DEPLOY
sys.path.insert(0, str(DEPLOY))

from web.board import SNAPSHOT_STALE_MAX, BoardCache, board_snapshot_bundle
from web.handler_post import PostRoutesMixin


def _payload():
    return {"gaps": []}, {"by_id": {}}


class _Sluggable:
    def __init__(self, slug):
        self.slug = slug


class SoftInvalidateTests(unittest.TestCase):
    def test_soft_invalidate_keeps_snapshot_expired_but_servable(self):
        cache = BoardCache()
        desk = object()
        data, meta = _payload()
        cache.snapshots[desk] = (time.monotonic() + 10, data, meta)

        cache.invalidate(desk, soft=True)

        self.assertIn(desk, cache.snapshots)
        expires, kept_data, kept_meta = cache.snapshots[desk]
        self.assertIs(kept_data, data)
        self.assertIs(kept_meta, meta)
        now = time.monotonic()
        self.assertLess(expires, now)
        self.assertLessEqual(now - expires, SNAPSHOT_STALE_MAX)
        self.assertEqual(cache.gen[desk], 1)

    def test_repeated_verdicts_do_not_revive_overdue_snapshots(self):
        cache, desk, other = BoardCache(), object(), object()
        desks = {"goldbach": desk, "other": other}
        expired = time.monotonic() - SNAPSHOT_STALE_MAX - 1
        for target in desks.values():
            cache.snapshots[target] = (expired, *_payload())
        cache.invalidate(desk, soft=True, verdicts=True, desks=desks)
        cache.invalidate(desk, soft=True)
        for target in desks.values():
            self.assertEqual(cache.snapshots[target][0], expired)
        updated = {"gaps": [], "counts": {"accepted": 0, "published": 1}}
        app = SimpleNamespace(BOARD_CACHE=cache, research_status=lambda *a, **kw: updated)
        self.assertIs(board_snapshot_bundle(app, desk)[0], updated)
        self.assertEqual(cache.snapshot_misses, 1)

    def test_soft_expired_snapshot_is_served_while_refreshing(self):
        cache = BoardCache()
        desk = _Sluggable("goldbach")
        data, meta = _payload()
        cache.snapshots[desk] = (time.monotonic() + 10, data, meta)
        cache.invalidate(desk, soft=True)

        class _App:
            BOARD_CACHE = cache

            def research_status(self, target, **kwargs):
                raise sqlite3.Error("unavailable")

        served_data, served_meta = board_snapshot_bundle(_App(), desk)
        self.assertIs(served_data, data)
        self.assertIs(served_meta, meta)
        self.assertEqual(cache.snapshot_hits, 1)
        self.assertEqual(cache.snapshot_misses, 0)

    def test_verdict_invalidation_hard_clears_only_the_current_desk(self):
        cache = BoardCache()
        desks = {f"desk-{i}": object() for i in range(11)}
        current = desks["desk-0"]
        payloads = {}
        for scope in desks.values():
            payloads[scope] = _payload()
            cache.snapshots[scope] = (time.monotonic() + 10, *payloads[scope])
        cache.verdict_cache[current] = (("k",), ([], {}, 0))

        cache.invalidate(current, verdicts=True, desks=desks)

        self.assertNotIn(current, cache.snapshots)
        self.assertNotIn(current, cache.verdict_cache)
        self.assertEqual(cache.verdict_gen[current], 1)
        now = time.monotonic()
        for scope in desks.values():
            self.assertEqual(cache.gen[scope], 1)
            if scope is current:
                continue
            self.assertIn(scope, cache.snapshots)
            expires, data, meta = cache.snapshots[scope]
            self.assertIs(data, payloads[scope][0])
            self.assertIs(meta, payloads[scope][1])
            self.assertLess(expires, now)
            self.assertLessEqual(now - expires, SNAPSHOT_STALE_MAX)

    def test_default_invalidation_still_hard_clears_the_desk(self):
        cache = BoardCache()
        sentinel = object()
        cache.snapshots[sentinel] = (999999.0, {"gaps": []}, {})
        cache.rankings_snapshots[sentinel] = (999999.0, ({}, {}))
        cache.verdict_cache[sentinel] = (("k",), ([], {}, 0))
        cache.claim_counts[sentinel] = (999999.0, {"L-1": (1, 0)})

        cache.invalidate(sentinel, verdicts=True)

        self.assertNotIn(sentinel, cache.snapshots)
        self.assertNotIn(sentinel, cache.rankings_snapshots)
        self.assertNotIn(sentinel, cache.verdict_cache)
        self.assertNotIn(sentinel, cache.claim_counts)
        self.assertEqual(cache.gen[sentinel], 1)
        self.assertEqual(cache.verdict_gen[sentinel], 1)

    def test_desk_outside_desks_mapping_is_still_hard_cleared(self):
        cache = BoardCache()
        desks = {f"desk-{i}": object() for i in range(11)}
        orphan = object()
        data, meta = _payload()
        cache.snapshots[orphan] = (time.monotonic() + 10, data, meta)
        for scope in desks.values():
            cache.snapshots[scope] = (time.monotonic() + 10, *_payload())

        cache.invalidate(orphan, verdicts=True, desks=desks)

        self.assertNotIn(orphan, cache.snapshots)
        self.assertEqual(cache.gen[orphan], 1)
        self.assertEqual(cache.verdict_gen[orphan], 1)
        for scope in desks.values():
            self.assertIn(scope, cache.snapshots)
            self.assertEqual(cache.gen[scope], 1)


class VerdictGenAtomicityTests(unittest.TestCase):
    def test_verdict_gen_is_bumped_before_refresh_lock_is_released(self):
        cache = BoardCache()
        desk = object()
        inner = cache.refresh_lock
        observed = []

        class _ReleaseProbe:
            """Sample both generations while invalidate() still holds refresh_lock."""

            def __enter__(self):
                inner.acquire()
                return self

            def __exit__(self, *exc_info):
                try:
                    observed.append((cache.gen.get(desk, 0), cache.verdict_gen.get(desk, 0)))
                finally:
                    inner.release()
                return False

        cache.refresh_lock = _ReleaseProbe()
        cache.invalidate(desk, verdicts=True)

        self.assertEqual(observed, [(1, 1)])

    def test_pre_verdict_build_cannot_store_an_expired_snapshot(self):
        cache = BoardCache()
        desk = object()
        inner = cache.refresh_lock
        pre_data, pre_meta = _payload()

        # A reader captures both generations and starts a long research_status() build.
        with cache.refresh_lock:
            gen = cache.gen.get(desk, 0)
            verdict_gen = cache.verdict_gen.get(desk, 0)

        stored = []

        class _StoreOnRelease:
            """Run the snapshot-store guard at the instant invalidate() drops refresh_lock."""

            def __enter__(self):
                inner.acquire()
                return self

            def __exit__(self, *exc_info):
                inner.release()
                with inner:
                    if cache.gen.get(desk, 0) == gen:
                        cache.snapshots[desk] = (time.monotonic() + 10, pre_data, pre_meta)
                        stored.append("fresh")
                    elif desk not in cache.snapshots and cache.verdict_gen.get(desk, 0) == verdict_gen:
                        cache.snapshots[desk] = (time.monotonic() - 0.001, pre_data, pre_meta)
                        stored.append("stale")
                return False

        cache.refresh_lock = _StoreOnRelease()
        cache.invalidate(desk, verdicts=True)

        self.assertEqual(stored, [])
        self.assertNotIn(desk, cache.snapshots)


class HandlerSoftInvalidateTests(unittest.TestCase):
    def _handler(self, app, payload):
        class DummyHandler(PostRoutesMixin):
            APP = app
            connection = SimpleNamespace(settimeout=lambda _t: None)

            def __init__(self, body):
                raw = json.dumps(body).encode("utf-8")
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw)), "X-Goldbach-Signature": "sha256=test"}
                self.response = None

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body):
                self.response = (status, json.loads(body.decode("utf-8")))
                return self.response

        return DummyHandler(payload)

    def test_check_failed_visits_all_desks_and_invalidates_every_match(self):
        recorded = []

        class _Scope:
            def __init__(self, name):
                self.name = name
                self.slug = name
                self.failures = None

            def signed(self, signature, raw):
                return True

            def record_check_failure(self, pr, head, run, now):
                self.failures = (pr, head, run, now)
                return True

        scopes = {f"desk-{i}": _Scope(f"desk-{i}") for i in range(11)}
        app = SimpleNamespace(
            DESKS=scopes,
            BOARD_CACHE=BoardCache(),
            invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: recorded.append((d, verdicts, soft)),
        )

        handler = self._handler(app, {"pr": 1, "head_sha": "a" * 40, "run_id": 7})
        handler.desk_post(scopes["desk-0"], "/api/desk/check-failed", "goldbach")

        self.assertEqual(handler.response, (200, {"status": "stored"}))
        self.assertEqual({scope for scope, _, _ in recorded}, set(scopes.values()))
        self.assertEqual(len(recorded), 11)
        for scope, verdicts, soft in recorded:
            self.assertIs(verdicts, False)
            self.assertIs(soft, True)
        for scope in scopes.values():
            self.assertIsNotNone(scope.failures)

    def test_check_failed_does_not_refresh_unrelated_desks_or_replayed_runs(self):
        from desk import Desk

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desks = {s: Desk(root / (s + ".sqlite3"), [], b"test", slug=s) for s in ("goldbach", "erdos")}
        for i, desk in enumerate(desks.values()):
            with desk.transaction(write=True) as conn:
                conn.execute("""
                    INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                        claimed_at,expires_at,absolute_expires_at,pr,head,run_id)
                    VALUES ('t','g','sha','user','ip',1,2,3,1,?,?)
                """, ("a" * 40, 7 + i))
        recorded = []
        app = SimpleNamespace(DESKS=desks, invalidate_desk_cache=lambda d, *, soft: recorded.append((d.slug, soft)))
        gate = SimpleNamespace(signed=lambda signature, raw: True)
        for run in (7, 7, 99, 8, 8):
            handler = self._handler(app, {"pr": 1, "head_sha": "a" * 40, "run_id": run})
            handler.desk_post(gate, "/api/desk/check-failed", "goldbach")
            self.assertEqual(handler.response, (200, {"status": "stored"}))
        self.assertEqual(recorded, [("goldbach", True), ("erdos", True)])
        for desk in desks.values():
            with desk.transaction() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM goldbach_check_failures").fetchone()[0], 1)

    def test_display_register_heartbeat_soft_invalidates(self):
        recorded = []

        class _Desk:
            slug = "goldbach"

            def dispatch(self, path, body, headers, client_ip, raw):
                return 200, {"credited_now": True}

        desk = _Desk()
        app = SimpleNamespace(
            DESKS={"goldbach": desk},
            BOARD_CACHE=BoardCache(),
            invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: recorded.append((d, verdicts, soft)),
        )

        handler = self._handler(app, {"gap": "L-goldbach-x"})
        handler.desk_post(desk, "/api/desk/display-register", "goldbach")

        self.assertEqual(handler.response, (200, {"credited_now": True}))
        self.assertEqual(recorded, [(desk, False, True)])


class RefreshCoalescingTests(unittest.TestCase):
    def test_burst_soft_invalidations_coalesce_instead_of_rebuilding_back_to_back(self):
        from web.board import trigger_background_refresh

        cache = BoardCache()
        cache.refresh_coalesce_s = 0.25
        cache.refresh_coalesce_max_s = 0.5
        desk = _Sluggable("goldbach")
        cache.snapshots[desk] = (time.monotonic() + 10, *_payload())

        build_times = []

        class _App:
            BOARD_CACHE = cache

            def research_status(self, target, **_kw):
                build_times.append(time.monotonic())
                return {"gaps": [], "counts": {"accepted": len(build_times), "published": 1}}

        app = _App()
        # First invalidation on an idle desk runs immediately.
        cache.invalidate(desk, verdicts=True, soft=True)
        t0 = time.monotonic()
        trigger_background_refresh(app, desk)
        deadline = time.monotonic() + 2.0
        while desk in cache.refreshing and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(build_times), 1)
        self.assertLess(build_times[0] - t0, 0.2)

        # Rapid burst right after build 1 must wait for the coalesce window and run only once.
        for _ in range(5):
            cache.invalidate(desk, verdicts=True, soft=True)
            trigger_background_refresh(app, desk)
        deadline = time.monotonic() + 2.0
        while desk in cache.refreshing and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(build_times), 2)
        self.assertGreaterEqual(build_times[1] - build_times[0], 0.20)
        self.assertGreaterEqual(cache.cache_stats()["snapshot_refresh_coalesced"], 1)

    def test_hard_invalidation_clears_refresh_cooldown(self):
        cache = BoardCache()
        desk = _Sluggable("goldbach")
        cache.snapshots[desk] = (time.monotonic() + 10, *_payload())
        cache.last_refresh_finished[desk] = time.monotonic()

        cache.invalidate(desk, verdicts=True, soft=False)

        self.assertNotIn(desk, cache.snapshots)
        self.assertNotIn(desk, cache.last_refresh_finished)


if __name__ == "__main__":
    unittest.main()
