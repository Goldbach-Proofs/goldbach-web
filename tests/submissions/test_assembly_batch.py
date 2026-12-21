"""Assembly query count and proof selection on a desk without JSON indexes."""
import json
import sqlite3
import unittest

from deploy import reductions


class AssemblyBatchTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE reductions(run INTEGER PRIMARY KEY, parent TEXT, state TEXT);
            CREATE TABLE cut_tasks(id TEXT, descriptor TEXT);
            CREATE TABLE cut_premises(run INTEGER, position INTEGER, child TEXT);
            CREATE TABLE assembled_proofs(gap TEXT, certificate TEXT);
            CREATE TABLE verdicts(run_id INTEGER, attempt INTEGER, body BLOB);
            CREATE TABLE goldbach_leases(run_id INTEGER, handle TEXT, pr INTEGER, head TEXT);
        """)
        self.gaps = {}

    def verdict(self, run, gap, module, kind=None, attempt=1, status="ACCEPTED"):
        body = dict(lemma_id=gap, run_id=run, module=module, verdict=status,
                    manifest={"rests_on": [{"module": module, "sha256": module + "-sha"}]})
        if kind:
            body["kind"] = kind
        self.db.execute("INSERT INTO verdicts VALUES (?,?,?)", (run, attempt, json.dumps(body).encode()))

    def add_cut(self, run):
        parent = f"P{run}"
        self.gaps[parent] = {"statement": parent}
        self.db.execute("INSERT INTO reductions VALUES (?,?,'live')", (run, parent))
        self.verdict(run, parent, "Cut", "cut")
        for pos in (1, 0):
            child = f"C{run}_{pos}"
            self.gaps[child] = {}
            self.db.execute("INSERT INTO cut_premises VALUES (?,?,?)", (run, pos, child))
            self.verdict(10000 + run * 2 + pos, child, child)

    def test_query_count_independent_of_live_cuts(self):
        queries = []
        self.db.set_trace_callback(queries.append)
        for run in range(1, 402):
            self.add_cut(run)
            if run in (1, 401):
                queries.clear()
                plans = list(reductions.assembly_plans(self.db, self.gaps))
                self.assertEqual(len(plans), run)
                self.assertEqual(sum("FROM verdicts" in sql for sql in queries), 1)
                self.assertEqual(sum("FROM assembled_proofs" in sql for sql in queries), 1)
                if run == 1:
                    baseline = len(queries)
                else:
                    self.assertEqual(len(queries), baseline)

    def test_cursor_order_precedence_and_lease(self):
        self.add_cut(10)
        self.add_cut(11)
        self.add_cut(12)
        self.verdict(15, "P12", "AlreadyProven")
        self.verdict(16, "C11_0", "Reject", status="REJECTED")
        self.verdict(17, "C11_0", "OtherCut", "cut")
        self.verdict(18, "C11_0", "Second", "prove", 2)
        self.verdict(18, "C11_0", "First", "prove")
        self.db.execute("INSERT INTO goldbach_leases VALUES (18,'alice',23,'head')")
        cert = {"proof": {"module": "Assembled"}}
        self.db.execute("INSERT INTO assembled_proofs VALUES ('C11_1',?)", (json.dumps(cert),))
        plan, = reductions.assembly_plans(self.db, self.gaps, after=10)
        self.assertEqual((plan["parent"], plan["proof"]["module"]), ("P11", "Cut"))
        first, second = plan["proof"]["premises"]
        self.assertEqual(first, dict(gap="C11_0", module="First", sha256="First-sha",
                                     run=18, handle="alice", pr=23, head="head"))
        self.assertEqual(second, cert["proof"])
        self.gaps["C11_0"]["refutation"] = True
        self.assertEqual(list(reductions.assembly_plans(self.db, self.gaps, after=10)), [])
