"""Zhihu OAuth, sponsor upload, session renewal, and GitHub device flow handler mixin."""

import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from . import community_submissions, image_cdn, library
from .metrics import read_body_chunk

if __package__ and __package__.startswith("deploy."):
    from ..desk import canonical_handle
    from ..github_identity import GithubProofError
    from .. import sponsors
    from ..zhihu_oauth import BASE as ZHIHU_PATH
else:
    from desk import canonical_handle
    from github_identity import GithubProofError
    import sponsors
    from zhihu_oauth import BASE as ZHIHU_PATH


class AuthAndSponsorMixin:
    def zhihu_request(self, path, query=""):
        app = self.APP
        if self.command == 'GET' and path == sponsors.DESK + '/form-script':
            # Serve the exact form logic from this backend slot, independent of the public static site.
            body = Path(sponsors.__file__).with_name('sponsor-upload.js').read_bytes()
            return self.oauth_response(path, (200, {'Content-Type': 'text/javascript; charset=utf-8'}, body))
        if self.command == "HEAD":
            return self.reply(405, b"{}")
        if self.command == "GET" and path == sponsors.DESK + "/upload-limit":
            return self.oauth_response(
                path,
                sponsors.upload_error(self.language(urlsplit(self.path)), kind=self.sponsor_kind()),
            )
        if self.command == "POST" and path == sponsors.DESK + "/upload":
            return self.sponsor_upload(path)
        community_post = self.command == "POST" and community_submissions.is_route(path)
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                limit = 196608 if path == library.PATH else community_submissions.FORM_LIMIT if community_post else 8192
                if not 0 < size <= limit or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    return self.reply(400, b"{}")
                self.connection.settimeout(8)
                raw = read_body_chunk(self, size)
                if len(raw) != size:
                    return self.reply(400, b"{}")
                query = raw.decode("utf-8")
            if path != library.PATH and not community_post and len(query) > 12000:
                return self.reply(400, b"{}")
            fields = parse_qs(query, keep_blank_values=True, max_num_fields=12,
                              errors="strict" if community_post else "replace")
            if any(len(vals) != 1 for vals in fields.values()):
                return self.reply(400, b"{}")
            network = app.DESK.network_key(str(self.client_ip())) if self.command == "POST" and not community_post else None
            status, headers, body = app.ZHIHU.handle(
                self.command,
                path,
                {k: v[0] for k, v in fields.items()},
                self.headers,
                network=network,
            )
        except (ValueError, OSError, sqlite3.Error):
            return self.reply(400, b"{}")
        return self.oauth_response(path, (status, headers, body))

    def sponsor_kind(self):
        # The form action names the section for the error pages raised before the body is parsed.
        return sponsors.kind_param(parse_qs(urlsplit(self.path).query).get("kind", [""])[0])

    def sponsor_upload(self, path):
        app = self.APP
        lang = self.language(urlsplit(self.path))
        kind = self.sponsor_kind()

        def notice(status, zh, en):
            return self.oauth_response(path, sponsors.upload_notice(status, lang, zh if lang == "zh" else en, kind))

        self.connection.settimeout(8)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size > sponsors.LIMIT:
                self.discard_upload(size)
                return self.oauth_response(path, sponsors.upload_error(lang, kind=kind))
            if not sponsors.same_origin_request(self.headers, sponsors.ORIGIN):
                self.discard_upload(size)
                return notice(403, "请从本站设置页重新提交。", "Resubmit from the site settings page.")
            if not app.ZHIHU.can_upload_sponsor(self.headers):
                self.discard_upload(size)
                return notice(403, "登录已过期，请重新登录知乎后提交。", "Your session expired. Sign in with Zhihu and retry.")
            if not app.SPONSOR_UPLOAD_SLOT.acquire(blocking=False):
                self.discard_upload(size)
                return self.oauth_response(path, sponsors.upload_error(lang, busy=True, kind=kind))
            try:
                raw = read_body_chunk(self, size) if size > 0 else b""
                if len(raw) != size or self.headers.get_content_type() != "multipart/form-data":
                    raise ValueError("incomplete upload")
                fields = sponsors.upload_fields(self.headers["Content-Type"], raw)
                fields["lang"] = lang
                result = app.ZHIHU.handle("POST", path, fields, self.headers)
            finally:
                app.SPONSOR_UPLOAD_SLOT.release()
        except (ValueError, RecursionError):
            return notice(400, "上传表单不完整，请重新选择图片后再试。", "The upload was incomplete. Select the image again and retry.")
        except TimeoutError:
            return notice(408, "上传超时，请重新提交。", "The upload timed out. Try again.")
        except sqlite3.Error:
            self.log_error("Sponsor submission database unavailable")
            return notice(503, "暂时无法保存投稿，请稍后重试。", "Submission could not be saved. Try again shortly.")
        return self.oauth_response(path, result)

    def discard_upload(self, size):
        # Drain a buffered proxy request so closing the TLS connection keeps the error response.
        remaining = min(size, 5 * 1024 * 1024)
        while remaining > 0:
            chunk = read_body_chunk(self, min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)

    def renew_zhihu_session(self):
        try:
            cookie = self.APP.ZHIHU.renew_cookie(self.headers)
        except sqlite3.Error:
            return
        if cookie:
            self.send_header("Set-Cookie", cookie)

    def oauth_response(self, path, result):
        status, headers, body = result
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if self.command == "GET" and status == 200 and "Set-Cookie" not in headers:
            self.renew_zhihu_session()
        self.send_header("Cache-Control", "no-store")
        # Form pages must preserve Origin on same-site POSTs for CSRF validation.
        policy = "same-origin" if path != ZHIHU_PATH + "/callback" else "no-referrer"
        self.send_header("Referrer-Policy", policy)
        image_sources = "'self' " + image_cdn.ORIGIN if image_cdn.asset_url("goldbach-icon.svg") else "'self'"
        payment = " https://ifdian.net https://afdian.com" if path == sponsors.DESK else ""
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; img-src {image_sources}; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; form-action 'self' https://openapi.zhihu.com http://openapi.zhihu.com "
            f"https://www.zhihu.com https://*.zhihu.com{payment}; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def github_device_post(self, desk, path, body):
        github_device = self.APP.GITHUB_DEVICE
        if github_device is None:
            return 503, {"error": "github_device_unavailable"}
        purpose = f"contributor:{desk.slug}"
        try:
            if path.endswith("/auth-device-start"):
                handle = canonical_handle(body.get("handle"))
                network = desk.network_key(str(self.client_ip()))
                if not handle or not network:
                    return 400, {"error": "invalid_auth"}
                return 200, github_device.start(purpose, network, handle)
            result = github_device.poll(purpose, body.get("ticket"))
            if result["state"] != "authorized":
                return 200, result
            return desk.issue_contributor_pass(result["github_uid"], result["handle"], int(time.time()))
        except GithubProofError as exc:
            return exc.status, {"error": exc.code}
