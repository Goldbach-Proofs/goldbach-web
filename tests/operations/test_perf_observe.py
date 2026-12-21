"""Public samples are bounded. Cumulative web counters and rolling CI windows stay separate."""
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from ops import perf_observe as perf


def sample(minute, n, *, worker=1, revision="a", version="4.5.7"):
    return {
        "at": f"2026-01-01T00:{minute:02d}:00+00:00",
        "ci": {"service_version": version, "jobs_24h_total": n},
        "health": {"site_revision": revision * 40, "jobs": {"queued": 8}},
        "metrics": {
            "started_at": worker, "requests": n,
            "latency": {"count": n, "sum_ms": n * 27.5},
            "routes": {"tasks": n}, "errors": {"client": n // 5, "server": 0},
            "buckets": {k: n if k == "<=50" else 0 for k in perf.BUCKETS},
            "cache": {"snapshot_builds": n // 10}, "pool": {"timeouts": 0},
        },
    }


class PublicObservationTests(unittest.TestCase):
    def test_only_named_public_fields_survive(self):
        payloads = [
            {"service_version": "4.5.9", "jobs_24h_total": 120, "hosts": [{"name": "sensitive"}],
             "tiers": [{"tier": "grh", "jobs_queued": 2, "sensitive": 1}, {"tier": "sensitive"}]},
            {"started_at": 1, "requests": {"total": 2, "by_route_group": {"tasks": 2, "sensitive": 123}},
             "latency_ms": {"count": 2, "sum_ms": 8, "buckets": {"<=10": 2}},
             "errors": {"client": 0, "server": 0}, "cache": {"sensitive": 5},
             "gateway": {"started": 222, "rejected": 8, "busy": 4, "sensitive": 1}},
            {"site_revision": "a" * 40, "control_plane": {"jobs": {"queued": 8, "sensitive": 12}}},
        ]
        with patch.object(perf, "urlopen", side_effect=[BytesIO(json.dumps(p).encode()) for p in payloads]) as get:
            result = perf.collect()
        self.assertEqual([call.args[0].full_url for call in get.call_args_list], list(perf.ENDPOINTS.values()))
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(result["ci"]["tiers"], {"grh": {"jobs_queued": 2}})
        self.assertEqual(result["metrics"]["routes"], {"tasks": 2})
        self.assertEqual(result["metrics"]["gateway"], {"started": 222, "rejected": 8})
        self.assertEqual(result["metrics"]["activity"], {"gateway": {"busy": 4}})
        self.assertEqual(result["health"]["jobs"]["queued"], 8)

    def test_occupancy_uses_socket_time_and_counts_work_between_identical_gauges(self):
        m = perf.Metrics()

        def take(minute, seconds, busy, pending, full):
            row = sample(minute, 0)
            payload = m.snapshot()
            payload["gateway"] = dict(workers=4, busy=1, pending=0, started=4, uptime_seconds=seconds,
                                      busy_ms=busy, pending_ms=pending, saturated_ms=full)
            row["metrics"] = perf.project("metrics", payload)
            return row

        # Both scrapes see the same load. The gateway actually spent 10 of
        # the 50 seconds between snapshots with no free worker.
        start = take(1, 100, 200000, 100, 3500)
        end = take(2, 150, 325000, 75100, 13500)
        window, = perf.report([start, end], include_windows=True)["web_windows"]
        self.assertEqual(window["seconds"], 60)
        self.assertEqual(window["gateway"], {
            "started": 0, "uptime_seconds": 50, "busy_ms": 125000, "pending_ms": 75000,
            "saturated_ms": 10000, "mean_busy": 2.5, "mean_pending": 1.5,
            "utilization_pct": 62.5, "saturated_pct": 20,
        })
        for bad in (take(2, 99, 325000, 75100, 13500), take(2, 150, 325000, 0, 13500),
                    take(2, 150, 325000, 75100, 63500), take(2, 100, 200000, 100, 3500)):
            self.assertEqual(perf.report([start, bad])["web_spans"][0]["gateway"], {})
        end["metrics"]["activity"]["gateway"]["workers"] = 8
        self.assertEqual(perf.report([start, end])["web_spans"][0]["gateway"], {})

    def test_live_request_and_capacity_gauges_are_never_differenced(self):
        m = perf.Metrics()

        def take(minute, busy):
            payload = m.snapshot()
            payload["inflight"] = {
                "tasks": {"handler": busy, "sensitive": 1}, "unparsed": {"headers": busy},
                "sensitive": {"count": busy},
            }
            payload["gateway"] = {"busy": busy, "workers": 64, "started": minute * 3}
            row = sample(minute, 0)
            row["metrics"] = perf.project("metrics", payload)
            return row

        first, second, last = take(0, 7), take(1, 2), take(2, 5)
        del last["health"]
        report = perf.report([first, second, last], include_windows=True)
        self.assertNotIn("sensitive", json.dumps(report))
        self.assertEqual(report["web_windows"][0]["gateway"], {"started": 3})
        self.assertEqual(report["web_windows"][0]["activity_at_end"], {
            "gateway": {"busy": 2, "workers": 64},
            "inflight": {"tasks": {"handler": 2}, "unparsed": {"headers": 2}},
        })
        self.assertEqual(report["latest_activity"]["at"], last["at"])
        self.assertEqual(report["latest_activity"]["gateway"]["busy"], 5)
        self.assertIsNone(perf.report([last, sample(3, 0)])["latest_activity"])
        self.assertEqual(perf.project("metrics", m.snapshot())["activity"], {"inflight": {}})

    def test_rate_limit_stops_collection_without_body_or_url(self):
        err = HTTPError("https://invalid.example/sensitive", 429, "sensitive", {}, BytesIO(b"sensitive"))
        with patch.object(perf, "urlopen", side_effect=err) as get:
            result = perf.collect()
        get.assert_called_once()
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(result["ci_error"], "http_429")

    def test_report_never_crosses_a_counter_reset_release_or_missing_window(self):
        rows = [
            sample(0, 0), sample(5, 300, version="4.5.8"),
            sample(10, 4, worker=2), sample(15, 14, worker=2),
            sample(16, 20, revision="b"), sample(17, 22, revision="b"),
            {"at": "2026-01-01T00:18:00+00:00", "metrics_error": "http_503"},
            sample(19, 7), sample(30, 27), sample(31, 26), sample(32, 28),
        ]
        with patch.object(perf, "urlopen", side_effect=AssertionError):
            r = perf.report(iter(rows))
        self.assertEqual(r["breaks"], {"restart": 2, "release": 1, "incomplete": 1, "gap": 1})
        self.assertEqual([span["requests"] for span in r["web_spans"]], [300, 10, 2, 2])
        span = r["web_spans"][0]
        self.assertEqual((span["requests_per_s"], span["avg_ms"], span["p95_bucket_ms"]), (1.0, 27.5, "<=50"))
        self.assertEqual(span["routes"], {"tasks": 300})
        self.assertEqual(r["latest_ci"]["jobs_24h_total"], 28)
        self.assertEqual(r["ci_versions"], {"4.5.7": 9, "4.5.8": 1})

    def test_missing_or_inconsistent_histograms_have_no_estimated_quantile(self):
        first, second = sample(0, 0), sample(1, 20)
        second["metrics"]["buckets"].pop("<=10")
        self.assertIsNone(perf.report([first, second])["web_spans"][0]["p95_bucket_ms"])
        self.assertEqual(perf.report([first])["web_spans"], [])
        self.assertIsNone(perf.report([])["latest_health"])
        with self.assertRaises(ValueError):
            perf.report([second, first])

    def test_slow_mean_bounds_use_disjoint_buckets_and_round_outwards(self):
        buckets = dict(zip(perf.BUCKETS, (533, 917, 1614, 2246, 240)))
        bounds = perf._slow_mean_bounds(buckets, 5550, 30660347.10)
        self.assertEqual(bounds["min"], 116834)
        self.assertEqual(bounds["max"], 125506)
        self.assertIsNone(perf._slow_mean_bounds(buckets, 5549, 30660347.10))
        self.assertIsNone(perf._slow_mean_bounds(buckets, 5550, 5))
        self.assertIsNone(perf._slow_mean_bounds({**buckets, ">1000": 0}, 5310, 30660347.10))

    def test_contiguous_windows_keep_only_fixed_slow_groups_and_valid_deltas(self):
        m = perf.Metrics()

        def take(minute):
            data = m.snapshot()
            data["latency_ms"]["by_route_group"]["private"] = {"slow": {"private": 1}, "buckets": {">1000": 1}}
            row = sample(minute, 0)
            row["metrics"] = perf.project("metrics", data)
            self.assertNotIn("private", json.dumps(row))
            return row

        start = take(0)
        m.record("GET", "/api/tasks?private", 200, 1200, headers_ms=50, body_ms=0)
        first = take(1)
        m.record("GET", "/api/tasks", 200, 500)
        m.record("POST", "/api/v1/ci-v4/events", 200, 62500, headers_ms=250, body_ms=500)
        second = take(2)
        end = take(20)
        self.assertNotIn("web_windows", perf.report([start, first]))
        first["metrics"]["gateway"] = {"started": 3, "rejected": 0, "busy": 3}
        second["metrics"]["gateway"] = {"started": 5, "rejected": 1, "busy": 5}
        r = perf.report([start, first, second, end], include_windows=True)
        self.assertEqual(r["breaks"], {"gap": 1})
        one, two = r["web_windows"]
        self.assertEqual(one["gateway"], {})
        self.assertEqual(two["gateway"], {"started": 2, "rejected": 1})
        self.assertEqual(one["slow_by_route_group"]["tasks"]["handler_ms"], 1150)
        self.assertEqual(set(two["slow_by_route_group"]), {"ci_callback"})
        self.assertEqual(two["slow_by_route_group"]["ci_callback"]["handler_ms"], 61750)
        self.assertEqual(two["slow_by_route_group"]["ci_callback"]["over_60s"], 1)
        self.assertEqual(len(r["web_spans"][0]["slow_by_route_group"]), 2)
        # Missing coverage in an old sample cannot stand in for a zero baseline.
        first["metrics"]["slow"] = {}
        self.assertEqual(perf.report([first, second])["web_spans"][0]["slow_by_route_group"], {})

    def test_bucket_is_an_upper_bound_with_an_open_ended_final_bin(self):
        histogram = dict.fromkeys(perf.BUCKETS, 0)
        histogram["<=200"] = 95
        histogram[">1000"] = 5
        self.assertEqual(perf._bucket95(histogram, 100), "<=200")
        histogram[">1000"] += 1
        self.assertEqual(perf._bucket95(histogram, 101), ">1000")
        self.assertIsNone(perf._bucket95(histogram, 100))
