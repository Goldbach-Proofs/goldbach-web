"""Regression tests for the /verified-imports.json overlay response cache in ops/runtime.py.

The overlay branch used to re-run merge_verified_imports_bytes() plus gzip.compress() on
every request. These tests drive the real ops/runtime.py request_handler closure over a real
loopback HTTP server, with a fake control-plane store, and count the merge/gzip work.
"""
import contextlib
import gzip
import hashlib
import http.client
import importlib
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PAYLOAD = json.dumps({"modules": {"Snapshot.Mod": "0" * 64}}).encode("utf-8")


def _ensure_fcntl():
    """ops/content.py imports POSIX-only fcntl at module level; stub it where it is missing."""
    if "fcntl" in sys.modules:
        return
    try:
        import fcntl  # noqa: F401
    except ImportError:
        stub = types.ModuleType("fcntl")
        stub.flock = lambda *args, **kwargs: None
        stub.LOCK_EX = 2
        stub.LOCK_NB = 4
        stub.LOCK_UN = 8
        sys.modules["fcntl"] = stub


def _close_jsonl_loggers():
    """Release the rotating JSONL log files so Windows can delete the temporary state directory."""
    from web import logging_util

    for logger in list(logging_util._LOGGER_CACHE.values()):
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
    logging_util._LOGGER_CACHE.clear()


class _FakeStore:
    """Minimal stand-in for PlatformStore, mirroring its verified-imports digest contract."""

    def __init__(self, modules):
        self.set_modules(modules)

    def set_modules(self, modules):
        self.modules = dict(modules)
        self._bytes = (json.dumps(self.modules, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.digest = hashlib.sha256(self._bytes).hexdigest()

    def overview(self):
        return {"verified_imports_count": len(self.modules), "verified_imports_sha256": self.digest}

    def verified_imports_sha256(self):
        return self.digest

    def get_verified_imports_bytes(self):
        return self._bytes


class _FakeControlPlane:
    def __init__(self, store):
        self.store = store

    def close(self):
        pass


class _RuntimeServerCase(unittest.TestCase):
    overlay_modules = None

    def setUp(self):
        _ensure_fcntl()
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        self.addCleanup(_close_jsonl_loggers)
        data_root = base / "data"
        snapshot = data_root / "current"
        snapshot.mkdir(parents=True)
        (snapshot / "revision").write_text("a" * 40, encoding="ascii")
        (snapshot / "openings.json").write_text("{}", encoding="ascii")
        (snapshot / "gaps.json").write_text(json.dumps({"gaps": []}), encoding="utf-8")
        (snapshot / "problems.json").write_text("{}", encoding="utf-8")
        (snapshot / "verified-imports.json").write_bytes(SNAPSHOT_PAYLOAD)
        state, release, creds = base / "state", base / "release", base / "creds"
        for folder in (state, release, creds):
            folder.mkdir()
        (creds / "webhook").write_bytes(b"test-webhook-secret")
        (creds / "staging-basic").write_bytes(b"staging:secret")

        env = {
            "DATA_ROOT": str(data_root),
            "RELEASE_ROOT": str(release),
            "STATE_DIRECTORY": str(state),
            "CREDENTIALS_DIRECTORY": str(creds),
            "WEB_ENV": "production",
            "PUBLIC_ORIGIN": "https://www.goldbach.tech",
            "SITE_SHA": "b" * 40,
        }
        previous = {key: os.environ.get(key) for key in env}
        os.environ.update(env)

        def restore_env():
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore_env)

        for extra in (str(ROOT / "ops"), str(ROOT / "deploy")):
            if extra not in sys.path:
                sys.path.insert(0, extra)
                self.addCleanup(sys.path.remove, extra)

        if "runtime" in sys.modules:
            runtime = importlib.reload(sys.modules["runtime"])
        else:
            runtime = importlib.import_module("runtime")
        self.runtime = runtime
        runtime.request_handler()
        self.app = runtime.current_app
        self.app.stop_background_threads()
        self.store = _FakeStore(self.overlay_modules or {})
        self.app.CONTROL_PLANE = _FakeControlPlane(self.store)

        self.server = runtime.Server(("127.0.0.1", 0), None)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, accept_encoding=None, if_none_match=None):
        headers = {}
        if accept_encoding is not None:
            headers["Accept-Encoding"] = accept_encoding
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", "/verified-imports.json", headers=headers)
            response = conn.getresponse()
            return response.status, response.getheader("ETag"), response.read()
        finally:
            conn.close()

    @contextlib.contextmanager
    def _spies(self):
        from web.control_plane import bridge

        with contextlib.ExitStack() as stack:
            merge_spy = stack.enter_context(mock.patch.object(
                bridge, "merge_verified_imports_bytes", wraps=bridge.merge_verified_imports_bytes
            ))
            gzip_spy = stack.enter_context(mock.patch.object(gzip, "compress", wraps=gzip.compress))
            yield merge_spy, gzip_spy


class OverlayMergeCacheTests(_RuntimeServerCase):
    overlay_modules = {"ControlPlane.Mod": "1" * 64}

    def test_repeated_requests_merge_and_gzip_once(self):
        with self._spies() as (merge_spy, gzip_spy):
            status1, etag1, body1 = self._get("gzip")
            status2, etag2, body2 = self._get("gzip")
        self.assertEqual((status1, status2), (200, 200))
        self.assertEqual(body1, body2)
        self.assertEqual(etag1, etag2)
        self.assertEqual(merge_spy.call_count, 1)
        self.assertEqual(gzip_spy.call_count, 1)

    def test_overlay_digest_change_invalidates_cache(self):
        with self._spies() as (merge_spy, gzip_spy):
            _, _, body1 = self._get("gzip")
            self.store.set_modules({"ControlPlane.Mod": "2" * 64})
            _, _, body2 = self._get("gzip")
        self.assertNotEqual(body1, body2)
        self.assertEqual(merge_spy.call_count, 2)
        self.assertEqual(gzip_spy.call_count, 2)
        merged = json.loads(gzip.decompress(body2))
        self.assertEqual(merged["ControlPlane.Mod"], "2" * 64)
        self.assertEqual(merged["modules"], {"Snapshot.Mod": "0" * 64})

    def test_gzip_and_plain_responses_share_one_merge(self):
        with self._spies() as (merge_spy, gzip_spy):
            status_gz, _, body_gz = self._get("gzip")
            status_plain, _, body_plain = self._get()
        self.assertEqual((status_gz, status_plain), (200, 200))
        self.assertEqual(gzip.decompress(body_gz), body_plain)
        self.assertEqual(merge_spy.call_count, 1)
        self.assertEqual(gzip_spy.call_count, 1)

    def test_response_bytes_and_etag_are_stable(self):
        gz_bodies, plain_bodies, etags = [], [], []
        for _ in range(3):
            status, etag, body = self._get("gzip")
            self.assertEqual(status, 200)
            gz_bodies.append(body)
            etags.append(etag)
            status, _, body = self._get()
            self.assertEqual(status, 200)
            plain_bodies.append(body)
        self.assertEqual(len(set(gz_bodies)), 1)
        self.assertEqual(len(set(plain_bodies)), 1)
        self.assertEqual(len(set(etags)), 1)
        self.assertEqual(gzip.decompress(gz_bodies[0]), plain_bodies[0])
        # gzip header mtime field must stay zero so the bytes (and therefore the ETag) are stable.
        self.assertEqual(gz_bodies[0][4:8], b"\x00\x00\x00\x00")
        self.assertEqual(etags[0], '"' + hashlib.sha256(gz_bodies[0]).hexdigest() + '"')
        status, etag, body = self._get("gzip", if_none_match=etags[0])
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(etag, etags[0])


class PureSnapshotBranchTests(_RuntimeServerCase):
    overlay_modules = None

    def test_snapshot_branch_is_unchanged(self):
        with self._spies() as (merge_spy, gzip_spy):
            status_gz, etag_gz, body_gz = self._get("gzip")
            status_plain, etag_plain, body_plain = self._get()
        self.assertEqual((status_gz, status_plain), (200, 200))
        self.assertEqual(gzip.decompress(body_gz), SNAPSHOT_PAYLOAD)
        self.assertEqual(body_plain, SNAPSHOT_PAYLOAD)
        self.assertEqual(etag_gz, '"' + hashlib.sha256(body_gz).hexdigest() + '"')
        self.assertEqual(etag_plain, '"' + hashlib.sha256(SNAPSHOT_PAYLOAD).hexdigest() + '"')
        self.assertEqual(merge_spy.call_count, 0)
        self.assertEqual(gzip_spy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
