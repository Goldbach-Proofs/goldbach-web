"""In-memory request helpers for a legacy desk with local verdict storage."""
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from deploy.desk import _RECOVER_FAILURES, Desk

GAPS = [
    {"id": f"L-goldbach-{i:03}", "statement": f"True {-i}"}
    for i in range(1, 6)
]
SECRET = b"test-secret"
BASE = "/api/desk/"
START = 1_000_000


class DeskFixture(unittest.TestCase):
    def setUp(self):
        _RECOVER_FAILURES.clear()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": folder, "GOLDBACH_CUTS_ENABLED": "1"}))
        self.db = Path(folder) / "verdicts.sqlite3"
        self.desk = Desk(self.db, GAPS, SECRET)

    def request(self, path, body, *, token=None, sign=False, now=START, ip="2001:db8::1"):
        content = json.dumps(body, separators=(",", ":")).encode()
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if sign:
            headers["X-Goldbach-Signature"] = "sha256=" + hmac.new(SECRET, content, hashlib.sha256).hexdigest()
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.dispatch(BASE + path, body, headers, ip, content)

    def claim(self, handle="Alice", **options):
        status, data = self.request("claim", {"handle": handle, "gap": GAPS[0]["id"]}, **options)
        self.assertEqual(status, 201, data)
        return data["lease"]["token"]

    def authorization(self, **changes):
        result = {
            "pr": 8,
            "head": "a" * 40,
            "handle": "Alice",
            "gap": GAPS[0]["id"],
            "run_id": 102,
            "statement_sha256": hashlib.sha256(GAPS[0]["statement"].encode()).hexdigest(),
        }
        result.update(changes)
        return result

    def record(self, run_id, lemma_id, verdict, attempt=1):
        data = {"run_id": run_id, "lemma_id": lemma_id, "verdict": verdict, "run_attempt": attempt}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS verdicts (
                    run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt)
                )
            """)
            conn.execute("INSERT INTO verdicts VALUES (?, ?, ?)", (run_id, attempt, json.dumps(data).encode()))
            self.desk.record_verdict(data, conn)

    def status(self, now=START):
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.public_status()
