import hashlib
import os
from collections import OrderedDict
from email.message import Message
import unittest
from unittest.mock import MagicMock, patch

from deploy.web import community, image_cdn, oss_cdn, static_release, storage


class PublicImageTests(unittest.TestCase):
    def test_production_and_nested_pages_use_direct_published_images(self):
        hashes = {name: hashlib.sha256(content).hexdigest()
                  for name, _, content in image_cdn.asset_files()}
        image_cdn.published_assets.cache_clear()
        self.addCleanup(image_cdn.published_assets.cache_clear)
        with patch.dict(os.environ, {"WEB_ENV": "production", "PUBLIC_ORIGIN": "https://www.goldbach.tech"}, clear=True), \
             patch.object(image_cdn, "publication", return_value=("test-bundle", hashes, {"1-0.png"})), \
             patch.object(image_cdn, "_receipt_fresh_until", float("inf")):
            for prefix in ("", "../", "../../"):
                page = (f'<link rel="icon" href="{prefix}goldbach-icon.svg"><link rel="stylesheet" href="{prefix}site.css">'
                        f'<img src="{prefix}wechat.svg"><section data-brand-sprite="{prefix}agent-icons.svg">'
                        f'<script src="{prefix}site.js"></script><a href="{prefix}api/overview">API</a>')
                versions = storage.build_asset_versions(image_cdn.ROOT)
                rendered = storage.version_assets(versions, page, prefix, "www.goldbach.tech")
                mirror = storage.version_assets(versions, page, prefix, "www.movan.tech")
                self.assertIn(f'data-brand-sprite="{prefix}agent-icons.svg?v=', mirror)
                for name in ("goldbach-icon.svg", "site.css", "wechat.svg", "agent-icons.svg"):
                    self.assertIn('"' + image_cdn.asset_url(name) + '"', rendered)
                self.assertIn(f'"{prefix}site.js?v=', rendered)
                self.assertIn(f'"{prefix}api/overview"', rendered)
                self.assertEqual(image_cdn.logo_url(1, 0, prefix), image_cdn.ORIGIN + "/uploads/sponsors/1-0.png")
            for path in community.QR_CODES:
                self.assertIn(f'src="{image_cdn.asset_url(path[1:])}"', community.qr_tile(path, "core-qr", "QR", ""))

    def test_new_revision_stays_on_origin_until_cdn_is_ready(self):
        with patch.dict(os.environ, {"GOLDBACH_IMAGE_CDN": "1"}), patch.object(image_cdn, "_pending", set()), \
             patch.object(image_cdn, "_recent", {}), patch.object(image_cdn._pool, "submit") as submit:
            name = "9999999-2.png"
            local = "../../sponsors/logo/" + name
            url = image_cdn.ORIGIN + "/uploads/sponsors/" + name
            self.assertEqual(image_cdn.logo_url(9999999, 2, "../../"), local)
            self.assertEqual(image_cdn.logo_url(9999999, 2, "../../"), local)
            submit.assert_called_once_with(image_cdn._check_logo, name, url)
            image_cdn._recent[name] = (True, float("inf"))
            self.assertEqual(image_cdn.logo_url(9999999, 2, "../../"), url)

    def test_local_and_rollback_use_original_urls_and_qr_renderer(self):
        for env in ({"WEB_ENV": "local"}, {"WEB_ENV": "production", "GOLDBACH_IMAGE_CDN": "0"}):
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(image_cdn.logo_url(1, 0, "../"), "../sponsors/logo/1-0.png")
                self.assertIsNone(image_cdn.asset_url("goldbach-icon.svg"))
                self.assertIn("data-qr=", community.qr_tile("/discussion-qr.svg", "discussion-code", "QR", "../"))

    def test_missing_object_is_rechecked_and_an_uploaded_png_is_used(self):
        name = "9999999-2.png"
        url = image_cdn.ORIGIN + "/uploads/sponsors/" + name
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        response.geturl.return_value = url
        response.headers = Message()
        response.headers["Content-Type"] = "image/png"
        response.headers["Content-Length"] = "300"
        with patch.dict(os.environ, {"GOLDBACH_IMAGE_CDN": "1"}), patch.object(image_cdn, "_recent", OrderedDict()), \
             patch.object(image_cdn, "_pending", {name}), patch.object(image_cdn, "urlopen", side_effect=[OSError(), response]) as get:
            image_cdn._check_logo(name, url)
            self.assertEqual(image_cdn.logo_url(9999999, 2, "/"), "/sponsors/logo/" + name)
            image_cdn._check_logo(name, url)
            self.assertEqual(image_cdn.logo_url(9999999, 2, "/"), url)
            self.assertEqual(get.call_args.args[0].get_method(), "HEAD")

    def test_changed_logo_also_disables_css_with_stale_relative_icon(self):
        files = [(name, mime, b"changed" if name == "goldbach-icon.svg" else content)
                 for name, mime, content in image_cdn.asset_files()]
        with patch.object(image_cdn, "asset_files", return_value=files):
            urls = image_cdn.published_assets.__wrapped__()
        self.assertNotIn("goldbach-icon.svg", urls)
        self.assertNotIn("site.css", urls)
        self.assertIn("wechat.svg", urls)

    def test_changed_css_and_unpublished_screenshot_use_versioned_origin_urls(self):
        assets = {name: content for name, _, content in image_cdn.asset_files()}
        icon_hash = hashlib.sha256(assets["goldbach-icon.svg"]).hexdigest()
        stale_receipt = ("old-bundle", {"goldbach-icon.svg": icon_hash, "site.css": "stale"}, set())
        image_cdn.published_assets.cache_clear()
        self.addCleanup(image_cdn.published_assets.cache_clear)
        with patch.dict(os.environ, {"WEB_ENV": "production"}, clear=True), \
             patch.object(image_cdn, "publication", return_value=stale_receipt):
            page = (image_cdn.ROOT / "zh.html").read_text(encoding="utf-8")
            versions = storage.build_asset_versions(image_cdn.ROOT)
            rendered = storage.version_assets(versions, page, "", "www.goldbach.tech")
            for name in ("site.css", "participation-github-star.jpg"):
                self.assertIsNone(image_cdn.asset_url(name))
                version = hashlib.sha256(assets[name]).hexdigest()[:8]
                self.assertIn(f'"{name}?v={version}"', rendered)
            self.assertIn(f'{image_cdn.ORIGIN}/assets/site/old-bundle/goldbach-icon.svg', rendered)

    def test_all_static_release_assets_match_oss_cdn_key_pattern(self):
        bundle = "0" * 64
        assets = static_release.files()
        self.assertIn("participation-github-star.jpg", assets)
        for name in assets:
            key = f"assets/site/{bundle}/{name}"
            self.assertIsNotNone(oss_cdn.IMMUTABLE_ASSET_KEY_RE.fullmatch(key), f"Rejected asset key: {key}")
