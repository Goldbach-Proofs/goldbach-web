"""Exercise identity linking with isolated sessions and stubbed provider network calls."""

from tests import enable_deploy_imports
import re
import io
import os
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

enable_deploy_imports()
import zhihu_oauth as oauth
import github_identity


class ZhihuProviderTests(unittest.TestCase):
    config = {"app_id": "1043", "app_key": "dummy-test-secret"}

    def exchange(self, *replies):
        responses = [io.BytesIO(json.dumps(r).encode()) for r in replies]
        with patch.object(oauth, "build_opener") as factory:
            factory.return_value.open.side_effect = responses
            profile = oauth.exchange_profile(self.config, "dummy-one-time-code")
            for call in factory.call_args_list:
                self.assertIsInstance(call.args[0], oauth.NoRedirect)
            return profile, [c.args[0] for c in factory.return_value.open.call_args_list]

    def test_server_side_exchange_and_minimal_profile_with_exact_user_id(self):
        token = {"access_token": "dummy-test-token", "token_type": "Bearer", "expires_in": 3600}
        uid = 969570047710216293
        result, (exchange, info) = self.exchange(token, {
            "uid": uid, "fullname": "测试昵称", "avatar_path": "https://picx.zhimg.com/avatar.jpg",
            "url_token": "test-author", "phone_no": "private-field", "email": "private@example.invalid",
            "url": f"https://openapi.zhihu.com/users/{uid}",
        })
        self.assertEqual(exchange.get_method(), "POST")
        self.assertEqual(exchange.full_url, "https://openapi.zhihu.com/access_token")
        self.assertEqual(exchange.get_header("Content-type"), "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(exchange.data.decode()), {
            "app_id": ["1043"], "app_key": [self.config["app_key"]],
            "grant_type": ["authorization_code"], "code": ["dummy-one-time-code"],
            "redirect_uri": ["https://www.goldbach.tech/auth/zhihu/callback"],
        })
        self.assertEqual(info.full_url, "https://openapi.zhihu.com/user")
        self.assertEqual(info.get_method(), "GET")
        self.assertEqual(info.get_header("Authorization"), "Bearer dummy-test-token")
        self.assertEqual(result, {
            "subject": str(uid), "name": "测试昵称", "avatar_url": "https://picx.zhimg.com/avatar.jpg",
            "profile_url": "https://www.zhihu.com/people/test-author",
        })

    def test_discard_unverified_urls(self):
        result, _ = self.exchange({"access_token": "ok"}, {
            "uid": "1", "fullname": "example", "avatar_path": "https://zhimg.com.example.invalid/fake.png",
            "url": "https://openapi.zhihu.com/users/1", "url_token": "../settings",
        })
        self.assertEqual((result["avatar_url"], result["profile_url"]), ("", ""))

    def test_invalid_provider_replies_fail_closed(self):
        for token in [{"code": 403}, {"access_token": ""}, {"access_token": "abc\r\nBad: header"}]:
            with self.subTest(token=token), self.assertRaises(ValueError):
                self.exchange(token)
        for profile in [{"code": 20004, "data": "Token type is error"}, {"uid": True, "fullname": "ok"},
                        {"uid": 1, "fullname": " "}, {"fullname": "only-name"}]:
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                self.exchange({"access_token": "ok"}, profile)


class ZhihuLinkTests(unittest.TestCase):
    origin = "https://www.goldbach.tech"
    home = "/auth/zhihu"
    callback = "/auth/zhihu/callback"
    gist = "https://gist.github.com/alice/" + "a" * 32

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config = {"app_id": "1043", "app_key": "dummy-test-secret"}
        self.directory = Path(directory)
        self.app = oauth.ZhihuOAuth(self.directory / "identity.sqlite3", self.config)
        self.exchange = self.enterContext(patch.object(oauth, "exchange_profile", return_value={
            "subject": "123", "name": "测试昵称", "avatar_url": "", "profile_url": "",
        }))
        self.verify = self.enterContext(patch.object(oauth, "verify_gist", return_value=(77, "alice")))

    def request(self, method, path, params=None, cookie="", origin=None):
        headers = {"Host": "www.goldbach.tech"}
        if cookie:
            headers["Cookie"] = cookie
        if method == "POST":
            headers["Origin"] = self.origin if origin is None else origin
        return self.app.handle(method, path, params or {}, headers, network="fixture-network")

    def page(self, cookie=""):
        status, headers, body = self.request("GET", self.home, cookie=cookie)
        self.assertEqual(status, 200)
        token = re.search(r'name="csrf" value="([^"]+)"', body.decode())
        self.assertIsNotNone(token)
        if "Set-Cookie" in headers:
            cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertTrue(cookie)
        return cookie, token[1]

    def start(self):
        cookie, csrf = self.page()
        status, headers, _ = self.request("POST", self.home + "/start", {"csrf": csrf}, cookie)
        self.assertEqual(status, 303)
        url = urlsplit(headers["Location"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "openapi.zhihu.com", "/authorize"))
        query = parse_qs(url.query)
        self.assertEqual(query["redirect_uri"], [self.origin + self.callback])
        self.assertEqual(query["app_id"], [self.config["app_id"]])
        self.assertNotIn(self.config["app_key"], headers["Location"])
        self.assertGreaterEqual(len(query["state"][0]), 22)
        return headers.get("Set-Cookie", cookie).split(";", 1)[0], query["state"][0]


    def test_session_lifetimes_renewal_and_logout(self):
        _, headers, _ = self.request("GET", self.home)
        self.assertIn("Max-Age=1200", headers["Set-Cookie"])
        pending = headers["Set-Cookie"].split(";", 1)[0]
        canonical = {"Host": "www.goldbach.tech", "Cookie": pending}
        self.assertIsNone(self.app.renew_cookie(canonical))
        signed_in, csrf = self.login()
        canonical["Cookie"] = signed_in
        self.assertIsNone(self.app.renew_cookie(canonical))
        sid = oauth.digest(signed_in.split("=", 1)[1])
        now = int(oauth.time.time())
        with closing(sqlite3.connect(self.app.db)) as db, db:
            expires, = db.execute("SELECT expires FROM sessions WHERE sid=?", (sid,)).fetchone()
            self.assertLessEqual(abs(expires - now - oauth.LOGIN_LIFETIME), 2)
            db.execute("UPDATE sessions SET expires=? WHERE sid=?", (now+300, sid))
        self.assertIn("Max-Age=1209600", self.app.renew_cookie(canonical))
        self.assertIsNone(self.app.renew_cookie(canonical))
        status, headers, _ = self.request("POST", self.home + "/logout", {"csrf": csrf}, signed_in)
        self.assertEqual(status, 303)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertFalse(self.app.can_upload_sponsor(canonical))

    def test_page_views_only_attribute_current_canonical_logins(self):
        signed_in, _ = self.login()
        canonical = {"Host": "www.goldbach.tech", "Cookie": signed_in}
        self.assertEqual(self.app.page_session(canonical), (None, "123"))
        self.assertEqual(self.app.page_session({"Host": "www.goldbach.tech"}), (None, ""))
        self.assertEqual(self.app.page_session(dict(canonical, Host="localhost")), (None, None))
        with closing(sqlite3.connect(self.app.db)) as db, db:
            db.execute("UPDATE sessions SET expires=0")
        self.assertEqual(self.app.page_session(canonical), (None, ""))

    def login(self):
        cookie, state = self.start()
        code = "authorization-code-for-this-session"
        status, headers, body = self.request("GET", self.callback, {"state": state, "authorization_code": code}, cookie)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], self.home)
        self.assertNotIn(code.encode(), body)
        rotated = headers["Set-Cookie"].split(";", 1)[0]
        self.assertNotEqual(rotated, cookie)
        self.exchange.assert_called_once_with(self.config, code)
        self.assertFalse(self.app.public_profiles())
        replay, _, _ = self.request("GET", self.callback, {"state": state, "authorization_code": code}, cookie)
        self.assertGreaterEqual(replay, 400)
        self.assertEqual(self.exchange.call_count, 1)
        return self.page(rotated)

    def subscribe(self, *owners):
        with closing(sqlite3.connect(self.app.db)) as db, db:
            db.executemany("""INSERT INTO participant_subscriptions(owner,afdian_user_id,expires_at) VALUES(?,?,?)
                              ON CONFLICT(owner) DO UPDATE SET expires_at=excluded.expires_at""",
                           [(owner, owner.zfill(32), int(time.time()) + 3600) for owner in owners])

    def review_form(self, admin, ident):
        import sponsors
        page = self.request("GET", sponsors.DESK, {}, admin)[2].decode()
        for form in re.findall(r'<form class="review".*?</form>', page, re.S):
            fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
            if fields["id"] == str(ident):
                return fields
        self.fail(f"Missing review form for submission {ident}")

    def test_logged_in_upload_review_publication_and_withdrawal(self):
        from PIL import Image
        import sponsors
        flow = sponsors.logo_publication
        self.enterContext(patch.dict(os.environ, WEB_ENV="production", GOLDBACH_UPLOADS_CDN="1", GOLDBACH_IMAGE_CDN="1",
                                    GOLDBACH_INITIAL_ADMIN_PROFILE="https://www.zhihu.com/people/site-admin"))
        cloud = self.enterContext(patch.object(flow, "oss_cdn", autospec=True))
        owner, token = self.login()
        self.subscribe("123")
        image = io.BytesIO()
        Image.new("RGB", (28, 14), "green").save(image, "JPEG")
        fields = {"csrf": token, "name": "Test Lab", "logo": image.getvalue()}
        path = sponsors.DESK
        sync = lambda: flow.sync_batch(self.app.db, sponsors.render_public_logo)
        wall = lambda: sponsors.wall(self.app.db, "zh", "../")
        self.assertEqual(self.request("POST", path + "/upload", fields)[0], 403)
        self.assertEqual(self.request("POST", path + "/upload", fields, owner)[0], 303)
        with closing(sqlite3.connect(self.app.db)) as db:
            ident = db.execute("SELECT id FROM sponsor_logos").fetchone()[0]
        self.assertNotIn(ident, {int(name.split("-")[0]) for name in flow.image_cdn.publication()[2]})
        self.assertEqual(self.request("GET", f"{path}/preview/{ident}", {}, owner)[0], 200)
        self.assertEqual(self.request("GET", f"{path}/preview/{ident}")[0], 403)
        self.assertEqual(sync(), 0)
        cloud.put.assert_not_called()
        cloud.delete_logo.assert_not_called()
        self.assertEqual(self.request("POST", path + "/review", {"csrf": token, "id": str(ident), "decision": "approved"}, owner)[0], 403)
        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="456", profile_url="https://www.zhihu.com/people/site-admin")
        admin, _ = self.login()
        def decide(action):
            return self.request("POST", path + "/review", {**self.review_form(admin, ident), "decision": action}, admin)[0]
        def retry():
            with closing(sqlite3.connect(self.app.db)) as db, db:
                db.execute("UPDATE logo_publications SET retry_at=0")

        self.assertEqual(sponsors.site_assets(self.app)[0], [])
        self.assertEqual(decide("approved"), 303)
        self.assertEqual(sponsors.site_assets(self.app)[0][0]["name"], "Test Lab")
        key = f"uploads/sponsors/{ident}-1.png"
        self.assertIn(f"../sponsors/logo/{ident}-1.png", wall())
        cloud.verify.side_effect = OSError("not visible at edge yet")
        self.assertEqual(sync(), 1)
        self.assertIn(f"../sponsors/logo/{ident}-1.png", wall())
        key_in_request, normalized, mime = cloud.put.call_args.args
        self.assertEqual((key_in_request, mime, normalized[:8]), (key, "image/png", b"\x89PNG\r\n\x1a\n"))
        cloud.verify.side_effect = None
        retry()
        self.assertEqual(sync(), 1)
        cloud.put.assert_called_once()
        self.assertIn(flow.image_cdn.ORIGIN + "/" + key, wall())
        self.assertEqual(decide("withdrawn"), 303)
        self.assertEqual(sponsors.site_assets(self.app)[0], [])
        self.assertNotIn(key, wall())
        self.assertIsNone(sponsors.public_logo_record(self.app.db, ident, 1))
        cloud.refresh_logo.side_effect = OSError("retry")
        self.assertEqual(sync(), 1)
        cloud.delete_logo.assert_called_once_with(key)
        cloud.refresh_logo.assert_called_once_with(key)
        cloud.refresh_logo.side_effect = None
        retry()
        self.assertEqual(sync(), 1)
        self.assertEqual(sync(), 0)
        cloud.delete_logo.assert_called_once()
        self.assertEqual(cloud.refresh_logo.call_count, 2)

    def test_sponsor_moderation_and_authenticated_header(self):
        from PIL import Image
        import sponsors
        desk = sponsors.DESK
        owner_url = "https://www.zhihu.com/people/cg-22-2"
        self.enterContext(patch.dict("os.environ", {"GOLDBACH_INITIAL_ADMIN_PROFILE": owner_url, "GOLDBACH_INITIAL_ADMIN_UID": ""}))
        self.exchange.return_value.update(name="lifesize", avatar_url="https://picx.zhimg.com/a.jpg",
                                          profile_url="https://www.zhihu.com/people/example-author")
        user, csrf = self.login()
        self.subscribe("123", "456", "789")
        head = self.app.account_link({"Host":"www.goldbach.tech","Cookie":user},"zh")
        self.assertIn("设置",head)
        self.assertIn("https://picx.zhimg.com/a.jpg",head)
        self.assertNotIn("设置",self.app.account_link({"Host":"www.goldbach.tech"},"zh"))
        png = io.BytesIO()
        Image.new("RGB",(4,2)).save(png,"PNG")
        url = "https://example.org/research?a=1&b=2"
        upload = {"csrf":csrf,"name":"Example <Org>","logo":png.getvalue(),"website":url}
        self.assertFalse(self.app.can_upload_sponsor({"Host":"www.goldbach.tech"}))
        self.assertTrue(self.app.can_upload_sponsor({"Host":"www.goldbach.tech","Cookie":user}))
        status, _, failure = self.request("POST",desk+"/upload",{**upload,"logo":b"<svg/>"},user)
        self.assertEqual(status, 400)
        self.assertIn("图片无法读取", failure.decode())
        for bad_url in ("javascript:alert(1)", "https://other.org@example.org", "https://127.0.0.1/"):
            self.assertEqual(self.request("POST",desk+"/upload",{**upload,"website":bad_url},user)[0],400)
        self.assertEqual(self.request("POST",desk+"/upload",upload,user,origin="https://invalid.example")[0],403)
        self.assertEqual(self.request("POST",desk+"/upload",upload,user)[0],303)
        self.assertIsNone(sponsors.public_logo(self.app.db,1))
        status, preview_headers, preview = self.request("GET",desk+"/preview/1",{},user)
        self.assertEqual(status,200)
        self.assertTrue(preview.startswith(b"\x89PNG"))
        self.assertEqual(preview_headers["Content-Type"],"image/png")
        self.assertIn("private",preview_headers.get("Cache-Control",""))
        etag = preview_headers["ETag"]
        again = self.app.handle("GET",desk+"/preview/1",{},
                                {"Host":"www.goldbach.tech","Cookie":user,"If-None-Match":etag})
        self.assertEqual(again[0],304)
        self.assertEqual(again[2],b"")
        self.assertNotIn("example.org", sponsors.wall(self.app.db,"zh",""))
        decision = {"csrf":csrf,"id":"1","decision":"approved"}
        self.assertEqual(self.request("POST",desk+"/review",decision,user)[0],403)
        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="456",profile_url=owner_url)
        admin, token = self.login()
        pending = self.request("GET",desk,{"view":"pending"},admin)[2].decode()
        self.assertIn('/sponsor-settings.css',pending)
        self.assertIn("提交人",pending)
        self.assertIn('href="https://www.zhihu.com/people/example-author"',pending)
        self.assertIn("UID 123",pending)
        self.assertNotIn("提交人",self.request("GET",desk,{},user)[2].decode())
        self.assertNotIn("赞助时请备注好单位名称", pending)
        self.assertIn('class="status pending"',pending)
        self.assertIn('value="approved"',pending)
        self.assertIn('https://example.org/research?a=1&amp;b=2', pending)
        self.assertEqual(self.request("POST",desk+"/review",{**decision,"csrf":token},admin)[0],303)
        self.assertNotIn('Example &lt;Org&gt;', self.request("GET",desk,{"view":"pending"},admin)[2].decode())
        self.assertIn("Example &lt;Org&gt;",sponsors.wall(self.app.db,"zh",""))
        self.assertIn('href="https://example.org/research?a=1&amp;b=2"', sponsors.wall(self.app.db,"zh",""))
        raw_logo = sponsors.public_logo(self.app.db,1)
        self.assertTrue(raw_logo.startswith(b"\x89PNG"))
        webp_bytes, webp_mime = sponsors.render_public_logo(raw_logo, webp=True)
        self.assertEqual(webp_mime, "image/webp")
        self.assertEqual(webp_bytes[:4], b"RIFF")
        self.assertEqual(webp_bytes[8:12], b"WEBP")
        png_bytes, png_mime = sponsors.render_public_logo(raw_logo, webp=False)
        self.assertEqual(png_mime, "image/png")
        self.assertTrue(png_bytes.startswith(b"\x89PNG"))
        noisy = Image.effect_noise((480, 240), 50).convert("RGBA")
        noisy_buf = io.BytesIO()
        noisy.save(noisy_buf, format="PNG")
        noisy_raw = noisy_buf.getvalue()
        self.assertGreater(len(noisy_raw), 20_480)
        hd_bytes, _ = sponsors.render_public_logo(noisy_raw, webp=True, hd=True)
        sd_bytes, _ = sponsors.render_public_logo(noisy_raw, webp=True, hd=False)
        self.assertEqual(Image.open(io.BytesIO(hd_bytes)).size, (480, 240))
        self.assertEqual(Image.open(io.BytesIO(sd_bytes)).size, (280, 140))
        self.assertIn('loading="lazy" decoding="async"', sponsors.wall(self.app.db,"zh",""))
        self.assertEqual(self.request("POST",desk+"/upload",{**upload,"csrf":token,"name":"Second Lab"},admin)[0],303)
        self.assertEqual(self.request("POST",desk+"/review",{**decision,"csrf":token,"id":"2"},admin)[0],303)
        sort = {"csrf":token,"original":"1,2","order":"2,1","kind":"participant"}
        self.assertNotIn(b'sponsor-sort-list',self.request("GET",desk,{"view":"approved"},user)[2])
        self.assertNotIn(b'sponsor-sort-list',self.request("GET",desk,{"view":"approved"},admin)[2])
        self.assertIn(b'sponsor-sort-list',self.request("GET",desk,{"view":"approved","kind":"participant"},admin)[2])
        self.assertEqual(self.request("POST",desk+"/order",{**sort,"csrf":csrf},user)[0],403)
        self.assertEqual(self.request("POST",desk+"/order",{**sort,"order":"1,1"},admin)[0],400)
        self.assertEqual(self.request("POST",desk+"/order",{**sort,"kind":""},admin)[0],400)
        self.assertEqual(self.request("POST",desk+"/order",sort,admin)[0],303)
        rendered = sponsors.wall(self.app.db,"zh","")
        self.assertLess(rendered.index("Second Lab"),rendered.index("Example &lt;Org&gt;"))
        self.assertIn("<h2>参与单位</h2>", rendered)
        self.assertIn("登记挂上参与单位 Logo", rendered)
        colophon_without_logo = sponsors.author_colophon(self.app.db, "zh", "")
        self.assertIn("发起团队:", colophon_without_logo)
        self.assertNotIn("@lifesize", colophon_without_logo)
        self.assertIn("联合发起：", colophon_without_logo)
        self.assertIn("<strong>知乎科学</strong>", colophon_without_logo)
        self.assertIn("colophon-sep", colophon_without_logo)
        self.assertNotIn("colophon-x", colophon_without_logo)
        self.assertNotIn("author-avatar", colophon_without_logo)
        self.assertNotIn("coinitiator-logo", colophon_without_logo)
        origin_note = sponsors.hero_origin_note("zh")
        self.assertIn("由 @lifesize 发起 · 知乎科学联合推动，知乎答主 lifesize 在知乎 AI4S 讨论社群「知乎 研 Club」中发起本次活动。", origin_note)
        self.assertIn("知乎科学持续支持研究者连接、公开讨论与阶段成果传播。", origin_note)
        self.assertIn("知乎 AI Works 入口", origin_note)
        self.assertNotIn("参与知乎公开讨论", origin_note)
        self.assertEqual(sponsors.hero_origin_note("zh", goldbach=False), "")
        sub_colophon = sponsors.author_colophon(self.app.db, "zh", "../../", goldbach=False)
        for lockup in (colophon_without_logo, sub_colophon, sponsors.footer_credit(None, "en", "../../")):
            self.assertIn('href="https://github.com/OurGoldbachProofs"', lockup)
            self.assertIn('aria-label="OurGoldbachProofs"', lockup)
            self.assertNotIn("/people/cg-22-2", lockup)
            self.assertNotIn("@lifesize", lockup)
        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="789", profile_url="https://www.zhihu.com/people/third-author")
        third, third_csrf = self.login()
        self.assertEqual(self.request("POST",desk+"/upload",{**upload,"csrf":third_csrf,"name":"知乎科学","website":"https://www.zhihu.com/org/zhi-hu-ke-xue"},third)[0],303)
        self.assertEqual(self.request("POST",desk+"/review",{**decision,"csrf":token,"id":"3"},admin)[0],303)
        colophon_with_logo = sponsors.author_colophon(self.app.db, "zh", "")
        self.assertIn('src="sponsors/logo/3-1.png"', colophon_with_logo)
        self.assertIn('alt="知乎科学"', colophon_with_logo)
        self.assertNotIn("<strong>知乎科学</strong>", colophon_with_logo)
        footer_lockup = sponsors.footer_credit(self.app.db, "zh", "")
        self.assertIn("OurGoldbachProofs", footer_lockup)
        self.assertIn('src="sponsors/logo/3-1.png"', footer_lockup)
        self.assertIn("colophon-sep", footer_lockup)
        self.assertNotIn("colophon-x", footer_lockup)
        self.assertIn("知乎科学", sponsors.wall(self.app.db, "zh", ""))
        self.assertEqual(self.request("POST",desk+"/order",sort,admin)[0],409)
        self.assertEqual(self.request("POST",desk+"/review",{**decision,"csrf":token},admin)[0],409)
        self.assertEqual(self.request("POST",desk+"/review",{**self.review_form(admin, 1),"decision":"withdrawn"},admin)[0],303)
        self.assertIsNone(sponsors.public_logo(self.app.db,1))
        self.assertEqual(self.request("POST",desk+"/logout",{"csrf":token},admin)[0],303)
        self.assertNotIn("设置",self.app.account_link({"Host":"www.goldbach.tech","Cookie":admin},"zh"))

    def test_one_desk_selects_and_reviews_both_sections(self):
        from PIL import Image
        import sponsors
        desk = sponsors.DESK
        owner_url = "https://www.zhihu.com/people/cg-22-2"
        self.enterContext(patch.dict("os.environ", {"GOLDBACH_INITIAL_ADMIN_PROFILE": owner_url, "GOLDBACH_INITIAL_ADMIN_UID": ""}))

        # A signed-out visitor from the sponsor wall signs in and comes back to the sponsor section.
        status, _, signin = self.request("GET", desk, {"kind": "sponsor"})
        self.assertEqual(status, 200)
        self.assertIn("管理员", signin.decode())
        self.assertNotIn("申请成为赞助单位", signin.decode())
        self.assertIn('name="next" value="sponsor-units"', signin.decode())
        cookie, csrf = self.page()
        status, headers, _ = self.request("POST", self.home + "/start", {"csrf": csrf, "next": "sponsor-units"}, cookie)
        self.assertEqual(status, 303)
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        status, headers, _ = self.request("GET", self.callback, {"state": state, "authorization_code": "code"}, cookie)
        self.assertEqual((status, headers["Location"]), (303, desk + "?kind=sponsor&lang=zh"))
        user, csrf = self.page(headers["Set-Cookie"].split(";", 1)[0])
        self.assertEqual(self.request("GET", desk, {"kind": "sponsor"}, user)[0], 403)
        self.subscribe("123")
        self.assertEqual(self.request("GET", desk, {"kind": "sponsor"}, user)[0], 403)

        png = io.BytesIO()
        Image.new("RGB", (4, 2)).save(png, "PNG")
        logo = png.getvalue()
        status, headers, _ = self.request("POST", desk + "/upload", {"csrf": csrf, "name": "Participating Lab", "logo": logo}, user)
        self.assertEqual((status, headers["Location"]), (303, desk + "?lang=zh"))
        sponsor_fields = {"csrf": csrf, "name": "Sponsoring Co", "logo": logo, "kind": "sponsor"}
        self.assertEqual(self.request("POST", desk + "/upload", sponsor_fields, user)[0], 403)
        self.assertEqual(self.request("POST", desk + "/upload",
                                      {"csrf": csrf, "name": "Wrong Wall", "logo": logo, "kind": "other"}, user)[0], 400)

        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="456", profile_url=owner_url)
        admin, token = self.login()
        status, headers, _ = self.request("POST", desk + "/upload", {**sponsor_fields, "csrf": token}, admin)
        self.assertEqual((status, headers["Location"]), (303, desk + "?kind=sponsor&lang=zh"))
        with closing(sqlite3.connect(self.app.db)) as db:
            self.assertEqual(db.execute("SELECT owner,kind,access_type,state FROM sponsor_logos ORDER BY id").fetchall(),
                             [("123", "participant", "subscription", "pending"), ("456", "sponsor", "internal", "pending")])
        page = self.request("GET", desk, {}, admin)[2].decode()
        self.assertIn("Participating Lab", page)
        self.assertIn("Sponsoring Co", page)
        self.assertIn('<span class="partition">参与单位</span>', page)
        self.assertIn('<span class="partition">赞助单位</span>', page)
        self.assertNotIn('value="move"', page)
        self.assertNotIn("Sponsoring Co", self.request("GET", desk, {}, user)[2].decode())
        self.assertEqual(self.request("GET", desk + "/preview/1", {}, user)[0], 200)
        self.assertEqual(self.request("GET", desk + "/preview/2", {}, user)[0], 404)
        self.assertEqual(self.request("GET", desk + "/preview/2", {}, admin)[0], 200)
        sponsor_entry = self.request("GET", desk, {"kind": "sponsor"}, admin)[2].decode()
        self.assertNotIn("申请成为赞助单位", sponsor_entry)
        self.assertIn('name="kind" value="sponsor"', sponsor_entry)
        self.assertIn("Sponsoring Co", sponsor_entry)
        self.assertNotIn("Participating Lab", sponsor_entry)

        # The public sponsor wall links to the administrator sign-in page.
        wall = sponsors.wall(self.app.db, "zh", "")
        self.assertIn("<h2>参与单位</h2>", wall)
        self.assertIn("<h2>赞助单位</h2>", wall)
        self.assertLess(wall.index("参与单位"), wall.index("赞助单位"))
        self.assertIn(f'href="https://www.goldbach.tech{desk}?kind=sponsor&amp;lang=zh"', wall)
        self.assertNotIn("Sponsoring Co", wall)
        self.assertIn("管理员入口", wall)
        self.assertNotIn("申请成为赞助单位", wall)
        english = sponsors.wall(self.app.db, "en", "")
        self.assertIn("<h2>Sponsoring organizations</h2>", english)
        self.assertIn("Admin", english)
        self.assertNotIn("Apply to become a sponsor", english)
        pending = self.request("GET", desk, {"view": "pending"}, admin)[2].decode()
        self.assertIn("Participating Lab", pending)
        self.assertIn("Sponsoring Co", pending)
        self.assertIn('value="approved"', pending)
        # Both kinds require approval in their original section, even for an administrator.
        conflict = {"csrf": token, "id": "2", "kind": "participant"}
        self.assertEqual(self.request("POST", desk + "/review", {**conflict, "decision": "approved"}, admin)[0], 400)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {"csrf": token, "id": "2", "decision": "approved", "kind": "sponsor"}, admin)[0], 303)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {**self.review_form(admin, 2), "kind": "participant", "decision": "move"}, admin)[0], 400)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {"csrf": token, "id": "1", "decision": "approved", "kind": "sponsor"}, admin)[0], 400)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {"csrf": token, "id": "1", "decision": "approved", "kind": "participant"}, admin)[0], 303)
        participating, sponsoring = sponsors.wall(self.app.db, "zh", "").split('id="sponsor-orgs"')
        self.assertIn("Participating Lab", participating)
        self.assertNotIn("Sponsoring Co", participating)
        self.assertNotIn("Participating Lab", sponsoring)
        self.assertIn("Sponsoring Co", sponsoring)
        self.assertIsNotNone(sponsors.public_logo(self.app.db, 1))

        # An approved participant cannot be moved into the internal section either.
        old_review = self.review_form(admin, 1)
        move = {**old_review, "decision": "move", "kind": "sponsor"}
        before = sponsors.public_logo_record(self.app.db, 1)
        self.assertEqual(self.request("POST", desk + "/review", move, admin)[0], 400)
        self.assertEqual(sponsors.public_logo_record(self.app.db, 1), before)
        self.assertEqual(self.review_form(admin, 1)["revision"], old_review["revision"])

        # Display order stays per section.
        self.assertEqual(self.request("POST", desk + "/upload",
                                      {"csrf": token, "name": "Second Sponsor", "logo": logo, "kind": "sponsor"}, admin)[0], 303)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {"csrf": token, "id": "3", "decision": "approved", "kind": "sponsor"}, admin)[0], 303)
        sort = {"csrf": token, "original": "2,3", "order": "3,2", "kind": "sponsor"}
        self.assertEqual(self.request("POST", desk + "/order", {**sort, "kind": "participant"}, admin)[0], 409)
        self.assertEqual(self.request("POST", desk + "/order", sort, admin)[0], 303)
        wall = sponsors.wall(self.app.db, "zh", "")
        self.assertLess(wall.index("Second Sponsor"), wall.index("Sponsoring Co"))

        # The co-initiator lockup keeps the Zhihu Science logo whichever wall it is shown on.
        self.assertEqual(self.request("POST", desk + "/upload",
                                      {"csrf": token, "name": "知乎科学", "logo": logo, "kind": "sponsor"}, admin)[0], 303)
        self.assertEqual(self.request("POST", desk + "/review",
                                      {"csrf": token, "id": "4", "decision": "approved", "kind": "sponsor"}, admin)[0], 303)
        self.assertIn('src="sponsors/logo/4-1.png"', sponsors.author_colophon(self.app.db, "zh", ""))
        self.assertIn('src="sponsors/logo/4-1.png"', sponsors.footer_credit(self.app.db, "zh", ""))

    def test_owner_edits_one_participant_and_changes_require_review(self):
        from PIL import Image
        import sponsors
        desk = sponsors.DESK
        self.enterContext(patch.dict("os.environ", {"GOLDBACH_INITIAL_ADMIN_UID": "456"}))
        user, csrf = self.login()
        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="456")
        admin, admin_csrf = self.login()
        self.subscribe("123")

        def make_logo(color):
            image = io.BytesIO()
            Image.new("RGB", (4, 2), color).save(image, "PNG")
            return image.getvalue()

        def submit(**fields):
            params = {"csrf": csrf, "name": "Original", "kind": "participant", **fields}
            return self.request("POST", desk + "/upload", params, user)[0]

        def review(revision, decision="approved"):
            return self.request("POST", desk + "/review", {
                "csrf": admin_csrf, "id": "1", "decision": decision, "revision": str(revision),
            }, admin)[0]

        original_logo = make_logo("red")
        original_url = "https://original.example.org/"
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [pool.submit(submit, logo=original_logo, website=original_url) for _ in range(2)]
            self.assertEqual(sorted(future.result() for future in responses), [303, 409])
        form = self.request("GET", desk, {}, user)[2].decode().split('id="logo-upload"', 1)[1].split("</form>", 1)[0]
        self.assertIn('value="Original"', form)
        self.assertIn(f'value="{original_url}"', form)
        self.assertIn('name="id" value="1"', form)
        self.assertIn('name="revision" value="0"', form)
        self.assertNotIn("required", re.search(r'<input [^>]*name="logo"[^>]*>', form)[0])
        self.assertEqual(review(0), 303)
        old_image = sponsors.public_logo(self.app.db, 1)
        old_wall = sponsors.wall(self.app.db, "zh", "")
        old_src = re.search(r'src="(sponsors/logo/[^"]+)"', old_wall)[1]
        foreign_edit = {"csrf": admin_csrf, "id": "1", "revision": "1", "name": "Other Owner", "logo": original_logo}
        self.assertIn(self.request("POST", desk + "/upload", foreign_edit, admin)[0], (403, 404, 409))
        self.assertEqual(sponsors.wall(self.app.db, "zh", ""), old_wall)

        edit = {"id": "1", "revision": "1", "name": "Renamed", "website": ""}
        self.assertEqual(submit(**edit), 303)
        self.assertIsNone(sponsors.public_logo(self.app.db, 1))
        self.assertNotIn("Renamed", sponsors.wall(self.app.db, "zh", ""))
        self.assertEqual(review(1), 409)
        self.assertEqual(submit(**edit), 409)
        self.assertEqual(review(2), 303)
        self.assertEqual(sponsors.public_logo(self.app.db, 1), old_image)
        wall = sponsors.wall(self.app.db, "zh", "")
        self.assertNotIn(original_url, wall)
        self.assertIn("Renamed", wall)

        new_url = "https://updated.example.org/"
        edit.update(revision="3", website=new_url, logo=make_logo("blue"))
        self.assertEqual(submit(**edit), 303)
        self.assertEqual(review(4), 303)
        wall = sponsors.wall(self.app.db, "zh", "")
        self.assertIn(f'href="{new_url}"', wall)
        self.assertNotIn(f'src="{old_src}"', wall)
        self.assertEqual(wall.count("<figure>"), 1)
        self.assertIsNone(sponsors.public_logo_record(self.app.db, 1, revision=1))
        self.assertNotEqual(sponsors.public_logo(self.app.db, 1), old_image)
        self.assertEqual(review(5, "withdrawn"), 303)
        self.assertEqual(submit(id="1", revision="6", logo=b""), 400)
        self.assertEqual(submit(id="1", revision="6", logo=original_logo), 303)
        self.assertEqual(review(7, "rejected"), 303)
        self.assertEqual(submit(id="1", revision="7", logo=original_logo), 409)
        self.assertEqual(submit(id="1", revision="8", logo=original_logo), 303)
        with closing(sqlite3.connect(self.app.db)) as db:
            self.assertEqual(db.execute("SELECT id,owner,state FROM sponsor_logos").fetchall(), [(1, "123", "pending")])

    def test_checkout_requires_csrf_and_does_not_submit_an_application(self):
        import sponsors
        user, csrf = self.login()
        path = sponsors.DESK + "/checkout"
        page = self.request("GET", sponsors.DESK, {}, user)[2].decode()
        self.assertIn(f'action="{path}"', page)
        self.assertIn('前往爱发电捐助', page)
        for interval, expected in [('60', '1 分钟'), ('15', '1 分钟'), ('invalid', '1 分钟'), ('120', '2 分钟')]:
            with patch.dict(os.environ, GOLDBACH_AFDIAN_SYNC_SECONDS=interval):
                self.assertIn('约每 ' + expected + ' 同步一次', self.request('GET', sponsors.DESK, {}, user)[2].decode())
        self.assertIn('单位全称', page)
        self.assertEqual(self.request("POST", path, {}, user)[0], 403)
        for name in ('   ', '甲'*81, 'A\nB'):
            self.assertEqual(self.request('POST', path, {'csrf':csrf, 'name':name}, user)[0], 400)
        with closing(sqlite3.connect(self.app.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM participant_checkouts").fetchone()[0], 0)
        status, headers, _ = self.request("POST", path, {"csrf": csrf, "name": " 测试单位 & A+B "}, user)
        self.assertEqual(status, 303)
        url = urlsplit(headers["Location"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "ifdian.net", "/order/create"))
        query = parse_qs(url.query)
        self.assertEqual(query['remark'], ['测试单位 & A+B'])
        self.assertEqual(query["plan_id"], ["e6132aa6fdd011f1891b525400c8052f"])
        with closing(sqlite3.connect(self.app.db)) as db:
            self.assertEqual(db.execute("SELECT owner,code FROM participant_checkouts").fetchall(),
                             [("123", query["custom_order_id"][0])])
            self.assertEqual(db.execute("SELECT count(*) FROM sponsor_logos").fetchone()[0], 0)
        self.assertNotIn(b'id="logo-upload"', self.request("GET", sponsors.DESK, {}, user)[2])

    def test_subscription_required_at_submission_review_and_publication(self):
        from PIL import Image
        import sponsors
        self.enterContext(patch.dict(os.environ, GOLDBACH_INITIAL_ADMIN_UID="456"))
        user, csrf = self.login()
        self.exchange.reset_mock()
        self.exchange.return_value.update(subject="456")
        admin, token = self.login()
        desk = sponsors.DESK
        image = io.BytesIO()
        Image.new("RGB", (4, 2), "teal").save(image, "PNG")
        fields = {"csrf": csrf, "name": "Paid Lab", "logo": image.getvalue()}

        def pending():
            return self.request("GET", desk, {"view": "pending"}, admin)[2].decode()

        def expire():
            with closing(sqlite3.connect(self.app.db)) as db, db:
                db.execute("UPDATE participant_subscriptions SET expires_at=1 WHERE owner='123'")

        self.subscribe("456")  # Another account's subscription must not unlock this form.
        page = self.request("GET", desk, {}, user)[2].decode()
        self.assertNotIn('id="logo-upload"', page)
        draft = page.split('id="participant-draft"')[1].split('</form>')[0]
        for field in ('name', 'website', 'logo'):
            self.assertLess(draft.index(f'name="{field}"'), draft.index('前往爱发电捐助'))
        status_path = desk + '/subscription-status'
        self.assertEqual(self.request('POST', status_path, {}, user)[0], 403)
        self.assertEqual(self.request('POST', status_path, {'csrf': csrf}, user)[2], b'{"active": false}')
        self.assertIn("订阅", page)
        for kind in ("participant", "sponsor"):
            self.assertEqual(self.request("POST", desk + "/upload", {**fields, "kind": kind}, user)[0], 403)
        self.assertNotIn("Paid Lab", pending())
        self.subscribe("123")
        self.assertEqual(self.request('POST', status_path, {'csrf': csrf}, user)[2], b'{"active": true}')
        with closing(sqlite3.connect(self.app.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sponsor_logos").fetchone()[0], 0)
        self.assertIn(b'id="logo-upload"', self.request("GET", desk, {}, user)[2])
        self.assertEqual(self.request("POST", desk + "/upload", fields, user)[0], 303)
        self.assertIn("Paid Lab", pending())
        self.assertNotIn("Paid Lab", sponsors.wall(self.app.db, "zh", ""))
        review = {**self.review_form(admin, 1), "csrf": token, "decision": "approved"}
        expire()
        self.assertNotIn("Paid Lab", pending())
        self.assertEqual(self.request("POST", desk + "/review", review, admin)[0], 409)
        self.assertEqual(self.request("POST", desk + "/upload", {**fields, "id": "1", "revision": "0"}, user)[0], 403)
        self.subscribe("123")
        self.assertIn("Paid Lab", pending())
        self.assertEqual(self.request("POST", desk + "/review", review, admin)[0], 303)
        self.assertIn("Paid Lab", sponsors.wall(self.app.db, "zh", ""))
        expire()
        self.assertNotIn("Paid Lab", sponsors.wall(self.app.db, "zh", ""))
        self.assertIsNone(sponsors.public_logo(self.app.db, 1))
        self.subscribe("123")
        self.assertIn("Paid Lab", sponsors.wall(self.app.db, "zh", ""))
        self.assertIsNotNone(sponsors.public_logo(self.app.db, 1))

    def test_admin_can_register_multiple_sponsors_without_a_subscription(self):
        from PIL import Image
        import sponsors
        self.enterContext(patch.dict("os.environ", {"GOLDBACH_INITIAL_ADMIN_UID": "123"}))
        user, csrf = self.login()
        image = io.BytesIO()
        Image.new("RGB", (4, 2), "navy").save(image, "PNG")
        url = sponsors.DESK + "/upload"

        def create(name):
            fields = {"csrf": csrf, "name": name, "kind": "sponsor", "logo": image.getvalue()}
            return self.request("POST", url, fields, user)[0]

        def approve(ident):
            fields = {**self.review_form(user, ident), "kind": "sponsor", "decision": "approved"}
            self.assertEqual(self.request("POST", sponsors.DESK + "/review", fields, user)[0], 303)

        for name in ("First", "Second", "Third"):
            self.assertEqual(create(name), 303)
        self.assertEqual(create("Fourth"), 303)
        self.assertNotIn("Fourth", sponsors.wall(self.app.db, "zh", ""))
        approve(4)
        self.assertIn("Fourth", sponsors.wall(self.app.db, "zh", ""))
        self.assertNotIn("First", sponsors.wall(self.app.db, "zh", ""))

    def test_legacy_logos_default_to_participants_and_only_latest_id_is_current(self):
        import sponsors
        path = self.directory / "legacy.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE sponsor_logos(
                id INTEGER PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, png BLOB,
                state TEXT NOT NULL DEFAULT 'pending', submitted INTEGER NOT NULL,
                reviewer TEXT, reviewed INTEGER, website TEXT NOT NULL DEFAULT '');
            INSERT INTO sponsor_logos(owner,name,state,submitted) VALUES('u','Legacy Org','approved',30),
                ('u','Newer Pending','pending',2), ('v','Single Approved','approved',1);
        """)
        sponsors.setup(db)
        self.assertEqual(db.execute("SELECT name,kind,participant_duplicate FROM sponsor_logos ORDER BY id").fetchall(),
                         [("Legacy Org", "participant", 1), ("Newer Pending", "participant", 0),
                          ("Single Approved", "participant", 0)])
        wall = sponsors.wall(str(path), "zh", "")
        self.assertNotIn("Legacy Org", wall)
        self.assertNotIn("Newer Pending", wall)
        self.assertLess(wall.index("Single Approved"), wall.index('id="sponsor-orgs"'))
        self.assertEqual(db.execute("SELECT access_type FROM sponsor_logos WHERE id IN (2,3) ORDER BY id").fetchall(),
                         [("subscription",), ("legacy",)])
        with db:
            db.execute("INSERT INTO sponsor_logos(owner,name,state,submitted) VALUES ('new','Post Migration','approved',31)")
        sponsors.setup(db)
        self.assertNotIn("Post Migration", sponsors.wall(str(path), "zh", ""))
        self.assertIn("Single Approved", sponsors.wall(str(path), "zh", ""))

    def test_previous_participant_flags_upgrade_to_highest_id_and_preserve_all_records(self):
        from PIL import Image
        import sponsors
        path = self.directory / "partitioned.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE sponsor_logos(
                    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, png BLOB,
                    state TEXT NOT NULL DEFAULT 'pending', submitted INTEGER NOT NULL,
                    reviewer TEXT, reviewed INTEGER, kind TEXT NOT NULL DEFAULT 'participant', display_position INTEGER);
                INSERT INTO sponsor_logos(id,owner,name,state,submitted,display_position) VALUES
                    (1,'a','First on Wall','approved',30,0), (2,'a','Second on Wall','approved',20,5),
                    (3,'a','Waiting','pending',10,NULL), (4,'b','Old Pending','pending',30,NULL),
                    (5,'b','Prior Pending','pending',20,NULL), (6,'b','Rejected','rejected',10,NULL),
                    (7,'c','Earlier Closed','rejected',20,NULL), (8,'c','Last Closed','withdrawn',10,NULL),
                    (11,'d','Single Approved','approved',20,NULL);
                INSERT INTO sponsor_logos(id,owner,name,state,kind,submitted) VALUES
                    (9,'a','Sponsor One','approved','sponsor',10), (10,'a','Sponsor Two','pending','sponsor',11);
            """)
            bytes_io = io.BytesIO()
            Image.new("RGB", (4, 2), "green").save(bytes_io, "PNG")
            db.execute("UPDATE sponsor_logos SET png=? WHERE state IN ('pending','approved')", (bytes_io.getvalue(),))
            db.commit()
            data_query = ("SELECT id,owner,name,png,state,submitted,kind,display_position "
                          "FROM sponsor_logos ORDER BY id")
            expected = [(ident, owner, name, image, "archived" if state == "pending" else state, submitted, kind, position)
                        for ident, owner, name, image, state, submitted, kind, position in db.execute(data_query)]
            # An installation may already have flagged extras using the previous ranking and locked its primaries.
            db.executescript("""
                ALTER TABLE sponsor_logos ADD COLUMN participant_duplicate INTEGER NOT NULL DEFAULT 0;
                UPDATE sponsor_logos SET participant_duplicate=1 WHERE id IN (2,3,5,6,8);
                CREATE UNIQUE INDEX one_participant_per_owner ON sponsor_logos(owner)
                    WHERE kind='participant' AND participant_duplicate=0;
            """)
            self.assertEqual(db.execute("SELECT id FROM sponsor_logos WHERE participant_duplicate=1 ORDER BY id").fetchall(),
                             [(2,), (3,), (5,), (6,), (8,)])
            for _ in range(2):
                sponsors.setup(db)
                self.assertEqual(db.execute(data_query).fetchall(), expected)
                kept = db.execute("SELECT id FROM sponsor_logos WHERE participant_duplicate=0 ORDER BY id").fetchall()
                self.assertEqual(kept, [(3,), (6,), (8,), (9,), (10,), (11,)])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO sponsor_logos(owner,name,submitted) VALUES ('a','Extra',20)")
        participating, sponsoring = sponsors.wall(path, "zh", "").split('id="sponsor-orgs"')
        self.assertEqual(participating.count("<figure>"), 1)
        self.assertIn("Single Approved", participating)
        for name in ("First on Wall", "Second on Wall", "Waiting"):
            self.assertNotIn(name, participating)
        self.assertIsNone(sponsors.public_logo_record(path, 1))
        self.assertIn("Sponsor One", sponsoring)
        self.app = oauth.ZhihuOAuth(path, self.config)
        self.enterContext(patch.dict("os.environ", {"GOLDBACH_INITIAL_ADMIN_UID": "a"}))
        self.exchange.return_value.update(subject="a")
        user, csrf = self.login()
        page = self.request("GET", sponsors.DESK, {"view": "pending"}, user)[2].decode()
        self.assertNotIn("Waiting", page)
        self.assertNotIn("Sponsor Two", page)
        self.subscribe("a")
        page = self.request("GET", sponsors.DESK, {}, user)[2].decode()
        self.assertIn('value="Waiting"', page)
        self.assertNotIn("First on Wall", page)
        self.assertNotIn("Second on Wall", page)
        response = self.request("POST", sponsors.DESK + "/upload",
                                {"csrf": csrf, "id": "1", "revision": "0", "name": "Modified Duplicate"}, user)
        self.assertIn(response[0], (403, 404, 409))
        self.assertEqual(self.request("GET", sponsors.DESK + "/preview/1", {}, user)[0], 404)
        move = {"csrf": csrf, "decision": "move", "kind": "sponsor"}
        self.assertEqual(self.request("POST", sponsors.DESK + "/review", {**move, "id": "1"}, user)[0], 400)
        approve = {"csrf": csrf, "decision": "approved", "kind": "participant", "id": "3"}
        self.assertEqual(self.request("POST", sponsors.DESK + "/review", approve, user)[0], 409)
        resubmit = {"csrf": csrf, "id": "3", "revision": "0", "name": "Waiting"}
        self.assertEqual(self.request("POST", sponsors.DESK + "/upload", resubmit, user)[0], 303)
        approve.update(self.review_form(user, 3))
        self.assertEqual(self.request("POST", sponsors.DESK + "/review", approve, user)[0], 303)
        self.assertIsNotNone(sponsors.public_logo(path, 3))
        self.assertIn("Waiting", sponsors.wall(path, "zh", ""))
        order = {"csrf": csrf, "kind": "participant", "original": "3,11", "order": "11,3"}
        self.assertEqual(self.request("POST", sponsors.DESK + "/order", {**order, "order": "1,11"}, user)[0], 400)
        self.assertEqual(self.request("POST", sponsors.DESK + "/order", order, user)[0], 303)
        self.assertEqual(self.request("POST", sponsors.DESK + "/review",
                                      {**self.review_form(user, 3), **move}, user)[0], 400)
        page = self.request("GET", sponsors.DESK, {}, user)[2].decode()
        self.assertNotIn('value="Second on Wall"', page)
        self.assertEqual(self.request("GET", sponsors.DESK + "/preview/2", {}, user)[0], 404)
        participating, sponsoring = sponsors.wall(path, "zh", "").split('id="sponsor-orgs"')
        self.assertNotIn("Second on Wall", participating)
        self.assertNotIn("First on Wall", participating)
        self.assertIn("Waiting", participating)
        self.assertNotIn("Waiting", sponsoring)
        self.assertIn("Sponsor One", sponsoring)

    def test_multipart_upload_and_error_pages_follow_the_selected_section(self):
        import sponsors
        boundary = "----goldbach-test"
        def form(**fields):
            raw = b"".join((f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n').encode()
                           + (value if isinstance(value, bytes) else value.encode()) + b"\r\n"
                           for key, value in fields.items())
            return f"multipart/form-data; boundary={boundary}", raw + f"--{boundary}--\r\n".encode()
        content_type, raw = form(name="Org", csrf="token", logo=b"\x89PNG", kind="sponsor")
        self.assertEqual(sponsors.upload_fields(content_type, raw)["kind"], "sponsor")
        content_type, raw = form(name="Org", csrf="token", logo=b"\x89PNG")
        self.assertNotIn("kind", sponsors.upload_fields(content_type, raw))
        for image_field in ({}, {"logo": b""}):
            content_type, raw = form(name="New Name", csrf="token", kind="participant",
                                     id="1", revision="0", website="", **image_field)
            fields = sponsors.upload_fields(content_type, raw)
            self.assertEqual((fields["id"], fields["revision"], fields["website"]), ("1", "0", ""))
        content_type, raw = form(name="Org", csrf="token", logo=b"\x89PNG", kind="other")
        with self.assertRaises(ValueError):
            sponsors.upload_fields(content_type, raw)
        self.assertIn(f'href="{sponsors.DESK}?kind=sponsor&amp;lang=zh"', sponsors.upload_error("zh", kind="sponsor")[2].decode())
        self.assertIn(f'href="{sponsors.DESK}?lang=zh"', sponsors.upload_error("zh")[2].decode())
        self.assertIn(f'href="{sponsors.DESK}?lang=zh"', sponsors.upload_notice(403, "zh", "x", "other")[2].decode())

    def test_explicit_language_parameter_wins_over_session_language(self):
        import sponsors
        user, _ = self.login()
        self.subscribe("123")
        self.assertIn("提交单位 Logo", self.request("GET", sponsors.DESK, {}, user)[2].decode())
        self.assertIn("Submit a logo", self.request("GET", sponsors.DESK, {"lang": "en"}, user)[2].decode())
        self.assertIn("Submit a logo", self.request("GET", sponsors.DESK, {}, user)[2].decode())
        self.assertIn("提交单位 Logo", self.request("GET", sponsors.DESK, {"lang": "zh"}, user)[2].decode())
        self.assertIn("提交单位 Logo", self.request("GET", sponsors.DESK, {}, user)[2].decode())

    def test_unrelated_session_missing_or_wrong_state_do_not_exchange(self):
        cookie, state = self.start()
        other, _ = self.page()
        for client, received in [(other, state), ("", state), (cookie, ""), (cookie, "unrelated")]:
            with self.subTest(client=client[:12], has_state=bool(received)):
                status, headers, body = self.request("GET", self.callback, {
                    "authorization_code": "sensitive-test-code", "state": received,
                }, client)
                self.assertGreaterEqual(status, 400)
                self.assertNotIn("sensitive-test-code", str(headers))
                self.assertNotIn(b"sensitive-test-code", body)
        self.exchange.assert_not_called()
        self.assertEqual(self.app.public_profiles(), {})

    def test_browser_link_requires_same_origin_csrf(self):
        cookie, csrf = self.page()
        for origin, token in [("https://other.example", csrf), (self.origin, "bad")]:
            status, _, _ = self.request("POST", self.home + "/start", {"csrf": token}, cookie, origin)
            self.assertGreaterEqual(status, 400)
        self.exchange.assert_not_called()

    def test_publish_only_verified_owner_with_explicit_consent_then_unlink(self):
        cookie, csrf = self.login()
        status, _, _ = self.request("POST", self.home + "/challenge", {"csrf": csrf, "handle": "alice"}, cookie)
        self.assertEqual(status, 303)
        cookie, csrf = self.page(cookie)
        bind = {"csrf": csrf, "gist": self.gist}
        status, _, _ = self.request("POST", self.home + "/bind", bind, cookie)
        self.assertGreaterEqual(status, 400)
        self.assertFalse(self.app.public_profiles())
        bind["public"] = "yes"
        with patch.object(oauth, "verify_gist", side_effect=oauth.GithubProofError("github_proof_mismatch", 422)):
            status, _, _ = self.request("POST", self.home + "/bind", bind, cookie)
            self.assertGreaterEqual(status, 400)
        self.assertFalse(self.app.public_profiles())
        status, _, _ = self.request("POST", self.home + "/bind", bind, cookie)
        self.assertEqual(status, 303)
        self.assertIn("alice", self.app.public_profiles())
        self.assertEqual(self.app.linked_subject("ALICE"), "123")
        self.assertIsNone(self.app.linked_subject("ali"))
        self.verify.assert_called_once()
        cookie, csrf = self.page(cookie)
        status, _, _ = self.request("POST", self.home + "/unlink", {"csrf": csrf}, cookie)
        self.assertEqual(status, 303)
        self.assertFalse(self.app.public_profiles())
        self.assertIsNone(self.app.linked_subject("alice"))

    def test_github_device_binding_confirms_public_consent_without_gist(self):
        self.app.github_device = github_identity.GithubDeviceAuth(self.directory / "devices.sqlite", "Iv1test12345")
        cookie, csrf = self.login()
        status, _, page = self.request("GET", self.home, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"/github-start", page)
        self.assertNotIn(b"Gist", page)

        device = {"device_code": "a" * 40, "user_code": "ABCD-1234", "expires_in": 900, "interval": 5}
        with (patch.object(github_identity, "github_json", side_effect=[
                   device, {"access_token": "fixture-token"}, {"id": 77, "login": "Alice", "type": "User"},
               ]) as github, patch.object(github_identity.time, "time", wraps=github_identity.time.time) as clock):
            status, _, page = self.request("POST", self.home + "/github-start", {"csrf": csrf}, cookie)
            self.assertEqual(status, 200)
            self.assertIn(b"ABCD-1234", page)
            ticket = re.search(rb'name="ticket" value="([^"]+)"', page)[1].decode()
            bind = {"csrf": csrf, "ticket": ticket}
            self.assertEqual(self.request("POST", self.home + "/github-bind", bind, cookie)[0], 400)
            self.assertEqual(github.call_count, 1)
            self.assertFalse(self.app.public_profiles())
            clock.return_value = clock() + 9
            bind["public"] = "yes"
            self.assertEqual(self.request("POST", self.home + "/github-bind", bind, cookie)[0], 303)
            self.assertIn("alice", self.app.public_profiles())
            self.verify.assert_not_called()

    def test_github_device_code_survives_reloads_and_transient_failures(self):
        self.app.github_device = github_identity.GithubDeviceAuth(self.directory / "devices.sqlite", "Iv1test12345")
        cookie, csrf = self.login()
        device = {"device_code": "a" * 40, "user_code": "ABCD-1234", "expires_in": 900, "interval": 5}
        with patch.object(github_identity, "github_json", side_effect=[device]):
            status, _, page = self.request("POST", self.home + "/github-start", {"csrf": csrf}, cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"ABCD-1234", page)
        ticket = re.search(rb'name="ticket" value="([^"]+)"', page)[1].decode()

        # Going back to the management page keeps the pending code and its ticket.
        status, _, page = self.request("GET", self.home, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"ABCD-1234", page)
        self.assertIn(ticket.encode(), page)

        bind = {"csrf": csrf, "ticket": ticket, "public": "yes"}
        with (patch.object(github_identity, "github_json",
                           side_effect=github_identity.GithubProofError("github_unreachable", 503)),
              patch.object(github_identity.time, "time", wraps=github_identity.time.time) as clock):
            clock.return_value = clock() + 9
            status, _, page = self.request("POST", self.home + "/github-bind", bind, cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"ABCD-1234", page)
        self.assertIn(ticket.encode(), page)
        self.assertFalse(self.app.public_profiles())

        # An expired grant clears the code and offers a fresh authorization on the management page.
        with (patch.object(github_identity, "github_json", side_effect=[{"error": "expired_token"}]),
              patch.object(github_identity.time, "time", wraps=github_identity.time.time) as clock):
            clock.return_value = clock() + 60
            status, _, page = self.request("POST", self.home + "/github-bind", bind, cookie)
        self.assertEqual(status, 200)
        self.assertNotIn(b"ABCD-1234", page)
        self.assertIn(b"/github-start", page)
        status, _, page = self.request("GET", self.home, cookie=cookie)
        self.assertNotIn(b"ABCD-1234", page)

    def test_publish_conflict_with_different_github_account_returns_409(self):
        cookie, csrf = self.login()
        status, _, _ = self.request("POST", self.home + "/challenge", {"csrf": csrf, "handle": "alice"}, cookie)
        self.assertEqual(status, 303)
        cookie, csrf = self.page(cookie)
        status, _, _ = self.request(
            "POST", self.home + "/bind", {"csrf": csrf, "gist": self.gist, "public": "yes"}, cookie)
        self.assertEqual(status, 303)
        self.assertIn("alice", self.app.public_profiles())

        # 同一知乎主体改绑另一个 GitHub 账号：所有权 WHERE 必须拦下（409），
        # 原绑定保持不动。这条冲突判定在 PostgreSQL 上曾因 SELECT changes()
        # 透传失败而变成裸 400（#249）。
        status, _, _ = self.request("POST", self.home + "/challenge", {"csrf": csrf, "handle": "bob"}, cookie)
        self.assertEqual(status, 303)
        cookie, csrf = self.page(cookie)
        with patch.object(oauth, "verify_gist", return_value=(999, "bob")):
            status, _, _ = self.request(
                "POST", self.home + "/bind", {"csrf": csrf, "gist": self.gist, "public": "yes"}, cookie)
        self.assertEqual(status, 409)
        self.assertIn("alice", self.app.public_profiles())

    def test_publish_rebind_same_github_account_updates_profile(self):
        cookie, csrf = self.login()
        status, _, _ = self.request("POST", self.home + "/challenge", {"csrf": csrf, "handle": "alice"}, cookie)
        self.assertEqual(status, 303)
        cookie, csrf = self.page(cookie)
        status, _, _ = self.request(
            "POST", self.home + "/bind", {"csrf": csrf, "gist": self.gist, "public": "yes"}, cookie)
        self.assertEqual(status, 303)

        # 同一账号重绑走 DO UPDATE（rowcount=1），不得误报 409。
        status, _, _ = self.request("POST", self.home + "/challenge", {"csrf": csrf, "handle": "alice"}, cookie)
        self.assertEqual(status, 303)
        cookie, csrf = self.page(cookie)
        status, _, _ = self.request(
            "POST", self.home + "/bind", {"csrf": csrf, "gist": self.gist, "public": "yes"}, cookie)
        self.assertEqual(status, 303)
        self.assertIn("alice", self.app.public_profiles())

    def test_callback_replayed_with_signed_in_session_redirects_to_destination(self):
        import sponsors
        status, headers, body = self.request("GET", sponsors.DESK, {"lang": "zh", "entry": "home"})
        self.assertEqual(status, 200)
        self.assertIn("<h1>知乎登录</h1>", body.decode())
        self.assertIn('name="next" value="home"', body.decode())
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        csrf = re.search(r'name="csrf" value="([^"]+)"', body.decode())[1]

        status, headers, _ = self.request("POST", self.home + "/start", {"csrf": csrf, "next": "home"}, cookie)
        self.assertEqual(status, 303)
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        code = "android-home-code"

        status, headers, _ = self.request("GET", self.callback, {"state": state, "authorization_code": code}, cookie)
        self.assertEqual((status, headers["Location"]), (303, "/?lang=zh"))
        rotated = headers["Set-Cookie"].split(";", 1)[0]
        self.exchange.assert_called_once_with(self.config, code)

        # Duplicate callback after the signed-in cookie is committed (e.g. Android double-tap or Back)
        # must land cleanly on the destination instead of showing a 400 error page.
        status, headers, _ = self.request("GET", self.callback, {"state": state, "authorization_code": code}, rotated)
        self.assertEqual((status, headers["Location"]), (303, "/?lang=zh"))
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.exchange.call_count, 1)

        # Replaying with the retired pre-login cookie must still fail closed with mobile recovery links.
        status, _, err_body = self.request("GET", self.callback, {"state": state, "authorization_code": code}, cookie)
        self.assertEqual(status, 400)
        self.assertIn('/auth/zhihu/sponsors?lang=zh&entry=home', err_body.decode())
        self.assertEqual(self.exchange.call_count, 1)

    def test_concurrent_double_tap_callback_coalesces_single_exchange(self):
        import threading
        import sponsors
        status, headers, body = self.request("GET", sponsors.DESK, {"lang": "zh", "entry": "home"})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        csrf = re.search(r'name="csrf" value="([^"]+)"', body.decode())[1]
        status, headers, _ = self.request("POST", self.home + "/start", {"csrf": csrf, "next": "home"}, cookie)
        self.assertEqual(status, 303)
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        code = "double-tap-code"

        entered = threading.Event()
        release = threading.Event()
        def slow_exchange(config, auth_code):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return {"subject": "999", "name": "并发测试", "avatar_url": "", "profile_url": ""}

        with patch.object(oauth, "exchange_profile", side_effect=slow_exchange) as mocked:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.request, "GET", self.callback,
                                    {"state": state, "authorization_code": code}, cookie)
                self.assertTrue(entered.wait(timeout=5))
                second = pool.submit(self.request, "GET", self.callback,
                                     {"state": state, "authorization_code": code}, cookie)
                # Give the duplicate request time to join the in-flight entry before releasing.
                threading.Event().wait(0.05)
                release.set()
                res1, res2 = first.result(timeout=5), second.result(timeout=5)
            mocked.assert_called_once_with(self.config, code)

        self.assertEqual((res1[0], res1[1]["Location"]), (303, "/?lang=zh"))
        self.assertEqual((res2[0], res2[1]["Location"]), (303, "/?lang=zh"))
        self.assertEqual(res1[1]["Set-Cookie"], res2[1]["Set-Cookie"])
        signed_in = res2[1]["Set-Cookie"].split(";", 1)[0]
        self.assertTrue(self.app.can_upload_sponsor({"Host": "www.goldbach.tech", "Cookie": signed_in}))
        self.assertFalse(self.app._inflight_callbacks)

        # After completion, a subsequent replay with the old cookie still returns 400.
        status, _, _ = self.request("GET", self.callback, {"state": state, "authorization_code": code}, cookie)
        self.assertEqual(status, 400)

    def test_concurrent_double_tap_callback_propagates_provider_error(self):
        import threading
        cookie, state = self.start()
        code = "failing-double-tap-code"
        entered = threading.Event()
        release = threading.Event()
        def failing_exchange(config, auth_code):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            raise ValueError("provider unavailable")

        with patch.object(oauth, "exchange_profile", side_effect=failing_exchange) as mocked:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.request, "GET", self.callback,
                                    {"state": state, "authorization_code": code}, cookie)
                self.assertTrue(entered.wait(timeout=5))
                second = pool.submit(self.request, "GET", self.callback,
                                     {"state": state, "authorization_code": code}, cookie)
                threading.Event().wait(0.05)
                release.set()
                res1, res2 = first.result(timeout=5), second.result(timeout=5)
            mocked.assert_called_once_with(self.config, code)

        self.assertEqual((res1[0], res2[0]), (502, 502))
        self.assertFalse(self.app._inflight_callbacks)

    def test_mobile_post_origin_fallback_requires_same_origin_signal_and_csrf(self):
        cookie, csrf = self.page()
        base_headers = {"Host": "www.goldbach.tech", "Cookie": cookie}

        # Missing Origin with Sec-Fetch-Site: same-origin succeeds.
        status, _, _ = self.app.handle(
            "POST", self.home + "/start", {"csrf": csrf, "next": "home"},
            {**base_headers, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 303)

        # Origin: null with same-origin Referer succeeds.
        status, _, _ = self.app.handle(
            "POST", self.home + "/start", {"csrf": csrf, "next": "home"},
            {**base_headers, "Origin": "null",
             "Referer": "https://www.goldbach.tech/auth/zhihu/sponsors?lang=zh&entry=home"},
        )
        self.assertEqual(status, 303)

        # Missing/null Origin without same-origin signal, cross-site Fetch Metadata, evil Origin/Referer,
        # or bad CSRF must all fail closed with 403 and link back to the login entry when next=home.
        rejected_cases = [
            ({}, csrf),
            ({"Origin": "null"}, csrf),
            ({"Origin": "null", "Sec-Fetch-Site": "cross-site",
              "Referer": "https://www.goldbach.tech/auth/zhihu/sponsors"}, csrf),
            ({"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"}, csrf),
            ({"Referer": "https://www.goldbach.tech.evil.example/auth/zhihu"}, csrf),
            ({"Sec-Fetch-Site": "same-origin"}, "wrong-csrf"),
        ]
        for extra_headers, token in rejected_cases:
            with self.subTest(headers=extra_headers, valid_csrf=(token == csrf)):
                status, _, body = self.app.handle(
                    "POST", self.home + "/start", {"csrf": token, "next": "home"},
                    {**base_headers, **extra_headers},
                )
                self.assertEqual(status, 403)
                self.assertIn(b"/auth/zhihu/sponsors?lang=zh&entry=home", body)

    def test_oauth_response_csp_allows_zhihu_redirect_chain(self):
        from web.handler_auth import AuthAndSponsorMixin
        sent = {}
        class StubHandler(AuthAndSponsorMixin):
            command = "GET"
            headers = {}
            def __init__(self):
                self.wfile = io.BytesIO()
            def send_response(self, status):
                sent["status"] = status
            def send_header(self, name, value):
                sent[name] = value
            def end_headers(self):
                pass
            def renew_zhihu_session(self):
                pass

        StubHandler().oauth_response("/auth/zhihu/sponsors", (200, {"Content-Type": "text/html"}, b"ok"))
        csp = sent["Content-Security-Policy"]
        actions = "form-action 'self' https://openapi.zhihu.com http://openapi.zhihu.com https://www.zhihu.com https://*.zhihu.com"
        self.assertIn(actions + " https://ifdian.net https://afdian.com;", csp)
        StubHandler().oauth_response("/auth/zhihu", (200, {"Content-Type": "text/html"}, b"ok"))
        self.assertIn(actions + ";", sent["Content-Security-Policy"])
