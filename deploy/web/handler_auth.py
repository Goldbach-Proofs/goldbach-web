"""Zhihu OAuth, sponsor upload, session renewal, and GitHub device flow handler mixin."""

import sqlite3
import time
from urllib.parse import parse_qs, urlsplit
from . import image_cdn

from .governance import PATH as GOVERNANCE_PATH

try:
    from desk import canonical_handle
    from github_identity import GithubProofError
    import sponsors
    from zhihu_oauth import BASE as ZHIHU_PATH, page as oauth_page, redirect as oauth_redirect
except ImportError:
    from ..desk import canonical_handle
    from ..github_identity import GithubProofError
    from .. import sponsors
    from ..zhihu_oauth import BASE as ZHIHU_PATH, page as oauth_page, redirect as oauth_redirect


class AuthAndSponsorMixin:
    def governance_request(self):
        def respond(status, content):
            return self.oauth_response(GOVERNANCE_PATH, oauth_page(status, "内部治理权限", content))

        if self.command not in ("GET", "POST"):
            return self.reply(405, b"{}")
        oauth = self.APP.ZHIHU
        governance = self.APP.GOVERNANCE
        try:
            session = oauth.authenticated_session(self.headers)
            if not session:
                return respond(401, f'<p>需要有效的内部授权会话。</p><a href="{ZHIHU_PATH}">知乎登录</a>')
            subject, csrf = session
            permissions = governance.permissions(subject)
            if not permissions:
                return respond(403, "<p>当前账号未获治理授权。</p>")
            if self.command == "GET":
                return respond(200, governance.dashboard(permissions, csrf))
            if "manage_access" not in permissions:
                return respond(403, "<p>仅治理管理员可以修改授权。</p>")
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                return respond(400, "<p>无效表单。</p>")
            self.connection.settimeout(8)
            raw = self.rfile.read(size)
            fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=5, errors="strict")
            if len(raw) != size or any(len(values) != 1 for values in fields.values()):
                return respond(400, "<p>无效表单。</p>")
            if not oauth.valid_session_post(self.headers, fields.get("csrf", [""])[0], csrf):
                return respond(403, "<p>请从本站治理页面重新提交。</p>")
            status = governance.change(subject, *(fields.get(key, [""])[0] for key in ("action", "target", "role", "reason")))
            if status == 200:
                return self.oauth_response(GOVERNANCE_PATH, oauth_redirect(GOVERNANCE_PATH))
            return respond(status, "<p>变更未执行。请确认权限、表单和来源批准仍有效。</p>")
        except (ValueError, OSError):
            return respond(400, "<p>无法读取表单。</p>")
        except sqlite3.Error:
            return respond(503, "<p>治理权限存储暂不可用。</p>")

    def zhihu_request(self, path, query=""):
        app = self.APP
        if self.command == "HEAD":
            return self.reply(405, b"{}")
        if self.command == "GET" and path == sponsors.DESK + "/upload-limit":
            return self.oauth_response(
                path,
                sponsors.upload_error(self.language(urlsplit(self.path)), kind=self.sponsor_kind()),
            )
        if self.command == "POST" and path == sponsors.DESK + "/upload":
            return self.sponsor_upload(path)
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    return self.reply(400, b"{}")
                self.connection.settimeout(8)
                query = self.rfile.read(size).decode("utf-8")
            if len(query) > 12000:
                return self.reply(400, b"{}")
            fields = parse_qs(query, keep_blank_values=True, max_num_fields=12)
            if any(len(vals) != 1 for vals in fields.values()):
                return self.reply(400, b"{}")
            network = app.DESK.network_key(str(self.client_ip())) if self.command == "POST" else None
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
            if self.headers.get("Origin") != sponsors.ORIGIN:
                self.discard_upload(size)
                return notice(403, "请从本站设置页重新提交。", "Resubmit from the site settings page.")
            if not app.ZHIHU.can_upload_sponsor(self.headers):
                self.discard_upload(size)
                return notice(403, "登录已过期，请重新登录知乎后提交。", "Your session expired. Sign in with Zhihu and retry.")
            if not app.SPONSOR_UPLOAD_SLOT.acquire(blocking=False):
                self.discard_upload(size)
                return self.oauth_response(path, sponsors.upload_error(lang, busy=True, kind=kind))
            try:
                raw = self.rfile.read(size) if size > 0 else b""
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
            chunk = self.rfile.read(min(remaining, 64 * 1024))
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
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; img-src {image_sources}; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; form-action 'self' https://openapi.zhihu.com https://www.zhihu.com; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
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
