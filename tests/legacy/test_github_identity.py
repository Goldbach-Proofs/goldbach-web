import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from deploy import github_identity as identity
from tests.legacy import _legacy_cli_fixture as cli


class GithubOwnershipTests(unittest.TestCase):
    def setUp(self):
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
        with (patch.object(identity.urllib.request, "build_opener") as opener,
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

        with (patch.object(identity.urllib.request, "build_opener") as opener,
              patch.object(identity.time, "sleep") as sleep,
              self.assertLogs(level="WARNING")):
            opener.return_value.open.side_effect = HTTPError(
                "https://github.com/login/device/code", 400, "Bad Request", {}, None,
            )
            with self.assertRaisesRegex(identity.GithubProofError, "github_unavailable"):
                identity.github_json("https://github.com/login/device/code")
        self.assertEqual(opener.return_value.open.call_count, 1)
        sleep.assert_not_called()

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
