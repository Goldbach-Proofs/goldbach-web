"""Exercise the real runtime over loopback without catalogue, secrets or live databases."""
import base64
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import unittest

from ops.frontend_probe import check_candidate


from tests import ROOT
SHA = "a" * 40
BASIC = "Basic " + base64.b64encode(b"staging:fixture").decode("ascii")

# Record even attempts that a catch-all exception handler might otherwise hide.
AUDIT = """
from pathlib import Path
import sys
import threading

def forbidden(action):
    with (Path(__file__).parent / 'violations').open('a') as f:
        f.write(action + '\\n')
    raise RuntimeError(action)

def audit(event, args):
    if event in ('sqlite3.connect', 'socket.connect', 'socket.sendto'):
        forbidden(event)
    if event == 'open' and isinstance(args[0], str):
        if args[0].endswith(('/deploy/server.py', '/webhook', '.sqlite3', '.sqlite')):
            forbidden('unexpected file access: ' + args[0])
sys.addaudithook(audit)

start = threading.Thread.start
def checked_start(self, *args, **kwargs):
    if self.name in ('afdian-sync', 'sponsor-cdn', 'presence-counts', 'ci-v4-dispatcher'):
        forbidden(self.name)
    return start(self, *args, **kwargs)
threading.Thread.start = checked_start
(Path(__file__).parent / 'installed').touch()
"""


class MaintenanceRuntimeTests(unittest.TestCase):
    @contextmanager
    def runtime(self, environment, *, held=True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            for directory in (state, root / "credentials", root / "data", root / "release"):
                directory.mkdir()
            if held:
                subprocess.run([sys.executable, '-B', str(ROOT/'ops/phase1_gate.py'), 'hold',
                                '--environment', environment, '--state-dir', str(state), '--site-sha', SHA],
                               check=True, capture_output=True)
            if environment == "staging":
                (root / "credentials/staging-basic").write_bytes(b"staging:fixture")
            (root / "sitecustomize.py").write_text(AUDIT, encoding="utf-8")
            env = dict(PATH=os.environ["PATH"], HOME=tmp, PYTHONPATH=tmp,
                       DATA_ROOT=str(root / "data"), RELEASE_ROOT=str(root / "release"),
                       CREDENTIALS_DIRECTORY=str(root / "credentials"), STATE_DIRECTORY=str(state),
                       WEB_ENV=environment, SITE_SHA=SHA, PUBLIC_ORIGIN="http://127.0.0.1",
                       GOLDBACH_STATIC_CDN="0", GOLDBACH_IMAGE_CDN="0")
            with (root / "runtime.log").open("w+") as log, subprocess.Popen(
                [sys.executable, "-B", str(ROOT / "ops/runtime.py")], cwd=ROOT,
                env=env, stdout=subprocess.PIPE, stderr=log, text=True,
            ) as proc:
                try:
                    with selectors.DefaultSelector() as ready:
                        ready.register(proc.stdout, selectors.EVENT_READ)
                        self.assertTrue(ready.select(15), "Maintenance server did not start")
                    line = proc.stdout.readline().strip()
                    if not line.isdigit():
                        log.seek(0)
                        self.fail("Invalid runtime port: " + line + "\n" + log.read())
                    self.assertTrue((root / "installed").is_file())
                    yield lambda: HTTPConnection("127.0.0.1", int(line), timeout=5)
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            violations = root / "violations"
            if violations.exists():
                self.fail(violations.read_text())
            unexpected = [p.name for p in state.rglob("*")
                          if p.is_file() and (".sqlite" in p.name or p.name == "ip-count.key")]
            self.assertEqual(unexpected, [])

    def request(self, connect, method, path, status, headers=None):
        with closing(connect()) as conn:
            body = b'{"key":"copy-home-prompt"}' if method in {"POST", "PUT", "PATCH"} else None
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, (method, path, data[:200]))
            if method == "HEAD":
                self.assertEqual(data, b"")
            return response.headers, data

    def test_production_identity_and_both_candidate_hosts(self):
        with self.runtime("production") as connect:
            for host in ("www.goldbach.tech", "www.movan.tech"):
                with self.subTest(host=host):
                    headers = {"Host": host}
                    check_candidate(connect, SHA, headers=headers)
                    _, body = self.request(connect, "GET", "/health", 200, headers)
                    health = json.loads(body)
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["site_revision"], SHA)
                    self.assertIs(health["maintenance"], True)
                    self.assertIs(health["writes_enabled"], False)
                    self.request(connect, "HEAD", "/health", 200, headers)
                    for path in ("/", "/?lang=zh"):
                        result, body = self.request(connect, "GET", path, 200, headers)
                        self.assertIn("no-store", result.get("Cache-Control", ""))
                        self.assertIn("服务器维护中", body.decode())
                        self.assertIn(b'href="site.css"', body)
                        self.assertNotIn(b"<script", body.lower())
                        self.assertNotIn("Set-Cookie", result)
                    self.request(connect, "HEAD", "/", 200, headers)

    def test_empty_unapproved_site_fails_health_without_advertising_manual_maintenance(self):
        with self.runtime('production', held=False) as connect:
            for path in ('/', '/api/tasks', '/health'):
                _, body = self.request(connect, 'GET', path, 503)
                self.assertNotIn('服务器维护中'.encode(), body)
                if path == '/health':
                    self.assertFalse(json.loads(body)['maintenance'])
                    self.assertFalse(json.loads(body)['writes_enabled'])

    def test_every_request_stays_out_of_the_app(self):
        with self.runtime("production") as connect:
            cases = [
                ("GET", "/problems/erdos/"), ("GET", "/api/overview?lang=zh"),
                ("GET", "/api/graph/summary"), ("GET", "/api/v1/jobs"),
                ("GET", "/api/presence"), ("HEAD", "/api/track"),
                ("GET", "/auth/zhihu/callback?code=test"), ("GET", "/versions"),
                ("POST", "/"), ("POST", "/health"), ("POST", "/api/track"),
                ("POST", "/api/desk/claim"), ("POST", "/api/desk/submit-direct"),
                ("POST", "/api/desk/display-renew"), ("POST", "/api/verdict"),
                ("POST", "/auth/zhihu/start"), ("POST", "/api/desk/assembly-complete"),
                ("POST", "/problems/erdos/api/desk/claim"), ("POST", "/api/v1/worker/lease"),
                ("POST", "/api/v1/worker/jobs/fixture/result"),
                ("POST", "/api/sponsors/afdian"), ("POST", "/api/presence"),
                ("PUT", "/api/v1/tasks/x"), ("PATCH", "/api/v1/tasks/x"),
                ("DELETE", "/api/v1/tasks/x"), ("OPTIONS", "/api/desk/claim"),
            ]
            for method, path in cases:
                with self.subTest(method=method, path=path):
                    headers, _ = self.request(connect, method, path, 503)
                    self.assertIn("no-store", headers.get("Cache-Control", ""))
                    self.assertTrue(headers.get("Retry-After"))
                    self.assertNotIn("Set-Cookie", headers)
            self.request(connect, "GET", "/health", 200)

    def test_staging_still_requires_basic_auth_before_maintenance(self):
        with self.runtime("staging") as connect:
            for method, path in (("GET", "/"), ("GET", "/health"), ("POST", "/api/track")):
                with self.subTest(method=method, path=path):
                    headers, _ = self.request(connect, method, path, 401)
                    self.assertIn("Basic", headers.get("WWW-Authenticate", ""))
            self.request(connect, "HEAD", "/health", 401, {"Authorization": "Basic invalid"})
            check_candidate(connect, SHA, headers={"Authorization": BASIC})
            headers = {"Authorization": "Bearer fixture", "X-Goldbach-Staging-Auth": BASIC}
            _, body = self.request(connect, "GET", "/health", 200, headers)
            self.assertIs(json.loads(body)["maintenance"], True)
            self.request(connect, "POST", "/api/desk/submit-direct", 503, headers)


if __name__ == "__main__":
    unittest.main()
