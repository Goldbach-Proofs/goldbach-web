"""Local HTTPS desk for the optional catalogue integration tests."""
import gzip
import hashlib
import hmac
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPSConnection
from pathlib import Path

from tests import DEPLOY, ROOT

if "GOLDBACH_TEST_DATA" not in os.environ:
    raise unittest.SkipTest("Set GOLDBACH_TEST_DATA to the isolated catalogue snapshot for scale tests")
CATALOGUE = Path(os.environ["GOLDBACH_TEST_DATA"])
PROBLEMS = json.loads((CATALOGUE / "problems.json").read_text(encoding="utf-8"))


class DeskServerTestCase(unittest.TestCase):
    def configure_catalogue(self, folder):
        pass

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = folder
        self.secret = secrets.token_hex(32).encode()
        (folder / "webhook").write_bytes(self.secret)
        (folder / "china-apnic.txt").write_bytes(b"")
        for source in ("deploy/server.py", "deploy/site.js", "deploy/site.css", "deploy/desk.py", "deploy/reductions.py", "deploy/model-aliases.json", "deploy/agent-icons.svg", "deploy/landau.py", "deploy/presence.py", "deploy/qr.py", "deploy/join.txt", "deploy/join-zh.txt",
                       "deploy/zhihu_oauth.py", "deploy/sponsors.py", "deploy/participant_billing.py",
                       "deploy/donations.py", "deploy/donations.css",
                       "deploy/github_identity.py", "deploy/zh.html", "deploy/en.html",
                       "research/gaps.json", "research/problems.json"):
            shutil.copy(CATALOGUE / Path(source).name if source.startswith("research/") else ROOT / source, folder)
        shutil.copytree(DEPLOY / "web", folder / "web")
        self.configure_catalogue(folder)
        openssl = os.environ.get("OPENSSL") or shutil.which("openssl")
        if not openssl and shutil.which("git"):
            git_openssl = Path(shutil.which("git")).parents[1] / "usr/bin/openssl.exe"
            if git_openssl.is_file():
                openssl = str(git_openssl)
        if not openssl:
            self.fail("Install OpenSSL or set OPENSSL to its executable to run the HTTPS scale test")
        subprocess.run([
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", "privkey.pem", "-out", "fullchain.pem",
        ], cwd=folder, check=True, capture_output=True)
        self.context = ssl.create_default_context(cafile=str(folder / "fullchain.pem"))

        # Use the production TLS/thread/SQLite handlers with a random loopback port and test-only state.
        launcher = """
import gzip, json, re
from urllib.parse import urlsplit, parse_qs
from server import Server, Handler, DESKS, research_status

class FixtureHandler(Handler):
    def log_request(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        match = re.fullmatch(r'(?:/problems/([a-z-]+))?/fixture-status', url.path)
        if match:
            view = parse_qs(url.query).get('view', [])
            data = research_status(DESKS[match[1] or 'goldbach'], compact=bool(view), board=view == ['board-gzip'])
            body = json.dumps(data).encode()
            if view:
                return self.reply(200, gzip.compress(body), encoding='gzip')
            return self.reply(200, body)
        return super().do_GET()

with Server(('127.0.0.1', 0), FixtureHandler) as server:
    print(server.server_port, flush=True)
    server.serve_forever()
"""
        self.server = subprocess.Popen(
            [sys.executable, "-B", "-c", launcher], cwd=folder,
            env={**os.environ, "CREDENTIALS_DIRECTORY": str(folder), "STATE_DIRECTORY": str(folder)},
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_server)
        self.port = int(self.server.stdout.readline())

    def stop_server(self):
        self.server.terminate()
        self.server.wait(timeout=10)
        self.server.stdout.close()

    def request(self, path, body=None, *, token=None, signed=False, ip=None, ticket=None, auth=None, extra_headers=None, expected=200, text=False):
        raw = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if auth:
            headers["X-Goldbach-Auth"] = auth
        if signed:
            headers["X-Goldbach-Signature"] = "sha256=" + hmac.new(self.secret, raw, hashlib.sha256).hexdigest()
        if ip:
            # The production proxy supplies this header to the loopback upstream.
            headers["X-Goldbach-Client-IP"] = ip
        if ticket:
            headers["X-Goldbach-Fleet"] = ticket
        if extra_headers:
            headers.update(extra_headers)
        with closing(HTTPSConnection("127.0.0.1", self.port, timeout=45, context=self.context)) as conn:
            conn.request("POST" if raw is not None else "GET", path, body=raw, headers=headers)
            response = conn.getresponse()
            if text:
                self.assertEqual(response.status, expected, path)
                return response.read().decode("utf-8")
            result = (json.loads(gzip.decompress(response.read())) if response.getheader("Content-Encoding") == "gzip"
                      else json.load(response))
            self.assertEqual(response.status, expected, (path, result.get("error")))
            return result
