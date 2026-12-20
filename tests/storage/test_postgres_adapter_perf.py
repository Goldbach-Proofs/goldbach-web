"""Row projection contracts for the PostgreSQL compatibility adapter."""

from contextlib import closing
from decimal import Decimal
import gc
import json
import os
import sqlite3
from types import SimpleNamespace
import unittest

from deploy.web import core_postgres as core
from deploy.web.desk.postgres_scope import model


class ProjectionModelTests(unittest.TestCase):
    def test_eviction_closes_only_after_the_last_validation_releases_its_model(self):
        fields = (("verdicts", ("run_id", "attempt")),)
        model.cache_clear()
        self.addCleanup(model.cache_clear)
        in_use = model("first", fields)
        db = in_use.db
        for i in range(model.cache_info().maxsize):
            model(f"replacement-{i}", fields)
        in_use.check("SELECT attempt FROM verdicts WHERE run_id=?", 1)
        with self.assertRaises(sqlite3.OperationalError):
            in_use.check("SELECT other FROM verdicts", 0)
        del in_use
        gc.collect()
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")


def factory(names, types, encoding="utf-8"):
    """Model the PGresult metadata used by psycopg, without a database."""
    result = SimpleNamespace(nfields=len(names), fname=lambda i: names[i].encode(encoding), ftype=types.__getitem__)
    cursor = SimpleNamespace(
        pgresult=result,
        connection=SimpleNamespace(info=SimpleNamespace(encoding=encoding)),
        adapters=SimpleNamespace(types=SimpleNamespace(get_oid={"numeric": 1700}.__getitem__)),
    )
    return core.records(cursor)


class RecordTests(unittest.TestCase):
    def test_tuple_and_named_access_preserve_column_order_and_duplicates(self):
        names = ("id", "ID", "id", "count(*)", "状态", "keys")
        values = (1, 2, 3, 4, "open", None)
        row = factory(names, (20, 20, 20, 20, 25, 25))(values)
        self.assertIsInstance(row, core.Record)
        self.assertIsInstance(row, tuple)
        self.assertEqual(row.keys(), names)
        self.assertEqual(row, values)
        self.assertIsNone(row[-1])
        self.assertEqual(row[1:4], (2, 3, 4))
        self.assertEqual(row["id"], 1)
        self.assertEqual(row["ID"], 2)
        self.assertEqual(dict(row), {"id": 1, "ID": 2, "count(*)": 4, "状态": "open", "keys": None})
        self.assertEqual(json.dumps(row), json.dumps(values))
        class Unhashable(str):
            __hash__ = None

        self.assertEqual(row[Unhashable("id")], 1)
        with self.assertRaises(ValueError):
            row["missing"]
        with self.assertRaises(IndexError):
            row[6]
        with self.assertRaises(TypeError):
            row[None]

    def test_shared_layout_does_not_store_row_values_or_reorder_columns(self):
        one = core.Record(("a", "open"), ("id", "status"))
        two = factory(("id", "status"), (25, 25))(("b", "closed"))
        other = factory(("status", "id"), (25, 25))(("proved", "c"))
        self.assertIs(type(one), type(two))
        self.assertIsNot(type(one), type(other))
        self.assertFalse(hasattr(one, "__dict__"))
        self.assertEqual(dict([one, two]), {"a": "open", "b": "closed"})
        self.assertEqual(dict(other), {"status": "proved", "id": "c"})
        key, value = two
        self.assertEqual((key, value), ("b", "closed"))
        with self.assertRaises(TypeError):
            one._indices["id"] = 1
        self.assertEqual(two["id"], "b")

    def test_identical_names_can_have_different_numeric_types(self):
        names = ("total", "score", "missing")
        plain = factory(names, (25, 25, 25))
        numeric = factory(names, (1700, 1700, 1700))
        data = [Decimal("12345678901234567890.00"), Decimal("-2.25"), None]
        row = numeric(data)
        self.assertIsInstance(data[0], Decimal)
        self.assertIs(type(row[0]), int)
        self.assertIs(type(row[1]), float)
        self.assertEqual(row, (12345678901234567890, -2.25, None))
        self.assertEqual(plain(["9", "1.2", None]), ("9", "1.2", None))
        self.assertEqual(factory(names, (25, 1700, 20))(["A", Decimal("1.5"), 7]), ("A", 1.5, 7))

    def test_column_encoding_and_bounded_layout_cache(self):
        self.addCleanup(core._record_type.cache_clear)
        row = factory(("déjà",), (25,), "latin-1")(("value",))
        self.assertEqual(row["déjà"], "value")
        self.assertEqual(core.records(SimpleNamespace(pgresult=None))([]), ())
        self.assertEqual(factory((), ())([]), ())
        for i in range(256):
            core.Record((i,), (f"field_{i}",))
        self.assertLessEqual(core._record_type.cache_info().currsize, 128)
        self.assertEqual(row["déjà"], "value")


@unittest.skipUnless(os.getenv("GOLDBACH_TEST_POSTGRES"), "requires a disposable PostgreSQL test database")
class PostgresRecordTests(unittest.TestCase):
    def test_real_driver_switches_metadata_and_preserves_nulls(self):
        import psycopg

        with closing(psycopg.connect(os.environ["GOLDBACH_TEST_POSTGRES"])) as pg:
            with pg.cursor(row_factory=core.records) as cur:
                cur.execute("SELECT SUM(n::bigint) AS x, 1.25::numeric AS y, NULL::numeric AS z "
                            "FROM generate_series(1, 3) n")
                row = cur.fetchone()
                self.assertEqual(dict(row), {"x": 6, "y": 1.25, "z": None})
                self.assertIs(type(row["x"]), int)
                self.assertIs(type(row["y"]), float)
                cur.execute("SELECT 'text' AS x, 1 AS y, 9 AS z")
                self.assertEqual(cur.fetchone(), ("text", 1, 9))
                cur.execute('SELECT 1 AS "状态", 2 AS "状态", 3 AS "not a name"')
                self.assertEqual(dict(cur.fetchone()), {"状态": 1, "not a name": 3})
                cur.execute("SELECT 1 AS x WHERE false")
                self.assertEqual(cur.fetchall(), [])
