from contextlib import redirect_stdout
from email.message import Message
import io
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from deploy.web import image_cdn, oss_cdn, static_release, storage
from ops.frontend_probe import check_candidate
from tools import build_assets, publish_frontend


class FrontendPublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, GOLDBACH_STATIC_MANIFEST_DIR=str(self.root / "markers"),
                                    GOLDBACH_STATIC_CDN="1", GOLDBACH_IMAGE_CDN="1", GOLDBACH_PUBLISH_ASSETS="1"))
        static_release.published_urls.cache_clear()
        self.addCleanup(static_release.published_urls.cache_clear)
        self.put = self.enterContext(patch.object(oss_cdn, "put"))
        self.verify = self.enterContext(patch.object(oss_cdn, "verify"))

    def test_build_publishes_only_public_assets_and_writes_both_previews(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(build_assets.main(["--check"]), 0)
        self.put.assert_not_called()
        output = self.root / "html"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(build_assets.main(["--upload", "--preview-dir", str(output)]), 0)
        files = static_release.files()
        public_routes = {path[1:] for path, mime in storage.ASSETS.items() if mime not in ("text/html", "text/plain")}
        self.assertEqual(set(files), public_routes)
        release = static_release.manifest(files)["bundle"]
        for name, (mime, body) in files.items():
            self.put.assert_any_call(f"assets/site/{release}/{name}", body, mime, immutable=True)
            self.verify.assert_any_call(f"assets/site/{release}/{name}", body, mime)
        self.assertEqual(self.put.call_count, len(files))
        html = (output / "index.html").read_text()
        self.assertEqual(html, (output / f"index-{release}.html").read_text())
        self.assertIn(f'{image_cdn.ORIGIN}/assets/site/{release}/site.js" data-site-script="http://', html)
        self.assertIn(f'{release}/share-card.css', html)
        self.assertIn("katex.js", files)
        self.assertIn("katex.css", files)
        self.assertIn("latex-boot.js", files)
        self.assertNotIn(b"fonts/KaTeX_", files["katex.css"][1])
        self.assertIn(b"data:font/woff2;base64,", files["katex.css"][1])
        self.assertIn('id="agent-brand-sprite"', html)
        self.assertNotIn("<!-- sponsor wall -->", html)
        static_release.publish()
        self.assertEqual(self.put.call_count, len(files))

    def test_dry_run_reports_candidate_without_writes(self):
        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(build_assets.main(["--upload", "--dry-run"]), 0)
        result = json.loads(printed.getvalue())
        self.assertIn(f"assets/site/{result['bundle']}/site.js", result["objects"])
        self.assertFalse((self.root / "markers").exists())
        self.put.assert_not_called()
        self.verify.assert_not_called()

    def test_staging_uses_only_its_verified_frontend_without_a_writable_manifest(self):
        receipt = self.root / "staging.sha256"
        output = self.root / "html"
        with patch.object(static_release, "STAGING_RECEIPT", receipt):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(build_assets.main(["--upload", "--staging", "--preview-dir", str(output)]), 0)
            bundle = static_release.manifest(static_release.files())["bundle"]
            self.assertEqual(receipt.read_text().strip(), bundle)
            self.verify.side_effect = ValueError("CDN mismatch")
            receipt.write_text("old pin")
            with self.assertRaisesRegex(ValueError, "CDN mismatch"):
                publish_frontend.publish_local(output, staging=True)
            self.assertEqual(receipt.read_text(), "old pin")
            receipt.write_text(bundle)
            origin = f"{image_cdn.ORIGIN}/assets/site/{bundle}"
            with patch.dict(os.environ, {"WEB_ENV": "staging", "GOLDBACH_STATIC_MANIFEST_DIR": str(self.root / "offline")}, clear=True):
                self.assertEqual(static_release.health("a" * 40), (200, {"status": "ok", "static_stylesheet_url": origin + "/site.css"}))
                self.assertEqual(static_release.url("site.js"), origin + "/site.js")
                page = storage.version_assets({"agent-icons.svg": "abcd"}, '<i data-brand-sprite="../agent-icons.svg"></i>',
                                              "../", "staging.goldbach.tech")
                self.assertIn(f'data-brand-sprite="{origin}/agent-icons.svg" data-brand-sprite-fallback="../agent-icons.svg?v=abcd"', page)
                with patch.dict(os.environ, WEB_ENV="production", GOLDBACH_STATIC_CDN="1"):
                    self.assertEqual(static_release.health("a" * 40)[0], 503)
                receipt.write_text("stale")
                static_release.published_urls.cache_clear()
                self.assertEqual(static_release.health("a" * 40), (200, {"status": "ok", "static_stylesheet_url": None}))

    def test_existing_marker_repairs_an_asset_missing_from_the_edge(self):
        from urllib.error import HTTPError
        record = static_release.publish()
        self.put.reset_mock()
        key = f"assets/site/{record['bundle']}/site.js"
        def check(path, *_):
            if path == key and not self.put.called:
                raise HTTPError(path, 404, "Missing", {}, None)
        self.verify.side_effect = check
        self.assertEqual(static_release.publish(), record)
        self.assertEqual(self.put.call_count, 1)
        self.assertEqual(self.put.call_args.args[0], key)

    def test_failed_release_preserves_working_urls_and_preview(self):
        output = self.root / "html"
        with redirect_stdout(io.StringIO()):
            publish_frontend.publish_local(output)
        latest = (output / "index.html").read_bytes()
        current = static_release.files()
        current["site.js"] = "text/javascript", b"new release"
        candidate = static_release.manifest(current)
        with patch.object(static_release, "files", return_value=current):
            self.verify.side_effect = ValueError("CDN mismatch")
            with self.assertRaises(ValueError):
                publish_frontend.publish_local(output)
            self.assertFalse(static_release.recorded(candidate))
            self.assertFalse((output / f"index-{candidate['bundle']}.html").exists())
        self.assertEqual((output / "index.html").read_bytes(), latest)

    def test_nested_scripts_keep_site_origin_and_mirror_sprite(self):
        static_release.publish()
        versions = storage.build_asset_versions(image_cdn.ROOT)
        page = '<script src="../../site.js"></script><script src="../../share-card.js"></script><script src="../../latex-boot.js"></script><i data-brand-sprite="../../agent-icons.svg"></i>'
        html = storage.version_assets(versions, page, "../../", "www.movan.tech")
        for name in ("site.js", "share-card.js", "latex-boot.js"):
            self.assertIn(f'src="{static_release.url(name)}" data-site-script="../../{name}"', html)
        self.assertIn('data-brand-sprite="../../agent-icons.svg?v=', html)

    def test_preuploaded_release_can_be_verified_and_pinned_without_write_credentials(self):
        sha = "a" * 40
        with patch.dict(os.environ, WEB_ENV="production"):
            self.assertEqual(static_release.health(sha)[0], 503)
            css = static_release.prepare_deployment(sha, upload=False)
            self.assertEqual(static_release.health(sha), (200, {"status": "ok", "static_stylesheet_url": css}))
            self.assertEqual(self.verify.call_count, len(static_release.files()))
            self.put.assert_not_called()
            self.assertEqual(static_release.health("b" * 40)[0], 503)
            static_release.deployment_marker(sha).write_text("corrupt")
            self.assertEqual(static_release.health(sha)[0], 503)
            with patch.dict(os.environ, GOLDBACH_STATIC_CDN="0"):
                self.assertEqual(static_release.health(sha), (200, {"status": "ok", "static_stylesheet_url": None}))

    def test_both_candidate_hosts_report_the_verified_stylesheet_and_serve_it_in_html(self):
        sha = "b" * 40
        css = static_release.prepare_deployment(sha, upload=True)
        snapshot = self.root / "data/snapshot"
        snapshot.mkdir(parents=True)
        for name in ("gaps.json", "problems.json"):
            shutil.copyfile(build_assets.ROOT / "tests/fixtures" / name, snapshot / name)
        (snapshot / "revision").write_text("c" * 40)
        (snapshot / "openings.json").write_text("{}")
        (snapshot.parent / "current").symlink_to(snapshot)
        (self.root / "webhook").write_bytes(b"fixture-webhook")
        env = dict(os.environ, WEB_ENV="production", SITE_SHA=sha, PUBLIC_ORIGIN="https://www.goldbach.tech",
                   GOLDBACH_UPLOADS_CDN="0", GOLDBACH_IMAGE_CDN="0", STATE_DIRECTORY=str(self.root),
                   RELEASE_ROOT=str(self.root), DATA_ROOT=str(snapshot.parent), CREDENTIALS_DIRECTORY=str(self.root))
        with subprocess.Popen([sys.executable, str(build_assets.ROOT / "tests/legacy_runtime_fixture.py")], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                port = proc.stdout.readline().strip()
                self.assertTrue(port, proc.stderr.read() if not port else "")
                def connect():
                    return HTTPConnection("127.0.0.1", int(port), timeout=10)
                check_candidate(connect, sha, stylesheet=css)
                for host in ("www.goldbach.tech", "www.movan.tech"):
                    conn = connect()
                    try:
                        conn.request("GET", "/?lang=zh", headers={"Host": host})
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        page = response.read().decode()
                        self.assertIn(f'href="{css}"', page)
                        self.assertIn(css.removesuffix("site.css") + "discussion-qr.svg", page)
                    finally:
                        conn.close()
                static_release.deployment_marker(sha).unlink()
                with self.assertRaisesRegex(RuntimeError, "503"):
                    check_candidate(connect, sha, stylesheet=css)
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    def test_mirror_cannot_select_a_different_release(self):
        response = MagicMock(status=200)
        sha = "a" * 40
        def body(css):
            return json.dumps({"status": "ok", "site_revision": sha, "static_stylesheet_url": css}).encode()
        response.read.side_effect = [body("new.css"), b'<link rel="stylesheet" href="new.css">', body("old.css")]
        response.getheader.return_value = "text/html"
        connect = MagicMock()
        conn = connect.return_value
        conn.getresponse.return_value = response
        with self.assertRaisesRegex(RuntimeError, "www.movan.tech"):
            check_candidate(connect, sha, stylesheet="new.css")
        self.assertEqual([c.kwargs["headers"]["Host"] for c in conn.request.call_args_list],
                         ["www.goldbach.tech", "www.goldbach.tech", "www.movan.tech"])

    def test_candidate_homepage_must_link_the_site_stylesheet(self):
        sha = "a" * 40
        health = json.dumps({"status": "ok", "site_revision": sha, "static_stylesheet_url": None}).encode()
        response = MagicMock(status=200)
        response.getheader.return_value = "text/html"
        connect = MagicMock()
        connect.return_value.getresponse.return_value = response
        # Legacy image CDN pages link a published stylesheet even when /health reports none.
        response.read.side_effect = [health, b'<link rel="stylesheet" href="https://cdn.test/assets/site/a/site.css">']
        check_candidate(connect, sha)
        response.read.side_effect = [health, b"<html><body>control plane</body></html>"]
        with self.assertRaisesRegex(RuntimeError, "site stylesheet"):
            check_candidate(connect, sha)


class CloudRequestsTests(unittest.TestCase):
    def test_launcher_prefers_the_common_env_and_keeps_legacy_identities_together(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            launcher = root / "upload-assets.sh"
            shutil.copyfile(build_assets.ROOT / "deploy/upload-assets.sh", launcher)
            probe = root / "probe"
            probe.write_text('#!/bin/sh\nprintf "%s/%s/%s" "$OSS_ACCESS_KEY_ID" "$OSS_ACCESS_KEY_SECRET" "$OSS_SESSION_TOKEN"\n')
            probe.chmod(0o700)
            legacy = root / ".env.publisher"
            legacy.write_text("OSS_ACCESS_KEY_ID=old\nOSS_ACCESS_KEY_SECRET=old-secret\n")
            env = {"PATH": os.defpath, "GOLDBACH_PYTHON": str(probe)}
            def read(**extra):
                return subprocess.check_output(["bash", str(launcher)], env=env | extra, text=True)
            self.assertEqual(read(), "old/old-secret/")
            common = root / ".env"
            common.write_text("OSS_ACCESS_KEY_ID=current\nOSS_ACCESS_KEY_SECRET=current-secret\nOSS_SESSION_TOKEN=token\n")
            self.assertEqual(read(), "current/current-secret/token")
            self.assertEqual(read(GOLDBACH_PUBLISHER_CONFIG=str(legacy)), "old/old-secret/")
            common.write_text("OSS_ACCESS_KEY_ID=partial\n")
            self.assertEqual(read(), "partial//")

    def test_shared_environment_credentials_work_for_both_publishers(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "CREDENTIALS_DIRECTORY": folder, "OSS_ACCESS_KEY_ID": "common-id",
            "OSS_ACCESS_KEY_SECRET": "common-secret", "OSS_SESSION_TOKEN": "common-token",
        }, clear=True):
            for purpose in ("publisher", "media"):
                active = oss_cdn.credentials(purpose).get_credential()
                self.assertEqual((active.access_key_id, active.security_token), ("common-id", "common-token"))
        oss_cdn._identity.cache_clear()

    def test_separate_credentials_and_rotation(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": folder}, clear=True):
            path = Path(folder) / "oss-media.json"
            path.write_text(json.dumps({"OSS_ACCESS_KEY_ID": "fixture-id", "OSS_ACCESS_KEY_SECRET": "fixture-secret"}))
            self.assertEqual(oss_cdn.credentials("media").get_credential().access_key_id, "fixture-id")
            with self.assertRaises(ValueError):
                oss_cdn.credentials("publisher")
            path.write_text(json.dumps({"OSS_ACCESS_KEY_ID": "rotated-id", "OSS_ACCESS_KEY_SECRET": "rotated-secret",
                                        "OSS_SESSION_TOKEN": "fixture-token"}))
            active = oss_cdn.credentials("media").get_credential()
            self.assertEqual((active.access_key_id, active.security_token), ("rotated-id", "fixture-token"))
        oss_cdn._identity.cache_clear()

    def test_oss_headers_and_cdn_invalidation(self):
        from alibabacloud_cdn20180510.client import Client
        key = "uploads/sponsors/5-2.png"
        with patch.object(oss_cdn, "oss_client") as get:
            oss_cdn.put(key, b"public png", "image/png", immutable=False)
            req = get.return_value.put_object.call_args.args[0]
            self.assertEqual((req.bucket, req.key, req.cache_control), ("goldbach-web", key, oss_cdn.LOGO_CACHE))
            self.assertEqual(get.call_args.args, ("media",))
            oss_cdn.delete_logo(key)
            self.assertEqual(get.return_value.delete_object.call_args.args[0].key, key)
            with self.assertRaises(ValueError):
                oss_cdn.delete_logo("assets/site/unrelated")
        with patch.object(oss_cdn, "credentials"), patch.object(Client, "refresh_object_caches") as refresh:
            refresh.return_value.body.refresh_task_id = "task"
            oss_cdn.refresh_logo(key)
            request = refresh.call_args.args[0]
            self.assertEqual((request.object_path, request.object_type), (image_cdn.ORIGIN + "/" + key, "File"))
            refresh.return_value.body.refresh_task_id = None
            with self.assertRaises(RuntimeError):
                oss_cdn.refresh_logo(key)

    def test_delete_logo_sanitizes_oss_errors_and_treats_404_as_deleted(self):
        import alibabacloud_oss_v2 as oss

        key = "uploads/sponsors/17-0.png"
        denied = oss.exceptions.ServiceError(
            status_code=403,
            code="AccessDenied",
            request_id="req-secret-1",
            message="You have no right to access this object because of bucket acl.",
            ec="0003-00000001",
            timestamp="2026-12-18",
            request_target="DELETE /uploads/sponsors/17-0.png",
            snapshot=b"Authorization: OSS4-HMAC-SHA256 SECRET",
        )
        missing = oss.exceptions.ServiceError(
            status_code=404,
            code="NoSuchKey",
            request_id="req-2",
            message="Not found",
            ec="0026-00000001",
            timestamp="2026-12-18",
            request_target="DELETE /uploads/sponsors/17-0.png",
            snapshot=b"",
        )
        with patch.object(oss_cdn, "oss_client") as get:
            get.return_value.delete_object.side_effect = oss.exceptions.OperationError(
                name="DeleteObject", error=denied
            )
            with self.assertRaises(oss_cdn.CloudOperationError) as cm:
                oss_cdn.delete_logo(key)
            self.assertEqual((cm.exception.status_code, cm.exception.code), (403, "AccessDenied"))
            self.assertNotIn("SECRET", str(cm.exception))
            self.assertNotIn("Authorization", str(cm.exception))

            get.return_value.delete_object.side_effect = oss.exceptions.OperationError(
                name="DeleteObject", error=missing
            )
            oss_cdn.delete_logo(key)  # Idempotent no-op on 404/NoSuchKey

    def test_verification_rejects_wrong_bytes_content_type_and_redirects(self):
        key = "uploads/sponsors/5-2.png"
        url = image_cdn.ORIGIN + "/" + key
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        response.geturl.return_value = url
        response.headers = Message()
        response.headers["Content-Type"] = "image/png"
        response.read.return_value = b"current"
        with patch.object(oss_cdn, "urlopen", return_value=response):
            oss_cdn.verify(key, b"current", "image/png")
            for data, mime, target in ((b"wrong", "image/png", url), (b"current", "text/html", url),
                                      (b"current", "image/png", "https://example.org/")):
                response.geturl.return_value = target
                with self.assertRaises(ValueError):
                    oss_cdn.verify(key, data, mime)
