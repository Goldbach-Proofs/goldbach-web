import json
import os
import sqlite3
import unittest
from unittest.mock import patch
from deploy.web import library, paper_sources, paper_schema
from ops.sqlite_3db import schema


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE site_admins(subject TEXT PRIMARY KEY,slot TEXT UNIQUE);
            INSERT INTO site_admins VALUES('1','initial');
            CREATE TABLE sessions(subject TEXT,sid TEXT,expires INTEGER);
            INSERT INTO sessions VALUES('1','a',5000000000),('2','b',5000000000),('3','c',5000000000);
        """)
        self.db.execute("ALTER TABLE sessions ADD COLUMN profile TEXT")
        paper_schema.install_sqlite(self.db)

    def call(self, uid, action="", csrf=True, **kw):
        self.db.commit()
        row = self.db.execute("SELECT * FROM sessions WHERE subject=?", (uid,)).fetchone()
        with self.db:
            return library.handle(self.db, row, "POST", dict(action=action, **kw), lambda _: csrf)[0]

    @patch.dict(os.environ, WEB_ENV="staging")
    def test_standby_is_read_only_until_writer_start(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from deploy.zhihu_oauth import ZhihuOAuth
        with TemporaryDirectory() as directory:
            path = Path(directory) / "identity.sqlite3"
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE mirrored_cdn_logos(logo_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)")
                before = path.read_bytes()
                app = ZhihuOAuth(path, None, prepared=True)
                self.assertEqual(before, path.read_bytes())
                app.start_paper_writer()
                app.start_paper_writer()
                self.assertEqual(db.execute("SELECT count(*) FROM site_papers").fetchone(), (24,))
            finally:
                db.close()

    def test_seed(self):
        self.assertTrue(schema.validate_papers(self.db))
        paper_schema.seed(self.db)
        items = library.catalogue(self.db)
        self.assertEqual(len(items), 24)
        links = [url for p in items for url in [p["url"], *p.get("related", [])]]
        self.assertEqual(len({paper_sources.identify(u)[:2] for u in links}), 27)
        self.assertTrue(all(p["authors"] and p["title"] and p["abstract"] for p in items))
        self.assertNotIn("overrides", items[0])

    def test_direct_uid_and_revoke(self):
        uid = "817512398918406145"
        self.assertEqual(self.call("1", "invite", target=uid), 200)
        self.assertEqual(library.role(self.db, uid), "admin")
        self.assertEqual(self.call("1", "invite", target=uid), 409)
        self.assertEqual(self.call("1", "invite", target="1"), 409)
        library.activate(self.db, dict(subject=uid, name="A", profile_url=""))
        self.assertEqual(self.db.execute("SELECT name FROM site_admin_profiles WHERE subject=?", (uid,)).fetchone()[0], "A")
        self.assertEqual(self.call("1", "revoke", target=uid), 200)
        self.assertIsNone(library.role(self.db, uid))
        for bad in ("0", "01", "9"*21, "https://evil.test/people/test", ""):
            self.assertEqual(self.call("1", "invite", target=bad), 400)

    def test_verified_url_and_manual_pending(self):
        url = "https://www.zhihu.com/people/test-user"
        profile = dict(subject="2", profile_url=url, name="A")
        self.db.execute("UPDATE sessions SET profile=? WHERE subject='2'", (json.dumps(profile),))
        self.assertEqual(self.call("1", "invite", target=url + "/?a=b"), 200)
        self.assertEqual(library.role(self.db, "2"), "admin")
        other = "https://www.zhihu.com/people/another"
        self.assertEqual(self.call("1", "invite", target=other), 200)
        self.assertEqual(self.call("2", "invite", target="3", pending=other), 409)
        self.assertEqual(self.call("1", "invite", target="2", pending=other), 409)
        self.assertEqual(self.call("1", "invite", target="3", pending=other), 200)
        self.assertEqual(library.role(self.db, "3"), "admin")
        self.assertEqual(self.db.execute("SELECT count(*) FROM site_admin_invites").fetchone()[0], 0)
        self.assertEqual(self.call("1", "invite", target="4", pending=other), 409)
        library.activate(self.db, dict(subject="3", name="B", profile_url=""))
        self.assertEqual(self.db.execute("SELECT profile_url FROM site_admin_profiles WHERE subject='3'").fetchone()[0], other)

    def test_missing_profile_cannot_activate(self):
        self.assertEqual(self.call("1","invite",target="abc"),200)
        library.activate(self.db, {"subject": "2"})
        self.assertIsNone(library.role(self.db,"2"))

    def test_access(self):
        self.assertEqual(self.call("2","invite",target="unknown"), 403)
        self.assertEqual(self.call("2","save"), 403)
        self.assertEqual(self.call("1","invite",csrf=False,target="other"), 403)
        for src, dst in (("1","2"), ("2","3")):
            url = "https://www.zhihu.com/people/example-" + dst
            self.assertEqual(self.call(src,"invite",target=url), 200)
            self.assertIsNone(library.role(self.db,dst))
            library.activate(self.db, dict(subject=dst, profile_url=url, name="lifesize"))
            self.assertEqual(library.role(self.db,dst),"admin")
        self.assertEqual(self.call("2","revoke",target="3"),403)
        self.assertEqual(self.call("1","revoke",target="1"),403)
        self.assertEqual(self.call("1","revoke",target="2"),200)
        self.assertEqual(self.call("2","invite",target="other"),403)

    def test_admin_grades_order_and_refresh(self):
        a,b = library.catalogue(self.db, True)[:2]
        self.assertEqual(a["grade"], "SSR")
        self.assertEqual(self.call("2", "save", id=a["id"], revision="1", grade="EX"), 403)
        self.db.execute("INSERT INTO site_admins(subject) VALUES ('2')")
        move = dict(id=b["id"], target=a["id"], revision="1", target_revision="1")
        self.assertEqual(self.call("2", "reorder", **move), 200)
        self.assertEqual(library.catalogue(self.db)[0]["id"], b["id"])
        self.assertEqual(self.call("2", "reorder", **move), 409)
        self.assertEqual(self.call("2", "save", id=a["id"], revision="2", grade="bad"), 400)
        self.assertEqual(self.call("2", "save", id=a["id"], revision="2", grade="EX",grade_reason="private"),200)
        with patch.object(paper_sources,"parse",return_value=dict(source=a["source"],external_id=a["external_id"],
                                                                  title="Refreshed",url=a["url"])):
            self.assertEqual(self.call("2","save",id=a["id"],revision="3",url=a["url"]),200)
        paper_schema.seed(self.db)
        public = library.catalogue(self.db)[0]
        self.assertEqual(public["grade"], "EX")
        self.assertNotIn("private", json.dumps(public))
        self.assertEqual(library.catalogue(self.db,True)[0]["grade_reason"],"private")

    def test_upgrade_keeps_hidden_paper_and_editorial_title(self):
        self.db.execute("DELETE FROM site_admin_logs")
        self.db.execute("DELETE FROM site_papers WHERE source='github'")
        self.db.execute("UPDATE site_papers SET overrides_json=?,status='hidden'", (json.dumps({"title":"custom"}),))
        paper_schema.seed(self.db)
        self.assertEqual(len(library.catalogue(self.db)), 12)
        self.assertEqual(library.catalogue(self.db,True)[0]["title"],"custom")

    def test_abstract_override_hides_stale_translation_until_cleared(self):
        self.db.execute("INSERT INTO site_admins(subject) VALUES ('2')")
        paper = next(item for item in library.catalogue(self.db, True)
                     if item.get("abstract_zh"))
        self.assertEqual(self.call("2", "save", id=paper["id"], revision=str(paper["revision"]),
                                   abstract="Edited abstract"), 200)

        public = next(item for item in library.catalogue(self.db) if item["id"] == paper["id"])
        admin = next(item for item in library.catalogue(self.db, True) if item["id"] == paper["id"])
        self.assertEqual(public["abstract"], "Edited abstract")
        self.assertNotIn("abstract_zh", public)
        self.assertNotIn("abstract_zh", admin)
        self.assertNotIn("grade_reason", public)

        self.assertEqual(self.call("2", "save", id=paper["id"], revision="2", abstract=""), 200)
        restored = next(item for item in library.catalogue(self.db) if item["id"] == paper["id"])
        self.assertEqual(restored["abstract_zh"], paper["abstract_zh"])
        self.assertEqual(restored["abstract"], paper["abstract"])

    def test_revision(self):
        p = library.catalogue(self.db,True)[0]
        args = dict(id=p["id"], revision="1", status="deleted")
        self.assertEqual(self.call("1","save", **args),200)
        self.assertEqual(self.call("1","save", **args),409)
        self.assertEqual(len(library.catalogue(self.db)),23)
        self.assertEqual(self.call("1","save",id=p["id"], revision="2", title="Edited",pinned="1"),200)
        self.assertEqual(library.catalogue(self.db)[0]["title"], "Edited")
        with patch.object(paper_sources,"parse",return_value=p):
            self.assertEqual(self.call("1","save",url=p["url"]),409)

    def test_sources(self):
        for url in ("http://github.com/a/b", "https://github.com.evil/a/b", "https://localhost/", "https://github.com/a/.."):
            with self.assertRaises(ValueError):
                paper_sources.identify(url)
        self.assertEqual(paper_sources.identify("https://arxiv.org/pdf/2612.04863v1.pdf"),("arxiv","2612.04863","v1"))
        self.assertEqual(paper_sources.identify("https://hexagonmath.org/abs/2612.02006"),("hexagon","2612.02006",""))
        def read(url):
            if "zenodo" in url:
                return json.dumps({"metadata":dict(title="A",creators=[dict(name="B")],publication_date="2026-01-01")})
            if "api.github" in url:
                return json.dumps(dict(name="repo",description="test"))
            return 'title: "Paper"\nauthors:\n  - family-names: "Li"\n    given-names: "A"\n'
        self.assertEqual(paper_sources.parse("https://zenodo.org/records/123",read)["authors"],["B"])
        self.assertEqual(paper_sources.parse("https://github.com/test/repo",read)["authors"],["A Li"])

    @unittest.skipUnless(os.getenv("GOLDBACH_TEST_POSTGRES"), "PostgreSQL integration")
    def test_postgres(self):
        import psycopg
        from ops.postgres_core.transfer import add_papers_tables, pg_has_papers
        with psycopg.connect(os.environ["GOLDBACH_TEST_POSTGRES"]) as db:
            db.execute("CREATE SCHEMA papers_test")
            db.execute("SET LOCAL search_path TO papers_test")
            tables = add_papers_tables(db, "papers_test")
            self.assertTrue(pg_has_papers(db,"papers_test",tables))
            paper_schema.seed(db,postgres=True)
            self.assertEqual(db.execute("SELECT count(*) FROM site_papers").fetchone(),(24,))
            db.rollback()
