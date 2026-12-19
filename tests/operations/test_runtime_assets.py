"""HTTP validators must describe the bytes served by the runtime."""
import gzip
import hashlib
import os
import unittest
from unittest.mock import patch

from tests.control_plane import test_control_plane_integration as control


class RuntimeAssetTests(unittest.TestCase):
    def setUp(self):
        self.site = control.ControlPlaneIntegrationTests()
        self.site.setUp()
        self.addCleanup(self.site.tearDown)
        self.app = self.site.rt.current_app
        self.assets = self.site.root / "assets"
        self.assets.mkdir()
        self.enterContext(patch.object(self.app, "ROOT", self.assets))

    def asset(self, path, *, encoding="identity", previous=None):
        headers = {"Accept-Encoding": encoding}
        if previous:
            headers["If-None-Match"] = previous
        status, response, body = self.site._req("GET", path, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["ETag"], '"' + hashlib.sha256(body).hexdigest() + '"')
        status, head, empty = self.site._req("HEAD", path, headers=headers)
        self.assertEqual((status, head["ETag"], head["Content-Length"], empty),
                         (200, response["ETag"], str(len(body)), b""))
        headers["If-None-Match"] = "W/" + response["ETag"]
        for method in ("GET", "HEAD"):
            status, cached, empty = self.site._req(method, path, headers=headers)
            self.assertEqual((status, cached["ETag"], empty), (304, response["ETag"], b""))
        return response, body

    def test_asset_origin_is_rewritten_before_gzip_and_validation(self):
        (self.assets / "site.js").write_bytes(b"https://www.goldbach.tech/a https://www.movan.tech/goldbach/b")
        path = "/site.js?v=" + self.app.ASSET_VERSIONS["site.js"]
        expected = b"https://staging.goldbach.tech/a https://staging.goldbach.tech/b"
        plain, body = self.asset(path)
        self.assertEqual(body, expected)
        with patch.object(gzip, "decompress", wraps=gzip.decompress) as decompress:
            encoded, body = self.asset(path, encoding="gzip", previous=plain["ETag"])
            decompress.assert_not_called()
        self.assertEqual(body, self.app.compressed_asset(expected))
        self.assertEqual(encoded["Content-Encoding"], "gzip")
        self.assertEqual(encoded["Vary"], "Accept-Encoding")
        self.assertEqual(encoded["Cache-Control"], "public, max-age=604800")
        with patch.dict(os.environ, PUBLIC_ORIGIN="https://example.org/"):
            changed, body = self.asset("/site.js?v=old", encoding="gzip", previous=encoded["ETag"])
        self.assertEqual(gzip.decompress(body), b"https://example.org/a https://example.org/b")
        self.assertEqual(changed["Cache-Control"], "public, max-age=300")

    def test_runtime_html_is_rendered_once_and_binary_assets_pass_through(self):
        (self.assets / "stage-results.html").write_bytes(b"<html><head></head><body></body></html>")
        with patch.dict(os.environ, PUBLIC_SNAPSHOT_DB=str(self.assets / "snapshot.sqlite")):
            staged, body = self.asset("/stage-results.html")
        self.assertIn(b"goldbach-public-snapshot", body)
        self.assertEqual(body.count(b"STAGING"), 1)
        self.assertEqual(body.count(b"Git versions /"), 1)
        with patch.object(self.site.rt, "STAGING", False):
            _, body = self.asset("/stage-results.html", previous=staged["ETag"])
        self.assertNotIn(b"STAGING", body)
        self.assertEqual(body.count(b"Git versions /"), 1)
        original = b"\x89PNG\x00https://www.goldbach.tech/"
        (self.assets / "stage-results.png").write_bytes(original)
        headers, body = self.asset("/stage-results.png", encoding="br, gzip")
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(body, original)
