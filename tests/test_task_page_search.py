"""Regression tests: null localized fields must not break task-page search or dynamic-task bridging."""

import hashlib
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web import board
from web.control_plane import bridge
from web.control_plane.store import PlatformStore


class FakeDesk:
    slug = "goldbach"

    def __init__(self):
        self.gaps = {}
        self.statement_hashes = {}

    def display_counts(self, now, gap_id=None):
        return {}

    @contextmanager
    def transaction(self, write=False):
        conn = sqlite3.connect(":memory:")
        try:
            yield conn
        finally:
            conn.close()


def make_gap(**overrides):
    gap = {
        "id": "L-dyn-null",
        "statement": "theorem dyn_null : True",
        "plain_statement": {"zh": "题面", "en": None},
        "brief": {"zh": None, "en": None},
        "route_id": "unclassified",
        "track": "circle",
        "role": "lemma",
        "depends_on": [],
        "proved": False,
        "points": 1,
        "resolved": False,
    }
    gap.update(overrides)
    return gap


def make_data(*gaps):
    return {"gaps": list(gaps), "desk": {"assignments": {}}}


class TaskPageNullSearchTests(unittest.TestCase):
    def setUp(self):
        self.desk = FakeDesk()

    def test_null_brief_does_not_break_zh_search(self):
        data = make_data(make_gap())
        # lang=en evaluates the null english statement and the null brief before the zh fallback matches.
        payload = board.task_page(self.desk, self.desk, data, {"q": "题面", "lang": "en"})
        self.assertEqual(payload["total"], 1)
        self.assertEqual([gap["id"] for gap in payload["gaps"]], ["L-dyn-null"])
        self.assertEqual(board.task_page(self.desk, self.desk, data, {"q": "题面", "lang": "zh"})["total"], 1)

    def test_null_english_statement_returns_empty_page(self):
        payload = board.task_page(self.desk, self.desk, make_data(make_gap()), {"q": "no-such-text", "lang": "en"})
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["gaps"], [])

    def test_missing_or_none_localized_fields_do_not_raise(self):
        missing = make_gap(id="L-dyn-missing")
        missing.pop("plain_statement")
        missing.pop("brief")
        nulled = make_gap(id="L-dyn-none", plain_statement=None, brief=None)
        data = make_data(missing, nulled)
        payload = board.task_page(self.desk, self.desk, data, {"q": "dyn", "lang": "en"})
        self.assertEqual(payload["total"], 2)
        self.assertEqual(sorted(gap["id"] for gap in payload["gaps"]), ["L-dyn-missing", "L-dyn-none"])
        empty = board.task_page(self.desk, self.desk, data, {"q": "no-such-text", "lang": "zh"})
        self.assertEqual(empty["gaps"], [])

    def test_route_filter_with_null_fields_does_not_raise(self):
        data = make_data(make_gap())
        payload = board.task_page(self.desk, self.desk, data, {"route": "circle", "q": "题面", "lang": "zh"})
        self.assertEqual(payload["total"], 1)
        self.assertEqual([gap["id"] for gap in payload["gaps"]], ["L-dyn-null"])
        # With a route filter the statement / other-language / program fields stay out of the search.
        scoped = board.task_page(self.desk, self.desk, data, {"route": "circle", "q": "theorem", "lang": "zh"})
        self.assertEqual(scoped["total"], 0)

    def test_well_formed_gap_still_matches_every_field(self):
        data = make_data(make_gap(plain_statement={"zh": "题面", "en": "Statement"}, brief={"zh": "简述", "en": "Brief"}))
        for query in ("theorem", "circle", "brief", "statement", "题面", "l-dyn-null"):
            with self.subTest(query=query):
                payload = board.task_page(self.desk, self.desk, data, {"q": query, "lang": "en"})
                self.assertEqual(payload["total"], 1, query)


class BridgeNormalisationTests(unittest.TestCase):
    """Guard for the bridge helpers already on dev: localized fields are always str, never None."""

    def test_dynamic_gap_localized_fields_are_always_strings(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "control-plane")
            try:
                now = int(time.time())
                statement = "theorem dyn_null : True"
                with store._lock:
                    store._conn.execute(
                        """
                        INSERT INTO tasks(id, desk, route_id, module, file, statement, statement_sha256, origin,
                                          opened_at, depends_on_json, imports_json, metadata_json, created_at, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            "T-dyn-null",
                            "goldbach",
                            "default",
                            "Conjectures.Goldbach.TDynNull",
                            "lean/Conjectures/Goldbach/TDynNull.lean",
                            statement,
                            hashlib.sha256(statement.encode("utf-8")).hexdigest(),
                            "dynamic",
                            now,
                            "[]",
                            "[]",
                            json.dumps(
                                {"plain_statement": {"zh": "题面", "en": None}, "brief": {"zh": None}},
                                ensure_ascii=False,
                            ),
                            now,
                            now,
                        ),
                    )
                desk = FakeDesk()
                app = SimpleNamespace(DESKS={"goldbach": desk})
                self.assertEqual(bridge.sync_dynamic_tasks_to_desks(app, store), 1)
                gap = desk.gaps["T-dyn-null"]
                # dev's helper fills a missing language from the other language, never from the task id.
                self.assertEqual(gap["plain_statement"], {"zh": "题面", "en": "题面"})
                self.assertEqual(gap["brief"], {"zh": "", "en": ""})
                for field in ("plain_statement", "brief"):
                    for value in gap[field].values():
                        self.assertIsInstance(value, str)
                        self.assertIsNotNone(value)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
