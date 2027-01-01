"""Cut registration semantics and lifecycle on the current Desk.

Migrated from CGandGameEngineLearner/goldbach-proofs PR #6652 and PR #6666. Adapted to
`goldbach-web`: the Desk now lives in-process with authoritative `record_verdict`,
`research_gaps` and `site_rankings`, so the default CI suite runs these tests without
GOLDBACH_TEST_DATA, OpenSSL or a Lean toolchain. Asserts the durable DB invariant that
pairs `reductions` with `cut_premises`: an attempt keeps premises exactly while its
`reason` stays NULL.
"""
import hashlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

from deploy import reductions
from deploy.web.desk.sqlite_util import ensure_verdicts_table
from tests.support.legacy_desk import GAPS, SECRET, START, DeskFixture

DESK = "/api/desk/"
PARENT = "L-goldbach-cut-integration"
OTHER = PARENT + "-other"
P = "∀ k : ℕ, 0 + k = k"
A = "∀ n : ℕ, n = 0"
B = "∀ n : ℕ, n + 0 = n"
C = "∀ n : ℕ, n + 1 = n + 1"
D = "∀ n : ℕ, 1 * n = n"


class CutLifecycleTests(DeskFixture):
    def setUp(self):
        super().setUp()
        roots = [
            {**GAPS[0], "id": PARENT, "statement": P, "parallel": True,
             "module": "Conjectures.Fixtures.Parent", "file": "lean/Conjectures/Fixtures/Parent.lean",
             "reductions": True},
            {**GAPS[1], "id": OTHER, "statement": "True", "parallel": True,
             "module": "Conjectures.Fixtures.Other", "file": "lean/Conjectures/Fixtures/Other.lean",
             "reductions": True},
        ]
        self.desk = type(self.desk)(self.db, roots, SECRET)
        self.i = 0

    def lease(self, ident, kind, handle, children=None):
        """Claim, submit and authorize one lease; return a callable delivering its verdict."""
        self.i += 1
        i = self.i
        status, receipt = self.request("claim", {"gap": ident, "kind": kind, "handle": handle},
                                       ip=f"10.9.{i}.1")
        self.assertEqual(status, 201, receipt)
        gap, token = receipt["gap"], receipt["lease"]["token"]
        head = f"{i:040x}"
        submission = {"pr": i, "head": head, "agent": {"model": "test", "harness": "codex"}}
        status, data = self.request("submit", submission, token=token)
        self.assertEqual(status, 200, data)
        status, data = self.request("authorize", {**submission, "gap": ident, "handle": handle, "kind": kind,
                                                  "module": gap["module"], "run_id": i,
                                                  "statement_sha256": hashlib.sha256(gap["statement"].encode()).hexdigest()},
                                    sign=True)
        self.assertEqual(status, 200, data)
        manifest = {"rests_on": [{"module": gap["module"], "sha256": head.zfill(64)}], "defs": []}
        if children is not None:
            manifest["children"] = children
        record = {"lemma_id": ident, "run_id": i, "run_attempt": 1, "head_sha": head, "kind": kind,
                  "module": gap["module"], "manifest": manifest, "verdict": "ACCEPTED"}
        return lambda: self.deliver(record)

    def deliver(self, record):
        with self.desk.transaction(write=True) as conn:
            ensure_verdicts_table(conn, self.db)
            conn.execute("INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                         (record["run_id"], record["run_attempt"],
                          json.dumps(record, separators=(",", ":")).encode()))
            with patch("deploy.desk.time.time", return_value=START):
                self.desk.record_verdict(record, conn)

    def board(self):
        with self.desk.transaction() as conn:
            return {g["id"]: g for g in self.desk.research_gaps(conn)}

    def connect(self):
        return closing(sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True))

    def reductions_rows(self):
        with self.connect() as conn:
            return conn.execute("""
                SELECT r.run, r.state, r.reason, l.kind, l.verdict,
                       (SELECT count(*) FROM cut_premises p WHERE p.run = r.run)
                FROM reductions r LEFT JOIN goldbach_leases l ON l.run_id = r.run
                ORDER BY r.run""").fetchall()

    def assert_lifecycle_invariant(self):
        """reason IS NULL exactly on premise-bearing rows, which only accepted cut leases write."""
        rows = self.reductions_rows()
        self.assertTrue(rows)
        for run, state, reason, kind, verdict, premises in rows:
            self.assertEqual(reason is None, bool(premises), f"run {run}: {state}/{reason}")
            if premises:
                self.assertEqual((kind, verdict), ("cut", "ACCEPTED"), f"run {run}")
        return rows

    def adopted_identity(self, parent):
        """The runs whose decomposition identity is durable: adopted, whether live or not."""
        with self.connect() as conn:
            return [run for run, in conn.execute("""
                SELECT r.run FROM reductions r JOIN goldbach_leases l ON l.run_id = r.run
                WHERE r.parent = ? AND r.reason IS NULL AND l.kind = 'cut' AND l.verdict = 'ACCEPTED'
                  AND EXISTS (SELECT 1 FROM cut_premises p WHERE p.run = r.run)""", (parent,))]

    def db_counts(self):
        with self.connect() as conn:
            return {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                    for name in ("cut_tasks", "cut_premises", "assembled_proofs")}

    def scores(self):
        with patch("deploy.desk.time.time", return_value=START):
            return {r["handle"]: r for r in self.desk.public_status()["rankings"]["all_time"]}

    # --- PR #6652: registration semantics boundaries ---

    def test_duplicate_cut_is_scoped_to_parent_and_live(self):
        self.lease(PARENT, "cut", "first-split", [A, B])()
        # The same child ID set under another parent is an independent alternative.
        self.lease(OTHER, "cut", "cross-parent", [B, A])()
        board = self.board()
        self.assertEqual([cut["status"] for cut in board[OTHER]["cuts"]], ["live"])
        self.assertEqual(board[PARENT]["reductions_live"], 1)
        # Reverse-order repeat under the same parent is a duplicate_cut with no children or points.
        self.lease(PARENT, "cut", "repeat-split", [B, A])()
        board = self.board()
        self.assertEqual([(cut["status"], cut["reason"]) for cut in board[PARENT]["cuts"]],
                         [("live", None), ("surplus", "duplicate_cut")])
        self.assertEqual(board[PARENT]["reductions_live"], 1)
        self.assertFalse(board[PARENT]["cuts"][1]["children"])
        self.assertEqual(board[PARENT]["cuts"][1].get("points", 0), 0)

    def test_numeric_series_differs_from_duplicate_cut(self):
        self.lease(PARENT, "cut", "first-instance", ["Nat.Prime 71", B])()
        self.lease(PARENT, "cut", "second-instance", ["Nat.Prime 73", B])()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(cut["status"], cut["reason"]) for cut in cuts],
                         [("live", None), ("surplus", "numeric_instance_series")])
        self.assertFalse(cuts[1]["children"])
        self.assertEqual(cuts[1].get("points", 0), 0)
        self.assertNotIn("Nat.Prime 73", {gap["statement"] for gap in self.board().values()})

    def test_text_variants_are_not_recognised_as_the_same_task(self):
        self.lease(PARENT, "cut", "original", [A, B])()
        variant = "(∀ n : ℕ, n = 0)"
        self.lease(PARENT, "cut", "reworded", [variant, C])()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([cut["status"] for cut in cuts], ["live", "live"])
        original_id, variant_id = cuts[0]["children"][0], cuts[1]["children"][0]
        self.assertNotEqual(original_id, variant_id)
        self.assertEqual(self.board()[original_id]["statement"], A)
        self.assertEqual(self.board()[variant_id]["statement"], variant)

    # --- PR #6666: full state lifecycle and adopted-cut dedup policy ---

    def test_state_lifecycle_and_premise_invariant(self):
        first = self.lease(PARENT, "cut", "route-one", [A, B])
        first()
        first()  # redelivering the same attempt stays inert
        self.lease(PARENT, "cut", "twin", [B, A])()
        self.lease(PARENT, "cut", "route-two", [C, D])()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason")) for c in cuts],
                         [("live", None), ("surplus", "duplicate_cut"), ("live", None)])
        a, _ = cuts[0]["children"]
        self.lease(a, "refute", "refuter", None)()
        self.lease(PARENT, "prove", "direct", None)()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason"), len(c["children"])) for c in cuts],
                         [("refuted", None, 2), ("surplus", "duplicate_cut", 0), ("superseded", None, 2)])
        rows = self.assert_lifecycle_invariant()
        self.assertEqual([(row[1], row[2], row[5]) for row in rows],
                         [("refuted", None, 2), ("surplus", "duplicate_cut", 0), ("superseded", None, 2)])
        self.assertEqual(self.adopted_identity(PARENT), [cuts[0]["run_id"], cuts[2]["run_id"]])
        scores = self.scores()
        self.assertEqual(scores["route-one"]["cuts"], 1)
        self.assertEqual(scores["route-two"]["cuts"], 1)
        self.assertNotIn("cuts", scores["direct"])
        self.assertNotIn("twin", scores)

    def test_completed_cut_identity_survives_but_is_not_re_adoptable(self):
        first = self.lease(PARENT, "cut", "split", [A, B])
        first()
        a, b = self.board()[PARENT]["cuts"][0]["children"]
        second = self.lease(PARENT, "cut", "rerun", [B, A])  # authorized, verdict withheld
        self.lease(a, "prove", "a-proof", None)()
        self.lease(b, "prove", "b-proof", None)()
        with self.desk.transaction() as conn:
            plan = next(reductions.assembly_plans(conn, self.desk.gaps), None)
        self.assertEqual((plan["parent"], plan["run"]), (PARENT, 1))
        self.assertEqual([p["handle"] for p in plan["proof"]["premises"]], ["a-proof", "b-proof"])
        plan_hash_frozen = reductions.plan_hash(plan)
        source = "-- assembled fixture proof\n"
        completion = {"parent": PARENT, "run": plan["run"], "plan_hash": plan_hash_frozen, "source": source,
                      "manifest": {"rests_on": [{"module": "Conjectures.Cuts.Assembly" + plan_hash_frozen[:24],
                                                 "sha256": reductions.digest(source)}], "defs": []}}
        for _ in range(2):
            with self.desk.transaction(write=True) as conn:
                with patch("deploy.desk.time.time", return_value=START):
                    reductions.complete(conn, self.desk, completion)
        with self.desk.transaction() as conn:
            self.assertIn(PARENT, self.desk.proved_gaps(conn))
            self.assertIsNone(next(reductions.assembly_plans(conn, self.desk.gaps), None))
        second()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason"), c["handle"], len(c["children"])) for c in cuts],
                         [("completed", None, "split", 2), ("surplus", "settled", "rerun", 0)])
        rows = self.assert_lifecycle_invariant()
        self.assertEqual([(row[1], row[2], row[5]) for row in rows],
                         [("completed", None, 2), ("surplus", "settled", 0)])
        self.assertEqual(self.adopted_identity(PARENT), [cuts[0]["run_id"]])
        with self.connect() as conn:
            live = [run for run, in conn.execute(
                "SELECT run FROM reductions WHERE parent=? AND state='live'", (PARENT,))]
        self.assertEqual(live, [])
        self.assertEqual(self.db_counts(), {"cut_tasks": 2, "cut_premises": 2, "assembled_proofs": 1})
        scores = self.scores()
        self.assertEqual((scores["split"]["points"], scores["split"]["cuts"]), (1, 1))
        self.assertNotIn("rerun", scores)

    def test_refuted_premise_blocks_reroute_without_dedup(self):
        self.lease(PARENT, "cut", "route", [A, B])()
        self.lease(PARENT, "cut", "spare", [C, D])()
        a, _ = self.board()[PARENT]["cuts"][0]["children"]
        self.lease(a, "refute", "refuter", None)()
        self.lease(PARENT, "cut", "reroute", [B, A])()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason"), len(c["children"])) for c in cuts],
                         [("refuted", None, 2), ("live", None, 2), ("refuted", "premise_refuted", 0)])
        self.assert_lifecycle_invariant()
        self.assertEqual(self.adopted_identity(PARENT), [cuts[0]["run_id"], cuts[1]["run_id"]])
        scores = self.scores()
        self.assertEqual((scores["route"]["points"], scores["route"]["cuts"]), (1, 1))
        self.assertNotIn("reroute", scores)

    def test_cut_limit_keeps_priority_over_refuted_premise(self):
        # Publish A under the sibling parent so its frozen task ID exists to refute.
        self.lease(OTHER, "cut", "seed", [A, C])()
        a, _ = self.board()[OTHER]["cuts"][0]["children"]
        leases = [self.lease(PARENT, "cut", handle, children) for handle, children in
                  (("one", [B, C]), ("two", [C, D]), ("three", [B, D]), ("retry", [B, A]))]
        self.lease(a, "refute", "refuter", None)()
        for lease in leases[:3]:
            lease()
        leases[3]()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason"), len(c["children"])) for c in cuts],
                         [("live", None, 2), ("live", None, 2), ("live", None, 2),
                          ("surplus", "cut_limit", 0)])
        self.assert_lifecycle_invariant()
        self.assertEqual(self.adopted_identity(PARENT), [c["run_id"] for c in cuts[:3]])
        scores = self.scores()
        for handle in ("one", "two", "three"):
            self.assertEqual((scores[handle]["points"], scores[handle]["cuts"]), (1, 1))
        self.assertNotIn("retry", scores)

    def test_cross_parent_sets_are_independent(self):
        self.lease(PARENT, "cut", "left", [A, B])()
        self.lease(OTHER, "cut", "right", [A, B])()
        cuts = self.board()
        self.assertEqual(cuts[PARENT]["cuts"][0]["children"], cuts[OTHER]["cuts"][0]["children"])
        self.assertEqual([c["status"] for c in cuts[PARENT]["cuts"]], ["live"])
        self.assertEqual([c["status"] for c in cuts[OTHER]["cuts"]], ["live"])
        self.assertEqual(len(self.adopted_identity(PARENT)), 1)
        self.assertEqual(len(self.adopted_identity(OTHER)), 1)
        scores = self.scores()
        self.assertEqual((scores["left"]["cuts"], scores["right"]["cuts"]), (1, 1))

    def test_duplicate_label_takes_priority_over_cut_limit(self):
        leases = [self.lease(PARENT, "cut", handle, children) for handle, children in
                  (("one", [A, B]), ("two", [A, C]), ("three", [A, D]), ("echo", [B, A]))]
        for lease in leases[:3]:
            lease()
        leases[3]()
        cuts = self.board()[PARENT]["cuts"]
        self.assertEqual([(c["status"], c.get("reason"), len(c["children"])) for c in cuts],
                         [("live", None, 2), ("live", None, 2), ("live", None, 2),
                          ("surplus", "duplicate_cut", 0)])
        self.assert_lifecycle_invariant()
        self.assertNotIn("echo", self.scores())
