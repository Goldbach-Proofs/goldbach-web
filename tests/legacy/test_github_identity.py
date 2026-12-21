import io
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from deploy import github_identity as identity
from deploy.web import http_pool
from tests.legacy import _legacy_cli_fixture as cli


class GithubOwnershipTests(unittest.TestCase):
    def setUp(self):
        identity._reset_proxy_state()
        self.addCleanup(identity._reset_proxy_state)
        self.challenge = identity.new_challenge()
        self.gist = "a" * 32
        self.url = f"https://gist.github.com/Example/{self.gist}"
        self.file = {"truncated": False, "content": identity.proof_text(self.challenge, "Example")}
        self.owner = {"id": 871, "type": "User", "login": "Example"}
        self.data = {"id": self.gist, "owner": self.owner, "files": {identity.PROOF_FILENAME: self.file}}

    def verify(self, gist=None):
        with patch.object(identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(self.data).encode())
            result = identity.verify_gist(gist or self.url, self.challenge, "example")
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, f"https://api.github.com/gists/{self.gist}")
            self.assertNotIn("Authorization", req.headers)
            return result

    def test_exact_challenge_and_user_for_web_and_cli(self):
        self.assertEqual(self.verify(), (871, "example"))
        self.file["content"] += "\r\n"
        self.assertEqual(self.verify(self.gist), (871, "example"))

    def test_wrong_owner_challenge_and_truncation(self):
        for obj, key, invalid in (
            (self.owner, "login", "impostor"),
            (self.owner, "id", True),
            (self.owner, "type", "Bot"),
            (self.file, "truncated", True),
            (self.file, "content", identity.proof_text(identity.new_challenge(), "Example")),
            (self.data, "id", "b" * 32),
        ):
            with self.subTest(key=key), patch.dict(obj, {key: invalid}):
                with self.assertRaises(identity.GithubProofError) as caught:
                    self.verify()
                self.assertEqual(caught.exception.status, 422)

    def test_untrusted_url_never_fetched(self):
        for url in ("https://gist.github.com.example.org/" + self.gist, "https://example.org/" + self.gist,
                    "https://gist.github.com@example.org/" + self.gist, self.url + "?v=2",
                    "http://gist.github.com/Example/" + self.gist, self.gist + "/../../other"):
            with self.subTest(url=url), patch.object(identity.urllib.request, "build_opener") as opener:
                with self.assertRaises(identity.GithubProofError) as caught:
                    identity.verify_gist(url, self.challenge, "example")
                self.assertEqual(caught.exception.status, 400)
                opener.assert_not_called()

    def test_upstream_failures_leave_challenge_retryable(self):
        for http_code, status in ((403, 503), (404, 422), (429, 503), (500, 503), (302, 503)):
            with self.subTest(http_code=http_code), patch.object(identity.urllib.request, "build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError(self.url, http_code, "", {}, None)
                with self.assertRaises(identity.GithubProofError) as caught:
                    identity.verify_gist(self.gist, self.challenge, "Example")
                self.assertEqual(caught.exception.status, status)

    def test_lease_recovery_purpose_is_domain_separated(self):
        recover_text = identity.proof_text(self.challenge, "Example", purpose="lease_recover")
        self.assertNotEqual(recover_text, self.file["content"])
        with patch.object(identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(self.data).encode())
            with self.assertRaises(identity.GithubProofError) as caught:
                identity.verify_gist(self.url, self.challenge, "example", purpose="lease_recover")
            self.assertEqual(caught.exception.status, 422)

        self.file["content"] = recover_text
        with patch.object(identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(self.data).encode())
            self.assertEqual(
                identity.verify_gist(self.url, self.challenge, "example", purpose="lease_recover"),
                (871, "example"),
            )
        with patch.object(identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(self.data).encode())
            with self.assertRaises(identity.GithubProofError) as caught:
                identity.verify_gist(self.url, self.challenge, "example", purpose="zhihu_link")
            self.assertEqual(caught.exception.status, 422)

    def test_github_json_retries_transient_errors_and_logs_without_secrets(self):
        secret_tok = "gho_super_secret_token_value"
        secret_code = "device_code_super_secret_value"
        with (patch.object(identity.urllib.request, "getproxies", return_value={}),
              patch.object(identity.urllib.request, "build_opener") as opener,
              patch.object(identity.time, "sleep") as sleep,
              self.assertLogs(level="WARNING") as logs):
            opener.return_value.open.side_effect = [
                TimeoutError("timed out"),
                HTTPError("https://github.com/login/device/code", 502, "Bad Gateway", {}, None),
                io.BytesIO(b'{"ok": true}'),
            ]
            res = identity.github_json(
                "https://github.com/login/device/code",
                form={"device_code": secret_code},
                token=secret_tok,
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(opener.return_value.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        joined = "\n".join(logs.output)
        self.assertIn("github.com/login/device/code", joined)
        self.assertIn("TimeoutError", joined)
        self.assertIn("HTTP 502", joined)
        self.assertNotIn(secret_tok, joined)
        self.assertNotIn(secret_code, joined)

        with (patch.object(identity.urllib.request, "getproxies", return_value={}),
              patch.object(identity.urllib.request, "build_opener") as opener,
              patch.object(identity.time, "sleep") as sleep,
              self.assertLogs(level="WARNING")):
            opener.return_value.open.side_effect = HTTPError(
                "https://github.com/login/device/code", 400, "Bad Request", {}, None,
            )
            with self.assertRaisesRegex(identity.GithubProofError, "github_unavailable"):
                identity.github_json("https://github.com/login/device/code")
        self.assertEqual(opener.return_value.open.call_count, 1)
        sleep.assert_not_called()

    @staticmethod
    def _is_direct_opener_call(call):
        return any(
            isinstance(h, identity.urllib.request.ProxyHandler) and h.proxies == {}
            for h in call.args
        )

    def test_github_json_falls_back_to_direct_with_cooldown_and_recovers_proxy(self):
        clock = [100.0]
        proxy_secret = "proxy_secret_pass_value"
        proxies = {"https": f"http://user:{proxy_secret}@127.0.0.1:7890"}
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=False),
              patch.dict(os.environ, {
                  "GOLDBACH_GITHUB_DIRECT_FALLBACK": "1",
                  "GOLDBACH_GITHUB_PROXY_COOLDOWN_S": "60",
              }, clear=False),
              patch.object(identity.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(identity.time, "sleep") as sleep,
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING") as logs):
            build.return_value.open.side_effect = [
                URLError(ssl.SSLEOFError(8, f"EOF via {proxy_secret}")),
                io.BytesIO(b'{"via": "direct1"}'),
                io.BytesIO(b'{"via": "direct2"}'),
                io.BytesIO(b'{"via": "proxy_recovered"}'),
            ]
            # Call 1: proxy fails -> immediate direct fallback (no sleep), activates 60s cooldown.
            res1 = identity.github_json("https://github.com/login/device/code")
            self.assertEqual(res1, {"via": "direct1"})
            self.assertEqual(sleep.call_count, 0)
            self.assertFalse(self._is_direct_opener_call(build.call_args_list[0]))
            self.assertTrue(self._is_direct_opener_call(build.call_args_list[1]))
            self.assertTrue(any(isinstance(h, http_pool.PooledHTTPSHandler) for h in build.call_args_list[1].args))

            # Call 2 during cooldown: goes straight to direct on attempt 1.
            clock[0] = 120.0
            res2 = identity.github_json("https://github.com/login/oauth/access_token", form={"grant_type": "x"})
            self.assertEqual(res2, {"via": "direct2"})
            self.assertTrue(self._is_direct_opener_call(build.call_args_list[2]))

            # Call 3 after cooldown expires: probes proxy again and stays on proxy once healthy.
            clock[0] = 161.0
            res3 = identity.github_json("https://github.com/login/device/code")
            self.assertEqual(res3, {"via": "proxy_recovered"})
            self.assertFalse(self._is_direct_opener_call(build.call_args_list[3]))

        joined = "\n".join(logs.output)
        self.assertIn("via proxy failed with URLError(SSLEOFError,errno=8)", joined)
        self.assertIn("succeeded via direct fallback", joined)
        self.assertNotIn(proxy_secret, joined)

    def test_github_json_cooldown_falls_back_to_proxy_when_direct_fails(self):
        clock = [200.0]
        proxies = {"https": "http://127.0.0.1:7890"}
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=False),
              patch.dict(os.environ, {"GOLDBACH_GITHUB_DIRECT_FALLBACK": "1"}, clear=False),
              patch.object(identity.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(identity.time, "sleep") as sleep,
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING") as logs):
            identity._mark_proxy_bypassed("github.com", 60.0)
            build.return_value.open.side_effect = [
                URLError(ConnectionRefusedError(111, "Connection refused")),
                io.BytesIO(b'{"via": "proxy_backup"}'),
                io.BytesIO(b'{"via": "proxy_next"}'),
            ]
            res1 = identity.github_json("https://github.com/login/device/code")
            self.assertEqual(res1, {"via": "proxy_backup"})
            self.assertEqual(sleep.call_count, 0)
            self.assertTrue(self._is_direct_opener_call(build.call_args_list[0]))
            self.assertFalse(self._is_direct_opener_call(build.call_args_list[1]))
            # Cooldown must be cleared once proxy recovers.
            res2 = identity.github_json("https://github.com/login/device/code")
            self.assertEqual(res2, {"via": "proxy_next"})
            self.assertFalse(self._is_direct_opener_call(build.call_args_list[2]))

        joined = "\n".join(logs.output)
        self.assertIn("URLError(ConnectionRefusedError,errno=111)", joined)
        self.assertIn("succeeded via proxy fallback", joined)

    def test_github_json_respects_disable_flag_no_proxy_and_non_proxy_http_errors(self):
        proxies = {"https": "http://127.0.0.1:7890"}
        # Disabled via env: stays on proxy for all 3 attempts.
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=False),
              patch.dict(os.environ, {"GOLDBACH_GITHUB_DIRECT_FALLBACK": "0"}, clear=False),
              patch.object(identity.time, "sleep") as sleep,
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING")):
            build.return_value.open.side_effect = URLError("secret-string-reason")
            with self.assertRaisesRegex(identity.GithubProofError, "github_unavailable"):
                identity.github_json("https://github.com/login/device/code")
            self.assertEqual(build.call_count, 3)
            self.assertTrue(all(not self._is_direct_opener_call(c) for c in build.call_args_list))
            self.assertEqual(sleep.call_count, 2)

        # HTTP 429 from GitHub must retry proxy without switching to direct or arming cooldown.
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=False),
              patch.dict(os.environ, {"GOLDBACH_GITHUB_DIRECT_FALLBACK": "1"}, clear=False),
              patch.object(identity.time, "sleep") as sleep,
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING")):
            build.return_value.open.side_effect = [
                HTTPError("https://github.com/login/device/code", 429, "Too Many Requests", {}, None),
                io.BytesIO(b'{"ok": true}'),
            ]
            self.assertEqual(identity.github_json("https://github.com/login/device/code"), {"ok": True})
            self.assertTrue(all(not self._is_direct_opener_call(c) for c in build.call_args_list))
            self.assertEqual(sleep.call_count, 1)
            self.assertFalse(identity._is_proxy_bypassed("github.com"))

        # String URLError reason must never leak into logs.
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=True),
              patch.object(identity.time, "sleep"),
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING") as logs):
            build.return_value.open.side_effect = URLError("http://alice:topsecret@proxy:7890")
            with self.assertRaisesRegex(identity.GithubProofError, "github_unavailable"):
                identity.github_json("https://api.github.com/user")
            self.assertTrue(all(not self._is_direct_opener_call(c) for c in build.call_args_list))
        self.assertNotIn("topsecret", "\n".join(logs.output))

    def test_verify_gist_falls_back_to_direct_on_proxy_failure(self):
        proxies = {"https": "http://127.0.0.1:7890"}
        with (patch.object(identity.urllib.request, "getproxies", return_value=proxies),
              patch.object(identity.urllib.request, "proxy_bypass", return_value=False),
              patch.dict(os.environ, {"GOLDBACH_GITHUB_DIRECT_FALLBACK": "1"}, clear=False),
              patch.object(identity.urllib.request, "build_opener") as build,
              self.assertLogs(level="WARNING") as logs):
            build.return_value.open.side_effect = [
                URLError(TimeoutError("timed out")),
                io.BytesIO(json.dumps(self.data).encode()),
            ]
            self.assertEqual(identity.verify_gist(self.url, self.challenge, "example"), (871, "example"))
            self.assertEqual(build.call_count, 2)
            self.assertFalse(self._is_direct_opener_call(build.call_args_list[0]))
            self.assertTrue(self._is_direct_opener_call(build.call_args_list[1]))
            self.assertTrue(identity._is_proxy_bypassed("api.github.com"))
        joined = "\n".join(logs.output)
        self.assertIn("api.github.com/gists", joined)
        self.assertNotIn(self.gist, joined)
        self.assertNotIn(self.challenge, joined)

    def test_real_opener_switches_from_proxy_tunnel_to_direct_pool_on_eof(self):
        pool = http_pool.ConnectionPool()
        created = []

        class _FakeResp:
            status = 200
            reason = "OK"
            headers = {"Content-Type": "application/json"}
            will_close = False
            length = 0
            chunked = False

            def __init__(self, payload):
                self._payload = payload
                self._closed = False

            def read(self, amt=None):
                self._closed = True
                return self._payload

            def isclosed(self):
                return self._closed

            def close(self):
                self._closed = True

        class _FakeConn:
            def __init__(self, host, timeout):
                self.host = host
                self.timeout = timeout
                self.tunnel = None
                self.sock = None
                self.calls = 0

            def set_tunnel(self, host, headers=None):
                self.tunnel = (host, headers)

            def request(self, method, selector, data=None, headers=None, encode_chunked=False):
                self.calls += 1
                if self.host == "127.0.0.1:7890":
                    raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")

            def getresponse(self):
                return _FakeResp(b'{"ok": true}')

            def close(self):
                self.sock = None

        class _SpyHTTPSHandler(http_pool.PooledHTTPSHandler):
            def __init__(self):
                super().__init__(pool=pool)

            def _new_connection(self, host, timeout):
                conn = _FakeConn(host, timeout)
                created.append(conn)
                return conn

        with (patch.dict(os.environ, {
                  "HTTPS_PROXY": "http://127.0.0.1:7890",
                  "NO_PROXY": "api.github.com",
                  "GOLDBACH_GITHUB_DIRECT_FALLBACK": "1",
                  "GOLDBACH_GITHUB_PROXY_COOLDOWN_S": "60",
              }, clear=False),
              patch.object(http_pool, "PooledHTTPSHandler", _SpyHTTPSHandler),
              self.assertLogs(level="WARNING") as logs):
            # Call 1: proxy tunnel fails with SSLEOFError -> immediate direct fallback succeeds.
            self.assertEqual(identity.github_json("https://github.com/login/device/code"), {"ok": True})
            # Call 2 (in cooldown): bypasses proxy and reuses pooled direct connection.
            self.assertEqual(identity.github_json("https://github.com/login/oauth/access_token", form={"a": "b"}), {"ok": True})
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0].host, "127.0.0.1:7890")
        self.assertEqual(created[0].tunnel[0], "github.com")
        self.assertEqual(created[1].host, "github.com")
        self.assertIsNone(created[1].tunnel)
        self.assertEqual(created[1].calls, 2)
        self.assertIn("URLError(SSLEOFError,errno=8)", "\n".join(logs.output))

class GithubDeviceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.auth = identity.GithubDeviceAuth(Path(directory) / "devices.sqlite", "Iv1test12345")
        self.clock = self.enterContext(patch.object(identity.time, "time", return_value=1000))
        self.github = self.enterContext(patch.object(identity, "github_json"))
        self.github.return_value = {"device_code": "a" * 40, "user_code": "ABCD-1234",
                                    "expires_in": 900, "interval": 5}
        self.ticket = self.auth.start("contributor:goldbach", "test-network", "alice")["ticket"]

    def test_pending_rate_limit_purpose_and_single_use(self):
        with self.assertRaisesRegex(identity.GithubProofError, "github_device_expired"):
            self.auth.poll("zhihu:other-session", self.ticket)
        self.assertEqual(self.auth.poll("contributor:goldbach", self.ticket)["retry_after"], 8)
        self.assertEqual(self.github.call_count, 1)
        self.clock.return_value = 1008
        self.github.return_value = {"error": "slow_down"}
        pending = self.auth.poll("contributor:goldbach", self.ticket)
        self.assertEqual(pending["retry_after"], 13)
        self.clock.return_value = 1021
        self.github.side_effect = [{"access_token": "fixture-token"}, {"id": 23, "login": "Alice", "type": "User"}]
        verified = self.auth.poll("contributor:goldbach", self.ticket)
        self.assertEqual(verified, {"state": "authorized", "github_uid": 23, "handle": "alice"})
        self.github.assert_called_with("https://api.github.com/user", token="fixture-token")
        with self.assertRaisesRegex(identity.GithubProofError, "github_device_expired"):
            self.auth.poll("contributor:goldbach", self.ticket)

    def test_wrong_github_account_cannot_authorize(self):
        self.clock.return_value = 1008
        self.github.side_effect = [{"access_token": "fixture-token"}, {"id": 27, "login": "bob", "type": "User"}]
        with self.assertRaisesRegex(identity.GithubProofError, "github_account_mismatch"):
            self.auth.poll("contributor:goldbach", self.ticket)
        with self.assertRaisesRegex(identity.GithubProofError, "github_device_expired"):
            self.auth.poll("contributor:goldbach", self.ticket)

    def test_cli_first_time_authorization_caches_goldbach_pass(self):
        receipt = {"handle": "alice", "github_uid": 23, "expires_at": 8000, "contributor_pass": "site-fixture"}
        start = {"state": "authorization_pending", "ticket": self.ticket, "user_code": "ABCD-1234",
                 "verification_uri": identity.GITHUB_DEVICE_URL, "expires_at": 1900, "retry_after": 8}
        with (patch.object(cli, "desk", side_effect=[start, {"state": "authorization_pending", "retry_after": 8},
                                                    receipt]) as desk,
              patch.object(cli, "load_cached_contributor_pass", return_value=None),
              patch.object(cli, "save_cached_contributor_pass") as save, patch.object(cli.time, "sleep"),
              patch("sys.stderr", new_callable=io.StringIO)):
            self.assertEqual(cli.ensure_contributor_pass("goldbach", "alice"), "site-fixture")
        self.assertEqual([item.args[0] for item in desk.call_args_list],
                         ["auth-device-start", "auth-device-poll", "auth-device-poll"])
        save.assert_called_once_with("alice", "site-fixture", 23, 8000)

    def test_failed_start_refunds_rate_limit_slot(self):
        self.github.side_effect = identity.GithubProofError("github_unavailable", 503)
        for _ in range(10):
            with self.assertRaisesRegex(identity.GithubProofError, "github_unavailable"):
                self.auth.start("contributor:goldbach", "net-retry", "alice")
        self.github.side_effect = None
        self.github.return_value = {"device_code": "b" * 40, "user_code": "EFGH-5678",
                                    "expires_in": 900, "interval": 5}
        started = self.auth.start("contributor:goldbach", "net-retry", "alice")
        self.assertEqual(started["user_code"], "EFGH-5678")

    def test_cli_device_poll_rides_out_transient_503(self):
        receipt = {"handle": "alice", "github_uid": 23, "expires_at": 8000, "contributor_pass": "site-fixture"}
        start = {"state": "authorization_pending", "ticket": self.ticket, "user_code": "ABCD-1234",
                 "verification_uri": identity.GITHUB_DEVICE_URL, "expires_at": 1900, "retry_after": 8}
        with (patch.object(cli, "desk", side_effect=[
                  start,
                  cli.DeskRefusal("auth-device-poll", 503, "github_unavailable"),
                  cli.DeskRefusal("auth-device-poll", 503, "github_unavailable"),
                  {"state": "authorization_pending", "retry_after": 8},
                  receipt,
              ]) as desk,
              patch.object(cli.time, "time", return_value=1000),
              patch.object(cli.time, "sleep"),
              patch("sys.stderr", new_callable=io.StringIO) as err):
            result = cli.authorize_contributor_device("goldbach", "alice")
        self.assertEqual(result, receipt)
        self.assertEqual(desk.call_count, 5)
        self.assertIn("retrying authorization poll", err.getvalue())
