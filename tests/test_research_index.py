import unittest
from deploy.web import research_index as index


class ResearchTest(unittest.TestCase):
    def test_published_record(self):
        p = index.record(dict(id="github:a/b", title="</script>", abstract="A & B",
                              authors=["A"], url="javascript:alert(1)", pdf="https://example.org/a.pdf"))
        self.assertTrue(index.ROUTE.fullmatch(p["permalink"][len(index.SITE):]))
        for lang in (True, False):
            html = index.page([p], p, lang)
            self.assertEqual(html.count("</script>"), 1)
            self.assertIn("A &amp; B", html)
            self.assertNotIn("javascript:", html)
            self.assertIn(p["id"], index.page([p], None, lang))
        self.assertIn(p["permalink"], index.markdown(p))
        self.assertIn(p["permalink"], index.bib(p))

    def test_live_public_exports(self):
        import json
        import re
        import xml.etree.ElementTree as ET
        from unittest.mock import Mock, patch
        from deploy.web import library

        handler = Mock(headers={})
        handler.public_conditional.side_effect = lambda body, mime, **kw: (200, body.decode(), mime)
        handler.reply.side_effect = lambda status, data, mime, **kw: (status, data.decode(), mime)

        def get(path):
            self.assertTrue(index.ROUTE.fullmatch(path))
            status, data, mime = index.respond(handler, path)
            self.assertEqual(status, 200)
            self.assertNotIn("internal-review", data)
            return data

        rows = [dict(id=str(i), title=f"Result {i}", authors=["Our Goldbach"], grade="SR", doi=None, abstract_zh=None,
                     source="github" if i else "arxiv", abstract=r"\(n^2\) </script></noscript>",
                     url="https://example.org/work", grade_reason="internal-review") for i in range(27)]
        with patch.object(library, "public", return_value={"papers": rows}):
            for lang in ("zh", "en"):
                html = get("/research/entry-" + lang)
                self.assertEqual(html.count("</noscript>"), 1)
                self.assertEqual(html.count("</script>"), 1)
                schema = json.loads(html.split(">", 1)[1].split("</script>")[0])
                self.assertEqual(schema["mainEntity"]["numberOfItems"], len(rows))
                self.assertIn("SoftwareSourceCode", html)
                self.assertIn("ScholarlyArticle", html)
                self.assertEqual(html.count("<article>"), len(rows))
            ids = set(re.findall(r'href="https://www.goldbach.tech/en/papers/([a-f0-9]+)"', html))
            self.assertEqual(ids, {r["id"].encode().hex() for r in rows})
            self.assertEqual(ids, {p["id"] for p in json.loads(get("/research/index.json"))})
            ET.fromstring(get("/sitemap.xml"))
            for ident in ids:
                path = "/papers/" + ident
                self.assertIn(path, get(path))
                self.assertIn(path, get("/en" + path))
                self.assertIn(path, get(path + ".md"))
                self.assertEqual(json.loads(get(path + ".json"))["id"], ident)
            rows.clear()
            for path in ("/research/entry-en", "/llms.txt", "/llms-full.txt", "/research/index.json"):
                self.assertNotIn("Result 0", get(path))
            self.assertEqual(index.respond(handler, "/papers/30")[0], 404)

    def test_bandwidth_and_session_boundaries(self):
        import gzip
        from unittest.mock import Mock, patch
        from deploy.web import library

        handler = Mock(headers={"Accept-Encoding": "gzip"})
        rows = [dict(id="1", title="Public", abstract="x" * 2000)]
        with patch.object(library, "public", return_value={"papers": rows}):
            index.respond(handler, "/papers")
            args, opts = handler.public_conditional.call_args
            self.assertEqual(opts["cache"], "public, no-cache")
            self.assertTrue(opts["vary"])
            self.assertEqual(gzip.decompress(args[0]).count(b"x" * 2000), 1)
            handler.headers.update({"Cookie": "a=b", "Accept-Encoding": "gzip;q=0"})
            index.respond(handler, "/papers")
            opts = handler.public_conditional.call_args.kwargs
            self.assertEqual(opts["cache"], "private, no-cache")
            self.assertIsNone(opts["encoding"])
            index.respond(handler, "/research/entry-en")
            self.assertEqual(handler.reply.call_args.kwargs["cache"], "no-store")
