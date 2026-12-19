"""Start a signed local HTTP site backed by disposable state."""
from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from tests import ROOT as REPO_ROOT
if str(REPO_ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "deploy"))


def _load_runtime_module():
    ops_dir = str(REPO_ROOT / "ops")
    if ops_dir not in sys.path:
        sys.path.insert(0, ops_dir)
    spec = importlib.util.spec_from_file_location("goldbach_runtime_cp_test", REPO_ROOT / "ops" / "runtime.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SignedRequests:
    def _req(self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None):
        hdrs = {"X-Goldbach-Staging-Auth": self.basic_header}
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def _post_v4_webhook(self, path: str, payload: dict):
        from deploy.web.control_plane import ci_v4

        if "event_id" not in payload:
            self._v4_evt_seq += 1
            payload = {"event_id": f"evt-int-{self._v4_evt_seq}", **payload}
        raw = json.dumps(payload).encode("utf-8")
        ts_hdr, sig_hdr = ci_v4.sign_ci_v4_webhook(self._ci_v4_token, raw)
        return self._req(
            "POST",
            path,
            headers={
                "Content-Type": "application/json",
                "X-Goldbach-CI-Timestamp": ts_hdr,
                "X-Goldbach-CI-Signature": sig_hdr,
            },
            body=raw,
        )


class RuntimeFixture(SignedRequests, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.state_dir = self.root / "state"
        self.cred_dir = self.root / "creds"
        self.release_dir = self.root / "receipt"
        for d in (self.data_root, self.state_dir, self.cred_dir, self.release_dir):
            d.mkdir(parents=True, exist_ok=True)

        (self.cred_dir / "webhook").write_bytes(b"test-webhook-secret\n")
        (self.cred_dir / "staging-basic").write_bytes(b"stage:pass123\n")
        self.basic_header = "Basic " + base64.b64encode(b"stage:pass123").decode("ascii")

        if os.name == "posix":
            snap = self.data_root / "snapshots" / ("a" * 40)
            snap.mkdir(parents=True)
            (self.data_root / "current").symlink_to(snap)
        else:
            snap = self.data_root / "current"
            snap.mkdir(parents=True)
        shutil.copyfile(REPO_ROOT / "tests" / "fixtures" / "gaps.json", snap / "gaps.json")
        shutil.copyfile(REPO_ROOT / "tests" / "fixtures" / "problems.json", snap / "problems.json")
        (snap / "revision").write_text("a" * 40, encoding="ascii")
        (snap / "history.json").write_text("[]", encoding="utf-8")
        (snap / "openings.json").write_text("{}", encoding="utf-8")
        (snap / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
        self.seed_mod = "Conjectures.Goldbach.SnapshotExisting"
        self.seed_sha = "1" * 64
        (snap / "verified-imports.json").write_text(
            json.dumps({self.seed_mod: self.seed_sha}),
            encoding="utf-8",
        )

        self._ci_v4_token = "test-ci-v4-secret-token"
        self._v4_evt_seq = 0
        self._saved_env = dict(os.environ)
        os.environ.update({
            "DATA_ROOT": str(self.data_root),
            "STATE_DIRECTORY": str(self.state_dir),
            "CREDENTIALS_DIRECTORY": str(self.cred_dir),
            "RELEASE_ROOT": str(self.release_dir),
            "WEB_ENV": "staging",
            "SITE_SHA": "b" * 40,
            "PUBLIC_ORIGIN": "https://staging.goldbach.tech",
            "GOLDBACH_STATIC_CDN": "0",
            "GOLDBACH_IMAGE_CDN": "0",
            "GOLDBACH_CI_V4_TOKEN": self._ci_v4_token,
        })

        self.rt = _load_runtime_module()
        self.rt.request_handler = self.rt.legacy_request_handler
        self.rt.request_handler()
        self.server = self.rt.Server(("127.0.0.1", 0), None)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        if getattr(self.rt, "current_app", None) is not None:
            self.rt.current_app.stop_background_threads()
        os.environ.clear()
        os.environ.update(self._saved_env)
        self._tmp.cleanup()
