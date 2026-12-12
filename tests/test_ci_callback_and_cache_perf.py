"""Regression tests for Root Cause 1 (CI callback incremental import scan & client disconnect)
and Root Cause 2 (soft cache invalidation, /api/task 404 fast-path, and rankings anti-stampede).
"""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web import board as web_board
from web.board import (
    BoardCache,
    desk_has_task,
    rebuild_snapshot,
    trigger_background_refresh,
)
from web.control_plane import bridge
from web.control_plane.router import ControlPlane
from web.control_plane.store import PlatformStore
from web.dep_overlay import (
    apply_runtime_proof_imports,
    parse_lean_imports,
    parse_lean_imports_file,
)
from web.handler_get import GetRoutesMixin
from web.share import rankings_snapshot


class ExternalDependencyTests(unittest.TestCase):
    class Desk:
        def __init__(self, slug, lifecycle):
            self.slug = slug
            self.three_db_lifecycle = lifecycle
            self.gaps = {"static-" + slug: {"refutation": {"status": "verified"}}}

        def resolution_group(self, ids):
            return ids | ({"alias"} if "proved" in ids else set())

    def test_concurrent_readers_reuse_one_batch_and_refresh_only_invalidated_desk(self):
        cache = BoardCache()
        lifecycle = SimpleNamespace(core_path="core")
        desks = {s: self.Desk(s, lifecycle) for s in ("main", "a", "b", "hidden")}
        calls = []

        def read(slugs):
            calls.append(set(slugs))
            return {"a": ({"proved"}, {"refuted"}), "b": (set(), set())}

        lifecycle.public_dependency_states = read
        resolved = web_board.external_resolved_for(cache, desks, desks["main"])
        refuted = web_board.external_refuted_for(cache, desks, desks["main"])
        with ThreadPoolExecutor(max_workers=6) as pool:
            for result in pool.map(lambda _: resolved(), range(12)):
                self.assertEqual(result, {"alias", "proved", "refuted"})
        self.assertEqual(refuted(), {"refuted", "static-a", "static-b"})
        self.assertEqual(calls, [{"a", "b", "hidden"}])
        cache.invalidate(desks["a"])
        self.assertEqual(refuted(), {"refuted", "static-a", "static-b"})
        self.assertEqual(calls[-1], {"a"})
        self.assertEqual(cache.cache_stats()["dependency_batches"], 2)
        self.assertEqual(cache.cache_stats()["dependency_desks"], 4)

    def test_invalidation_during_batch_does_not_restore_stale_entries(self):
        cache = BoardCache()
        lifecycle = SimpleNamespace(core_path="core")
        desks = {s: self.Desk(s, lifecycle) for s in ("main", "a")}

        def read(slugs):
            cache.invalidate(desks["a"], verdicts=True)
            return {"a": ({"old"}, {"old"})}

        lifecycle.public_dependency_states = read
        web_board._prefetch_external_states(cache, desks, desks["main"])
        self.assertNotIn(desks["a"], cache.resolved_cache)
        self.assertNotIn(desks["a"], cache.refuted_cache)


class IncrementalImportScanTests(unittest.TestCase):
    def test_parse_lean_imports_file_streams_header_without_reading_full_body(self):
        header = (
            "/- outer /- nested import Conjectures.Goldbach.Fake -/ -/\n"
            "-- /- line comment does not open block\n"
            "prelude\n"
            "module\n"
            "import Mathlib\n"
            "public import Conjectures.Goldbach.Alpha -- comment\n"
            "meta import «Conjectures.TwinPrimes.Beta»\n"
            "\n"
            "theorem big_body : True := by\n"
        )
        big_tail = ("  -- import Conjectures.Goldbach.NeverReached\n" * 40000) + "  trivial\n"
        full_src = header + big_tail

        with tempfile.TemporaryDirectory() as folder:
            lean_file = Path(folder) / "Big.lean"
            lean_file.write_text(full_src, encoding="utf-8")

            expected = ["Mathlib", "Conjectures.Goldbach.Alpha", "Conjectures.TwinPrimes.Beta"]
            self.assertEqual(parse_lean_imports(full_src), expected)
            self.assertEqual(parse_lean_imports_file(lean_file), expected)

            # Confirm the streaming parser stops right after `theorem big_body` instead of reading the whole file.
            lines_read = []

            def _gen():
                for line in full_src.splitlines(keepends=True):
                    lines_read.append(line)
                    yield line

            from web.dep_overlay import _parse_lean_imports_lines

            self.assertEqual(_parse_lean_imports_lines(_gen()), expected)
            self.assertLess(len(lines_read), 15)

    def test_apply_runtime_proof_imports_incremental_only_reads_selected_relpaths(self):
        with tempfile.TemporaryDirectory() as folder:
            proofs_dir = Path(folder)
            target = proofs_dir / "lean/Conjectures/Goldbach/Target.lean"
            helper = proofs_dir / "lean/Conjectures/Goldbach/Target/Helper.lean"
            unrelated = proofs_dir / "lean/Conjectures/Goldbach/Unrelated.lean"
            outside = proofs_dir / "outside.lean"
            target.parent.mkdir(parents=True)
            helper.parent.mkdir(parents=True)

            target.write_text(
                "import Conjectures.Goldbach.BaseA\ntheorem t : True := trivial\n",
                encoding="utf-8",
            )
            helper.write_text(
                "import Conjectures.TwinPrimes.TpBase\n"
                "import Conjectures.Cuts.Task0123456789abcdef01234567\n"
                "theorem h : True := trivial\n",
                encoding="utf-8",
            )
            unrelated.write_text(
                "import Conjectures.Goldbach.BaseA\ntheorem u : True := trivial\n",
                encoding="utf-8",
            )
            outside.write_text(
                "import Conjectures.Goldbach.BaseA\ntheorem o : True := trivial\n",
                encoding="utf-8",
            )

            desks = {
                "goldbach": SimpleNamespace(gaps={
                    "L-goldbach-base-a": {
                        "id": "L-goldbach-base-a",
                        "module": "Conjectures.Goldbach.BaseA",
                        "depends_on": [],
                    },
                    "L-goldbach-target": {
                        "id": "L-goldbach-target",
                        "module": "Conjectures.Goldbach.Target",
                        "depends_on": [],
                    },
                    "L-goldbach-unrelated": {
                        "id": "L-goldbach-unrelated",
                        "module": "Conjectures.Goldbach.Unrelated",
                        "depends_on": [],
                    },
                }),
                "twin-primes": SimpleNamespace(gaps={
                    "L-tp-base": {
                        "id": "L-tp-base",
                        "module": "Conjectures.TwinPrimes.TpBase",
                        "depends_on": [],
                    },
                }),
            }

            opened = []
            orig_parse = parse_lean_imports_file

            def _tracking_parse(path):
                opened.append(Path(path).name)
                return orig_parse(path)

            with mock.patch("web.dep_overlay.parse_lean_imports_file", side_effect=_tracking_parse):
                # Empty relpaths performs zero disk reads.
                self.assertEqual(apply_runtime_proof_imports(desks, proofs_dir, relpaths=[]), {})
                self.assertEqual(opened, [])

                touched = apply_runtime_proof_imports(
                    desks,
                    proofs_dir,
                    relpaths=[
                        "lean/Conjectures/Goldbach/Target.lean",
                        "lean/Conjectures/Goldbach/Target/Helper.lean",
                        "lean/Conjectures/../../outside.lean",
                        "not-lean/foo.txt",
                    ],
                )

            self.assertEqual(touched, {"goldbach": {"L-goldbach-target"}})
            self.assertEqual(sorted(opened), ["Helper.lean", "Target.lean"])
            self.assertEqual(
                set(desks["goldbach"].gaps["L-goldbach-target"]["depends_on"]),
                {"L-goldbach-base-a", "L-tp-base"},
            )
            self.assertEqual(
                desks["goldbach"].gaps["L-goldbach-target"]["cut_imports"],
                ["Conjectures.Cuts.Task0123456789abcdef01234567"],
            )
            # Unrelated proof was never scanned or modified.
            self.assertEqual(desks["goldbach"].gaps["L-goldbach-unrelated"]["depends_on"], [])


class ClientDisconnectHandlingTests(unittest.TestCase):
    def _run_disconnect(self, exc_cls):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder))
            try:
                cp = ControlPlane(
                    store,
                    public_origin="https://staging.goldbach.tech",
                    start_ci_v4_dispatcher=False,
                )
                sent_statuses = []

                class _FakeHandler:
                    def __init__(self):
                        self.path = "/api/v1/overview"
                        self.headers = {"Content-Length": "0"}
                        self.rfile = io.BytesIO(b"")
                        self.close_connection = False

                    def client_ip(self):
                        return "127.0.0.1"

                    def reply(self, status, _raw, _ctype="application/json", **_kw):
                        sent_statuses.append(status)
                        raise exc_cls("client timed out")

                handler = _FakeHandler()
                cp_logger = logging.getLogger("goldbach.control_plane")
                records = []

                class _Capture(logging.Handler):
                    def emit(self, record):
                        records.append(record)

                cap = _Capture()
                cp_logger.addHandler(cap)
                stderr_buf = io.StringIO()
                try:
                    with mock.patch("sys.stderr", stderr_buf):
                        cp.handle_request(handler, "GET")
                finally:
                    cp_logger.removeHandler(cap)

                self.assertTrue(handler.close_connection)
                # Only the initial 200 write was attempted; no bogus 500 fallback or traceback was emitted.
                self.assertEqual(sent_statuses, [200])
                self.assertEqual(stderr_buf.getvalue(), "")
                self.assertEqual([r for r in records if r.levelno >= logging.WARNING], [])
            finally:
                store.close()

    def test_router_swallows_broken_pipe_without_sending_500_or_logging_error(self):
        self._run_disconnect(BrokenPipeError)

    def test_router_swallows_connection_reset_without_sending_500_or_logging_error(self):
        self._run_disconnect(ConnectionResetError)

    def test_gateway_handle_error_suppresses_disconnect_tracebacks(self):
        spec = importlib.util.spec_from_file_location(
            "_test_socket_server", ROOT / "ops" / "compose" / "socket_server.py"
        )
        mod = importlib.util.module_from_spec(spec)
        stub_runtime = SimpleNamespace(request_handler=lambda: None)
        with mock.patch.dict(sys.modules, {"runtime": stub_runtime}):
            spec.loader.exec_module(mod)
        gateway = mod.Gateway.__new__(mod.Gateway)
        for exc_cls in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                try:
                    raise exc_cls("peer closed")
                except exc_cls:
                    gateway.handle_error(None, ("127.0.0.1", 12345))
            self.assertEqual(buf.getvalue(), "")


class BridgeIncrementalAndSoftInvalidateTests(unittest.TestCase):
    def _make_desk(self, root: Path):
        db_path = root / "desk.sqlite3"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE goldbach_leases (
                    token_hash TEXT PRIMARY KEY,
                    gap TEXT NOT NULL,
                    statement_sha256 TEXT NOT NULL,
                    handle TEXT NOT NULL,
                    ip_key TEXT NOT NULL,
                    claimed_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    absolute_expires_at INTEGER NOT NULL,
                    pr INTEGER NOT NULL DEFAULT 0,
                    head TEXT,
                    run_id INTEGER,
                    kind TEXT NOT NULL DEFAULT 'prove',
                    target_module TEXT,
                    released_at INTEGER,
                    release_reason TEXT,
                    finished_at INTEGER,
                    verdict TEXT,
                    private_diagnostic TEXT
                )
                """
            )

        class _FakeDesk:
            slug = "goldbach"

            def __init__(self):
                self.db_path = db_path
                self.verdicts_recorded = []
                self.gaps = {
                    "L-goldbach-base": {
                        "id": "L-goldbach-base",
                        "module": "Conjectures.Goldbach.Base",
                        "file": "lean/Conjectures/Goldbach/Base.lean",
                        "statement": "1 = 1",
                        "depends_on": [],
                    },
                    "L-goldbach-target": {
                        "id": "L-goldbach-target",
                        "module": "Conjectures.Goldbach.Target",
                        "file": "lean/Conjectures/Goldbach/Target.lean",
                        "statement": "2 = 2",
                        "depends_on": [],
                    },
                    "L-goldbach-unrelated": {
                        "id": "L-goldbach-unrelated",
                        "module": "Conjectures.Goldbach.Unrelated",
                        "file": "lean/Conjectures/Goldbach/Unrelated.lean",
                        "statement": "3 = 3",
                        "depends_on": [],
                    },
                }

            @contextmanager
            def transaction(self, write=False):
                conn = sqlite3.connect(self.db_path)
                try:
                    yield conn
                    if write:
                        conn.commit()
                finally:
                    conn.close()

            def record_verdict(self, record, _conn, external_state=None):
                self.verdicts_recorded.append(record)

        return _FakeDesk()

    def test_sync_verified_to_desk_scans_incrementally_and_soft_invalidates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = PlatformStore(root / "cp")
            try:
                desk = self._make_desk(root)
                now = int(time.time())
                sha = "a" * 64
                entry_rel = "lean/Conjectures/Goldbach/Target.lean"
                helper_rel = "lean/Conjectures/Goldbach/Target/Aux.lean"
                unrelated_rel = "lean/Conjectures/Goldbach/Unrelated.lean"

                for rel, text in (
                    (entry_rel, "import Conjectures.Goldbach.Target.Aux\ntheorem t : True := trivial\n"),
                    (helper_rel, "import Conjectures.Goldbach.Base\ntheorem h : True := trivial\n"),
                    (unrelated_rel, "import Conjectures.Goldbach.Base\ntheorem u : True := trivial\n"),
                ):
                    path = store.proofs_dir / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")

                with store._tx():
                    store._conn.execute(
                        "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES('goldbach','G','G',?)",
                        (now,),
                    )
                    store._conn.execute(
                        """
                        INSERT INTO tasks(
                            id, desk, route_id, module, file, statement, statement_sha256,
                            origin, depth, status, closed_reason, points_base, opened_at,
                            depends_on_json, imports_json, metadata_json, author_handle,
                            lean_checked_at, resolved_module, resolved_sha256,
                            canonical_submission_id, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            "L-goldbach-target", "goldbach", "default",
                            "Conjectures.Goldbach.Target", entry_rel, "2 = 2", "b" * 64,
                            "seed", 0, "proved", "", 1, now, "[]", "[]", "{}", "alice",
                            now, "Conjectures.Goldbach.Target", sha, "sub_1", now, now,
                        ),
                    )
                    store._conn.execute(
                        """
                        INSERT INTO verified_proofs(
                            module, desk, task_id, submission_id, entry_file, entry_sha256,
                            decl_name, files_json, manifest_json, verified_at, ci_backend
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            "Conjectures.Goldbach.Target", "goldbach", "L-goldbach-target", "sub_1",
                            entry_rel, sha, "t",
                            json.dumps([
                                {"path": entry_rel, "bytes": 10, "sha256": sha},
                                {"path": helper_rel, "bytes": 10, "sha256": "c" * 64},
                            ]),
                            "{}", now, "ci_v4",
                        ),
                    )
                    store._conn.execute(
                        """
                        INSERT INTO jobs(
                            id, kind, target_id, desk, state, payload_json,
                            created_at, finished_at
                        ) VALUES(?,?,?,?,?,?,?,?)
                        """,
                        (
                            "job_1", "verify", "sub_1", "goldbach", "completed",
                            json.dumps({
                                "task_id": "L-goldbach-target",
                                "kind": "prove",
                                "entry_file": entry_rel,
                            }),
                            now, now,
                        ),
                    )

                cache = BoardCache()
                old_snap = ({"gaps": [], "counts": {"accepted": 0, "published": 0}}, {"by_id": {}})
                cache.snapshots[desk] = (time.monotonic() + 10, *old_snap)
                cache.rankings_snapshots[desk] = (time.monotonic() + 10, ({"all_time": [], "hour": []}, {}))
                cache.claim_counts[desk] = (time.monotonic() + 5, {"L-goldbach-target": (1, 0)})

                invalidate_calls = []
                refresh_done = threading.Event()

                def _invalidate(d, *, verdicts=False, soft=False):
                    invalidate_calls.append((d, verdicts, soft))
                    cache.invalidate(d, verdicts=verdicts, desks={"goldbach": desk}, soft=soft)

                def _research_status(_d, **_kw):
                    refresh_done.set()
                    return {"gaps": [], "counts": {"accepted": 1, "published": 1}}

                app = SimpleNamespace(
                    DESKS={"goldbach": desk},
                    GAPS=[desk.gaps["L-goldbach-target"]],
                    PROBLEMS={},
                    BOARD_CACHE=cache,
                    invalidate_desk_cache=_invalidate,
                    research_status=_research_status,
                )

                opened = []
                orig_parse = parse_lean_imports_file

                def _track(path):
                    opened.append(Path(path).name)
                    return orig_parse(path)

                with mock.patch("web.dep_overlay.parse_lean_imports_file", side_effect=_track):
                    ok = bridge.sync_verified_to_desk(app, store, "job_1", {"verdict": "accepted"})

                self.assertTrue(ok)
                # Only the newly verified entry + helper files were parsed (NOT Unrelated.lean).
                self.assertEqual(sorted(opened), ["Aux.lean", "Target.lean"])
                self.assertEqual(desk.gaps["L-goldbach-target"]["depends_on"], ["L-goldbach-base"])
                self.assertEqual(desk.gaps["L-goldbach-unrelated"]["depends_on"], [])
                # Cache invalidation was soft and preserved SWR snapshots + stale rankings/claim counts.
                self.assertEqual(invalidate_calls, [(desk, True, True)])
                self.assertIn(desk, cache.snapshots)
                self.assertIn(desk, cache.rankings_snapshots_stale)
                self.assertIn(desk, cache.claim_counts_stale)
                # Background refresh kicked off automatically.
                self.assertTrue(refresh_done.wait(timeout=3.0))
            finally:
                store.close()

    def test_sync_rejected_and_cancelled_soft_invalidate_and_legacy_mock_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = PlatformStore(root / "cp")
            try:
                desk = self._make_desk(root)
                now = int(time.time())
                with desk.transaction(write=True) as conn:
                    conn.execute(
                        """
                        INSERT INTO goldbach_leases(
                            token_hash, gap, statement_sha256, handle, ip_key,
                            claimed_at, expires_at, absolute_expires_at, pr, head
                        ) VALUES('tok1','L-goldbach-target',?,'alice','1.2.3.4',?,?,?,0,'dsub_1')
                        """,
                        ("b" * 64, now, now + 600, now + 1200),
                    )
                    conn.execute(
                        """
                        INSERT INTO goldbach_leases(
                            token_hash, gap, statement_sha256, handle, ip_key,
                            claimed_at, expires_at, absolute_expires_at, pr, head
                        ) VALUES('tok2','L-goldbach-target',?,'bob','1.2.3.4',?,?,?,0,'dsub_2')
                        """,
                        ("b" * 64, now, now + 600, now + 1200),
                    )
                with store._tx():
                    store._conn.execute(
                        "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES('goldbach','G','G',?)",
                        (now,),
                    )
                    store._conn.execute(
                        """
                        INSERT INTO tasks(
                            id, desk, route_id, module, file, statement, statement_sha256,
                            origin, depth, status, closed_reason, points_base, opened_at,
                            depends_on_json, imports_json, metadata_json, author_handle,
                            lean_checked_at, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            "L-goldbach-target", "goldbach", "default",
                            "Conjectures.Goldbach.Target", "lean/Conjectures/Goldbach/Target.lean",
                            "2 = 2", "b" * 64, "seed", 0, "open", "", 1, now, "[]", "[]", "{}",
                            "alice", now, now, now,
                        ),
                    )
                    for jid, dsub in (("job_rej", "dsub_1"), ("job_can", "dsub_2")):
                        store._conn.execute(
                            """
                            INSERT INTO jobs(
                                id, kind, target_id, desk, state, payload_json,
                                created_at
                            ) VALUES(?,?,?,?,?,?,?)
                            """,
                            (
                                jid, "verify", f"sub_{jid}", "goldbach", "failed",
                                json.dumps({
                                    "task_id": "L-goldbach-target",
                                    "desk": "goldbach",
                                    "desk_submission_id": dsub,
                                    "kind": "prove",
                                }),
                                now,
                            ),
                        )

                calls = []
                app = SimpleNamespace(
                    DESKS={"goldbach": desk},
                    BOARD_CACHE=BoardCache(),
                    invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: calls.append((d, verdicts, soft)),
                )

                self.assertTrue(bridge.sync_rejected_to_desk(app, store, "job_rej", {"verdict": "rejected", "diagnostic": "bad"}))
                self.assertTrue(bridge.sync_cancelled_to_desk(app, store, "job_can", reason="superseded"))
                self.assertEqual(calls, [(desk, True, True), (desk, False, True)])

                # Legacy mock without `soft` kwarg still succeeds cleanly.
                legacy_calls = []
                legacy_app = SimpleNamespace(
                    invalidate_desk_cache=lambda d, verdicts=False: legacy_calls.append((d, verdicts)),
                )
                bridge._invalidate_desk_cache(legacy_app, desk, verdicts=True, soft=True, trigger_refresh=True)
                self.assertEqual(legacy_calls, [(desk, True)])
            finally:
                store.close()


class ApiTask404FastPathTests(unittest.TestCase):
    def _make_handler(self, app):
        class _DummyGetHandler(GetRoutesMixin):
            APP = app

            def __init__(self):
                self.last = None

            def reply(self, status, body, **kwargs):
                self.last = (status, json.loads(body.decode("utf-8")), kwargs)
                return self.last

            def public_json(self, payload):
                self.last = (200, payload, {})
                return self.last

        return _DummyGetHandler()

    def test_unknown_lemma_returns_404_without_acquiring_detail_slots_or_building_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "desk.sqlite3"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("CREATE TABLE cut_tasks (id TEXT PRIMARY KEY, descriptor TEXT NOT NULL)")
                conn.execute("INSERT INTO cut_tasks VALUES ('L-goldbach-cut-alive1', '{}')")

            class _Desk:
                slug = "goldbach"

                def __init__(self):
                    self.db_path = db_path
                    self.gaps = {"L-goldbach-static": {"id": "L-goldbach-static"}}

                @contextmanager
                def transaction(self):
                    conn = sqlite3.connect(self.db_path)
                    try:
                        yield conn
                    finally:
                        conn.close()

            desk = _Desk()
            cache = BoardCache()
            # Exhaust all 16 detail_slots to prove unknown lemmas never contend on detail_slots!
            for _ in range(16):
                self.assertTrue(cache.detail_slots.acquire(blocking=False))

            detail_calls = []
            app = SimpleNamespace(
                BOARD_CACHE=cache,
                METRICS=SimpleNamespace(record_sqlite_error=lambda: None),
                task_detail_cached=lambda d, gid: (detail_calls.append(gid) or {"id": gid}),
            )
            handler = self._make_handler(app)

            # 1. Dead cut lemma -> instant 404 even when detail_slots are 100% exhausted!
            self.assertFalse(desk_has_task(cache, desk, "L-goldbach-cut-62365a7860b0ecd58dc93caa"))
            status, body, _ = handler._get_api_task(
                desk, "goldbach", urlsplit("/api/task?lemma=L-goldbach-cut-62365a7860b0ecd58dc93caa")
            )
            self.assertEqual(status, 404)
            self.assertEqual(body, {"error": "task not found"})
            self.assertEqual(detail_calls, [])

            # 2. Existing static lemma & existing cut_tasks lemma pass existence check and hit detail_slots -> 429.
            for existing in ("L-goldbach-static", "L-goldbach-cut-alive1"):
                self.assertTrue(desk_has_task(cache, desk, existing))
                status, body, _ = handler._get_api_task(
                    desk, "goldbach", urlsplit(f"/api/task?lemma={existing}")
                )
                self.assertEqual(status, 429)
                self.assertEqual(body, {"error": "detail_busy"})

            # 3. Once a slot is free, existing cut_tasks lemma succeeds with 200.
            cache.detail_slots.release()
            status, body, _ = handler._get_api_task(
                desk, "goldbach", urlsplit("/api/task?lemma=L-goldbach-cut-alive1")
            )
            self.assertEqual(status, 200)
            self.assertEqual(body, {"id": "L-goldbach-cut-alive1"})
            self.assertEqual(detail_calls, ["L-goldbach-cut-alive1"])


class RankingsAntiStampedeAndRefreshCatchUpTests(unittest.TestCase):
    def test_prewarm_evicts_old_verdict_and_skips_if_reader_already_rebuilt(self):
        cache, desk, cold = BoardCache(), object(), object()
        data = {"gaps": [], "counts": {"accepted": 1, "published": 1}}
        app = SimpleNamespace(BOARD_CACHE=cache, invalidate_desk_cache=cache.invalidate,
                              research_status=mock.Mock(return_value=data))
        cache.snapshots[desk] = (time.monotonic() + 10, {}, {})
        cache.verdict_cache[desk] = (("old",), ([], {}, 0))
        with mock.patch.object(web_board, "Thread") as thread:
            for target in (desk, cold):
                bridge._invalidate_desk_cache(app, target, verdicts=True, trigger_refresh=True)
            self.assertNotIn(desk, cache.snapshots)
            self.assertNotIn(desk, cache.verdict_cache)
            trigger_background_refresh(app, desk)
            thread.assert_called_once()
            self.assertIs(web_board.board_snapshot_bundle(app, desk)[0], data)
            thread.call_args.kwargs["target"]()
        app.research_status.assert_called_once()
        self.assertFalse(cache.refreshing)
        self.assertEqual(cache.cache_stats()["snapshot_refresh_skips"], 1)
        self.assertEqual(cache.cache_stats()["snapshot_builds"], 1)

    def test_failed_thread_start_leaves_snapshot_retryable(self):
        cache, desk = BoardCache(), object()
        with mock.patch.object(web_board, "Thread", side_effect=RuntimeError):
            trigger_background_refresh(SimpleNamespace(BOARD_CACHE=cache), desk)
        self.assertNotIn(desk, cache.refreshing)

    def test_rankings_snapshot_single_flight_cold_miss(self):
        cache = BoardCache()
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        class _Desk:
            slug = "goldbach"

            def public_status(self):
                nonlocal calls
                with calls_lock:
                    calls += 1
                started.set()
                release.wait(timeout=3.0)
                return {
                    "rankings": {"all_time": [{"handle": "alice", "points": 10}], "hour": []},
                    "agent_rankings": {"providers": [], "models": [], "harnesses": []},
                }

        desk = _Desk()
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(rankings_snapshot(cache, desk)))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(timeout=2.0))
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=3.0)

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(r == results[0] for r in results))

    def test_rankings_snapshot_soft_invalidate_serves_stale_and_refreshes_once_in_background(self):
        cache = BoardCache()
        started = threading.Event()
        release = threading.Event()
        calls = 0

        class _Desk:
            slug = "goldbach"

            def public_status(self):
                nonlocal calls
                calls += 1
                started.set()
                release.wait(timeout=3.0)
                return {
                    "rankings": {"all_time": [{"handle": "bob", "points": 99}], "hour": []},
                    "agent_rankings": {"providers": [], "models": [], "harnesses": []},
                }

        desk = _Desk()
        v1 = ({"all_time": [{"handle": "alice", "points": 10}], "hour": []}, {"providers": [], "models": [], "harnesses": []})
        cache.rankings_snapshots[desk] = (time.monotonic() + 10, v1)
        cache.rankings_snapshots_stale[desk] = (time.monotonic(), v1)

        cache.invalidate(desk, verdicts=True, soft=True)
        self.assertNotIn(desk, cache.rankings_snapshots)
        self.assertIn(desk, cache.rankings_snapshots_stale)

        # Multiple concurrent readers return stale immediately without blocking on public_status().
        t0 = time.monotonic()
        got = [rankings_snapshot(cache, desk) for _ in range(6)]
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5)
        self.assertTrue(all(item == v1 for item in got))
        self.assertTrue(started.wait(timeout=2.0))

        # Release background refresh and wait for it to publish v2.
        release.set()
        deadline = time.monotonic() + 3.0
        while desk in cache.rankings_refreshing and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(calls, 1)
        v2 = rankings_snapshot(cache, desk)
        self.assertEqual(v2[0]["all_time"][0]["handle"], "bob")

    def test_rankings_snapshot_hard_invalidate_clears_stale_and_rebuilds_sync(self):
        cache = BoardCache()
        v1 = ({"all_time": [{"handle": "old", "points": 1}], "hour": []}, {"providers": [], "models": [], "harnesses": []})

        class _Desk:
            slug = "goldbach"

            def public_status(self):
                return {
                    "rankings": {"all_time": [{"handle": "fresh", "points": 42}], "hour": []},
                    "agent_rankings": {"providers": [], "models": [], "harnesses": []},
                }

        desk = _Desk()
        cache.rankings_snapshots[desk] = (time.monotonic() + 10, v1)
        cache.rankings_snapshots_stale[desk] = (time.monotonic(), v1)

        cache.invalidate(desk, verdicts=True, soft=False)
        self.assertNotIn(desk, cache.rankings_snapshots)
        self.assertNotIn(desk, cache.rankings_snapshots_stale)
        got = rankings_snapshot(cache, desk)
        self.assertEqual(got[0]["all_time"][0]["handle"], "fresh")

    def test_trigger_background_refresh_catches_up_after_mid_build_soft_verdict(self):
        cache = BoardCache()

        class _Desk:
            slug = "goldbach"

        desk = _Desk()
        v0 = {"gaps": [], "counts": {"accepted": 0, "published": 1}}
        cache.snapshots[desk] = (time.monotonic() + 10, v0, {"by_id": {}})
        cache.invalidate(desk, verdicts=True, soft=True)

        builds = 0

        class _App:
            BOARD_CACHE = cache

            def research_status(self, target, **_kw):
                nonlocal builds
                builds += 1
                if builds == 1:
                    # A second verdict arrives mid-build!
                    cache.invalidate(target, verdicts=True, soft=True)
                    return {"gaps": [], "counts": {"accepted": 1, "published": 1}}
                return {"gaps": [], "counts": {"accepted": 2, "published": 1}}

        trigger_background_refresh(_App(), desk)
        deadline = time.monotonic() + 3.0
        while desk in cache.refreshing and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(builds, 2)
        expires, data, _ = cache.snapshots[desk]
        self.assertEqual(data["counts"]["accepted"], 2)
        self.assertGreater(expires, time.monotonic())

    def test_hard_verdict_invalidation_mid_build_never_stores_pre_verdict_snapshot(self):
        cache = BoardCache()

        class _Desk:
            slug = "goldbach"

        desk = _Desk()

        class _App:
            BOARD_CACHE = cache

            def research_status(self, target, **_kw):
                cache.invalidate(target, verdicts=True, soft=False)
                return {"gaps": [], "counts": {"accepted": 0, "published": 1}}

        rebuild_snapshot(_App(), desk)
        self.assertNotIn(desk, cache.snapshots)


if __name__ == "__main__":
    unittest.main()
