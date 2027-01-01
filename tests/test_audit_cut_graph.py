"""Fixtures and expectations for the read-only cut graph audit tool.

Every fixture mirrors the production schema written by deploy/desk.py and
deploy/reductions.py (lease column list copied from Desk.__init__; cut graph
DDL imported from reductions.SCHEMA). The audit must leave the database file
byte-for-byte identical, so several suites hash the file before and after.
"""

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from deploy.reductions import SCHEMA, digest
from deploy import audit_cut_graph as tool
from deploy import reductions

ROOT = Path(__file__).resolve().parents[1]
SLUG = "goldbach"
HEAD_A = "b" * 40
HANDLE = "audit-handle-marker"
PR = 987654
SECRET_MARKERS = ("tokhash-secret", "192.0.2.7", "diag-secret", HANDLE, str(PR), HEAD_A)

LEASE_DDL = """
CREATE TABLE IF NOT EXISTS goldbach_leases (
    token_hash TEXT PRIMARY KEY,
    gap TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    handle TEXT NOT NULL,
    ip_key TEXT NOT NULL,
    claimed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    absolute_expires_at INTEGER NOT NULL,
    pr INTEGER,
    head TEXT,
    submitted_at INTEGER,
    run_id INTEGER UNIQUE,
    checking_at INTEGER,
    released_at INTEGER,
    release_reason TEXT,
    finished_at INTEGER,
    verdict TEXT CHECK(verdict IN ('ACCEPTED', 'REJECTED')),
    kind TEXT NOT NULL DEFAULT 'prove',
    target_module TEXT,
    last_polled_at INTEGER,
    model TEXT NOT NULL DEFAULT 'unknown',
    harness TEXT NOT NULL DEFAULT 'unknown',
    harness_version TEXT NOT NULL DEFAULT 'unknown',
    agent_reported INTEGER NOT NULL DEFAULT 0,
    points INTEGER,
    github_uid INTEGER,
    source_sha256 TEXT,
    kproof_sha256 TEXT,
    kernel_verified_at INTEGER,
    private_diagnostic TEXT,
    published_sha TEXT
);
CREATE TABLE IF NOT EXISTS goldbach_task_openings (gap TEXT PRIMARY KEY, opened_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt));
"""

LEASE_INSERT = "INSERT INTO goldbach_leases VALUES (" + ",".join(["?"] * 31) + ")"


def cut_id(statement):
    return f"L-{SLUG}-cut-" + digest(SLUG + "\n" + statement)[:24]


def descriptor(statement, run, position, *, route_parent="L-goldbach-root", depth=1):
    return {"id": cut_id(statement), "statement": statement,
            "imports": ["Conjectures.Fixtures"],
            "plain_statement": {"zh": "fixture", "en": "fixture"},
            "program": "foundation", "route_parent": route_parent, "reductions": True, "depth": depth,
            "cut_origin": {"run": run, "pr": PR, "head": HEAD_A, "position": position,
                           "contributor_wording": False}}


class Fixture:
    """Builds a desk-shaped SQLite file with the audited subset of production DDL."""

    def __init__(self, path, wal=False):
        self.conn = sqlite3.connect(path)
        if wal:
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(LEASE_DDL)
        self.conn.executescript(SCHEMA)

    def close(self):
        if self.conn is not None:
            self.conn.commit()
            self.conn.close()
            self.conn = None

    def task(self, statement, *, task_id=None, origin_run=None, origin_position=1,
             origin_head=HEAD_A, route_parent="L-goldbach-root"):
        task_id = task_id or cut_id(statement)
        data = descriptor(statement, origin_run, origin_position, route_parent=route_parent)
        if origin_run is None:
            data.pop("cut_origin")
        else:
            data["cut_origin"]["head"] = origin_head
        self.conn.execute("INSERT INTO cut_tasks VALUES (?,?)", (task_id, json.dumps(data)))
        return task_id

    def allow_duplicate_positions(self):
        """Model a corrupted snapshot whose cut_premises table lacks the production primary key."""
        self.conn.executescript("""
            DROP TABLE cut_premises;
            CREATE TABLE cut_premises (run INTEGER NOT NULL, position INTEGER NOT NULL, child TEXT NOT NULL,
                                       UNIQUE(run, child));
        """)

    def lease(self, run, gap, *, kind="cut", verdict="ACCEPTED", head=HEAD_A, pr=PR, handle=HANDLE,
              finished_at=None, published_sha=None):
        finished_at = 1000 + run if finished_at is None else finished_at
        i = run
        self.conn.execute(LEASE_INSERT, (
            f"tokhash-secret-{i}", gap, digest(gap), handle, "192.0.2.7", 900 + i, 800 + i, 700 + i,
            pr, head, 600 + i, run, 500 + i, None, None, finished_at, verdict, kind,
            "Conjectures.Fixtures." + str(gap), 400 + i, "unknown", "unknown", "unknown", 0, 1,
            12345 + i, None, None, None, "diag-secret", published_sha))
        return run

    def reduction(self, run, parent, state="live", reason=None):
        self.conn.execute("INSERT INTO reductions VALUES (?,?,?,?,?)",
                          (run, parent, "Conjectures.Fixtures", state, reason))

    def premise(self, run, position, child):
        self.conn.execute("INSERT INTO cut_premises VALUES (?,?,?)", (run, position, child))

    def opening(self, gap, opened_at=1000):
        self.conn.execute("INSERT INTO goldbach_task_openings VALUES (?,?)", (gap, opened_at))

    def verdict(self, run, lemma, *, kind="prove", module="Conjectures.Fixtures", source=None):
        source = source or f"{lemma} source"
        body = {"verdict": "ACCEPTED", "kind": kind, "lemma_id": lemma, "run_id": run,
                "manifest": {"rests_on": [{"module": module, "sha256": digest(source)}]}}
        self.conn.execute("INSERT INTO verdicts VALUES (?,?,?)", (run, 1, json.dumps(body).encode()))

    def assembly(self, gap, run, statement, premises, *, plan_hash=None, source="assembly source",
                 module=None, statement_sha=None, raw=None):
        plan_hash = plan_hash or digest(f"plan {gap}")
        module = module or tool.ASSEMBLY_MODULE + plan_hash[:24]
        cert = {"run": run, "plan_hash": plan_hash, "source": source, "module": module,
                "manifest": {"rests_on": [{"module": module, "sha256": digest(source)}]},
                "statement_sha256": statement_sha or digest(statement),
                "proof": {"premises": premises}}
        self.conn.execute("INSERT INTO assembled_proofs VALUES (?,?,?)",
                          (gap, run, raw if raw is not None else json.dumps(cert)))

    def healthy(self):
        """Root cut (live), grandchild cut (live), and a completed cut with a frozen assembly."""
        # reductions.register() numbers cut_origin.position from 1 while
        # cut_premises.position starts at 0, so every fixture row records both.
        plan = [("c1", 1, 1), ("c2", 1, 2), ("g1", 2, 1), ("g2", 2, 2), ("k1", 3, 1), ("k2", 3, 2)]
        statements = {key: f"{key} statement" for key, _, _ in plan}
        ids = {key: self.task(statements[key], origin_run=run, origin_position=position)
               for key, run, position in plan}
        for key in ids:
            self.opening(ids[key])
        self.lease(1, "L-goldbach-root")
        self.reduction(1, "L-goldbach-root")
        self.premise(1, 0, ids["c1"])
        self.premise(1, 1, ids["c2"])
        self.lease(2, ids["c1"])
        self.reduction(2, ids["c1"])
        self.premise(2, 0, ids["g1"])
        self.premise(2, 1, ids["g2"])
        self.lease(3, ids["c2"])
        self.reduction(3, ids["c2"], state="completed")
        self.premise(3, 0, ids["k1"])
        self.premise(3, 1, ids["k2"])
        self.verdict(101, ids["k1"], module="Conjectures.K1", source="k1 source")
        self.verdict(102, ids["k2"], module="Conjectures.K2", source="k2 source")
        self.verdict(3, ids["c2"], kind="cut")
        self.assembly(ids["c2"], 3, statements["c2"], [
            {"gap": ids["k1"], "run": 101, "module": "Conjectures.K1", "sha256": digest("k1 source")},
            {"gap": ids["k2"], "run": 102, "module": "Conjectures.K2", "sha256": digest("k2 source")},
        ])
        self.conn.commit()
        return ids


def run_tool(path, *extra):
    stdout = StringIO()
    with redirect_stdout(stdout):
        code = tool.main(["--db", str(path), *extra])
    return code, stdout.getvalue()


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        if getattr(self, "_fix", None) is not None:
            self._fix.close()
        self.tmp.cleanup()

    def fixture(self, name="desk.sqlite3", wal=False):
        path = self.dir / name
        fix = Fixture(path, wal=wal)
        self._fix = fix
        return path, fix

    def run_json(self, path, *extra):
        code, output = run_tool(path, "--json", *extra)
        report = json.loads(output)
        return code, {alert["rule"] for alert in report["alerts"]}, report, output

    def assert_codes(self, path, *rules, expected=1, extra=()):
        code, found, report, output = self.run_json(path, *extra)
        self.assertEqual(code, expected, output)
        for rule in rules:
            self.assertIn(rule, found, output)
        return report

    def write_minimal_gaps(self):
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [{"id": "L-goldbach-root", "statement": "root"}]}))
        return gaps

    def write_gaps(self, data):
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps(data), encoding="utf-8")
        return gaps

    def fresh_fixture(self, name="desk.sqlite3"):
        """Close the previous fixture before opening another one in the same test."""
        if getattr(self, "_fix", None) is not None:
            self._fix.close()
            self._fix = None
        return self.fixture(name)

    def edit_origin(self, fix, task_id, **fields):
        data = json.loads(fix.conn.execute(
            "SELECT descriptor FROM cut_tasks WHERE id=?", (task_id,)).fetchone()[0])
        data["cut_origin"].update(fields)
        fix.conn.execute("UPDATE cut_tasks SET descriptor=? WHERE id=?", (json.dumps(data), task_id))


class HealthyGraph(AuditCase):
    def test_clean_exit_with_by_design_info(self):
        path, fix = self.fixture()
        fix.healthy()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [{"id": "L-goldbach-root", "statement": "root"}]}))
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["status"], "ok")
        self.assertIn("unreachable_dynamic", found)  # completed run's leaves are inactive by design
        self.assertTrue(all(a["severity"] == "info" for a in report["alerts"]))
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})
        self.assertEqual(report["counts"]["live_depth"], 2)
        self.assertEqual(report["counts"]["static_root_parents"], 3)


class ProductionShape(AuditCase):
    """Rows exactly as reductions.register() writes them: origin 1-based, premises 0-based."""

    def test_two_three_and_four_premise_cuts_are_clean(self):
        path, fix = self.fixture()
        run = 0
        for size in (2, 3, 4):
            run += 1
            children = [fix.task(f"shape {size} child {slot}", origin_run=run, origin_position=slot + 1)
                        for slot in range(size)]
            for child in children:
                fix.opening(child)
            fix.lease(run, "L-goldbach-root")
            fix.reduction(run, "L-goldbach-root")
            for slot, child in enumerate(children):
                fix.premise(run, slot, child)
        fix.conn.commit()
        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_minimal_gaps()), "--include-provenance")
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 9, "complete": 9})
        self.assertEqual(report["provenance_unverified"], 0)
        for rule in ("premise_count", "premise_positions", "premise_position_type",
                     "provenance_inconsistent"):
            self.assertNotIn(rule, found, output)


class ProductionWriter(AuditCase):
    """Cross-check the hand-written fixture shape against the real register()."""

    def test_register_writes_one_based_origins_and_zero_based_premises(self):
        path, fix = self.fixture()
        parent = {"id": "L-goldbach-root", "statement": "root", "depth": 0}
        gaps = {parent["id"]: parent}
        lease = {"run_id": 7, "pr": PR, "head": HEAD_A,
                 "target_module": "Conjectures.Fixtures", "finished_at": 1000}
        children = ["registered child a", "registered child b", "registered child c"]
        with patch.object(reductions, "cuts_enabled", return_value=True):
            reductions.register(fix.conn, parent, lease, children, gaps, SLUG, set(), set())
        fix.lease(7, "L-goldbach-root")
        fix.conn.commit()

        stored = [row[0] for row in fix.conn.execute(
            "SELECT position FROM cut_premises WHERE run=7 ORDER BY position")]
        self.assertEqual(stored, [0, 1, 2])
        origins = [json.loads(body)["cut_origin"]["position"] for _, body in fix.conn.execute(
            "SELECT id, descriptor FROM cut_tasks ORDER BY rowid")]
        self.assertEqual(origins, [1, 2, 3])

        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_minimal_gaps()), "--include-provenance")
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 3, "complete": 3})
        self.assertNotIn("premise_positions", found)
        self.assertNotIn("provenance_inconsistent", found)

    def test_register_parent_removed_is_clean_and_read_only(self):
        path, fix = self.fixture()
        run = 8
        gone = "L-goldbach-removed-root"
        lease = {"run_id": run, "gap": gone, "pr": PR, "head": HEAD_A,
                 "target_module": "Conjectures.Fixtures", "finished_at": 1000}
        with patch.object(reductions, "cuts_enabled", return_value=True):
            reductions.register(fix.conn, None, lease, ["removed child a", "removed child b"],
                                {}, SLUG, set(), set())
        fix.lease(run, gone)
        fix.verdict(run, gone, kind="cut")
        fix.conn.commit()
        self.assertEqual(
            fix.conn.execute("SELECT state, reason FROM reductions WHERE run=?", (run,)).fetchone(),
            ("surplus", "parent_removed"))
        self.assertEqual(
            fix.conn.execute("SELECT count(*) FROM cut_premises WHERE run=?", (run,)).fetchone()[0], 0)
        before = sha256_file(path)
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertNotIn("unknown_reason", found, output)
        self.assertNotIn("parent_unknown", found, output)
        self.assertIn("parent_unverified", found, output)
        self.assertEqual(found, {"parent_unverified"}, output)
        self.assertEqual(before, sha256_file(path))

    def test_register_parent_removed_history_is_info_with_catalogue(self):
        path, fix = self.fixture()
        run = 9
        gone = "L-goldbach-removed-root"
        lease = {"run_id": run, "gap": gone, "pr": PR, "head": HEAD_A,
                 "target_module": "Conjectures.Fixtures", "finished_at": 1000}
        with patch.object(reductions, "cuts_enabled", return_value=True):
            reductions.register(fix.conn, None, lease, ["removed child a", "removed child b"],
                                {}, SLUG, set(), set())
        fix.lease(run, gone)
        fix.verdict(run, gone, kind="cut")
        fix.conn.commit()
        before = sha256_file(path)
        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_minimal_gaps()))
        self.assertEqual(code, 0, output)
        self.assertNotIn("parent_unknown", found, output)
        self.assertEqual(found, {"parent_removed_history"}, output)
        alerts = [a for a in report["alerts"] if a["rule"] == "parent_removed_history"]
        self.assertEqual(len(alerts), 1, output)
        self.assertEqual(alerts[0]["severity"], "info")
        self.assertEqual(alerts[0]["parent"], gone)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(before, sha256_file(path))


class ReadOnlyGuarantee(AuditCase):
    def test_hash_invariant_plain_journal(self):
        path, fix = self.fixture()
        fix.healthy()
        before = sha256_file(path)
        code, _ = run_tool(path)
        self.assertEqual(code, 0)
        self.assertEqual(before, sha256_file(path))
        self.assertFalse(Path(str(path) + "-journal").exists())

    def test_live_wal_is_refused_and_all_sqlite_files_unchanged(self):
        path, fix = self.fixture(wal=True)
        fix.healthy()
        wal = Path(str(path) + "-wal")
        shm = Path(str(path) + "-shm")
        self.assertTrue(wal.exists())
        self.assertTrue(shm.exists())
        before = {name: sha256_file(p) for name, p in (("db", path), ("wal", wal), ("shm", shm))}
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path)])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("live WAL", caught.exception.message)
        self.assertEqual(before, {"db": sha256_file(path), "wal": sha256_file(wal), "shm": sha256_file(shm)})

    def test_checkpointed_wal_database_is_audited_read_only(self):
        path, fix = self.fixture(wal=True)
        fix.healthy()
        fix.close()
        # Closing the last WAL connection checkpoints the sidecars. The database
        # is still journal_mode=wal, but no live -wal frames remain. SQLite may
        # still create fresh -wal/-shm files, so the enforced guarantee is that
        # the main database and any pre-existing sidecars keep their bytes.
        self.assertFalse(Path(str(path) + "-wal").exists())
        check = sqlite3.connect(path)
        try:
            self.assertEqual(check.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            check.close()
        before = sha256_file(path)
        code, _ = run_tool(path)
        self.assertEqual(code, 0)
        self.assertEqual(before, sha256_file(path))

    def test_output_refused_inside_repository(self):
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(self.dir / "x.db"), "--output", str(ROOT / "deploy" / "report.json")])
        self.assertEqual(caught.exception.code, 2)

    def test_output_allows_tmp_and_writes_report(self):
        path, fix = self.fixture()
        fix.healthy()
        out = self.dir / "report.json"
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [{"id": "L-goldbach-root", "statement": "root"}]}))
        code, output = run_tool(path, "--json", "--gaps", str(gaps), "--output", str(out))
        self.assertEqual(code, 0)
        self.assertIn('"status": "ok"', out.read_text())


class GraphStructure(AuditCase):
    def test_missing_child(self):
        path, fix = self.fixture()
        fix.healthy()
        ghost = fix.task("ghost statement", origin_run=9)
        fix.reduction(9, "L-goldbach-root")
        fix.premise(9, 0, ghost)
        fix.premise(9, 1, "L-goldbach-cut-" + digest(SLUG + "\nphantom")[:24])
        fix.lease(9, "L-goldbach-root")
        fix.conn.commit()
        self.assert_codes(path, "premise_child_missing")

    def test_orphan_premises_run(self):
        path, fix = self.fixture()
        fix.healthy()
        some_task = next(iter(fix.conn.execute("SELECT id FROM cut_tasks")))[0]
        fix.premise(999, 0, some_task)
        fix.conn.commit()
        self.assert_codes(path, "orphan_premises_run")

    def test_orphan_cut_task(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.task("unreferenced statement", origin_run=77)
        fix.lease(77, "L-goldbach-root")
        fix.reduction(77, "L-goldbach-root", state="surplus", reason="duplicate_cut")
        fix.conn.commit()
        self.assert_codes(path, "task_unreferenced")

    def test_positions_must_be_contiguous(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("posA", origin_run=5), fix.task("posB", origin_run=5, origin_position=3)
        fix.lease(5, "L-goldbach-root")
        fix.reduction(5, "L-goldbach-root")
        fix.premise(5, 0, a)
        fix.premise(5, 2, b)
        fix.conn.commit()
        self.assert_codes(path, "premise_positions")

    def test_one_based_premise_positions_are_rejected(self):
        # The fixture bug this regression covers: register() writes 0..N-1, so 1..N is corrupt.
        path, fix = self.fixture()
        a = fix.task("onebased A", origin_run=60, origin_position=1)
        b = fix.task("onebased B", origin_run=60, origin_position=2)
        fix.opening(a)
        fix.opening(b)
        fix.lease(60, "L-goldbach-root")
        fix.reduction(60, "L-goldbach-root")
        fix.premise(60, 1, a)
        fix.premise(60, 2, b)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 1, output)
        alert = next(alert for alert in report["alerts"] if alert["rule"] == "premise_positions")
        self.assertIn("contiguous from 0", alert["detail"])

    def test_non_integer_premise_position_is_rejected(self):
        path, fix = self.fixture()
        a = fix.task("floatpos A", origin_run=61, origin_position=1)
        b = fix.task("floatpos B", origin_run=61, origin_position=2)
        fix.opening(a)
        fix.opening(b)
        fix.lease(61, "L-goldbach-root")
        fix.reduction(61, "L-goldbach-root")
        fix.premise(61, 0.5, a)
        fix.premise(61, 1, b)
        fix.conn.commit()
        self.assert_codes(path, "premise_position_type")

    def test_duplicate_premise_positions_are_rejected(self):
        # The production PRIMARY KEY prevents this; a corrupted snapshot must still be reported.
        path, fix = self.fixture()
        fix.allow_duplicate_positions()
        a = fix.task("duppos A", origin_run=62, origin_position=1)
        b = fix.task("duppos B", origin_run=62, origin_position=1)
        fix.opening(a)
        fix.opening(b)
        fix.lease(62, "L-goldbach-root")
        fix.reduction(62, "L-goldbach-root")
        fix.premise(62, 0, a)
        fix.premise(62, 0, b)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 1, output)
        alert = next(alert for alert in report["alerts"] if alert["rule"] == "premise_positions")
        self.assertIn("unique", alert["detail"])

    def test_duplicate_child_set_live_is_error(self):
        path, fix = self.fixture()
        a, b = fix.task("dupA", origin_run=1), fix.task("dupB", origin_run=1, origin_position=2)
        for run in (1, 2):
            fix.lease(run, "L-goldbach-root")
            fix.reduction(run, "L-goldbach-root")
            fix.premise(run, 0, a)
            fix.premise(run, 1, b)
        fix.opening(a)
        fix.opening(b)
        fix.conn.commit()
        self.assert_codes(path, "duplicate_childset_live")

    def test_duplicate_child_set_against_settled_is_warning(self):
        path, fix = self.fixture()
        a, b = fix.task("dupS1"), fix.task("dupS2")
        fix.lease(1, "L-goldbach-root", finished_at=900)
        fix.reduction(1, "L-goldbach-root", state="superseded")
        fix.premise(1, 0, a)
        fix.premise(1, 1, b)
        fix.lease(2, "L-goldbach-root", finished_at=901)
        fix.reduction(2, "L-goldbach-root")
        fix.premise(2, 0, a)
        fix.premise(2, 1, b)
        fix.opening(a)
        fix.opening(b)
        fix.conn.commit()
        self.assert_codes(path, "duplicate_childset_settled")

    def test_live_cycle(self):
        path, fix = self.fixture()
        a, b = fix.task("cycA"), fix.task("cycB")
        filler1, filler2 = fix.task("cycFiller1"), fix.task("cycFiller2")
        fix.lease(1, a)
        fix.reduction(1, a)
        fix.premise(1, 0, b)
        fix.premise(1, 1, filler1)
        fix.lease(2, b)
        fix.reduction(2, b)
        fix.premise(2, 0, a)
        fix.premise(2, 1, filler2)
        for task in (a, b, filler1, filler2):
            fix.opening(task)
        fix.conn.commit()
        self.assert_codes(path, "live_cycle")

    def test_depth_exceeded(self):
        path, fix = self.fixture()
        parent = "L-goldbach-root"
        for run in range(1, 10):
            filler = fix.task(f"depth filler {run}", origin_run=run, origin_position=2)
            first = fix.task(f"depth node {run}", origin_run=run)
            fix.lease(run, parent)
            fix.reduction(run, parent)
            fix.premise(run, 0, first)
            fix.premise(run, 1, filler)
            fix.opening(filler)
            fix.opening(first)
            parent = first
            fix.conn.commit()
        report = self.assert_codes(path, "depth_exceeded")
        self.assertGreater(report["counts"]["live_depth"], 8)

    def test_live_count_exceeded(self):
        path, fix = self.fixture()
        for run in range(1, 5):
            a, b = fix.task(f"live{run}a", origin_run=run), fix.task(
                f"live{run}b", origin_run=run, origin_position=2)
            fix.lease(run, "L-goldbach-root")
            fix.reduction(run, "L-goldbach-root")
            fix.premise(run, 0, a)
            fix.premise(run, 1, b)
            fix.opening(a)
            fix.opening(b)
            fix.conn.commit()
        self.assert_codes(path, "live_count_exceeded")

    def test_parent_unknown_with_gaps(self):
        path, fix = self.fixture()
        fix.healthy()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [{"id": "L-goldbach-root", "statement": "root"}]}))
        fix.reduction(42, "L-goldbach-not-anywhere")
        fix.conn.commit()
        self.assert_codes(path, "parent_unknown", extra=("--gaps", str(gaps)))

    def test_removed_parent_with_live_cut_is_still_unknown(self):
        path, fix = self.fixture()
        parent = "L-goldbach-removed-parent"
        children = [fix.task("live child a", origin_run=30),
                    fix.task("live child b", origin_run=30, origin_position=2)]
        for child in children:
            fix.opening(child)
        fix.lease(30, parent)
        fix.reduction(30, parent)
        for slot, child in enumerate(children):
            fix.premise(30, slot, child)
        fix.lease(31, parent)
        fix.reduction(31, parent, state="surplus", reason="parent_removed")
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_minimal_gaps()))
        self.assertEqual(code, 1, output)
        self.assertIn("parent_unknown", found, output)
        self.assertNotIn("parent_removed_history", found, output)

    def test_removed_parent_scan_is_linear_in_runs(self):
        # Review finding (deploy/audit_cut_graph.py _historical_removal_only): the
        # old implementation re-scanned audit.runs once per unknown parent, so P
        # removed parents over N runs cost P x N entry visits. The parent rows are
        # aggregated in a single pass instead. This guard counts how many
        # (run, row) pairs are yielded from audit.runs.items() during one audit:
        # with 16 removed parents the quadratic version visits >= 20 x N entries,
        # while the linear version only performs the five fixed passes the audit
        # already does (premises, adoption, parent map, leases, assemblies), so
        # the 8 x N bound separates them.
        path, fix = self.fixture("linear-scan.sqlite3")
        fix.healthy()
        removed = 16
        for index in range(removed):
            run = 100 + index
            fix.lease(run, f"L-goldbach-removed-{index}")
            fix.reduction(run, f"L-goldbach-removed-{index}", state="surplus", reason="parent_removed")
        fix.conn.commit()

        class CountingRuns(dict):
            """Dict whose .items() counts every (run, row) pair yielded."""

            def __init__(self, source):
                super().__init__(source)
                self.visits = 0

            def items(self):
                entries = super().items()

                def counted():
                    for entry in entries:
                        self.visits += 1
                        yield entry
                return counted()

        original = tool.audit_states
        captured = {}

        def counting_audit_states(audit, conn, counts):
            runs = original(audit, conn, counts)
            counted = CountingRuns(runs)
            captured["runs"] = counted
            audit.runs = counted
            return runs

        with patch.object(tool, "audit_states", counting_audit_states):
            gaps = self.write_minimal_gaps()
            code, output = run_tool(path, "--json", "--gaps", str(gaps))
            counted = captured["runs"]
        entries = len(counted)

        # Behaviour is unchanged: every removed parent still reports as info.
        self.assertEqual(code, 0, output)
        report = json.loads(output)
        history = [a for a in report["alerts"] if a["rule"] == "parent_removed_history"]
        self.assertEqual(len(history), removed, output)
        self.assertTrue(all(a["severity"] == "info" for a in history), output)
        self.assertGreaterEqual(entries, 3 + removed)
        # Linear bound: the audit makes five fixed passes over runs; any
        # per-parent rescan would add P full passes on top (old: >= 20x N).
        self.assertLessEqual(counted.visits, 8 * entries,
                             f"{counted.visits} entry visits over {entries} runs with "
                             f"{removed} removed parents — the per-parent rescan is back")

    def test_static_parent_without_gaps_is_unverified(self):
        path, fix = self.fixture()
        fix.lease(47, "L-goldbach-root")
        fix.reduction(47, "L-goldbach-root")
        static_child = "L-goldbach-static-child"
        other_child = "L-goldbach-static-other"
        fix.premise(47, 0, static_child)
        fix.premise(47, 1, other_child)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertEqual(report["status"], "unverified")
        self.assertIn("parent_unverified", found)
        self.assertNotIn("parent_unknown", found)
        self.assertEqual(report["counts"]["unverified_parents"], 1)
        self.assertEqual(report["alert_counts"]["unverified"], 3)

    def test_static_child_with_gaps_is_confirmed(self):
        path, fix = self.fixture()
        static_child = "L-goldbach-static-child"
        other_child = "L-goldbach-static-other"
        fix.lease(43, "L-goldbach-root")
        fix.reduction(43, "L-goldbach-root")
        fix.premise(43, 0, static_child)
        fix.premise(43, 1, other_child)
        fix.conn.commit()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root proposition"},
            {"id": static_child, "statement": "static child proposition"},
            {"id": other_child, "statement": "other static proposition"},
        ]}), encoding="utf-8")
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertNotIn("premise_child_missing", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_static_child_without_gaps_is_unverified_not_missing(self):
        path, fix = self.fixture()
        static_child = "L-goldbach-static-child"
        other_child = "L-goldbach-static-other"
        fix.lease(44, "L-goldbach-root")
        fix.reduction(44, "L-goldbach-root")
        fix.premise(44, 0, static_child)
        fix.premise(44, 1, other_child)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertEqual(report["status"], "unverified")
        self.assertFalse(report["static_catalogue_supplied"])
        self.assertIn("premise_child_unverified", found)
        self.assertNotIn("premise_child_missing", found)

    def test_absent_static_child_with_gaps_is_missing(self):
        path, fix = self.fixture()
        ghost = "L-goldbach-absent-child"
        other_child = "L-goldbach-static-other"
        fix.lease(45, "L-goldbach-root")
        fix.reduction(45, "L-goldbach-root")
        fix.premise(45, 0, ghost)
        fix.premise(45, 1, other_child)
        fix.conn.commit()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root proposition"},
            {"id": other_child, "statement": "other proposition"},
        ]}))
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 1, output)
        self.assertIn("premise_child_missing", found)

    def test_dynamic_child_exists_and_missing(self):
        path, fix = self.fixture()
        ids = fix.healthy()
        dynamic = ids["c1"]
        fix.lease(46, "L-goldbach-root")
        fix.reduction(46, "L-goldbach-root")
        fix.premise(46, 0, dynamic)
        fix.premise(46, 1, "L-goldbach-cut-" + "0" * 24)
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_minimal_gaps()))
        self.assertEqual(code, 1, output)
        self.assertIn("premise_child_missing", found)
        self.assertNotIn("premise_child_unverified", found)
        for alert in report["alerts"]:
            if alert["rule"] == "premise_child_missing":
                self.assertEqual(alert["child"], "L-goldbach-cut-" + "0" * 24)

    def test_empty_object_catalogue_makes_static_parent_and_children_missing(self):
        path, fix = self.fixture()
        static_child, other_child = "L-goldbach-static-a", "L-goldbach-static-b"
        fix.lease(48, "L-goldbach-root")
        fix.reduction(48, "L-goldbach-root")
        fix.premise(48, 0, static_child)
        fix.premise(48, 1, other_child)
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_gaps({})))
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("parent_unknown", found)
        self.assertIn("premise_child_missing", found)
        self.assertNotIn("parent_unverified", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_empty_gaps_list_catalogue_makes_static_parent_and_children_missing(self):
        path, fix = self.fixture()
        static_child, other_child = "L-goldbach-static-a", "L-goldbach-static-b"
        fix.lease(49, "L-goldbach-root")
        fix.reduction(49, "L-goldbach-root")
        fix.premise(49, 0, static_child)
        fix.premise(49, 1, other_child)
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_gaps({"gaps": []})))
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("parent_unknown", found)
        self.assertIn("premise_child_missing", found)
        self.assertNotIn("parent_unverified", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_nonempty_catalogue_without_target_ids_makes_references_missing(self):
        path, fix = self.fixture()
        static_child, other_child = "L-goldbach-static-a", "L-goldbach-static-b"
        fix.lease(50, "L-goldbach-not-listed")
        fix.reduction(50, "L-goldbach-not-listed")
        fix.premise(50, 0, static_child)
        fix.premise(50, 1, other_child)
        fix.conn.commit()
        gaps = self.write_gaps({"gaps": [{"id": "L-goldbach-root", "statement": "root"}]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("parent_unknown", found)
        self.assertIn("premise_child_missing", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_nonempty_catalogue_confirms_static_parent_and_children(self):
        path, fix = self.fixture()
        static_child, other_child = "L-goldbach-static-a", "L-goldbach-static-b"
        fix.lease(51, "L-goldbach-root")
        fix.reduction(51, "L-goldbach-root")
        fix.premise(51, 0, static_child)
        fix.premise(51, 1, other_child)
        fix.conn.commit()
        gaps = self.write_gaps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root"},
            {"id": static_child, "statement": "a"},
            {"id": other_child, "statement": "b"},
        ]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertNotIn("parent_unknown", found)
        self.assertNotIn("premise_child_missing", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_malformed_gaps_entry_fails_closed(self):
        path, fix = self.fixture()
        fix.lease(52, "L-goldbach-root")
        fix.reduction(52, "L-goldbach-root")
        fix.premise(52, 0, "L-goldbach-static-a")
        fix.premise(52, 1, "L-goldbach-static-b")
        fix.conn.commit()
        gaps = self.write_gaps({"gaps": [{"statement": "no id"}]})
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path), "--gaps", str(gaps)])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("non-empty string id", caught.exception.message)

    def test_malformed_gaps_container_fails_closed(self):
        path, fix = self.fixture()
        fix.lease(53, "L-goldbach-root")
        fix.reduction(53, "L-goldbach-root")
        fix.premise(53, 0, "L-goldbach-static-a")
        fix.premise(53, 1, "L-goldbach-static-b")
        fix.conn.commit()
        gaps = self.write_gaps({"gaps": {"L-goldbach-root": {"statement": "root"}}})
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path), "--gaps", str(gaps)])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("must be a JSON list", caught.exception.message)

    def test_non_string_gaps_statement_fails_closed(self):
        cases = (
            ("list-entry-list", {"gaps": [{"id": "L-goldbach-root", "statement": ["root"]}]}),
            ("list-entry-object", {"gaps": [{"id": "L-goldbach-root", "statement": {"text": "root"}}]}),
            ("mapping-list", {"L-goldbach-root": {"statement": ["root"]}}),
            ("mapping-object", {"L-goldbach-root": {"statement": {"text": "root"}}}),
        )
        for label, catalogue in cases:
            with self.subTest(catalogue=label):
                gaps = self.write_gaps(catalogue)
                with self.assertRaises(tool.SystemExitWith) as caught:
                    tool.main(["--db", str(self.dir / "unused.sqlite3"), "--gaps", str(gaps)])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("non-string statement", caught.exception.message)

    def test_minimal_catalogue_without_statement_remains_valid(self):
        path, fix = self.fixture()
        fix.healthy()
        gaps = self.write_gaps({"gaps": [{"id": "L-goldbach-root"}]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertNotIn("descriptor_json", found)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})


class GapsPathHandling(AuditCase):
    """--gaps must distinguish an absent catalogue from a supplied one."""

    def static_fixture(self):
        path, fix = self.fixture("gaps.sqlite3")
        fix.lease(54, "L-goldbach-root")
        fix.reduction(54, "L-goldbach-root")
        fix.premise(54, 0, "L-goldbach-static-a")
        fix.premise(54, 1, "L-goldbach-static-b")
        fix.conn.commit()
        return path

    def run_cli(self, *args):
        # The child writes messages that embed temp paths (which may be non-ASCII)
        # to stderr; force UTF-8 on both sides instead of the locale default
        # (ACP=CP936 on Windows would raise UnicodeDecodeError under text=True).
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "deploy.audit_cut_graph", *args],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")

    def test_without_gaps_no_catalogue_is_supplied(self):
        path = self.static_fixture()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertFalse(report["static_catalogue_supplied"])
        self.assertIn("parent_unverified", found)
        self.assertIn("premise_child_unverified", found)
        self.assertNotIn("parent_unknown", found)
        self.assertNotIn("premise_child_missing", found)

    def test_empty_catalogue_file_is_a_supplied_empty_catalogue(self):
        path = self.static_fixture()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_gaps({})))
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("parent_unknown", found)
        self.assertIn("premise_child_missing", found)
        self.assertNotIn("parent_unverified", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_nonempty_catalogue_file_is_loaded(self):
        path = self.static_fixture()
        gaps = self.write_gaps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root"},
            {"id": "L-goldbach-static-a", "statement": "a"},
            {"id": "L-goldbach-static-b", "statement": "b"},
        ]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertNotIn("parent_unknown", found)
        self.assertNotIn("premise_child_missing", found)
        self.assertNotIn("parent_unverified", found)
        self.assertNotIn("premise_child_unverified", found)

    def test_empty_gaps_path_is_rejected_with_exit_code_two(self):
        path = self.static_fixture()
        done = self.run_cli("--db", str(path), "--gaps", "")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--gaps path must not be empty", done.stderr)

    def test_missing_gaps_file_still_fails_closed(self):
        path = self.static_fixture()
        # The missing-file message embeds this path: a non-ASCII temp name must
        # survive the subprocess round trip no matter the OS locale (ACP=CP936).
        done = self.run_cli("--db", str(path), "--gaps", str(self.dir / "缺口-no-such-gaps.json"))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--gaps file unreadable", done.stderr)


class StateConsistency(AuditCase):
    def test_unknown_state_and_reason_pairs(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("stA", origin_run=10), fix.task("stB", origin_run=10, origin_position=2)
        fix.lease(10, "L-goldbach-root")
        fix.reduction(10, "L-goldbach-root", state="weird")
        fix.premise(10, 0, a)
        fix.premise(10, 1, b)
        fix.lease(11, "L-goldbach-root")
        fix.reduction(11, "L-goldbach-root", reason="duplicate_cut")  # live row carrying a reason
        fix.premise(11, 0, a)
        fix.premise(11, 1, b)
        fix.lease(12, "L-goldbach-root")
        fix.reduction(12, "L-goldbach-root", state="surplus")  # surplus without a reason
        fix.conn.commit()
        self.assert_codes(path, "unknown_state", "reason_state_mismatch")

    def test_unknown_reason_is_still_warned(self):
        path, fix = self.fixture()
        fix.healthy()
        reason = "never_recorded_reason"
        self.assertNotIn(reason, tool.REASONS)
        fix.lease(18, "L-goldbach-root")
        fix.reduction(18, "L-goldbach-root", state="surplus", reason=reason)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 1, output)
        self.assertIn("unknown_reason", found, output)
        alerts = [a for a in report["alerts"] if a["rule"] == "unknown_reason"]
        self.assertEqual(len(alerts), 1, output)
        self.assertEqual(alerts[0]["severity"], "warning")

    def test_surplus_must_not_reference_children(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("surpA"), fix.task("surpB")
        fix.lease(13, "L-goldbach-root")
        fix.reduction(13, "L-goldbach-root", state="surplus", reason="duplicate_cut")
        fix.premise(13, 0, a)
        fix.premise(13, 1, b)
        fix.conn.commit()
        self.assert_codes(path, "surplus_with_premises")

    def test_registration_refuted_without_premises_is_clean(self):
        # register() writes state=refuted, reason=premise_refuted and returns before
        # cut_premises when a child was already refuted at registration time.
        path, fix = self.fixture()
        fix.healthy()
        fix.lease(14, "L-goldbach-root")
        fix.reduction(14, "L-goldbach-root", state="refuted", reason="premise_refuted")
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        for rule in ("premise_count", "refuted_registration_with_premises"):
            self.assertNotIn(rule, found, output)

    def test_registration_refuted_with_premises_is_reported(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("regRefA"), fix.task("regRefB")
        fix.lease(15, "L-goldbach-root")
        fix.reduction(15, "L-goldbach-root", state="refuted", reason="premise_refuted")
        fix.premise(15, 0, a)
        fix.premise(15, 1, b)
        fix.conn.commit()
        self.assert_codes(path, "refuted_registration_with_premises")

    def test_later_refutation_with_legal_premises_is_clean(self):
        # settle() flips an adopted live cut to refuted with reason NULL and keeps
        # its premises; this is an awarded cut, not a registration-time rejection.
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("settleRefA"), fix.task("settleRefB")
        fix.lease(16, "L-goldbach-root")
        fix.reduction(16, "L-goldbach-root", state="refuted")
        fix.premise(16, 0, a)
        fix.premise(16, 1, b)
        fix.opening(a)
        fix.opening(b)
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertNotIn("premise_count", found, output)
        self.assertNotIn("refuted_registration_with_premises", found, output)

    def test_later_refutation_with_broken_premises_is_reported(self):
        path, fix = self.fixture()
        fix.healthy()
        a = fix.task("settleBrokenA")
        fix.lease(17, "L-goldbach-root")
        fix.reduction(17, "L-goldbach-root", state="refuted")
        fix.premise(17, 0, a)
        fix.opening(a)
        fix.conn.commit()
        self.assert_codes(path, "premise_count")

    def test_completed_without_assembly(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.lease(20, "L-goldbach-root")
        fix.reduction(20, "L-goldbach-root", state="completed")
        fix.conn.commit()
        self.assert_codes(path, "completed_without_assembly")

    def test_assembly_mismatch(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.lease(21, "L-goldbach-root")
        fix.reduction(21, "L-goldbach-root", state="completed")
        fix.assembly("L-goldbach-other-gap", 21, "some statement", [])
        fix.conn.commit()
        self.assert_codes(path, "assembly_mismatch")

    def test_corrupt_certificate(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.lease(22, "L-goldbach-root")
        fix.reduction(22, "L-goldbach-root", state="completed")
        fix.assembly("L-goldbach-root", 22, "root statement", [], raw="{not json")
        fix.conn.commit()
        self.assert_codes(path, "assembly_certificate")

    def test_assembly_module_rules(self):
        path, fix = self.fixture()
        fix.healthy()
        wrong = fix.task("asmW statement", origin_run=23)
        fix.opening(wrong)
        fix.lease(23, wrong)
        fix.reduction(23, wrong, state="completed")
        fix.assembly(wrong, 23, "asmW statement", [],
                     module=tool.ASSEMBLY_MODULE + "0" * 24)  # module not derived from the plan hash
        fix.conn.commit()
        self.assert_codes(path, "assembly_certificate")

    def test_statement_sha_binding(self):
        path, fix = self.fixture()
        fix.healthy()
        wrong = fix.task("shaW statement", origin_run=24)
        fix.opening(wrong)
        fix.lease(24, wrong)
        fix.reduction(24, wrong, state="completed")
        fix.assembly(wrong, 24, "a different statement", [])
        fix.conn.commit()
        self.assert_codes(path, "assembly_statement")

    def test_assembly_premise_proof_checks(self):
        path, fix = self.fixture()
        fix.healthy()
        wrong = fix.task("preW statement", origin_run=25)
        fix.opening(wrong)
        fix.lease(25, wrong)
        fix.reduction(25, wrong, state="completed")
        fix.assembly(wrong, 25, "preW statement", [
            {"gap": "L-goldbach-cut-" + digest(SLUG + "\nnope")[:24], "run": 999,
             "module": "Conjectures.Nope", "sha256": digest("x")},
        ])
        fix.conn.commit()
        self.assert_codes(path, "assembly_premise_gaps", "assembly_premise_proof")

    def test_lease_links(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("leaseA"), fix.task("leaseB")
        fix.reduction(30, "L-goldbach-root")  # no lease at all
        fix.premise(30, 0, a)
        fix.premise(30, 1, b)
        fix.lease(31, "L-goldbach-somewhere-else", kind="prove")  # wrong kind and gap
        fix.reduction(31, "L-goldbach-root")
        fix.premise(31, 0, a)
        fix.premise(31, 1, b)
        fix.conn.commit()
        self.assert_codes(path, "lease_missing", "lease_kind_mismatch", "lease_gap_mismatch")

    def test_refuted_child_must_leave_live(self):
        path, fix = self.fixture()
        fix.healthy()
        a, b = fix.task("refA"), fix.task("refB")
        fix.lease(40, a, kind="refute")
        fix.lease(41, "L-goldbach-root")
        fix.reduction(41, "L-goldbach-root")
        fix.premise(41, 0, a)
        fix.premise(41, 1, b)
        fix.opening(a)
        fix.opening(b)
        fix.conn.commit()
        self.assert_codes(path, "refuted_child_live")


class Identity(AuditCase):
    def test_corrupt_descriptor_is_partial_not_fatal(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.conn.execute("INSERT INTO cut_tasks VALUES (?,?)", (cut_id("broken"), "{oops"))
        fix.conn.commit()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 1)
        self.assertIn("descriptor_json", found)
        # the remaining graph is still audited: healthy tasks keep their provenance verdict
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})

    def test_non_object_descriptor_is_reported_and_partial(self):
        for label, value in (("null", None), ("list", []), ("number", 1), ("string", "text")):
            with self.subTest(descriptor=label):
                path, fix = self.fresh_fixture(f"descriptor-{label}.sqlite3")
                fix.healthy()
                fix.conn.execute("INSERT INTO cut_tasks VALUES (?,?)",
                                 (cut_id(f"nonobject {label}"), json.dumps(value)))
                fix.conn.commit()
                code, found, report, output = self.run_json(path)
                self.assertEqual(code, 1, output)
                self.assertIn("descriptor_json", found)
                alert = next(alert for alert in report["alerts"] if alert["rule"] == "descriptor_json")
                self.assertIn("not a JSON object", alert["detail"])
                # the remaining graph is still audited
                self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})

    def test_id_digest_binding(self):
        path, fix = self.fixture()
        fix.healthy()
        forged = cut_id("forged statement")
        fix.task("forged statement", task_id=forged[:-1] + ("0" if forged[-1] != "0" else "1"),
                 origin_run=50)
        fix.lease(50, "L-goldbach-root")
        fix.reduction(50, "L-goldbach-root", state="surplus", reason="duplicate_cut")
        fix.conn.commit()
        self.assert_codes(path, "id_digest")

    def test_duplicate_statement(self):
        path, fix = self.fixture()
        fix.healthy()
        # same statement text under a different id: writers reuse the existing id instead
        twin = cut_id("c1 statement")
        fix.task("c1 statement", task_id=twin[:-1] + ("0" if twin[-1] != "0" else "1"),
                 route_parent="L-goldbach-other")
        fix.conn.commit()
        self.assert_codes(path, "duplicate_statement")


class Provenance(AuditCase):
    def test_default_output_never_leaks_provenance_or_auth_material(self):
        path, fix = self.fixture()
        fix.healthy()
        # Break head sync so the incomplete-provenance path executes in default mode.
        c1 = cut_id("c1 statement")
        data = json.loads(fix.conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (c1,)).fetchone()[0])
        data["cut_origin"]["head"] = "c" * 40
        fix.conn.execute("UPDATE cut_tasks SET descriptor=? WHERE id=?", (json.dumps(data), c1))
        fix.conn.commit()
        code, output = run_tool(path, "--json")
        self.assertEqual(code, 0, output)  # provenance issues surface as counts in default mode
        for marker in SECRET_MARKERS + ("c" * 40,):
            self.assertNotIn(marker, output, "default report leaked provenance/auth material")
        code, found, report, _ = self.run_json(path)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 5})
        self.assertTrue(report["provenance_hidden"])
        for alert in report["alerts"]:
            self.assertNotIn("head", alert)
            self.assertNotIn("pr", alert)

    def test_include_provenance_shows_head_but_never_auth(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.conn.execute("UPDATE goldbach_leases SET head=? WHERE run_id=2", ("d" * 40,))
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn(HEAD_A, output)  # the recorded head is shown once the flag is set
        for marker in ("tokhash-secret", "192.0.2.7", "diag-secret"):
            self.assertNotIn(marker, output, "auth material must never be read or emitted")

    def test_provenance_position_mismatch_with_flag(self):
        path, fix = self.fixture()
        fix.healthy()
        g1 = cut_id("g1 statement")
        self.edit_origin(fix, g1, position=7)
        fix.conn.commit()
        code, found, _, output = self.run_json(path, "--include-provenance")
        self.assertEqual(code, 1)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("out of range", output)

    def test_origin_position_off_by_one_is_reported(self):
        # g1 is cut_premises.position 0 and g2 is position 1. Recording the
        # unshifted 0-based value (or shifting the other way) must be an error.
        for key, wrong in (("g1", 2), ("g2", 1)):
            with self.subTest(task=key, position=wrong):
                path, fix = self.fresh_fixture(f"offbyone-{key}.sqlite3")
                ids = fix.healthy()
                self.edit_origin(fix, ids[key], position=wrong)
                fix.conn.commit()
                code, found, report, output = self.run_json(
                    path, "--gaps", str(self.write_minimal_gaps()), "--include-provenance")
                self.assertEqual(code, 1, output)
                self.assertIn("provenance_inconsistent", found)
                self.assertIn("do not match cut_premises", output)
                self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 5})

    def test_invalid_origin_positions_are_reported(self):
        cases = (
            ("bool", True, "not an integer"),
            ("float", 1.5, "not an integer"),
            ("string", "1", "not an integer"),
            ("zero", 0, "positive integer"),
            ("negative", -1, "positive integer"),
            ("out_of_range", 3, "out of range"),
        )
        for label, value, message in cases:
            with self.subTest(position=label):
                path, fix = self.fresh_fixture(f"origin-{label}.sqlite3")
                ids = fix.healthy()
                self.edit_origin(fix, ids["g1"], position=value)
                fix.conn.commit()
                code, found, report, output = self.run_json(
                    path, "--gaps", str(self.write_minimal_gaps()), "--include-provenance")
                self.assertEqual(code, 1, output)
                self.assertIn("provenance_inconsistent", found)
                self.assertIn(message, output)
                self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 5})

    def test_non_integer_origin_run_is_reported_without_crashing(self):
        cases = (
            ("string", "1"),
            ("bool", True),
            ("list", [1]),
            ("object", {"run": 1}),
            ("null", None),
            ("float", 1.0),
        )
        for label, value in cases:
            with self.subTest(run=label):
                path, fix = self.fresh_fixture(f"origin-run-{label}.sqlite3")
                ids = fix.healthy()
                self.edit_origin(fix, ids["g1"], run=value)
                fix.conn.commit()
                code, found, report, output = self.run_json(path, "--include-provenance")
                self.assertEqual(code, 1, output)
                self.assertIn("provenance_inconsistent", found)
                self.assertIn("cut_origin run is not an integer", output)
                self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 5})

    def test_route_parent_anchor_is_checked_against_the_origin_reduction(self):
        # healthy(): c2 is cut from c1, and register() makes c2 inherit c1's
        # route_parent (L-goldbach-root). The check must follow that anchor,
        # not demand route_parent == the immediate parent c1.
        path, fix = self.fixture()
        fix.healthy()
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})
        # Every route points at the static root; without --gaps the root's
        # existence cannot be confirmed and must be reported as unverified,
        # not as a broken relation.
        self.assertEqual(report["provenance_unverified"], 6)
        self.assertIn("provenance_unverified", found)

    def test_gaps_catalogue_verifies_the_static_root_anchor(self):
        path, fix = self.fixture()
        fix.healthy()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root proposition"},
        ]}), encoding="utf-8")
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})
        self.assertEqual(report["provenance_unverified"], 0)
        self.assertNotIn("provenance_unverified", found)

    def test_route_parent_mismatch_is_reported(self):
        path, fix = self.fixture()
        ids = fix.healthy()
        # g1 is cut from c2; register() anchors it at c2's route_parent (root).
        g1 = ids["g1"]
        data = json.loads(fix.conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (g1,)).fetchone()[0])
        data["route_parent"] = "L-goldbach-other"
        fix.conn.execute("UPDATE cut_tasks SET descriptor=? WHERE id=?", (json.dumps(data), g1))
        fix.conn.commit()
        code, _, report, _ = self.run_json(path)
        self.assertEqual(code, 0)  # default mode reports counts only
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 5})
        code, found, _, output = self.run_json(path, "--include-provenance")
        self.assertEqual(code, 1)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("origin reduction parent", output)

    def test_origin_run_without_reduction_is_reported(self):
        path, fix = self.fixture()
        fix.healthy()
        task = fix.task("no reduction statement", origin_run=77)
        fix.opening(task)
        fix.lease(77, "L-goldbach-root")
        fix.conn.commit()
        code, found, _, output = self.run_json(path, "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("origin run has no reduction", output)

    def test_route_parent_pointing_to_a_missing_dynamic_task_is_reported(self):
        path, fix = self.fixture()
        fix.healthy()
        ghost = "L-goldbach-cut-" + "0" * 24
        task = fix.task("ghost route statement", origin_run=88, route_parent=ghost)
        fix.opening(task)
        fix.lease(88, "L-goldbach-root")
        fix.reduction(88, "L-goldbach-root")
        fix.conn.commit()
        code, found, _, output = self.run_json(path, "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("dynamic task that does not exist", output)

    def test_static_route_parent_inheritance_is_verified_with_gaps(self):
        # A cut of a static segment task inherits the segment's route_parent,
        # not the segment id; the check must mirror that inheritance.
        path, fix = self.fixture()
        ids = fix.healthy()
        task = fix.task("segment child statement", origin_run=90,
                        route_parent="L-goldbach-root")
        fix.opening(task)
        fix.lease(90, "L-goldbach-segment")
        fix.reduction(90, "L-goldbach-segment")
        fix.premise(90, 0, task)
        fix.premise(90, 1, ids["c1"])
        fix.conn.commit()
        gaps = self.dir / "gaps.json"
        gaps.write_text(json.dumps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root proposition"},
            {"id": "L-goldbach-segment", "route_parent": "L-goldbach-root",
             "statement": "segment proposition"},
        ]}), encoding="utf-8")
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 7, "complete": 7})
        self.assertEqual(report["provenance_unverified"], 0)
        self.assertNotIn("provenance_unverified", found)

    def route_fixture(self, route_parent):
        path, fix = self.fixture()
        task = fix.task("route target statement", origin_run=60, route_parent=route_parent)
        other = fix.task("route other statement", origin_run=60, origin_position=2,
                         route_parent=route_parent)
        fix.opening(task)
        fix.opening(other)
        fix.lease(60, "L-goldbach-segment")
        fix.reduction(60, "L-goldbach-segment")
        fix.premise(60, 0, task)
        fix.premise(60, 1, other)
        fix.conn.commit()
        return path, fix, task, other

    def test_static_route_parent_without_gaps_is_unverified(self):
        path, fix, task, other = self.route_fixture("L-goldbach-static-route")
        code, found, report, output = self.run_json(path)
        self.assertEqual(code, 0, output)
        self.assertFalse(report["static_catalogue_supplied"])
        self.assertGreaterEqual(report["provenance_unverified"], 1)
        self.assertNotIn("provenance_inconsistent", found)

    def test_static_route_parent_in_empty_object_catalogue_is_missing(self):
        path, fix, task, other = self.route_fixture("L-goldbach-static-route")
        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_gaps({})), "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("route_parent is absent from the static catalogue", output)

    def test_static_route_parent_in_empty_list_catalogue_is_missing(self):
        path, fix, task, other = self.route_fixture("L-goldbach-static-route")
        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_gaps({"gaps": []})), "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertTrue(report["static_catalogue_supplied"])
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("route_parent is absent from the static catalogue", output)

    def test_static_route_parent_absent_from_nonempty_catalogue_is_missing(self):
        path, fix, task, other = self.route_fixture("L-goldbach-static-route")
        gaps = self.write_gaps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root"},
            {"id": "L-goldbach-segment", "route_parent": "L-goldbach-static-route",
             "statement": "segment"},
        ]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps), "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("route_parent is absent from the static catalogue", output)
        self.assertEqual(report["provenance_complete"], {"tasks": 2, "complete": 0})

    def test_static_route_parent_present_in_catalogue_is_confirmed(self):
        path, fix, task, other = self.route_fixture("L-goldbach-static-route")
        gaps = self.write_gaps({"gaps": [
            {"id": "L-goldbach-root", "statement": "root"},
            {"id": "L-goldbach-segment", "route_parent": "L-goldbach-static-route",
             "statement": "segment"},
            {"id": "L-goldbach-static-route", "statement": "route target"},
        ]})
        code, found, report, output = self.run_json(path, "--gaps", str(gaps))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 2, "complete": 2})
        self.assertEqual(report["provenance_unverified"], 0)

    def test_published_sha_is_the_provenance_head(self):
        # record_published() may store the merge commit in published_sha while
        # keeping a previously registered head when another lease owns (pr, head).
        path, fix = self.fixture()
        ids = fix.healthy()
        published = "e" * 40
        fix.conn.execute("UPDATE goldbach_leases SET published_sha=? WHERE run_id=2", (published,))
        for key in ("g1", "g2"):
            data = json.loads(fix.conn.execute(
                "SELECT descriptor FROM cut_tasks WHERE id=?", (ids[key],)).fetchone()[0])
            data["cut_origin"]["head"] = published
            fix.conn.execute("UPDATE cut_tasks SET descriptor=? WHERE id=?", (json.dumps(data), ids[key]))
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_minimal_gaps()))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})

    def test_published_sha_does_not_mask_a_stale_origin_head(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.conn.execute("UPDATE goldbach_leases SET published_sha=? WHERE run_id=2", ("e" * 40,))
        fix.conn.commit()
        code, found, report, output = self.run_json(
            path, "--gaps", str(self.write_minimal_gaps()), "--include-provenance")
        self.assertEqual(code, 1, output)
        self.assertIn("provenance_inconsistent", found)
        self.assertIn("head disagrees with the lease", output)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 4})

    def test_old_schema_without_published_sha_remains_auditable(self):
        path, fix = self.fixture()
        fix.healthy()
        fix.conn.execute("ALTER TABLE goldbach_leases DROP COLUMN published_sha")
        fix.conn.commit()
        code, found, report, output = self.run_json(path, "--gaps", str(self.write_minimal_gaps()))
        self.assertEqual(code, 0, output)
        self.assertEqual(report["provenance_complete"], {"tasks": 6, "complete": 6})


class FailClosed(AuditCase):
    def test_missing_tables(self):
        path = self.dir / "empty.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE other (x INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path)])
        self.assertEqual(caught.exception.code, 2)

    def test_missing_columns(self):
        path = self.dir / "old.sqlite3"
        conn = sqlite3.connect(path)
        # drop the reductions.module column to simulate an unknown schema
        conn.executescript(SCHEMA.replace("parent TEXT NOT NULL, module TEXT NOT NULL,",
                                          "parent TEXT NOT NULL,"))
        conn.commit()
        conn.close()
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path)])
        self.assertEqual(caught.exception.code, 2)

    def test_not_a_database(self):
        path = self.dir / "garbage.sqlite3"
        path.write_bytes(b"this is not sqlite" * 100)
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(path)])
        self.assertEqual(caught.exception.code, 2)

    def test_missing_file(self):
        with self.assertRaises(tool.SystemExitWith) as caught:
            tool.main(["--db", str(self.dir / "nope.sqlite3")])
        self.assertEqual(caught.exception.code, 2)


class Scale(AuditCase):
    def test_large_graph_within_limits(self):
        path, fix = self.fixture("scale.sqlite3")
        tasks, openings, reductions_rows, premises, leases = [], [], [], [], []
        run = 0
        for chain in range(20):  # 20 chains of 8 live cuts, each with 3 children
            parent = f"L-goldbach-root-{chain}"
            for level in range(8):
                run += 1
                children = [f"scale {chain}-{level}-{slot}" for slot in range(3)]
                ids = [cut_id(statement) for statement in children]
                for slot, (statement, task_id) in enumerate(zip(children, ids), 1):
                    tasks.append((task_id, json.dumps(descriptor(statement, run, slot))))
                    openings.append((task_id, 1000))
                reductions_rows.append((run, parent, "Conjectures.Fixtures", "live", None))
                leases.append((run, parent))
                for slot, task_id in enumerate(ids):
                    premises.append((run, slot, task_id))
                parent = ids[0]
        fix.conn.executemany("INSERT INTO cut_tasks VALUES (?,?)", tasks)
        fix.conn.executemany("INSERT INTO goldbach_task_openings VALUES (?,?)", openings)
        fix.conn.executemany("INSERT INTO reductions VALUES (?,?,?,?,?)", reductions_rows)
        fix.conn.executemany("INSERT INTO cut_premises VALUES (?,?,?)", premises)
        fix.conn.executemany(LEASE_INSERT, [
            (f"tokhash-secret-{i}", gap, digest(gap), HANDLE, "192.0.2.7", 0, 1, 2, PR, HEAD_A, 0,
             i, 0, None, None, 1000 + i, "ACCEPTED", "cut", None, 0, "unknown", "unknown", "unknown",
             0, 1, 1, None, None, None, "diag-secret", None) for i, gap in leases])
        fix.conn.commit()

        started = time.monotonic()
        code, output = run_tool(path, "--json")
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, output)
        self.assertLess(elapsed, 60.0, f"audit took {elapsed:.1f}s")
        try:
            import resource
            peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            self.assertLess(peak_mb, 512, f"audit peaked at {peak_mb:.0f} MiB")
        except ImportError:
            pass  # ru_maxrss is unavailable on Windows; wall time is the enforced bound here
        _, _, report, _ = self.run_json(path)
        self.assertEqual(report["counts"]["cut_tasks"], 480)
        self.assertEqual(report["counts"]["live_depth"], 8)
        self.assertEqual(report["provenance_complete"], {"tasks": 480, "complete": 480})


if __name__ == "__main__":
    unittest.main()
