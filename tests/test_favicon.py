"""Tests for /favicon.ico serving in deploy.web.handler_get."""

from pathlib import Path
from types import SimpleNamespace
import unittest

from deploy.web import handler_get


class _FakeGetHandler(handler_get.GetRoutesMixin):
    def __init__(self, path: str, root: Path):
        self.path = path
        self.headers = {}
        self.APP = SimpleNamespace(
            ROOT=root,
            ASSETS={"/goldbach-icon.svg": "image/svg+xml"},
            ADMIN_ASSETS={},
            ASSET_VERSIONS={},
            CONTROL_PLANE=None,
            ZHIHU=None,
            PROBLEMS=(),
        )
        self.responses = []

    def scope(self, raw_path: str):
        return SimpleNamespace(), raw_path, "goldbach"

    def public_conditional(self, content, mime, *, encoding=None, cache="", vary=False):
        self.responses.append(("conditional", 200, mime, cache, content))

    def reply(self, status, body, mime="application/json", *args, **kwargs):
        self.responses.append(("reply", status, mime, kwargs.get("cache", ""), body))


class FaviconTests(unittest.TestCase):
    def test_favicon_ico_serves_valid_png_in_ico_from_goldbach_icon_png(self):
        root = Path(__file__).resolve().parents[1] / "deploy"
        h = _FakeGetHandler("/favicon.ico", root)
        h.do_GET()
        self.assertEqual(len(h.responses), 1)
        kind, status, mime, cache, body = h.responses[0]
        self.assertEqual((kind, status, mime), ("conditional", 200, "image/x-icon"))
        self.assertIn("max-age=86400", cache)
        # Valid ICO header: reserved=0, type=1 (icon), count=1
        self.assertEqual(body[:6], b"\x00\x00\x01\x00\x01\x00")
        # Embedded PNG magic starts right after the 22-byte ICO header
        self.assertEqual(body[22:30], b"\x89PNG\r\n\x1a\n")
        # Compact 48x48 favicon must stay lightweight (well under 16 KiB)
        self.assertLessEqual(len(body), 16384)

    def test_favicon_ico_falls_back_cleanly_when_png_missing(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            h = _FakeGetHandler("/favicon.ico", Path(td))
            h.APP.ASSETS = {}
            h.do_GET()
        self.assertEqual(h.responses[0][1], 204)


if __name__ == "__main__":
    unittest.main()
