"""Exercise the merged desk schema without importing the service or using real data."""

from tests import ROOT
import sqlite3
import unittest


SCHEMA = ROOT / "ops" / "sqlite_3db" / "desks.sql"


class MergedDeskTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE desks (slug TEXT PRIMARY KEY);
            INSERT INTO desks VALUES ('goldbach'), ('erdos');
        """)
        self.db.executescript(SCHEMA.read_text(encoding="utf-8"))

    def lease(self, desk, seq, *, token=None, receipt=None, run=None, head=None):
        self.db.execute("""
            INSERT INTO goldbach_leases (
                desk, lease_seq, token_hash, gap, statement_sha256, handle, ip_key,
                claimed_at, expires_at, absolute_expires_at, pr, head, run_id, receipt_id
            ) VALUES (?, ?, ?, 'g', 'sha', ?, 'ip', 0, 1, 2, 0, ?, ?, ?)
        """, (desk, seq, token or f"t{seq}", desk, head, run, receipt))

    def test_desk_keys_and_foreign_keys(self):
        tables = self.db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name!='desks'"
        ).fetchall()
        self.assertEqual(len(tables), 20)
        for (table,) in tables:
            with self.subTest(table=table):
                columns = self.db.execute(f'PRAGMA table_info("{table}")').fetchall()
                self.assertEqual([c[1] for c in columns if c[5] == 1], ["desk"])
                refs = self.db.execute(f'PRAGMA foreign_key_list("{table}")')
                self.assertIn(("desks", "desk", "slug"), [row[2:5] for row in refs])
                for index in self.db.execute(f'PRAGMA index_list("{table}")'):
                    if index[2]:  # Includes both explicit and automatic unique indexes.
                        first = self.db.execute(f'PRAGMA index_info("{index[1]}")').fetchone()
                        self.assertEqual(first[2], "desk", index[1])

    def test_lease_uniqueness_and_sparse_pagination(self):
        for desk in ("goldbach", "erdos"):
            self.lease(desk, 80, receipt="r", run=5, head="h")
            self.lease(desk, 3)
            self.lease(desk, 19)
        for collision in ({"seq": 80, "token": "other"}, {"token": "t80"},
                          {"receipt": "r"}, {"run": 5}, {"run": 6, "head": "h"}):
            with self.subTest(collision=collision), self.assertRaises(sqlite3.IntegrityError):
                self.lease("goldbach", **{"seq": 99, **collision})
        # Simulate continuing an old rowid cursor after importing in a different order.
        page = """SELECT lease_seq, token_hash FROM goldbach_leases
                  WHERE desk=? AND lease_seq>? ORDER BY lease_seq LIMIT 1"""
        self.assertEqual(self.db.execute(page, ("goldbach", 3)).fetchall(), [(19, "t19")])
        self.assertEqual(self.db.execute(page, ("goldbach", 19)).fetchall(), [(80, "t80")])
        self.assertEqual(self.db.execute(page, ("goldbach", 80)).fetchall(), [])

    def test_reward_views_join_on_desk_even_with_identical_ids(self):
        for desk, finalized_at in (("goldbach", 3601), ("erdos", None)):
            self.lease(desk, 1, receipt="r")
            self.db.execute("""
                INSERT INTO reward_pools (desk, id, target, version, opener, opened_at,
                                          closes_at, finalized_at)
                VALUES (?, 1, 'g', 'v', 'r', 0, 3600, ?)
            """, (desk, finalized_at))
            self.db.execute("INSERT INTO reward_shares VALUES (?, 1, 7, 'r', 1, 2)", (desk,))
        pools = self.db.execute("SELECT desk, opener_handle FROM public_reward_pools ORDER BY desk")
        self.assertEqual(pools.fetchall(), [("erdos", "erdos"), ("goldbach", "goldbach")])
        shares = self.db.execute("SELECT desk, handle, credited_at, credit FROM posted_reward_shares")
        self.assertEqual(shares.fetchall(), [("goldbach", "goldbach", 3601, 0.5)])

    def test_reward_constraints(self):
        self.db.execute("INSERT INTO reward_pools (desk,id,target,version) VALUES ('erdos',1,'g','v')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO reward_shares VALUES ('goldbach',1,7,'r',1,2)")
        for numerator, denominator in ((0, 1), (1, 0)):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("INSERT INTO reward_shares VALUES ('erdos',1,7,'r',?,?)",
                                (numerator, denominator))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("""
                INSERT INTO reward_pools (desk,id,target,version,opened_at,closes_at)
                VALUES ('erdos',2,'g','v2',0,3599)
            """)

    def test_sequence_domains_and_desk_isolation(self):
        for desk in ("goldbach", "erdos"):
            self.db.execute("INSERT INTO desk_sequences VALUES (?, 'goldbach_leases', 7)", (desk,))
        self.db.execute("""UPDATE desk_sequences SET last_id=last_id+1
                           WHERE desk='erdos' AND entity='goldbach_leases'""")
        self.assertEqual(dict(self.db.execute("SELECT desk,last_id FROM desk_sequences")),
                         {"goldbach": 7, "erdos": 8})
        for row in (("missing", "reward_pools", 0), ("erdos", "other", 0),
                    ("erdos", "reward_pools", -1), ("erdos", "reward_pools", 0.5)):
            with self.subTest(row=row), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("INSERT INTO desk_sequences VALUES (?,?,?)", row)
