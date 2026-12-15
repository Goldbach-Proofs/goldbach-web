from email.message import Message
from io import BytesIO
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from deploy.web.certificate import ORIGIN, render_certificate, serve_certificate
from deploy.zhihu_oauth import CANONICAL_HOSTS, ZhihuOAuth


class CertificateRenderTests(unittest.TestCase):
    def render(self, **overrides):
        fields = dict(handle='quietsmile', task_id='L-goldbach-ffsum-linear', run=123, attempt=2,
                      finished_at=1797317216, gap={}, lang='zh', page_path='/certificate',
                      task_path='/?lemma=L-goldbach-ffsum-linear', evidence_url='')
        return render_certificate(**(fields | overrides)).decode()

    def test_reviewed_example_has_concise_math_and_download(self):
        for lang in ('zh', 'en'):
            with self.subTest(lang=lang):
                sheet, actions = self.render(lang=lang).split('</main>', 1)
                for text in ('quietsmile', '形式化证明贡献证书', 'Formal Proof Certificate',
                             '三元域一次筛', 'Linear Sieve over F₃', '命题摘要', 'Statement',
                             '精确计数', 'Counts monic', '研究价值', 'Research value',
                             '一次因子筛', 'Provides a local sieve count', 'GB-123-2'):
                    self.assertIn(text, sheet)
                self.assertIn('download=1', actions)
                self.assertIn('@page', sheet)

    def test_other_tasks_do_not_invent_value_and_escape_catalogue(self):
        page = self.render(task_id='L-other', handle='<mark>test</mark>', lang='en',
                           gap={'title_en': '<em>New task</em>', 'plain_statement_en': 'A short statement.'})
        self.assertIn('A short statement.', page)
        self.assertIn('&lt;mark&gt;test&lt;/mark&gt;', page)
        self.assertNotIn('<em>New task</em>', page)
        self.assertNotIn('Research value', page)

    def test_owner_controls_keep_the_signature_out_of_the_url(self):
        page = self.render(identity={'handle': 'new-handle', 'name': '知乎昵称', 'csrf': 'token'})
        self.assertIn('method="post"', page)
        self.assertIn('知乎昵称', page)
        self.assertIn('new-handle', page)
        self.assertIn('name="real_name"', page)
        self.assertNotIn('name="real_name"', self.render())

    def test_customized_certificate_download_submits_the_name_only_in_the_body(self):
        page = self.render(handle='张三', identity={'handle': 'quietsmile', 'csrf': 'token'},
                           signature='real', real_name='张三', author_handle='quietsmile')
        self.assertIn('class="recipient">张三', page)
        self.assertIn('@quietsmile', page)
        self.assertIn('name="action" value="download"', page)
        self.assertNotIn('download=1', page)
        self.assertNotIn('real_name=', page)

    def test_owner_is_matched_by_github_id_and_current_zhihu_nickname(self):
        def connect(**_):
            db = sqlite3.connect(':memory:')
            db.executescript('''
                CREATE TABLE sessions(sid TEXT, subject TEXT, expires INTEGER, profile TEXT, csrf TEXT);
                CREATE TABLE links(subject TEXT, github_id INTEGER, handle TEXT);
                INSERT INTO sessions VALUES ('session','author',9999999999,'{"name":"Current nickname"}','token');
                INSERT INTO links VALUES ('author',42,'renamed-handle');
            ''')
            return db
        oauth = SimpleNamespace(config=True, session_id=lambda _: 'session', _connect=connect)
        headers = {'Host': next(iter(CANONICAL_HOSTS))}
        self.assertIsNone(ZhihuOAuth.certificate_identity(oauth, headers, 43))
        self.assertEqual(ZhihuOAuth.certificate_identity(oauth, headers, 42),
                         {'handle': 'renamed-handle', 'name': 'Current nickname', 'csrf': 'token'})

    def post_signature(self, signature, real_name='', *, action='preview', origin=ORIGIN, owner=True, csrf='token'):
        body = urlencode(dict(signature=signature, real_name=real_name, csrf=csrf, action=action)).encode()
        headers = Message()
        for key, value in {'Origin': origin, 'Content-Type': 'application/x-www-form-urlencoded',
                           'Content-Length': str(len(body))}.items():
            headers[key] = value
        identity = {'handle': 'renamed', 'name': '知乎昵称', 'csrf': 'token'}
        reply = Mock()
        handler = SimpleNamespace(command='POST', APP=SimpleNamespace(ZHIHU=SimpleNamespace(
            certificate_identity=lambda headers, uid: identity if owner and uid == 42 else None)),
            headers=headers, rfile=BytesIO(body), connection=Mock(), reply=reply, language=lambda _: 'zh')
        serve_certificate(handler, None, 'goldbach', urlsplit('/certificate?run=123&attempt=2'),
                          dict(handle='quietsmile', github_uid=42, task_id='L-goldbach-ffsum-linear',
                               run=123, attempt=2, finished_at=1797317216, gap={},
                               evidence_url='/api/record-manifest?run=123&attempt=2'))
        return (*reply.call_args.args[:2], reply.call_args.kwargs)

    def test_signature_sources_ignore_unselected_real_name(self):
        for mode, name in [('github', 'renamed'), ('nickname', '知乎昵称')]:
            status, body, _ = self.post_signature(mode, 'unused typed name')
            self.assertEqual(status, 200)
            self.assertIn(f'class="recipient">{name}'.encode(), body)
            self.assertNotIn(b'unused typed name', body)

    def test_download_keeps_selected_real_name_but_not_session_token(self):
        status, body, kw = self.post_signature('real', ' 张三 ', action='download')
        self.assertEqual(status, 200)
        self.assertEqual(kw['disposition'], 'attachment; filename="GB-123-2.zip"')
        with ZipFile(BytesIO(body)) as archive:
            self.assertEqual(archive.namelist(), ['GB-123-2.html'])
            self.assertEqual(archive.getinfo('GB-123-2.html').compress_type, ZIP_DEFLATED)
            page = archive.read('GB-123-2.html')
        self.assertLess(len(body), len(page))
        self.assertIn('class="recipient">张三'.encode(), page)
        self.assertNotIn(b'name="csrf"', page)
        self.assertNotIn('知乎昵称'.encode(), page)
        self.assertIn(f'href="{ORIGIN}/?lemma='.encode(), page)
        self.assertIn(f'href="{ORIGIN}/api/record-manifest?'.encode(), page)
        self.assertEqual(kw['cache'], 'private, no-store')

    def test_post_rejects_non_owner_cross_origin_bad_csrf_and_invalid_name(self):
        for fields in ({'owner': False}, {'origin': 'https://other.invalid'}, {'csrf': 'wrong'}):
            self.assertEqual(self.post_signature('real', '张三', **fields)[0], 403)
        for name in (' ', 'a' * 65, 'A\u202eB'):
            self.assertEqual(self.post_signature('real', name)[0], 400)
