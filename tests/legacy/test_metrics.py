"""Run with python -m unittest tests.legacy.test_metrics -v (Python 3.11+ and OpenSSL)."""

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPSConnection

from tests.legacy.test_desk_scale import DeskServerTestCase


# Counting happens in Handler.log_request, so the fixture must silence log_message
# instead of log_request. The inherited launcher overrides log_request and would
# bypass the counters entirely.
LAUNCHER = """
from server import Server, Handler

class FixtureHandler(Handler):
    def log_message(self, *args):
        pass

with Server(('127.0.0.1', 0), FixtureHandler) as server:
    print(server.server_port, flush=True)
    server.serve_forever()
"""

# Exercises Metrics directly inside the server's own import environment.
PROBE = """
import json
from concurrent.futures import ThreadPoolExecutor
from server import Metrics

results = {}
m = Metrics()
for code, expected_status, expected_class in (
    (200, "200", "2xx"), ("404", "404", "4xx"), ("-", "unknown", "other"),
    (None, "unknown", "other"), ("abc", "unknown", "other"), (999, "unknown", "other"),
    (99, "unknown", "other"), (599, "599", "5xx"), (True, "unknown", "other"),
    (200.0, "unknown", "other"), ("\\u00b2", "unknown", "other"),
):
    before = m.snapshot()["requests"]
    m.record("GET", "/health", code)
    after = m.snapshot()["requests"]
    results[f"code={code!r}"] = [
        after["by_status"].get(expected_status, 0) - before["by_status"].get(expected_status, 0),
        after["by_class"][expected_class] - before["by_class"][expected_class],
        after["total"] - before["total"],
    ]

# str(HTTPStatus.NOT_IMPLEMENTED) is the enum name before Python 3.11, so the bucket
# must be the numeric code on every supported version.
from http import HTTPStatus
before = m.snapshot()["requests"]
m.record("GET", "/health", HTTPStatus.NOT_IMPLEMENTED)
after = m.snapshot()["requests"]
results["http_status_enum"] = [
    after["by_status"].get("501", 0) - before["by_status"].get("501", 0),
    after["by_class"]["5xx"] - before["by_class"]["5xx"],
    after["total"] - before["total"],
]

# Arbitrary method and path tokens must collapse onto the fixed buckets.
before = m.snapshot()["requests"]
m.record("TRACE", "/anything/at/all?x=1", 200)
after = m.snapshot()["requests"]
results["unlisted_tokens"] = [
    after["by_method"]["OTHER"] - before["by_method"]["OTHER"],
    after["by_endpoint"]["other"] - before["by_endpoint"]["other"],
]

# The metrics endpoint must never count itself, with or without a query string.
before = m.snapshot()
for path in ("/api/metrics", "/api/metrics?x=1"):
    m.record("GET", path, 200)
m.record("HEAD", "/api/metrics", 200)
m.record("POST", "/api/metrics", 404)
after = m.snapshot()
results["self_exclusion"] = [after["requests"]["total"] - before["requests"]["total"],
                             after["excluded"]["self"] - before["excluded"]["self"]]
results["rejected_self"] = [
    after["requests"]["by_status"].get("404", 0) - before["requests"]["by_status"].get("404", 0),
    after["errors"]["client"] - before["errors"]["client"],
]

# Concurrent recording must not lose counts, and snapshot must stay safe mid-flight.
concurrent = Metrics()
def hammer(_):
    for _ in range(10000):
        concurrent.record("GET", "/health", 200)

with ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(hammer, range(8)))
snap = concurrent.snapshot()["requests"]
results["concurrent"] = [snap["total"], snap["by_status"].get("200", 0)]

mixed = Metrics()
def writer():
    for _ in range(20000):
        mixed.record("GET", "/health", 200)
def reader():
    for _ in range(2000):
        mixed.snapshot()
with ThreadPoolExecutor(max_workers=4) as pool:
    futures = [pool.submit(writer), pool.submit(writer), pool.submit(reader), pool.submit(reader)]
    for future in futures:
        future.result()
results["mixed_total"] = mixed.snapshot()["requests"]["total"]

print(json.dumps(results))
"""


class MetricsEndpointTest(DeskServerTestCase):
    def setUp(self):
        super().setUp()
        # Replace the inherited launcher, which silences log_request and would skip counting.
        self.restart_server()

    def raw(self, method, path, payload=None):
        with closing(HTTPSConnection("127.0.0.1", self.port, timeout=45, context=self.context)) as conn:
            conn.request(method, path, body=payload, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()

    def metrics(self, path="/api/metrics"):
        status, headers, body = self.raw("GET", path)
        self.assertEqual(status, 200, path)
        self.assertEqual(headers.get("Cache-Control"), "no-store", path)
        return json.loads(body)

    def restart_server(self):
        self.stop_server()
        self.server = subprocess.Popen(
            [sys.executable, "-B", "-c", LAUNCHER], cwd=self.folder,
            env={**os.environ, "CREDENTIALS_DIRECTORY": str(self.folder), "STATE_DIRECTORY": str(self.folder)},
            stdout=subprocess.PIPE, text=True,
        )
        self.port = int(self.server.stdout.readline())

    def test_initial_snapshot_is_zero_and_complete(self):
        snapshot = self.metrics()
        self.assertIsInstance(snapshot["started_at"], float)
        self.assertGreater(snapshot["started_at"], 0)
        self.assertGreaterEqual(snapshot["uptime_seconds"], 0)
        self.assertEqual(snapshot["requests"]["total"], 0)
        self.assertEqual(snapshot["requests"]["by_status"], {})
        self.assertEqual(set(snapshot["requests"]["by_class"]), {"1xx", "2xx", "3xx", "4xx", "5xx", "other"})
        self.assertEqual(set(snapshot["requests"]["by_class"].values()), {0})
        self.assertEqual(set(snapshot["requests"]["by_method"]),
                         {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "OTHER"})
        self.assertEqual(set(snapshot["requests"]["by_endpoint"]),
                         {"/api/presence", "/api/track", "/health", "other"})
        self.assertEqual(snapshot["errors"], {"total": 0, "client": 0, "server": 0})
        # log_request runs inside send_response, after this snapshot was taken.
        self.assertEqual(snapshot["excluded"], {"self": 0, "failed": 0})

    def test_request_and_error_code_deltas(self):
        before = self.metrics()
        for _ in range(3):
            self.assertEqual(self.raw("GET", "/health")[0], 200)
        for _ in range(2):
            self.assertEqual(self.raw("GET", "/no-such-path")[0], 404)
        after = self.metrics()
        self.assertEqual(after["requests"]["total"] - before["requests"]["total"], 5)
        self.assertEqual(after["requests"]["by_status"]["200"] - before["requests"]["by_status"].get("200", 0), 3)
        self.assertEqual(after["requests"]["by_status"]["404"] - before["requests"]["by_status"].get("404", 0), 2)
        self.assertEqual(after["requests"]["by_class"]["2xx"] - before["requests"]["by_class"]["2xx"], 3)
        self.assertEqual(after["requests"]["by_class"]["4xx"] - before["requests"]["by_class"]["4xx"], 2)
        self.assertEqual(after["requests"]["by_endpoint"]["/health"]
                         - before["requests"]["by_endpoint"]["/health"], 3)
        self.assertEqual(after["requests"]["by_endpoint"]["other"]
                         - before["requests"]["by_endpoint"]["other"], 2)
        self.assertEqual(after["errors"]["client"] - before["errors"]["client"], 2)
        self.assertEqual(after["errors"]["total"] - before["errors"]["total"], 2)

    def test_disallowed_put_and_unimplemented_verb_are_counted_separately(self):
        before = self.metrics()
        self.assertEqual(self.raw("PUT", "/health")[0], 405)
        self.assertEqual(self.raw("UNIMPLEMENTED", "/health")[0], 501)
        after = self.metrics()
        self.assertEqual(after["requests"]["by_status"]["405"] - before["requests"]["by_status"].get("405", 0), 1)
        self.assertEqual(after["requests"]["by_status"]["501"] - before["requests"]["by_status"].get("501", 0), 1)
        self.assertEqual(after["requests"]["by_class"]["5xx"] - before["requests"]["by_class"]["5xx"], 1)
        self.assertEqual(after["requests"]["by_method"]["PUT"] - before["requests"]["by_method"]["PUT"], 1)
        self.assertEqual(after["requests"]["by_method"]["OTHER"] - before["requests"]["by_method"]["OTHER"], 1)
        self.assertEqual(after["errors"]["client"] - before["errors"]["client"], 1)
        self.assertEqual(after["errors"]["server"] - before["errors"]["server"], 1)

    def test_metrics_endpoint_excludes_itself(self):
        before = self.metrics()
        for _ in range(5):
            self.metrics()
        self.metrics("/api/metrics?x=1")
        self.assertEqual(self.raw("HEAD", "/api/metrics")[0], 200)
        after = self.metrics()
        self.assertEqual(after["requests"]["total"], before["requests"]["total"])
        # Six reads after the baseline, plus the baseline read itself: log_request for the
        # baseline runs after its own snapshot was taken, so it lands in the later delta.
        self.assertEqual(after["excluded"]["self"] - before["excluded"]["self"], 8)
        self.assertEqual(after["excluded"]["failed"], 0)

    def test_rejected_metrics_method_is_still_an_error(self):
        before = self.metrics()
        self.assertEqual(self.raw("POST", "/api/metrics")[0], 404)
        after = self.metrics()
        self.assertEqual(after["requests"]["by_status"]["404"] - before["requests"]["by_status"].get("404", 0), 1)
        self.assertEqual(after["errors"]["client"] - before["errors"]["client"], 1)
        # Only the baseline read's own log_request lands here; the rejected POST must not.
        self.assertEqual(after["excluded"]["self"] - before["excluded"]["self"], 1)

    def test_redirects_are_counted_as_3xx(self):
        before = self.metrics()
        status, _, _ = self.raw("GET", "/api/overview")
        self.assertIn(status, (200, 308))
        after = self.metrics()
        if status == 308:
            self.assertEqual(after["requests"]["by_class"]["3xx"] - before["requests"]["by_class"]["3xx"], 1)
        self.assertEqual(after["requests"]["total"] - before["requests"]["total"], 1)

    def test_totals_stay_consistent(self):
        for path in ("/health", "/no-such-path", "/api/presence", "/"):
            self.raw("GET", path)
        self.raw("PUT", "/health")
        requests = self.metrics()["requests"]
        total = requests["total"]
        self.assertGreater(total, 0)
        for group in ("by_status", "by_class", "by_method", "by_endpoint"):
            self.assertEqual(sum(requests[group].values()), total, group)

    def test_concurrent_requests_are_all_counted(self):
        before = self.metrics()
        def hit(_):
            return self.raw("GET", "/health")[0]
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(set(pool.map(hit, range(40))), {200})
        after = self.metrics()
        self.assertEqual(after["requests"]["total"] - before["requests"]["total"], 40)

    def test_restart_clears_counters_and_moves_started_at(self):
        for _ in range(3):
            self.raw("GET", "/health")
        before = self.metrics()
        self.assertGreater(before["requests"]["total"], 0)
        self.restart_server()
        after = self.metrics()
        self.assertEqual(after["requests"]["total"], 0)
        self.assertEqual(after["requests"]["by_status"], {})
        self.assertGreater(after["started_at"], before["started_at"])

    def test_record_classification_and_thread_safety(self):
        probe = subprocess.run(
            [sys.executable, "-B", "-c", PROBE], cwd=self.folder,
            env={**os.environ, "CREDENTIALS_DIRECTORY": str(self.folder), "STATE_DIRECTORY": str(self.folder)},
            capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        results = json.loads(probe.stdout.strip().splitlines()[-1])
        for label, deltas in results.items():
            if not label.startswith("code=") and label != "http_status_enum":
                continue
            status_delta, class_delta, total_delta = deltas
            self.assertEqual(total_delta, 1, label)
            self.assertEqual(status_delta, 1, label)
            self.assertEqual(class_delta, 1, label)
        self.assertEqual(results["unlisted_tokens"], [1, 1])
        self.assertEqual(results["self_exclusion"], [1, 3])
        self.assertEqual(results["rejected_self"], [1, 1])
        self.assertEqual(results["concurrent"], [80000, 80000])
        self.assertEqual(results["mixed_total"], 40000)


if __name__ == "__main__":
    unittest.main()
