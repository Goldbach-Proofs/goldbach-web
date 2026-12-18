"""Unit and HTTP integration tests for token-bucket rate limiting and security hardening."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.message import Message
import gc
import http.client
from http.server import ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

from web import logging_util
from web.rate_limit import (
    MAX_REQUEST_TARGET_LENGTH,
    RateLimiter,
    TokenBucketPolicy,
    TokenBucketPool,
    build_origin_policy,
    classify_http_policy,
    client_network_key,
    is_auth_protected_route,
    origin_allowed,
    validate_request_hygiene,
)


def _close_jsonl_loggers():
    """Release file handles held by cached JSONL loggers so temp dirs can be removed on Windows."""
    for logger in list(logging_util._LOGGER_CACHE.values()):
        for log_handler in list(logger.handlers):
            log_handler.close()
            logger.removeHandler(log_handler)
    logging_util._LOGGER_CACHE.clear()


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class TokenBucketUnitTests(unittest.TestCase):
    def test_burst_refill_and_retry_after(self):
        clock = FakeClock(100.0)
        pool = TokenBucketPool(TokenBucketPolicy("test", capacity=3.0, refill_rate=0.5), clock=clock)

        for expected_rem in (2, 1, 0):
            dec = pool.consume("net-a")
            self.assertTrue(dec.allowed)
            self.assertEqual(dec.remaining, expected_rem)
            self.assertEqual(dec.limit, 3)

        denied = pool.consume("net-a")
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.remaining, 0)
        self.assertEqual(denied.retry_after, 2)  # 1 token at 0.5/s = 2s
        self.assertEqual(denied.scope, "network")

        clock.advance(1.0)
        still_denied = pool.consume("net-a")
        self.assertFalse(still_denied.allowed)
        self.assertEqual(still_denied.retry_after, 1)

        clock.advance(1.0)
        recovered = pool.consume("net-a")
        self.assertTrue(recovered.allowed)
        self.assertEqual(recovered.remaining, 0)

        # Long idle refills up to capacity and no higher.
        clock.advance(1000.0)
        full = pool.consume("net-a")
        self.assertTrue(full.allowed)
        self.assertEqual(full.remaining, 2)

    def test_global_bucket_is_isolated_from_single_noisy_ip(self):
        clock = FakeClock(50.0)
        pool = TokenBucketPool(
            TokenBucketPolicy(
                "heavy",
                capacity=2.0,
                refill_rate=0.1,
                global_capacity=4.0,
                global_refill_rate=0.5,
            ),
            clock=clock,
        )
        # Attacker IP exhausts its own bucket (2 tokens) and hammers 20 more times.
        self.assertTrue(pool.consume("attacker").allowed)
        self.assertTrue(pool.consume("attacker").allowed)
        for _ in range(20):
            dec = pool.consume("attacker")
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.scope, "network")

        # Global bucket still has 2 tokens left for legitimate users.
        self.assertTrue(pool.consume("user-1").allowed)
        self.assertTrue(pool.consume("user-2").allowed)

        # Now global bucket is exhausted; user-3 is denied globally WITHOUT burning user-3's own tokens.
        glob_denied = pool.consume("user-3")
        self.assertFalse(glob_denied.allowed)
        self.assertEqual(glob_denied.scope, "global")
        self.assertEqual(glob_denied.limit, 4)

        # Once global refills 2 tokens (4s), user-3 still has its full per-network capacity (2).
        clock.advance(4.0)
        self.assertTrue(pool.consume("user-3").allowed)
        self.assertTrue(pool.consume("user-3").allowed)

    def test_lru_bounds_memory_under_ip_spray(self):
        clock = FakeClock(10.0)
        pool = TokenBucketPool(TokenBucketPolicy("bounded", capacity=2.0, refill_rate=1.0, max_keys=16), clock=clock)
        for i in range(100):
            self.assertTrue(pool.consume(f"net-{i}").allowed)
        self.assertLessEqual(pool.active_count(), 16)

    def test_concurrent_consume_is_thread_safe(self):
        clock = FakeClock(10.0)
        pool = TokenBucketPool(TokenBucketPolicy("conc", capacity=50.0, refill_rate=0.0001), clock=clock)
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda _: pool.consume("shared").allowed, range(120)))
        self.assertEqual(sum(results), 50)

    def test_network_key_groups_ipv6_by_64_and_unwraps_ipv4_mapped(self):
        secret = b"test-secret"
        self.assertEqual(
            client_network_key("2001:db8:abcd:0012::1", secret=secret),
            client_network_key("2001:db8:abcd:0012:ffff:ffff:ffff:ffff", secret=secret),
        )
        self.assertNotEqual(
            client_network_key("2001:db8:abcd:0012::1", secret=secret),
            client_network_key("2001:db8:abcd:0013::1", secret=secret),
        )
        self.assertEqual(
            client_network_key("::ffff:203.0.113.42", secret=secret),
            client_network_key("203.0.113.42", secret=secret),
        )
        self.assertNotEqual(
            client_network_key("203.0.113.42", secret=secret),
            client_network_key("203.0.113.43", secret=secret),
        )


class PolicyAndSecurityHelperTests(unittest.TestCase):
    def test_route_classification_covers_all_tiers(self):
        cases = [
            ("GET", "/api/versions/diff?base=a&head=b", "heavy_git"),
            ("GET", "/api/versions/source?ref=main&path=a.lean", "heavy_git"),
            ("GET", "/api/task-search?q=prime&lang=en&scope=all", "search_graph"),
            ("GET", "/problems/erdos/api/task-search?q=x&lang=zh&scope=brief", "search_graph"),
            ("GET", "/api/graph/subgraph?root=L-1", "search_graph"),
            ("GET", "/api/records?page=1", "search_graph"),
            ("POST", "/api/desk/auth-challenge", "auth_challenge"),
            ("POST", "/problems/erdos/api/desk/recover-challenge", "auth_challenge"),
            ("POST", "/api/v1/admin/bootstrap", "auth_challenge"),
            ("POST", "/api/desk/auth-verify", "auth_verify"),
            ("POST", "/api/desk/recover", "auth_verify"),
            ("GET", "/auth/zhihu", "zhihu_auth"),
            ("POST", "/auth/zhihu/sponsors/upload", "zhihu_auth"),
            ("POST", "/api/sponsors/afdian", "webhook_afdian"),
            ("POST", "/api/track", "public_track"),
            ("POST", "/api/presence", "public_presence_ping"),
            ("POST", "/api/analytics/v2", "public_analytics"),
            ("POST", "/api/verdict", "ci_signed"),
            ("POST", "/api/v1/ci-v4/events", "ci_signed"),
            ("POST", "/api/desk/authorize", "ci_signed"),
            ("POST", "/api/desk/claim", "desk_api"),
            ("POST", "/problems/erdos/api/desk/submit-direct", "desk_api"),
            ("POST", "/api/v1/submissions", "control_plane_write"),
            ("PUT", "/api/v1/desk-upload", "control_plane_write"),
            ("GET", "/", "page_html"),
            ("GET", "/problems/", "page_html"),
            ("GET", "/problems/erdos/", "page_html"),
            ("GET", "/versions", "page_html"),
            ("GET", "/api/tasks?limit=20", "read_api"),
            ("GET", "/verified-imports.json", "read_api"),
            ("GET", "/site.js?v=1234", "static_asset"),
            ("GET", "/sponsors/logo/1-2.png", "static_asset"),
            ("GET", "/downloads/gb.py", "static_asset"),
            ("GET", "/wp-login.php", "fallback"),
        ]
        for method, path, expected in cases:
            self.assertEqual(classify_http_policy(method, path), expected, (method, path))

        self.assertTrue(is_auth_protected_route("POST", "/api/internal/proofmesh/distributions"))
        self.assertTrue(
            is_auth_protected_route(
                "GET", "/api/internal/proofmesh/credit-status?desk=D1&submission_id=S1"
            )
        )

    def test_origin_validation_allows_same_site_and_mirror_and_blocks_spoofs(self):
        pol = build_origin_policy("https://www.goldbach.tech")
        for ok_origin in (
            None,
            "",
            "https://www.goldbach.tech",
            "https://goldbach.tech",
            "https://staging.goldbach.tech",
            "https://www.movan.tech",
            "https://movan.tech",
        ):
            self.assertTrue(origin_allowed(ok_origin, "same-origin", pol), ok_origin)
        for bad_origin in (
            "null",
            "http://www.goldbach.tech",
            "https://evil.com",
            "https://evil-goldbach.tech",
            "https://goldbach.tech.evil.com",
            "https://user@www.goldbach.tech",
            "https://www.goldbach.tech/path",
        ):
            self.assertFalse(origin_allowed(bad_origin, None, pol), bad_origin)
        self.assertFalse(origin_allowed("https://www.goldbach.tech", "cross-site", pol))

        extra = build_origin_policy("https://www.goldbach.tech", "https://mirror.example.org")
        self.assertTrue(origin_allowed("https://mirror.example.org", "same-site", extra))

    def test_request_hygiene_rejects_oversized_url_and_ambiguous_framing(self):
        self.assertIsNone(validate_request_hygiene("GET", "/api/tasks?limit=20", Message()))
        self.assertEqual(
            validate_request_hygiene("GET", "/" + "a" * MAX_REQUEST_TARGET_LENGTH, Message()),
            (414, "uri_too_long"),
        )
        self.assertEqual(
            validate_request_hygiene("GET", "/api/\x00bad", Message()),
            (400, "invalid_request_target"),
        )

        dup_cl = Message()
        dup_cl["Content-Length"] = "10"
        dup_cl["Content-Length"] = "20"
        self.assertEqual(validate_request_hygiene("POST", "/api/track", dup_cl), (400, "invalid_content_length"))

        cl_te = Message()
        cl_te["Content-Length"] = "10"
        cl_te["Transfer-Encoding"] = "chunked"
        self.assertEqual(validate_request_hygiene("POST", "/api/track", cl_te), (400, "ambiguous_framing"))

        neg_cl = Message()
        neg_cl["Content-Length"] = "-5"
        self.assertEqual(validate_request_hygiene("POST", "/api/track", neg_cl), (400, "invalid_content_length"))

    def test_modes_env_overrides_loopback_exemption_and_auth_fail_penalty(self):
        clock = FakeClock(100.0)
        limiter = RateLimiter(
            public_origin="https://www.goldbach.tech",
            secret=b"k" * 32,
            clock=clock,
            env={"GOLDBACH_RATE_LIMIT": "enforce", "GOLDBACH_RL_READ_API": "2:0.5", "GOLDBACH_RL_AUTH_FAIL": "3:0.5"},
        )
        # Direct loopback health/metrics probes are exempt, but forwarded external IPs are not.
        for _ in range(10):
            dec = limiter.check_request("GET", "/health", "127.0.0.1", peer_ip="127.0.0.1", forwarded_header=None)
            self.assertTrue(dec.allowed)
            self.assertEqual(dec.scope, "exempt")

        self.assertTrue(limiter.check_request("GET", "/health", "203.0.113.9", peer_ip="127.0.0.1", forwarded_header="203.0.113.9").allowed)
        self.assertTrue(limiter.check_request("GET", "/health", "203.0.113.9", peer_ip="127.0.0.1", forwarded_header="203.0.113.9").allowed)
        denied = limiter.check_request("GET", "/health", "203.0.113.9", peer_ip="127.0.0.1", forwarded_header="203.0.113.9")
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.bucket, "read_api")

        # Auth failure penalty bucket: 3 failures block protected routes, recovers after 2s.
        attacker = "198.51.100.77"
        for _ in range(3):
            limiter.record_auth_failure(attacker)
        blocked = limiter.check_request("POST", "/api/verdict", attacker)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.bucket, "auth_fail")
        clock.advance(2.0)
        unblocked = limiter.check_request("POST", "/api/verdict", attacker)
        self.assertTrue(unblocked.allowed)

        # Shadow mode never blocks but tracks shadow_total.
        shadow = RateLimiter(
            public_origin="https://www.goldbach.tech",
            secret=b"k" * 32,
            clock=clock,
            env={"GOLDBACH_RATE_LIMIT": "shadow", "GOLDBACH_RL_PUBLIC_TRACK": "1:0.1"},
        )
        self.assertTrue(shadow.check_request("POST", "/api/track", "198.51.100.1").allowed)
        dec2 = shadow.check_request("POST", "/api/track", "198.51.100.1")
        self.assertTrue(dec2.allowed)
        self.assertEqual(dec2.scope, "shadow")
        self.assertEqual(shadow.snapshot()["shadow_total"], 1)

        # Off mode bypasses completely.
        off = RateLimiter(mode="off", secret=b"k" * 32)
        self.assertTrue(off.check_request("GET", "/api/versions/diff", "198.51.100.1").allowed)

    def test_js_error_warn_throttle_and_event_debounce(self):
        clock = FakeClock(500.0)
        limiter = RateLimiter(secret=b"k" * 32, clock=clock)
        self.assertEqual([limiter.allow_js_error_warn("203.0.113.1") for _ in range(5)], [True, True, True, False, False])
        self.assertTrue(limiter.should_emit_event("rate_limited", "203.0.113.1", bucket="public_track"))
        self.assertFalse(limiter.should_emit_event("rate_limited", "203.0.113.1", bucket="public_track"))
        clock.advance(31.0)
        self.assertTrue(limiter.should_emit_event("rate_limited", "203.0.113.1", bucket="public_track"))


class HttpSecurityIntegrationTests(unittest.TestCase):
    """End-to-end HTTP tests exercising deploy/server.py Handler over loopback TCP."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt"))))
        self.addCleanup(self._cleanup_app)
        (self.folder / "webhook").write_bytes(b"integration-test-secret")
        (self.folder / "gaps.json").write_text(
            json.dumps({
                "gaps": [
                    {
                        "id": "L-goldbach-rl-1",
                        "statement": "theorem rl1 : True := trivial",
                        "depends_on": [],
                        "plain_statement": {"zh": "测试题", "en": "Test lemma"},
                    }
                ]
            }),
            encoding="utf-8",
        )
        (self.folder / "problems.json").write_text("{}", encoding="utf-8")
        (self.folder / "openings.json").write_text("{}", encoding="utf-8")
        (self.folder / "revision").write_text("a" * 40, encoding="ascii")

        env_patch = patch.dict(
            os.environ,
            {
                "CREDENTIALS_DIRECTORY": str(self.folder),
                "STATE_DIRECTORY": str(self.folder),
                "PUBLIC_ORIGIN": "https://www.goldbach.tech",
                "GOLDBACH_ANALYTICS_DSN": "",
                "GOLDBACH_RATE_LIMIT": "enforce",
                "GOLDBACH_RL_PUBLIC_TRACK": "3:0.01",
                "GOLDBACH_RL_PUBLIC_PRESENCE_NEW": "2:0.01",
                "GOLDBACH_RL_AUTH_CHALLENGE": "2:0.01",
                "GOLDBACH_RL_AUTH_FAIL": "3:0.01",
                "GOLDBACH_RL_DESK_UNAUTH": "2:0.01",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        spec = importlib.util.spec_from_file_location("goldbach_rl_test_server", DEPLOY / "server.py")
        app = importlib.util.module_from_spec(spec)
        app.DATA_SNAPSHOT = self.folder
        spec.loader.exec_module(app)
        self.app = app
        self.addCleanup(app.stop_background_threads)

        class QuietHandler(app.Handler):
            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_httpd)

    def _cleanup_app(self):
        _close_jsonl_loggers()
        self.app = None
        gc.collect()

    def _stop_httpd(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        if body is not None and isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw

    def test_security_headers_and_metrics_rate_limit_snapshot(self):
        status, headers, _ = self.request("GET", "/?lang=en", headers={"X-Goldbach-Client-IP": "203.0.113.10"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("referrer-policy"), "strict-origin-when-cross-origin")
        self.assertIn("camera=()", headers.get("permissions-policy", ""))
        self.assertEqual(headers.get("cross-origin-opener-policy"), "same-origin-allow-popups")

        m_status, _, m_body = self.request("GET", "/api/metrics")
        self.assertEqual(m_status, 200)
        snap = json.loads(m_body)
        self.assertEqual(snap["rate_limit"]["mode"], "enforce")
        self.assertIn("limited_total", snap["rate_limit"])
        self.assertNotIn("gateway", snap)
        self.httpd.gateway_stats = lambda: {"started": 120, "rejected": 2}
        _, _, body = self.request("GET", "/api/metrics")
        self.assertEqual(json.loads(body)["gateway"], {"started": 120, "rejected": 2})

    def test_live_request_is_visible_before_status_and_cleared_after_response(self):
        entered, release = threading.Event(), threading.Event()
        sending, finish = threading.Event(), threading.Event()
        seen = []

        def serve(handler, *args):
            entered.set()
            release.wait(5)
            handler.send_response(200)
            sending.set()
            finish.wait(5)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with patch.object(self.app.Handler, "_get_api_tasks", serve), ThreadPoolExecutor(1) as pool:
            client = pool.submit(self.request, "GET", "/api/tasks?query=private")
            try:
                for event, unlock in [(entered, release), (sending, finish)]:
                    self.assertTrue(event.wait(5))
                    status, _, body = self.request("GET", "/api/metrics")
                    self.assertEqual(status, 200)
                    self.assertNotIn(b"private", body)
                    sample = json.loads(body)
                    self.assertEqual(set(sample["inflight"]), {"tasks"})
                    seen.append((sample["inflight"]["tasks"], sample["requests"]["total"]))
                    unlock.set()
            finally:
                release.set()
                finish.set()
            self.assertEqual(client.result(timeout=5)[0], 200)
        self.assertEqual((seen[0][0]["handler"], seen[0][1]), (1, 0))
        self.assertEqual((seen[1][0]["response"], seen[1][1]), (1, 1))
        self.assertEqual(json.loads(self.request("GET", "/api/metrics")[2])["inflight"], {})

    def test_slow_track_separates_header_body_and_handler_time(self):
        # Patch only the handler and metric clocks. Socket, rate-limit and
        # thread deadlines keep using the real monotonic clock.
        with patch.object(self.app, "time") as request_clock, patch.object(self.app._metrics, "time") as body_clock:
            request_clock.monotonic.side_effect = [1.0, 1.25, 3.5]
            body_clock.monotonic.side_effect = [1.5, 2.0]
            status, _, _ = self.request("POST", "/api/track", {"key": "zhihu-question"},
                                       headers={"Origin": "https://www.goldbach.tech"})
        self.assertEqual(status, 200)
        slow = self.app.METRICS.snapshot()["latency_ms"]["by_route_group"]["platform"]["slow"]
        self.assertEqual((slow["timed"], slow["headers_ms"], slow["body_ms"], slow["handler_ms"]),
                         (1, 250, 500, 1750))

    def test_track_origin_gate_and_token_bucket(self):
        ip = "203.0.113.20"
        # Cross-site browser Origin rejected with 403 and does not increment clicks.
        st, _, _ = self.request(
            "POST",
            "/api/track",
            {"key": "zhihu-question"},
            headers={"X-Goldbach-Client-IP": ip, "Origin": "https://evil.example"},
        )
        self.assertEqual(st, 403)
        st_sfs, _, _ = self.request(
            "POST",
            "/api/track",
            {"key": "zhihu-question"},
            headers={"X-Goldbach-Client-IP": ip, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st_sfs, 403)

        # Same-site requests work up to the bucket capacity (3 total on fresh IP), then 429 with headers.
        ip2 = "203.0.113.21"
        for origin in ("https://www.goldbach.tech", "https://www.movan.tech", "https://goldbach.tech"):
            st_ok, _, _ = self.request(
                "POST",
                "/api/track",
                {"key": "zhihu-question"},
                headers={"X-Goldbach-Client-IP": ip2, "Origin": origin},
            )
            self.assertEqual(st_ok, 200)
        st_rl, hdrs_rl, body_rl = self.request(
            "POST",
            "/api/track",
            {"key": "zhihu-question"},
            headers={"X-Goldbach-Client-IP": ip2, "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st_rl, 429)
        self.assertEqual(json.loads(body_rl)["error"], "rate_limited")
        self.assertEqual(json.loads(body_rl)["bucket"], "public_track")
        self.assertTrue(int(hdrs_rl["retry-after"]) >= 1)
        self.assertEqual(hdrs_rl["x-ratelimit-limit"], "3")
        self.assertEqual(hdrs_rl["x-ratelimit-remaining"], "0")

    def test_presence_blocks_cross_site_and_caps_new_visitors_while_allowing_heartbeats(self):
        ip = "203.0.113.30"
        st_bad, _, _ = self.request(
            "POST",
            "/api/presence",
            b"",
            headers={"X-Goldbach-Client-IP": ip, "Origin": "https://attacker.test", "X-Goldbach-Visit": "a" * 32},
        )
        self.assertEqual(st_bad, 403)

        # Two fresh visitors succeed (bucket capacity = 2).
        for vid in ("1" * 32, "2" * 32):
            st, _, _ = self.request(
                "POST",
                "/api/presence",
                b"",
                headers={"X-Goldbach-Client-IP": ip, "Origin": "https://www.goldbach.tech", "X-Goldbach-Visit": vid},
            )
            self.assertEqual(st, 200)

        # Third brand-new visitor ID from the same network hits 429 (public_presence_new).
        st_new, hdrs, body = self.request(
            "POST",
            "/api/presence",
            b"",
            headers={"X-Goldbach-Client-IP": ip, "Origin": "https://www.goldbach.tech", "X-Goldbach-Visit": "3" * 32},
        )
        self.assertEqual(st_new, 429)
        self.assertEqual(json.loads(body)["bucket"], "public_presence_new")
        self.assertIn("retry-after", hdrs)

        # Existing visitor heartbeat still succeeds (200) without consuming new-visitor quota.
        st_hb, _, _ = self.request(
            "POST",
            "/api/presence",
            b"",
            headers={"X-Goldbach-Client-IP": ip, "Origin": "https://www.goldbach.tech", "X-Goldbach-Visit": "1" * 32},
        )
        self.assertEqual(st_hb, 200)

    def test_auth_challenge_and_unauth_prepare_task_are_rate_limited(self):
        ip = "203.0.113.40"
        for _ in range(2):
            st, _, _ = self.request(
                "POST",
                "/api/desk/auth-challenge",
                {"handle": "alice"},
                headers={"X-Goldbach-Client-IP": ip},
            )
            self.assertEqual(st, 200)
        st_rl, _, body_rl = self.request(
            "POST",
            "/api/desk/recover-challenge",
            {"handle": "alice"},
            headers={"X-Goldbach-Client-IP": ip},
        )
        self.assertEqual(st_rl, 429)
        self.assertEqual(json.loads(body_rl)["bucket"], "auth_challenge")

        ip2 = "203.0.113.41"
        for _ in range(2):
            st, _, _ = self.request(
                "POST",
                "/api/desk/prepare-task",
                {"gap": "L-goldbach-rl-1"},
                headers={"X-Goldbach-Client-IP": ip2},
            )
            self.assertEqual(st, 200)
        st_unauth, _, body_unauth = self.request(
            "POST",
            "/api/desk/prepare-task",
            {"gap": "L-goldbach-rl-1"},
            headers={"X-Goldbach-Client-IP": ip2},
        )
        self.assertEqual(st_unauth, 429)
        self.assertEqual(json.loads(body_unauth)["bucket"], "desk_unauth")

    def test_auth_failure_penalty_blocks_signature_brute_force(self):
        ip = "203.0.113.50"
        for _ in range(3):
            st, _, _ = self.request(
                "POST",
                "/api/verdict",
                {"lemma_id": "L-goldbach-rl-1"},
                headers={"X-Goldbach-Client-IP": ip, "X-Goldbach-Signature": "sha256=" + "0" * 64},
            )
            self.assertEqual(st, 401)
        st_blk, hdrs, body = self.request(
            "POST",
            "/api/verdict",
            {"lemma_id": "L-goldbach-rl-1"},
            headers={"X-Goldbach-Client-IP": ip, "X-Goldbach-Signature": "sha256=" + "0" * 64},
        )
        self.assertEqual(st_blk, 429)
        self.assertEqual(json.loads(body)["error"], "auth_rate_limited")
        self.assertEqual(hdrs.get("connection"), "close")

    def test_auth_failure_penalty_blocks_proofmesh_signature_brute_force(self):
        ip_post = "203.0.113.51"
        for _ in range(3):
            st, _, _ = self.request(
                "POST",
                "/api/internal/proofmesh/distributions",
                {"desk": "goldbach", "submission_id": "S1"},
                headers={
                    "X-Goldbach-Client-IP": ip_post,
                    "X-PM-Uid": "101",
                    "X-PM-Time": "1700000000",
                    "X-PM-Signature": "0" * 64,
                },
            )
            self.assertEqual(st, 401)
        st_blk, hdrs, body = self.request(
            "POST",
            "/api/internal/proofmesh/distributions",
            {"desk": "goldbach", "submission_id": "S1"},
            headers={
                "X-Goldbach-Client-IP": ip_post,
                "X-PM-Uid": "101",
                "X-PM-Time": "1700000000",
                "X-PM-Signature": "0" * 64,
            },
        )
        self.assertEqual(st_blk, 429)
        self.assertEqual(json.loads(body)["error"], "auth_rate_limited")
        self.assertEqual(json.loads(body)["bucket"], "auth_fail")
        self.assertEqual(hdrs.get("connection"), "close")

        ip_get = "203.0.113.52"
        for _ in range(3):
            st, _, _ = self.request(
                "GET",
                "/api/internal/proofmesh/credit-status?desk=goldbach&submission_id=S1",
                headers={
                    "X-Goldbach-Client-IP": ip_get,
                    "X-PM-Uid": "101",
                    "X-PM-Time": "1700000000",
                    "X-PM-Signature": "0" * 64,
                },
            )
            self.assertEqual(st, 401)
        st_blk2, hdrs2, body2 = self.request(
            "GET",
            "/api/internal/proofmesh/credit-status?desk=goldbach&submission_id=S1",
            headers={
                "X-Goldbach-Client-IP": ip_get,
                "X-PM-Uid": "101",
                "X-PM-Time": "1700000000",
                "X-PM-Signature": "0" * 64,
            },
        )
        self.assertEqual(st_blk2, 429)
        self.assertEqual(json.loads(body2)["error"], "auth_rate_limited")
        self.assertEqual(json.loads(body2)["bucket"], "auth_fail")
        self.assertGreaterEqual(int(hdrs2.get("retry-after", "0")), 1)

    def test_request_hygiene_rejects_oversized_url(self):
        st, hdrs, body = self.request(
            "GET",
            "/api/tasks?" + "a=" + ("x" * MAX_REQUEST_TARGET_LENGTH),
            headers={"X-Goldbach-Client-IP": "203.0.113.60"},
        )
        self.assertEqual(st, 414)
        self.assertEqual(json.loads(body)["error"], "uri_too_long")
        self.assertEqual(hdrs.get("connection"), "close")

    def test_request_hygiene_rejects_ambiguous_framing_over_raw_socket(self):
        raw_req = (
            b"POST /api/track HTTP/1.1\r\n"
            b"Host: www.goldbach.tech\r\n"
            b"X-Goldbach-Client-IP: 203.0.113.61\r\n"
            b"Content-Length: 20\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"\r\n"
        )
        with closing(socket.create_connection(("127.0.0.1", self.port), timeout=5)) as sock:
            sock.sendall(raw_req)
            resp = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                resp += chunk
        self.assertIn(b"HTTP/1.0 400", resp)
        self.assertIn(b'"error":"ambiguous_framing"', resp)

    def test_debounced_security_events_and_js_error_warn_throttling(self):
        ip = "203.0.113.70"
        # First 3 js-error reports succeed, then 5 more hit 429; events.jsonl should only get debounced rate_limited.
        for _ in range(3):
            st, _, _ = self.request(
                "POST",
                "/api/track",
                {"key": "js-error"},
                headers={"X-Goldbach-Client-IP": ip, "Origin": "https://www.goldbach.tech"},
            )
            self.assertEqual(st, 200)
        for _ in range(5):
            st, _, _ = self.request(
                "POST",
                "/api/track",
                {"key": "js-error"},
                headers={"X-Goldbach-Client-IP": ip, "Origin": "https://www.goldbach.tech"},
            )
            self.assertEqual(st, 429)
        events_path = self.folder / "logs" / "events.jsonl"
        self.assertTrue(events_path.is_file())
        records = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        rl_events = [r for r in records if r.get("event") == "rate_limited" and r.get("bucket") == "public_track"]
        self.assertEqual(len(rl_events), 1)
        js_events = [r for r in records if r.get("event") == "frontend_js_error"]
        self.assertEqual(len(js_events), 3)


if __name__ == "__main__":
    unittest.main()
