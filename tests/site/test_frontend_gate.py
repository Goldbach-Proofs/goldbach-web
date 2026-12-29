"""Tests for Nginx frontend-gate fast-path, homepage template cache, and single-query sponsor sections."""

from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web import handler_get
from deploy.web.three_db_guard import connect_service

try:
    from deploy import sponsors
except ModuleNotFoundError:
    sponsors = None


class _FakeGateHandler(handler_get.GetRoutesMixin):
    def __init__(self, path: str, *, client_ip: str = "127.0.0.1", headers: dict[str, str] | None = None,
                 command: str = "GET", root: Path | None = None):
        self.path = path
        self.command = command
        self.client_address = (client_ip, 12345)
        self.headers = dict(headers or {})
        self.APP = SimpleNamespace(
            ROOT=root or Path("/nonexistent"),
            ASSETS={},
            ADMIN_ASSETS={},
            ASSET_VERSIONS={},
            CONTROL_PLANE=None,
            ZHIHU=SimpleNamespace(db=None, account_link=lambda *_a: ""),
            PROBLEMS={"legendre": {}},
            THREE_DB_DIR=None,
            CATALOGUE_ROOT=Path("/nonexistent"),
            RELEASE_SHA="",
            PUBLIC_SITE="https://www.goldbach.tech/",
            goldbach_roadmap_page=lambda page, lang: page,
            problem_page=lambda page, slug, lang: page,
            presence_widget=lambda *_a, **_kw: "",
            hero_community_card=lambda *_a, **_kw: "",
            site_dock=lambda *_a, **_kw: "",
            directory_page=lambda lang: "<main>dir</main>",
            twin_primes_page=lambda lang: "<html>tp</html>",
            version_assets=lambda page, *_a: page,
        )
        self.responses = []

    def language(self, url):
        return "en" if "lang=en" in url.query else "zh"

    def scope(self, raw_path: str):
        if raw_path.startswith("/problems/legendre/"):
            return SimpleNamespace(slug="legendre"), raw_path.removeprefix("/problems/legendre"), "legendre"
        if raw_path.startswith("/problems/"):
            return None, raw_path, None
        return SimpleNamespace(slug="goldbach"), raw_path, "goldbach"

    def reply(self, status, body, content_type="application/json", language=None, **kwargs):
        self.responses.append((status, body, content_type, language, kwargs))


class FrontendGateTests(unittest.TestCase):
    def test_loopback_gate_short_circuits_public_html_routes_without_rendering(self):
        gate_headers = {"X-Goldbach-Frontend-Gate": "1"}
        for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            for path, expected_lang in (
                ("/", "zh"),
                ("/?lang=en", "en"),
                ("/problems/legendre/", "zh"),
                ("/problems/legendre/?lang=en", "en"),
                ("/problems/", "zh"),
                ("/community/", "zh"),
                ("/ratings/", "en"),
                ("/problems/twin-primes/", "zh"),
            ):
                req_path = f"{path}?lang=en" if path == "/ratings/" else path
                h = _FakeGateHandler(req_path, client_ip=peer, headers=gate_headers)
                with (
                    patch.object(handler_get, "render_homepage", side_effect=AssertionError("should not render")),
                    patch.object(handler_get.community_showcase, "render", side_effect=AssertionError("should not render")),
                ):
                    h.do_GET()
                self.assertEqual(len(h.responses), 1, (peer, req_path))
                status, body, ctype, lang, _kw = h.responses[0]
                self.assertEqual((status, body, ctype, lang), (200, b"", "text/html", expected_lang))

    def test_loopback_gate_preserves_route_and_query_validation(self):
        gate_headers = {"X-Goldbach-Frontend-Gate": "1"}
        # Unknown desk still returns 404
        h_404 = _FakeGateHandler("/problems/nonexistent/", headers=gate_headers)
        h_404.do_GET()
        self.assertEqual(h_404.responses[0][0], 404)

        # /research-changes validates `end` query param even in gate mode
        h_ok = _FakeGateHandler("/research-changes?end=20", headers=gate_headers)
        with patch.object(handler_get, "research_changes_page", side_effect=AssertionError("should not render")):
            h_ok.do_GET()
        self.assertEqual(h_ok.responses[0][:3], (200, b"", "text/html"))

        h_bad = _FakeGateHandler("/research-changes?end=notanumber", headers=gate_headers)
        h_bad.do_GET()
        self.assertEqual(h_bad.responses[0][0], 400)

    def test_non_loopback_peer_ignores_frontend_gate_header(self):
        h = _FakeGateHandler("/", client_ip="203.0.113.5", headers={"X-Goldbach-Frontend-Gate": "1"})
        with patch.object(handler_get, "render_homepage", return_value="<html>full</html>") as render:
            h.do_GET()
        render.assert_called_once()
        self.assertEqual(h.responses[0][:4], (200, b"<html>full</html>", "text/html", "zh"))

    def test_html_template_cache_reuses_unchanged_file_and_invalidates_on_write(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "zh.html"
            p.write_text("<html>v1</html>", encoding="utf-8")
            with handler_get._HTML_TEMPLATE_LOCK:
                handler_get._HTML_TEMPLATE_CACHE.clear()
            with patch.object(Path, "read_text", wraps=p.read_text) as read_spy:
                self.assertEqual(handler_get._read_html_template(p), "<html>v1</html>")
                self.assertEqual(handler_get._read_html_template(p), "<html>v1</html>")
                self.assertEqual(read_spy.call_count, 1)
            p.write_text("<html>v2-longer</html>", encoding="utf-8")
            self.assertEqual(handler_get._read_html_template(p), "<html>v2-longer</html>")

    @unittest.skipIf(sponsors is None, "requires Pillow for deploy.sponsors")
    def test_public_page_sections_matches_standalone_helpers_with_single_db_checkout(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "sponsors.sqlite3"
            with sqlite3.connect(db_path) as db:
                sponsors.setup(db)
                db.execute(
                    """
                    INSERT INTO sponsor_logos(id, owner, name, png, state, submitted, website, kind, revision,
                                              participant_duplicate, access_type)
                    VALUES
                        (1, 'u1', '知乎科学', X'89504E47', 'approved', 100, 'https://www.zhihu.com/org/zhi-hu-ke-xue', 'sponsor', 2, 0, 'internal'),
                        (2, 'u2', 'Alpha Lab', X'89504E47', 'approved', 101, 'https://alpha.example', 'participant', 1, 0, 'legacy')
                    """
                )
            for lang, prefix in (("zh", ""), ("en", "../../")):
                expected = (
                    sponsors.author_colophon(str(db_path), lang, prefix),
                    sponsors.footer_credit(str(db_path), lang, prefix),
                    sponsors.wall(str(db_path), lang, prefix),
                )
                with patch.object(sponsors, "connect_service", wraps=connect_service) as conn_spy:
                    actual = sponsors.public_page_sections(str(db_path), lang, prefix)
                self.assertEqual(actual, expected)
                self.assertEqual(conn_spy.call_count, 1)

            # Fallback on sqlite3.Error matches render_homepage contract (fallback credits, empty wall)
            with patch.object(sponsors, "connect_service", side_effect=sqlite3.OperationalError("locked")):
                colophon, footer, wall_html = sponsors.public_page_sections(str(db_path), "zh", "")
            self.assertIn("知乎科学", colophon)
            self.assertIn("知乎科学", footer)
            self.assertEqual(wall_html, "")


if __name__ == "__main__":
    unittest.main()
