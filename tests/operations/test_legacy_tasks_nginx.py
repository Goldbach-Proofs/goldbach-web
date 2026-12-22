"""Exercise both gateway configs with real Nginx and an isolated loopback origin."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

CONFIG = Path(__file__).resolve().parents[2] / "ops/nginx"
NGINX = os.environ.get("NGINX_BIN") or shutil.which("nginx")
URL = "https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest"
PHRASE = "Gone - Upgrade goldbach-proofs-cli to the latest version at " + URL


@unittest.skipUnless(NGINX, "Nginx required for the gateway integration test")
class UpgradeGateway(unittest.TestCase):
    def test_staging_and_public_list_routes(self):
        for staging in (True, False):
            with self.subTest(staging=staging), tempfile.TemporaryDirectory() as root:
                self.run_gateway(Path(root), staging)

    def run_gateway(self, root, staging):
        calls = []

        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers))
                # An unavailable origin must never poison the notice cache.
                if len(calls) == 1:
                    self.send_response(503)
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    return
                self.send_response(410, PHRASE)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Request-Id", "origin-request")
                self.end_headers()
                self.wfile.write(b'{"error":"endpoint_retired"}')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin:
            thread = threading.Thread(target=origin.serve_forever, daemon=True)
            thread.start()
            try:
                self.check_requests(root, staging, origin.server_port)
            finally:
                origin.shutdown()
                thread.join()
        self.assertEqual(len(calls), 2)
        for path, headers in calls:
            self.assertEqual(path, "/api/tasks")
            for name in ("Authorization", "Cookie", "X-Goldbach-Auth", "X-Goldbach-Token"):
                self.assertIsNone(headers.get(name))
            self.assertEqual(headers.get("X-Goldbach-Staging-Auth"), "fixture" if staging else None)

    def check_requests(self, root, staging, upstream_port):
        name = "staging" if staging else "production"
        upstream = "goldbach_staging_compose" if staging else "goldbach_prod_compose"
        http = (CONFIG / "legacy-tasks-http.conf").read_text().replace(
            "/var/cache/nginx/goldbach-legacy-tasks", str(root / "cache"))
        location = (CONFIG / f"legacy-tasks-{name}.inc").read_text().replace(
            "include /etc/nginx/goldbach/legacy-tasks.inc;", f'include "{CONFIG}/legacy-tasks.inc";')
        (root / "logs").mkdir()
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        conf = root / "nginx.conf"
        conf.write_text(f"""daemon off;
master_process off;
pid {root}/nginx.pid;
events {{}}
http {{
    access_log off;
    client_body_temp_path {root}/client;
    proxy_temp_path {root}/proxy;
    fastcgi_temp_path {root}/fastcgi;
    scgi_temp_path {root}/scgi;
    uwsgi_temp_path {root}/uwsgi;
    {http}
    upstream {upstream} {{ server 127.0.0.1:{upstream_port}; }}
    server {{
        listen 127.0.0.1:{port};
        set $goldbach_page_auth fixture;
        {location}
        location / {{ return 404; }}
    }}
}}
""")
        with subprocess.Popen([NGINX, "-e", "stderr", "-p", str(root) + "/", "-c", str(conf)]) as proc:
            try:
                for _ in range(100):
                    self.assertIsNone(proc.poll(), "nginx failed to start")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.02)

                def request(method, path, status):
                    conn = HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        conn.request(method, path, headers={
                            "Authorization": "Bearer private", "Cookie": "session=private",
                            "X-Goldbach-Auth": "private", "X-Goldbach-Token": "private",
                            "X-Goldbach-Staging-Auth": "private",
                        })
                        res = conn.getresponse()
                        body = res.read()
                        self.assertEqual(res.status, status, path)
                        if status == 410:
                            self.assertEqual(res.reason, PHRASE)
                            self.assertIn(URL, res.getheader("X-Goldbach-Hint", ""))
                            self.assertIsNone(res.getheader("X-Request-Id"))
                            self.assertEqual(body, b"" if method == "HEAD" else b'{"error":"endpoint_retired"}')
                    finally:
                        conn.close()

                request("GET", "/api/tasks?limit=3", 503)
                request("GET", "/problems/legendre/api/tasks?view=compact", 410)
                request("GET", "/api/tasks?limit=1&view=full", 410)
                request("HEAD", "/problems/erdos/api/tasks?limit=1", 410)
                request("GET", "/goldbach/api/tasks", 404 if staging else 410)
                request("GET", "/goldbach/problems/legendre/api/tasks", 404 if staging else 410)
                request("POST", "/api/tasks", 405)
                for path in ("/api/v1/tasks", "/api/task", "/api/tasks/extra", "/api/task-page"):
                    request("GET", path, 404)
            finally:
                if proc.poll() is None:
                    proc.terminate()
