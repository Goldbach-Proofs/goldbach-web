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
