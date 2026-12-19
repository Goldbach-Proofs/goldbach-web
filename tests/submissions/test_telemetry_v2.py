import ipaddress
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import DEPLOY
sys.path.insert(0, str(DEPLOY))

import desk as desk_mod
from presence import SitePresence
from web import logging_util, metrics as metrics_mod, storage


class TelemetryAndLoggingV2Tests(unittest.TestCase):
    def test_inflight_ages_count_once_per_phase_and_hide_raw_values(self):
        m = metrics_mod.Metrics()
        with patch.object(metrics_mod, "time") as clock:
            clock.monotonic.return_value = 100
            requests = [m.begin_request(100 - age) for age in (1, 10, 60, 61)]
            for active in requests:
                active.parsed("POST", "/api/v1/console/private-path?id=hidden")
            requests[0].phase("response")
            requests[2].phase("body")
            reading = m.begin_request(90)
            probes = [m.begin_request(0) for _ in range(2)]
            for probe, method in zip(probes, ("GET", "HEAD")):
                probe.parsed(method, "/api/metrics?token=private")
            snapshot = m.snapshot()
            self.assertNotIn("private", json.dumps(snapshot, allow_nan=False))
            self.assertNotIn("hidden", json.dumps(snapshot))
            self.assertEqual(snapshot["requests"]["total"], 0)
            live = snapshot["inflight"]
            self.assertEqual(set(live), {"console", "unparsed"})
            self.assertEqual(live["unparsed"]["headers"], 1)
            self.assertEqual(live["console"], {
                "count": 4, "headers": 0, "handler": 2, "body": 1, "response": 1,
                "over_1s": 3, "over_10s": 2, "over_60s": 1, "oldest_ms": 61000,
            })
            live["console"].clear()
            reading.parsed("POST", "/api/metrics")
            again = m.snapshot()["inflight"]
            self.assertEqual(again["console"]["count"], 4)
            self.assertEqual(again["other"]["handler"], 1)
            for request in [reading, *requests, *probes]:
                m.end_request(request)
            self.assertEqual(m.snapshot()["inflight"], {})

    def test_inflight_body_returns_to_handler_even_on_timeout(self):
        m = metrics_mod.Metrics()
        active = m.begin_request(time.monotonic())
        active.parsed("POST", "/api/v1/ci-v4/events")
        handler = SimpleNamespace(rfile=Mock(), _body_read_s=0, _active_request=active)

        def read(size):
            self.assertEqual(m.snapshot()["inflight"]["ci_callback"]["body"], 1)
            raise TimeoutError()

        handler.rfile.read.side_effect = read
        with self.assertRaises(TimeoutError):
            metrics_mod.read_body_chunk(handler, 10)
        self.assertEqual(m.snapshot()["inflight"]["ci_callback"]["handler"], 1)
        m.end_request(active)

    def test_slow_request_stages_and_thresholds_are_bounded_and_independent(self):
        m = metrics_mod.Metrics()
        for ms in (1_000, 10_000, 60_000, 60_001):
            m.record("PUT", "/api/v1/console/private-path", 200, ms, headers_ms=10, body_ms=90)
        m.record("GET", "/api/v1/console/private-path", 408, 1100)
        m.record("GET", "/api/v1/console/private-path", 400, 2000, headers_ms=1900, body_ms=101)
        m.record("GET", "/api/tasks", 200, 999)
        m.record("GET", "/api/metrics", 200, 70_000)
        snapshot = m.snapshot()
        self.assertNotIn("private", json.dumps(snapshot, allow_nan=False))
        groups = snapshot["latency_ms"]["by_route_group"]
        self.assertNotIn("slow", groups["tasks"])
        self.assertEqual(groups["console"]["buckets"][">1000"], 5)
        self.assertEqual(groups["console"]["slow"], {
            "sum_ms": 133101, "over_10s": 2, "over_60s": 1, "timed": 3,
            "headers_ms": 30, "body_ms": 270, "handler_ms": 129701,
        })
        groups["console"]["slow"].clear()
        self.assertEqual(m.snapshot()["latency_ms"]["by_route_group"]["console"]["slow"]["timed"], 3)

    def test_body_timing_accumulates_partial_reads_and_preserves_exceptions(self):
        handler = SimpleNamespace(rfile=Mock(), _body_read_s=0.0)
        handler.rfile.read.side_effect = [b"abc", TimeoutError()]
        with patch.object(metrics_mod, "time") as clock:
            clock.monotonic.side_effect = [1, 2, 7, 7.25]
            self.assertEqual(metrics_mod.read_body_chunk(handler, 4), b"abc")
            with self.assertRaises(TimeoutError):
                metrics_mod.read_body_chunk(handler, 1)
        self.assertEqual(handler._body_read_s, 1.25)

    def test_short_post_bodies_preserve_route_errors_and_are_not_read_twice(self):
        from web.handler_post import PostRoutesMixin
        for route, args, status, timeout in (
            ("track_post", (), 400, 10),
            ("desk_post", (None, "/api/desk/submit", "goldbach"), 400, 10),
            ("_post_verdict", (None,), 400, 10),
            ("afdian_webhook", (), 200, 8),
        ):
            with self.subTest(route=route):
                handler = SimpleNamespace(APP=SimpleNamespace(TRACK_BODY_LIMIT=10),
                    headers={"Content-Length": "5"}, connection=Mock(), rfile=Mock(),
                    reply=lambda code, body: (code, json.loads(body)), _body_read_s=0)
                handler.rfile.read.return_value = b"{}"
                actual, body = getattr(PostRoutesMixin, route)(handler, *args)
                self.assertEqual(actual, status)
                if route == "afdian_webhook":
                    self.assertEqual(body["ec"], 400001)
                handler.connection.settimeout.assert_called_once_with(timeout)
                handler.rfile.read.assert_called_once_with(5)
                self.assertTrue(handler._body_consumed)

    def test_http_errors_use_fixed_route_labels_even_without_latency(self):
        m = metrics_mod.Metrics()
        m.record("POST", "/api/desk/heartbeat?token=private", 429, 11)
        m.record("GET", "/api/desk/expired", "410", None)
        m.record("POST", "/api/v1/ci-v4/events", 503, 22)
        m.record("GET", "/api/metrics", 500, 1)
        m.record("GET", "/api/tasks?desk=private", 200, 0)
        m.record("GET", "/api/v1/submissions/private", 404, float("nan"))
        snap = m.snapshot()
        rows = snap["requests"]["errors_by_route_group"]
        self.assertEqual(rows["desk_write"], {"4xx": 2, "429": 1, "5xx": 0})
        self.assertEqual(rows["tasks"], {"4xx": 0, "429": 0, "5xx": 0})
        self.assertEqual(rows["ci_callback"]["5xx"], 1)
        self.assertEqual(rows["control_plane"]["4xx"], 1)
        self.assertEqual(snap["errors"], {"client": 3, "server": 1, "total": 4})
        self.assertNotIn("private", json.dumps(snap))
        self.assertEqual(sum(r["429"] for r in rows.values()), snap["requests"]["by_status"]["429"])
        rows["desk_write"].clear()
        self.assertEqual(m.snapshot()["requests"]["errors_by_route_group"]["desk_write"]["4xx"], 2)

    def test_group_latency_has_bounded_keys_and_raw_bucket_counts(self):
        m = metrics_mod.Metrics()
        m.record("GET", "/api/metrics", 200, 900)
        for i, value in enumerate((0, 10, 10.01, 50, 200, 1000, 1001)):
            m.record("GET", f"/api/v1/console/jobs?q=private-{i}", 200, value)
        m.record("POST", "/api/v1/ci-v4/events", 200, 50)
        m.record("POST", "/api/v1/ci-v4/archived", 502, 2001)
        m.record("GET", "/api/v1/submissions/private-id", 404, float("inf"))
        m.record("GET", "/api/v1/tasks", 200, 20)
        m.record("GET", "/problems/abc/api/tasks", 200, 3)
        snap = m.snapshot()
        self.assertNotIn("private", json.dumps(snap, allow_nan=False))
        latency = snap["latency_ms"]
        groups = latency["by_route_group"]
        self.assertEqual(set(groups), {"console", "ci_callback", "control_plane", "tasks"})
        self.assertEqual(groups["console"]["buckets"], {
            "<=10": 2, "<=50": 2, "<=200": 1, "<=1000": 1, ">1000": 1,
        })
        self.assertEqual(groups["ci_callback"]["avg_ms"], 1025.5)
        self.assertEqual(groups["control_plane"]["count"], 1)
        self.assertEqual(snap["requests"]["by_route_group"]["control_plane"], 2)
        self.assertEqual(latency["count"], 11)
        for label, n in latency["buckets"].items():
            self.assertEqual(n, sum(v["buckets"][label] for v in groups.values()))
        groups["console"]["buckets"]["<=10"] = 0
        self.assertEqual(m.snapshot()["latency_ms"]["by_route_group"]["console"]["buckets"]["<=10"], 2)

    def test_metrics_route_groups_latency_buckets_and_cache_db_stats(self):
        m = metrics_mod.Metrics()
        m.record("GET", "/", 200, latency_ms=4.2)
        m.record("GET", "/api/overview", 200, latency_ms=25.0)
        m.record("POST", "/api/desk/submit-direct", 200, latency_ms=140.0)
        m.record("POST", "/api/verdict", 503, latency_ms=1250.0)
        m.record("GET", "/internal/ops/actor", 403, latency_ms=2.0)
        m.record_sqlite_error()

        snap = m.snapshot(cache_stats={"snapshot_hits": 9, "snapshot_misses": 1})
        self.assertEqual(set(snap["requests"]["by_endpoint"]), {"/api/presence", "/api/track", "/health", "other"})
        groups = snap["requests"]["by_route_group"]
        self.assertEqual(groups["html"], 1)
        self.assertEqual(groups["overview"], 1)
        self.assertEqual(groups["desk_write"], 1)
        self.assertEqual(groups["verdict"], 1)
        self.assertEqual(groups["ops"], 1)
        self.assertEqual(snap["latency_ms"]["count"], 5)
        self.assertEqual(snap["latency_ms"]["buckets"]["<=10"], 2)
        self.assertEqual(snap["latency_ms"]["buckets"]["<=50"], 1)
        self.assertEqual(snap["latency_ms"]["buckets"]["<=200"], 1)
        self.assertEqual(snap["latency_ms"]["buckets"][">1000"], 1)
        self.assertEqual(snap["db"]["sqlite_errors"], 1)
        self.assertEqual(snap["cache"]["snapshot_hits"], 9)

    def test_daily_bucketed_pv_uv_and_expanded_track_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "verdicts.sqlite3"
            pv_db, _, ip_key, clicks_db = storage.init_telemetry_stores(db)
            day1 = 1_760_000_000  # fixed UTC timestamp
            day2 = day1 + 86400

            ip1 = ipaddress.ip_address("198.51.100.1")
            ip2 = ipaddress.ip_address("198.51.100.2")
            storage.record_page_view(pv_db, ip_key, ip1, now=day1)
            storage.record_page_view(pv_db, ip_key, ip1, now=day1 + 10)
            storage.record_page_view(pv_db, ip_key, ip2, now=day1 + 20)
            storage.record_page_view(pv_db, ip_key, ip1, now=day2)

            storage.record_link_click(clicks_db, "copy-home-prompt", now=day1)
            storage.record_link_click(clicks_db, "copy-home-prompt", now=day1 + 5)
            storage.record_link_click(clicks_db, "copy-lemma-prompt", now=day2)

            totals = storage.read_link_clicks(clicks_db)
            self.assertEqual(totals["copy-home-prompt"], 2)
            self.assertEqual(totals["copy-lemma-prompt"], 1)
            self.assertEqual(totals["js-error"], 0)

            daily = storage.read_daily_telemetry(pv_db, clicks_db, days=7, now=day2)
            self.assertEqual(len(daily), 2)
            self.assertEqual(daily[0]["day"], storage.utc_day(day2))
            self.assertEqual(daily[0]["page_views"], 1)
            self.assertEqual(daily[0]["unique_ips"], 1)
            self.assertEqual(daily[0]["clicks"], {"copy-lemma-prompt": 1})
            self.assertEqual(daily[1]["day"], storage.utc_day(day1))
            self.assertEqual(daily[1]["page_views"], 3)
            self.assertEqual(daily[1]["unique_ips"], 2)
            self.assertEqual(daily[1]["clicks"], {"copy-home-prompt": 2})

            # Sparse data older than the calendar window is excluded by days=7.
            old_day = day2 - 80 * 86400
            storage.record_page_view(pv_db, ip_key, ip1, now=old_day)
            recent = storage.read_daily_telemetry(pv_db, clicks_db, days=7, now=day2)
            self.assertNotIn(storage.utc_day(old_day), [row["day"] for row in recent])

    def test_presence_counts_task_display_heartbeat_agents(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "verdicts.sqlite3"
            gaps = [{"id": "L-goldbach-p1", "statement": "∀ n : Nat, n = n", "module": "M.One", "file": "lean/One.lean", "imports": []}]
            secret = b"0" * 32
            desk = desk_mod.Desk(db, gaps, secret, slug="goldbach")
            now = int(time.time())
            auth = desk_mod.contributor_pass(secret, 701, "alice", now + 600)
            status, _ = desk.display_lease("register", {"gap": "L-goldbach-p1"}, auth, now)
            self.assertEqual(status, 200)
            presence = SitePresence([desk])
            snap = presence.snapshot()
            self.assertEqual(snap["reported_agents"], 1)
            self.assertEqual(snap["agents"], 1)

    def test_logging_util_request_id_and_events_jsonl(self):
        self.assertEqual(logging_util.classify_client("Mozilla/5.0 Chrome/130.0"), "browser")
        self.assertEqual(logging_util.classify_client("goldbach-cli/1.0"), "cli")
        self.assertEqual(logging_util.classify_client("goldbach-ops/1.0"), "ops_agent")
        self.assertEqual(logging_util.classify_client("Googlebot/2.1"), "bot")
        self.assertEqual(logging_util.classify_client(""), "other")

        with tempfile.TemporaryDirectory() as folder, patch.dict(logging_util._LOGGER_CACHE):
            log_dir = Path(folder) / "logs"
            tok = logging_util.set_request_id("req123456789")
            try:
                ok = logging_util.emit_event("moderation_logged", desk="goldbach", log_dir=log_dir, kind="tamper")
                self.assertTrue(ok)
            finally:
                logging_util.reset_request_id(tok)
                # The rotating handler owns the file until it is explicitly
                # closed, even after the request context is gone.
                logger = logging_util.get_jsonl_logger("events", "events.jsonl", log_dir)
                if logger:
                    for handler in logger.handlers[:]:
                        logger.removeHandler(handler)
                        handler.close()
            lines = (log_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            ev = json.loads(lines[0])
            self.assertEqual(ev["request_id"], "req123456789")
            self.assertEqual(ev["event"], "moderation_logged")
            self.assertEqual(ev["desk"], "goldbach")
            self.assertEqual(ev["kind"], "tamper")
