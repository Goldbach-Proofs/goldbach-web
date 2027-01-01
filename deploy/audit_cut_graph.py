#!/usr/bin/env python3
"""Read-only consistency audit for a desk's persisted cut graph.

Audits cut_tasks, reductions, cut_premises, assembled_proofs and the lease rows
they must agree with, entirely through a read-only SQLite connection
(file:...?mode=ro plus PRAGMA query_only). The tool never migrates, repairs or
writes anything, and it never reads auth material: token hashes, IP keys,
GitHub UIDs and private diagnostics are not part of any SELECT. Contributor
handles are not selected either. PR numbers and head SHAs are provenance
fields: they *are* selected in every mode so cut_origin consistency can be
checked, but only --include-provenance prints them.

Default output is sanitized: task IDs, run IDs, state/reason, child IDs, depth
and consistency alerts only. PR numbers, head SHAs and raw cut_origin JSON
require --include-provenance; even then no auth secret or handle is emitted.
On a live desk the database runs in WAL mode -- SQLite may create or rewrite
the -wal/-shm sidecars even through a read-only connection, so an audit
of a live WAL database is refused. Audit a copied snapshot (.db together with
-wal/-shm) or a plain-journal database instead.

Scope in `goldbach-web`: the production desk now runs on a three-file SQLite
layout (`reductions` -> `desk_reductions` with a `desk` column, plus a Postgres
control plane and fact graph). This tool audits a single-desk legacy SQLite
snapshot / exported desk database using the logical table names produced by
`deploy/web/desk/three_db.py`; it does not connect to Postgres or to a live
three-file core database directly. Fail-closed schema checks report missing
tables rather than guessing a mapping.

Exit codes: 0 no errors or warnings, 1 alerts were found, 2 the audit could not
be completed (missing file, missing tables/columns, unusable database). Unverified
references are reported explicitly but do not affect the exit code; they are
neither confirmed nor missing.

Usage:
    python -m deploy.audit_cut_graph --db desk.sqlite3 [--json] [--gaps gaps.json]
        [--include-provenance] [--output report.json] [--max-alerts N]
"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from deploy.reductions import GENERATED_ID, MAX_DEPTH, MAX_LIVE, digest, inactive_tasks, live_depths

STATES = {"live", "surplus", "refuted", "completed", "superseded"}
REASONS = {"cuts_closed", "cut_depth_limit", "cut_limit", "cut_inactive", "numeric_instance_series",
           "cyclic_cut", "duplicate_cut", "parent_removed", "premise_refuted", "settled"}
ASSEMBLY_MODULE = "Conjectures.Cuts.Assembly"
REQUIRED_TABLES = {
    "cut_tasks": ("id", "descriptor"),
    "reductions": ("run", "parent", "module", "state", "reason"),
    "cut_premises": ("run", "position", "child"),
    "assembled_proofs": ("gap", "run", "certificate"),
    # Only these lease columns are ever selected; token_hash, ip_key, github_uid
    # and private_diagnostic stay unread in every mode. head/pr are provenance:
    # always read for cut_origin consistency, printed only with
    # --include-provenance. published_sha is optional so pre-publication
    # snapshots keep working; when present it carries the merge commit that
    # record_published() may store instead of overwriting head.
    "goldbach_leases": ("run_id", "gap", "kind", "verdict", "head", "pr"),
    "goldbach_task_openings": ("gap", "opened_at"),
}
SEVERITY_ORDER = {"error": 0, "warning": 1, "unverified": 2, "info": 3}
UNVERIFIED_EXIT_CODES = False
LEASE_COLUMNS = ("run_id", "gap", "kind", "verdict", "head", "pr")
OPTIONAL_LEASE_COLUMNS = ("published_sha",)


class SystemExitWith(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


class Audit:
    def __init__(self, static, include_provenance, *, static_catalogue_supplied=False):
        self.static = static or {}
        # A supplied-but-empty catalogue is different from no catalogue at all:
        # the former can prove a static id is missing, the latter cannot.
        self.static_catalogue_supplied = bool(static_catalogue_supplied)
        self.static_statements = {entry.get("statement") for entry in self.static.values()
                                  if isinstance(entry, dict)}
        self.include_provenance = include_provenance
        self.max_alerts = 500
        self.alerts = []
        self.cut_ids = set()
        self.lease_columns = set()
        self.runs, self.premises, self.leases = {}, {}, {}
        self.verdicts = None
        self.provenance_total = 0
        self.provenance_complete = 0
        self.provenance_unverified = 0

    def alert(self, rule, severity, detail=None, **ids):
        record = {"rule": rule, "severity": severity}
        record.update({key: value for key, value in ids.items() if value is not None})
        if detail:
            record["detail"] = detail
        self.alerts.append(record)

    @property
    def errors(self):
        return sum(1 for a in self.alerts if a["severity"] == "error")

    @property
    def warnings(self):
        return sum(1 for a in self.alerts if a["severity"] == "warning")

    def reference(self, task_id):
        """Classify a task reference as confirmed, missing or unverified.

        A dynamic cut task is always in audited scope. Static catalogue ids are
        confirmed only when a supplied catalogue contains them; when a catalogue
        was supplied, an absent static id is missing (an empty catalogue means
        no static id exists), otherwise the id is unverified. Generated ids with
        no cut_tasks row are missing in every mode.
        """
        if task_id in self.cut_ids:
            return "confirmed"
        if GENERATED_ID.fullmatch(task_id):
            return "missing"
        if task_id in self.static:
            return "confirmed"
        if self.static_catalogue_supplied:
            return "missing"
        return "unverified"

    def known(self, task_id):
        return self.reference(task_id) == "confirmed"


def open_readonly(db_path):
    path = Path(db_path)
    if not path.is_file():
        raise SystemExitWith(2, f"not a file: {path}")
    wal_sidecar = Path(str(path) + "-wal")
    if wal_sidecar.exists() and wal_sidecar.stat().st_size > 0:
        raise SystemExitWith(2, "live WAL database detected: audit a copied snapshot "
                                "(.db together with -wal/-shm) instead")
    uri = "file:" + str(path.resolve()).replace("\\", "/") + "?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise SystemExitWith(2, f"cannot open {path} read-only: {exc}. "
                                "If the desk runs with WAL, audit a copied snapshot (.db with -wal/-shm).") from exc
    return conn


def table_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def check_schema(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = []
    for table, columns in REQUIRED_TABLES.items():
        if table not in tables:
            missing.append(table)
            continue
        present = table_columns(conn, table)
        absent = [column for column in columns if column not in present]
        if absent:
            raise SystemExitWith(2, f"table {table} is missing columns: {', '.join(absent)}")
    if missing:
        raise SystemExitWith(2, f"database is missing cut graph tables: {', '.join(missing)}")
    if "verdicts" not in tables:
        return False
    return {"run_id", "body"} <= table_columns(conn, "verdicts")


def load_gaps(path):
    if path is None:
        return {}
    if not path:
        raise SystemExitWith(2, "--gaps path must not be empty")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExitWith(2, f"--gaps file unreadable: {exc}") from exc
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        if "gaps" in data:
            entries = data["gaps"]
            if not isinstance(entries, list):
                raise SystemExitWith(2, '--gaps "gaps" must be a JSON list')
        else:
            entries = data
    else:
        raise SystemExitWith(2, '--gaps must be a JSON object keyed by task id, or {"gaps": [...]}')
    if isinstance(entries, list):
        catalogue = {}
        for gap in entries:
            if not isinstance(gap, dict) or not isinstance(gap.get("id"), str) or not gap["id"]:
                raise SystemExitWith(2, "--gaps entries must be objects with a non-empty string id")
            if "statement" in gap and not isinstance(gap["statement"], str):
                raise SystemExitWith(2, f"--gaps entry {gap['id']!r} has a non-string statement")
            if gap["id"] in catalogue:
                raise SystemExitWith(2, f"--gaps contains duplicate id {gap['id']!r}")
            catalogue[gap["id"]] = gap
        return catalogue
    if isinstance(entries, dict):
        for key, gap in entries.items():
            if not isinstance(key, str) or not key or not isinstance(gap, dict):
                raise SystemExitWith(2, "--gaps mappings must map task ids to objects")
            if "id" in gap and gap["id"] != key:
                raise SystemExitWith(2, f"--gaps entry id {gap['id']!r} does not match key {key!r}")
            if "statement" in gap and not isinstance(gap["statement"], str):
                raise SystemExitWith(2, f"--gaps entry {key!r} has a non-string statement")
        return entries
    raise SystemExitWith(2, '--gaps must be a JSON object keyed by task id, or {"gaps": [...]}')


def audit_states(audit, conn, counts):
    runs = {}
    for row in conn.execute("SELECT run, parent, state, reason FROM reductions"):
        runs[row["run"]] = {"parent": row["parent"], "state": row["state"], "reason": row["reason"]}
        counts["reductions"] += 1
        if row["state"] not in STATES:
            audit.alert("unknown_state", "error", f"state {row['state']!r} is written by no code path",
                        run=row["run"], parent=row["parent"])
        if row["reason"] is not None and row["reason"] not in REASONS:
            audit.alert("unknown_reason", "warning", f"reason {row['reason']!r} is unknown to this version",
                        run=row["run"], parent=row["parent"])
        # register() stores a reason only on rows that never adopted premises; settle()
        # flips live rows to refuted/superseded later, keeping both premises and reason NULL.
        if row["reason"] is not None:
            if row["state"] == "surplus":
                pass
            elif row["state"] == "refuted" and row["reason"] == "premise_refuted":
                pass  # rejected at registration, before any premise was written
            else:
                audit.alert("reason_state_mismatch", "error",
                            "only surplus rows carry a registration reason",
                            run=row["run"], parent=row["parent"], state=row["state"], reason=row["reason"])
        elif row["state"] == "surplus":
            audit.alert("reason_state_mismatch", "error", "surplus rows always carry a reason",
                        run=row["run"], parent=row["parent"])
    audit.runs = runs
    return runs


def audit_premises(audit, conn, counts):
    premises = {}
    for row in conn.execute("SELECT run, position, child FROM cut_premises ORDER BY run, position"):
        premises.setdefault(row["run"], []).append((row["position"], row["child"]))
        counts["cut_premises"] += 1
    audit.premises = premises

    for run, _items in premises.items():
        if run not in audit.runs:
            audit.alert("orphan_premises_run", "error", "premises reference a run with no reductions row", run=run)
    for run, row in audit.runs.items():
        items = premises.get(run, [])
        state, reason = row["state"], row["reason"]
        if state == "surplus":
            # register() returns before inserting premises for rejected attempts.
            if items:
                audit.alert("surplus_with_premises", "error",
                            "a rejected attempt must not reference children", run=run, parent=row["parent"])
            continue
        if state == "refuted" and reason == "premise_refuted":
            # register() writes this exact state/reason when a child was already
            # refuted *before adoption*: it writes reductions and returns before
            # cut_premises, so a clean row must have none. A later settle()
            # refutation leaves reason NULL and preserves the adopted premises.
            if items:
                audit.alert("refuted_registration_with_premises", "error",
                            "a registration-time premise_refuted rejection must not have premises",
                            run=run, parent=row["parent"])
            continue
        # validate_children admits exactly 2-4 premises per adopted run.
        if not 2 <= len(items) <= 4:
            audit.alert("premise_count", "error", "adopted cuts carry 2-4 premises",
                        run=run, parent=row["parent"], count=len(items))
        else:
            positions = [position for position, _ in items]
            # register() stores cut_premises with enumerate(tasks), so positions
            # run 0..N-1. cut_origin.position is separately 1-based.
            if any(type(position) is not int for position in positions):
                audit.alert("premise_position_type", "error", "premise positions must be integers",
                            run=run, parent=row["parent"])
            elif len(set(positions)) != len(positions):
                audit.alert("premise_positions", "error", "premise positions must be unique",
                            run=run, parent=row["parent"])
            elif positions != list(range(len(items))):
                audit.alert("premise_positions", "error", "positions must be contiguous from 0",
                            run=run, parent=row["parent"])
        for _, child in items:
            status = audit.reference(child)
            if status == "missing":
                audit.alert("premise_child_missing", "error",
                            "child is neither a cut task nor a known static task",
                            run=run, parent=row["parent"], child=child)
            elif status == "unverified":
                audit.alert("premise_child_unverified", "unverified",
                            "child cannot be confirmed without --gaps",
                            run=run, parent=row["parent"], child=child)

    referenced = {child for items in premises.values() for _, child in items}
    audit.referenced = referenced
    for task_id in sorted(audit.cut_ids - referenced):
        audit.alert("task_unreferenced", "warning", "cut task is not a premise of any run", task=task_id)


def audit_adoption(audit):
    """Per-parent duplicate detection, mirroring the duplicate_cut guard (live only)."""
    groups = {}
    for run, row in audit.runs.items():
        items = audit.premises.get(run)
        if items:
            groups.setdefault(row["parent"], []).append(
                (run, sorted(child for _, child in items), row["state"]))
    for parent, runs in groups.items():
        by_ids = {}
        for run, ids, state in runs:
            by_ids.setdefault(tuple(ids), []).append((run, state))
        for _ids, adopters in by_ids.items():
            if len(adopters) < 2:
                continue
            live = [run for run, state in adopters if state == "live"]
            runs_out = sorted(run for run, _ in adopters)
            if len(live) > 1:
                audit.alert("duplicate_childset_live", "error",
                            "duplicate_cut must have rejected the second attempt",
                            parent=parent, runs=runs_out)
            else:
                audit.alert("duplicate_childset_settled", "warning",
                            "the same child set was adopted under two runs (the guard only compares live)",
                            parent=parent, runs=runs_out)


def _historical_removal_only(audit, conn, parent):
    """True when every reductions row for this parent is a lawful parent_removed record."""
    rows = audit.runs_by_parent.get(parent, [])
    if not rows or parent in audit.referenced:
        return False
    if conn.execute("SELECT 1 FROM assembled_proofs WHERE gap=? LIMIT 1", (parent,)).fetchone():
        return False
    return all(row["state"] == "surplus" and row["reason"] == "parent_removed"
               and not audit.premises.get(run) for run, row in rows)


def audit_live_shape(audit, conn, counts):
    # Group reductions rows by parent in one pass so _historical_removal_only is
    # a table lookup instead of a full audit.runs rescan per unknown parent.
    audit.runs_by_parent = {}
    for run, row in audit.runs.items():
        audit.runs_by_parent.setdefault(row["parent"], []).append((run, row))

    edges = {}
    for parent, child in conn.execute(
            "SELECT r.parent, p.child FROM reductions r JOIN cut_premises p ON p.run=r.run WHERE r.state='live'"):
        edges.setdefault(parent, set()).add(child)
    counts["live_edges"] = sum(len(children) for children in edges.values())

    for cycle in find_cycle(edges):
        audit.alert("live_cycle", "error", "live cuts form a cycle; cyclic_cut must prevent this", cycle=cycle)

    incoming, outgoing = live_depths(conn)
    depth = max([*incoming.values(), *outgoing.values(), 0])
    counts["live_depth"] = depth
    if depth > MAX_DEPTH:
        audit.alert("depth_exceeded", "error", f"live chain longer than MAX_DEPTH={MAX_DEPTH}", depth=depth)

    for parent, live in conn.execute(
            "SELECT parent, count(*) FROM reductions WHERE state='live' GROUP BY parent HAVING count(*) > ?",
            (MAX_LIVE,)):
        audit.alert("live_count_exceeded", "error", f"more than MAX_LIVE={MAX_LIVE} live cuts per parent",
                    parent=parent, count=live)

    unreachable = inactive_tasks(conn)
    counts["inactive_tasks"] = len(unreachable)
    if unreachable:
        audit.alert("unreachable_dynamic", "info",
                    "cut tasks unreachable from any live root are inactive by design (claims_closed)")

    static_roots = unverified = unknown = 0
    for parent in {row[0] for row in conn.execute("SELECT parent FROM reductions")}:
        status = audit.reference(parent)
        if status == "confirmed":
            static_roots += 1
        elif status == "unverified":
            audit.alert("parent_unverified", "unverified",
                        "parent cannot be confirmed without --gaps", parent=parent)
            unverified += 1
        elif _historical_removal_only(audit, conn, parent):
            audit.alert("parent_removed_history", "info",
                        "parent was removed before its cut was registered; recorded as a historical removal",
                        parent=parent)
        else:
            audit.alert("parent_unknown", "error", "parent is neither a cut task nor a static gap",
                        parent=parent)
            unknown += 1
    counts["static_root_parents"] = static_roots
    counts["unknown_parents"] = unknown
    counts["unverified_parents"] = unverified


def find_cycle(edges):
    """Iterative DFS over live edges; yields each cycle as a node path."""
    color = {}
    for root in sorted(edges):
        if color.get(root):
            continue
        color[root] = 1
        path = [root]
        stack = [iter(sorted(edges[root]))]
        while stack:
            child = next(stack[-1], None)
            if child is None:
                stack.pop()
                color[path.pop()] = 2
            elif color.get(child) == 1:
                yield path[path.index(child):] + [child]
            elif not color.get(child):
                color[child] = 1
                path.append(child)
                stack.append(iter(sorted(edges[child])) if child in edges else iter(()))


def audit_identity(audit):
    by_statement = {}
    for task_id, body in audit.descriptors.items():
        if not isinstance(body, dict):
            continue
        statement = body.get("statement")
        if not isinstance(statement, str):
            audit.alert("descriptor_json", "error", "descriptor has no statement string", task=task_id)
            continue
        match = GENERATED_ID.fullmatch(task_id)
        if not match:
            audit.alert("id_format", "error", "task id does not match the generated pattern", task=task_id)
        elif digest(match.group(1) + "\n" + statement)[:24] != match.group(2):
            audit.alert("id_digest", "error", "id suffix does not bind sha256(slug, statement)", task=task_id)
        by_statement.setdefault(statement, []).append(task_id)
    for statement, ids in by_statement.items():
        if len(ids) > 1:
            # by_statement reuse (reductions.register) folds verbatim identical statements,
            # so two persisted tasks with the same text cannot come from a writer.
            audit.alert("duplicate_statement", "error", "identical statement text registered twice",
                        tasks=sorted(ids))
        elif statement in audit.static_statements:
            audit.alert("duplicate_statement", "error", "statement equals a static gap instead of reusing it",
                        tasks=ids)


def audit_openings(audit, conn):
    openings = dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"))
    for task_id in sorted(audit.cut_ids):
        if task_id not in openings:
            audit.alert("opening_missing", "warning", "cut task has no goldbach_task_openings row", task=task_id)


def audit_leases(audit, conn, counts):
    leases = {}
    columns = list(LEASE_COLUMNS)
    if "published_sha" in audit.lease_columns:
        columns.extend(OPTIONAL_LEASE_COLUMNS)
    for row in conn.execute(f"SELECT {', '.join(columns)} FROM goldbach_leases WHERE run_id IS NOT NULL"):
        leases[row["run_id"]] = dict(row)
        counts["leases"] += 1
    audit.leases = leases

    refuted_gaps = set()
    for _run, lease in leases.items():
        if lease["kind"] == "refute" and lease["verdict"] == "ACCEPTED":
            refuted_gaps.add(lease["gap"])
    audit.refuted_gaps = refuted_gaps

    for run, row in audit.runs.items():
        lease = leases.get(run)
        if lease is None:
            audit.alert("lease_missing", "error", "reductions row has no matching lease",
                        run=run, parent=row["parent"])
            continue
        if lease["kind"] != "cut":
            audit.alert("lease_kind_mismatch", "error", "cut registrations only follow kind='cut' leases",
                        run=run, parent=row["parent"])
        if lease["verdict"] != "ACCEPTED":
            audit.alert("lease_verdict_mismatch", "error", "registered cuts only follow ACCEPTED leases",
                        run=run, parent=row["parent"])
        if lease["gap"] != row["parent"]:
            audit.alert("lease_gap_mismatch", "error", "lease gap differs from the reductions parent",
                        run=run, parent=row["parent"])

    for run, items in audit.premises.items():
        if audit.runs.get(run, {}).get("state") != "live":
            continue
        refuted = sorted({child for _, child in items if child in refuted_gaps})
        if refuted:
            audit.alert("refuted_child_live", "error",
                        "settle() must move cuts with a verified refuted premise out of live",
                        run=run, children=refuted)


def audit_assemblies(audit, conn, counts):
    assemblies = {}
    for gap, run, body in conn.execute("SELECT gap, run, certificate FROM assembled_proofs"):
        assemblies[gap] = (run, body)
    counts["assembled_proofs"] = len(assemblies)
    verdict_proofs = load_verdict_proofs(conn) if audit.verdicts else {}

    for gap, (run, body) in assemblies.items():
        row = audit.runs.get(run)
        if row is None or row["parent"] != gap or row["state"] != "completed":
            audit.alert("assembly_mismatch", "error",
                        "assembled_proofs must match a completed reductions row for the same gap",
                        run=run, parent=gap)
        try:
            cert = json.loads(body)
            if not isinstance(cert, dict):
                raise ValueError
        except ValueError:
            audit.alert("assembly_certificate", "error", "certificate is not a JSON object", parent=gap, run=run)
            continue
        plan_hash, source, module = cert.get("plan_hash"), cert.get("source"), cert.get("module")
        if not isinstance(plan_hash, str) or not isinstance(source, str) or not isinstance(module, str):
            audit.alert("assembly_certificate", "error", "certificate lacks plan_hash/source/module",
                        parent=gap, run=run)
        else:
            if module != ASSEMBLY_MODULE + plan_hash[:24]:
                audit.alert("assembly_certificate", "error", "module is not derived from the plan hash",
                            parent=gap, run=run)
            rests_on = cert.get("manifest", {}).get("rests_on") if isinstance(cert.get("manifest"), dict) else None
            if not isinstance(rests_on, list) or not any(
                    isinstance(item, dict) and item.get("module") == module and item.get("sha256") == digest(source)
                    for item in rests_on):
                audit.alert("assembly_certificate", "error",
                            "manifest.rests_on must contain the assembly module with the source digest",
                            parent=gap, run=run)
        statement = (audit.descriptors.get(gap) or audit.static.get(gap) or {}).get("statement")
        if isinstance(statement, str) and cert.get("statement_sha256") != digest(statement):
            audit.alert("assembly_statement", "error", "statement_sha256 does not bind the parent statement",
                        parent=gap, run=run)
        proof = cert.get("proof")
        if not isinstance(proof, dict) or not isinstance(proof.get("premises"), list):
            audit.alert("assembly_certificate", "error", "certificate lacks proof.premises", parent=gap, run=run)
            continue
        for premise in proof["premises"]:
            if not isinstance(premise, dict) or not isinstance(premise.get("gap"), str):
                audit.alert("assembly_premise_gaps", "error", "premise entry lacks a gap", parent=gap, run=run)
                continue
            child = premise["gap"]
            status = audit.reference(child)
            if status == "missing":
                audit.alert("assembly_premise_gaps", "warning",
                            "assembled proof premise is not a known task", parent=gap, run=run, child=child)
            elif status == "unverified":
                audit.alert("assembly_premise_unverified", "unverified",
                            "assembled proof premise cannot be confirmed without --gaps",
                            parent=gap, run=run, child=child)
            if audit.verdicts and isinstance(premise.get("run"), int):
                verify_premise_proof(audit, premise, parent=gap, run=run, verdict_proofs=verdict_proofs)

    for run, row in audit.runs.items():
        if row["state"] == "completed" and assemblies.get(row["parent"], (None,))[0] != run:
            audit.alert("completed_without_assembly", "error",
                        "completed reductions need a matching assembled_proofs row",
                        run=run, parent=row["parent"])


def load_verdict_proofs(conn):
    """Map run_id -> (lemma_id, rests_on list) for ACCEPTED prove verdicts."""
    proofs = {}
    query = ("SELECT run_id, json_extract(CAST(body AS TEXT), '$.verdict'),"
             " json_extract(CAST(body AS TEXT), '$.kind'),"
             " json_extract(CAST(body AS TEXT), '$.lemma_id'),"
             " json_extract(CAST(body AS TEXT), '$.manifest.rests_on') FROM verdicts")
    for run, verdict, kind, lemma, rests in conn.execute(query):
        if verdict != "ACCEPTED" or (kind or "prove") != "prove":
            continue
        try:
            rests = json.loads(rests) if isinstance(rests, str) else rests
        except ValueError:
            rests = None
        proofs[run] = (lemma, rests)
    return proofs


def verify_premise_proof(audit, premise, *, parent, run, verdict_proofs):
    lemma, rests = verdict_proofs.get(premise["run"], (None, None))
    if lemma is None:
        audit.alert("assembly_premise_proof", "error", "premise run has no ACCEPTED prove verdict",
                    parent=parent, run=run, child=premise["gap"])
        return
    if lemma != premise["gap"]:
        audit.alert("assembly_premise_proof", "error", "premise verdict was recorded for another gap",
                    parent=parent, run=run, child=premise["gap"])
        return
    module, sha = premise.get("module"), premise.get("sha256")
    if isinstance(module, str) and isinstance(sha, str) and (
            not isinstance(rests, list) or not any(
                isinstance(item, dict) and item.get("module") == module and item.get("sha256") == sha
                for item in rests)):
        audit.alert("assembly_premise_proof", "error",
                    "premise module/sha256 missing from the verdict manifest",
                    parent=parent, run=run, child=premise["gap"])


def _route_anchor(audit, parent_id):
    """The route_parent a child of `parent_id` must carry, per reductions.register.

    register() stores ``parent.get("route_parent", parent["id"])`` on every new
    child, so the anchor is the parent's own route_parent when it has one, and
    the parent id otherwise. Returns (anchor, status) where status is the same
    confirmed/missing/unverified classification used for every task reference.
    """
    body = audit.descriptors.get(parent_id)
    if isinstance(body, dict):
        anchor = body.get("route_parent")
        return (anchor if isinstance(anchor, str) and anchor else parent_id), "confirmed"
    status = audit.reference(parent_id)
    if status == "confirmed":
        entry = audit.static.get(parent_id)
        if isinstance(entry, dict):
            anchor = entry.get("route_parent")
            return (anchor if isinstance(anchor, str) and anchor else parent_id), "confirmed"
        return None, "unverified"
    return None, status


def audit_provenance(audit):
    """cut_origin cross-checks. Default mode contributes only the count pairs."""
    for task_id, body in audit.descriptors.items():
        if not isinstance(body, dict):
            continue
        audit.provenance_total += 1
        origin = body.get("cut_origin")
        problems = []
        route_unverified = False
        if not isinstance(origin, dict) or not {"run", "pr", "head", "position", "contributor_wording"} <= set(origin):
            problems.append("cut_origin missing or malformed")
        else:
            origin_run = origin.get("run")
            position = origin.get("position")
            if type(origin_run) is not int:
                problems.append("cut_origin run is not an integer")
                lease = None
            else:
                lease = audit.leases.get(origin_run)
            if type(position) is not int:
                # bool subclasses int, so isinstance() would accept JSON true.
                problems.append("cut_origin position is not an integer")
            elif position <= 0:
                problems.append("cut_origin position must be a positive integer")
            elif type(origin_run) is int:
                items = audit.premises.get(origin_run, [])
                shifted = position - 1
                # register() writes cut_origin.position as 1-based and
                # cut_premises.position as 0-based; compare the shifted value.
                if not any(shifted == db_position and child == task_id
                           for db_position, child in items):
                    numeric = [db_position for db_position, _ in items
                               if type(db_position) is int]
                    if not numeric or shifted > max(numeric):
                        problems.append("cut_origin position is out of range for its run")
                    else:
                        problems.append("cut_origin run/position do not match cut_premises")
            if lease is None:
                problems.append("origin run has no lease")
            else:
                # record_published() stores the merge commit in published_sha and
                # may leave the registered head untouched when another accepted
                # lease already owns that (pr, head). The origin descriptor is
                # updated to the published commit, so compare against it first.
                expected_head = lease.get("published_sha") or lease["head"]
                if expected_head != origin.get("head"):
                    problems.append("head disagrees with the lease")
                if lease["pr"] != origin.get("pr"):
                    problems.append("pr disagrees with the lease")
            route = body.get("route_parent")
            if not isinstance(route, str) or not route:
                problems.append("route_parent missing or malformed")
            else:
                # The relation to verify is the one register() wrote: the origin
                # run's reduction parent contributes its own route_parent (or id)
                # as the anchor, not necessarily itself (nested cuts inherit).
                # Only a real int may key audit.runs; JSON arrays/objects are
                # unhashable and must have been rejected above.
                reduction = audit.runs.get(origin_run) if type(origin_run) is int else None
                if reduction is None:
                    problems.append("origin run has no reduction")
                else:
                    anchor, anchor_status = _route_anchor(audit, reduction["parent"])
                    if anchor_status == "confirmed" and anchor != route:
                        problems.append("route_parent disagrees with the route anchor of the origin reduction parent")
                    elif anchor_status == "missing":
                        problems.append("origin reduction parent is absent from the audited scope")
                    elif anchor_status == "unverified":
                        route_unverified = True
                # The target itself must resolve in the audited scope.
                target_status = audit.reference(route)
                if target_status == "missing":
                    if GENERATED_ID.fullmatch(route):
                        problems.append("route_parent names a dynamic task that does not exist")
                    else:
                        problems.append("route_parent is absent from the static catalogue")
                elif target_status == "unverified":
                    route_unverified = True
        if route_unverified:
            audit.provenance_unverified += 1
        complete = not problems
        audit.provenance_complete += complete
        if problems and audit.include_provenance:
            fields = origin if isinstance(origin, dict) else {}
            audit.alert("provenance_inconsistent", "warning", "; ".join(problems), task=task_id,
                        run=fields.get("run"), pr=fields.get("pr"), head=fields.get("head"),
                        position=fields.get("position"),
                        contributor_wording=fields.get("contributor_wording"))
    if audit.provenance_unverified:
        audit.alert("provenance_unverified", "info",
                    f"{audit.provenance_unverified} tasks have route_parent relations that need "
                    "--gaps to verify (reported, never rewritten)")
    if audit.provenance_total and audit.provenance_complete < audit.provenance_total:
        audit.alert("provenance_shape", "warning" if audit.include_provenance else "info",
                    f"{audit.provenance_total - audit.provenance_complete} tasks have incomplete cut_origin "
                    "provenance (reported, never rewritten)")


def render_text(audit, db_name, counts):
    lines = [f"cut graph audit: {db_name}",
             "mode: read-only (mode=ro, query_only)  provenance: "
             + ("shown" if audit.include_provenance else "hidden"),
             "catalogue: " + ("supplied" if audit.static_catalogue_supplied else "absent")
             + f" ({len(audit.static)} entries)",
             f"tables: {counts['cut_tasks']} cut_tasks, {counts['reductions']} reductions, "
             f"{counts['cut_premises']} cut_premises, {counts['assembled_proofs']} assembled_proofs, "
             f"{counts['leases']} leases",
             f"live graph: {counts['live_edges']} edges, depth {counts['live_depth']}, "
             f"{counts['inactive_tasks']} inactive tasks, {counts['static_root_parents']} static roots"]
    if audit.provenance_total:
        line = f"provenance_complete: {audit.provenance_complete}/{audit.provenance_total} tasks"
        if audit.provenance_unverified:
            line += f" (route_parent unverified for {audit.provenance_unverified}: pass --gaps)"
        lines.append(line)
    errors, warnings = audit.errors, audit.warnings
    verified = sum(1 for a in audit.alerts if a["severity"] == "unverified")
    infos = len(audit.alerts) - errors - warnings - verified
    if not audit.alerts:
        lines.append("alerts: none")
    else:
        lines.append(f"alerts: {len(audit.alerts)} ({errors} errors, {warnings} warnings, "
                     f"{verified} unverified, {infos} info)")
        for alert in audit.alerts[:audit.max_alerts]:
            ids = " ".join(f"{key}={json.dumps(value)}" for key, value in alert.items()
                           if key not in {"rule", "severity"} and value is not None)
            lines.append(f"[{alert['severity']}] {alert['rule']} {ids}".rstrip())
        if len(audit.alerts) > audit.max_alerts:
            lines.append(f"... {len(audit.alerts) - audit.max_alerts} more alerts suppressed (--max-alerts)")
    return "\n".join(lines)


def render_json(audit, db_name, counts):
    hidden = set() if audit.include_provenance else {"pr", "head"}
    alerts = [{key: value for key, value in alert.items() if key not in hidden}
              for alert in audit.alerts[:audit.max_alerts]]
    return json.dumps({
        "db": db_name, "read_only": True, "provenance_hidden": not audit.include_provenance,
        "static_catalogue_supplied": audit.static_catalogue_supplied,
        "status": "alerts" if audit.errors or audit.warnings else (
            "unverified" if any(a["severity"] == "unverified" for a in audit.alerts) else "ok"),
        "counts": counts,
        "provenance_complete": {"tasks": audit.provenance_total, "complete": audit.provenance_complete},
        "provenance_unverified": audit.provenance_unverified,
        "alerts": alerts,
        "alert_counts": {"errors": audit.errors, "warnings": audit.warnings,
                         "unverified": sum(1 for a in audit.alerts if a["severity"] == "unverified"),
                         "info": len(audit.alerts) - audit.errors - audit.warnings
                                 - sum(1 for a in audit.alerts if a["severity"] == "unverified")},
    }, indent=2, sort_keys=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only audit of a desk's persisted cut graph.")
    parser.add_argument("--db", required=True, help="path to the desk SQLite file (opened read-only)")
    parser.add_argument("--gaps", help="optional static catalogue JSON for cross-checking roots and children; "
                                     "an empty supplied catalogue means no static id exists")
    parser.add_argument("--json", action="store_true", help="machine-readable report on stdout")
    parser.add_argument("--include-provenance", action="store_true",
                        help="show pr/head provenance; handles and auth material are never read either way")
    parser.add_argument("--output", help="write the report to this explicit path (outside the repository)")
    parser.add_argument("--max-alerts", type=int, default=500, help="maximum alerts printed (default 500)")
    args = parser.parse_args(argv)

    audit = Audit(load_gaps(args.gaps), args.include_provenance,
                  static_catalogue_supplied=args.gaps is not None)
    audit.max_alerts = args.max_alerts
    counts = {"cut_tasks": 0, "reductions": 0, "cut_premises": 0, "assembled_proofs": 0, "leases": 0,
              "live_edges": 0, "live_depth": 0, "inactive_tasks": 0,
              "static_root_parents": 0, "unknown_parents": 0, "unverified_parents": 0}

    repo_root = Path(__file__).resolve().parents[1]
    if args.output:
        target, db_path = Path(args.output).resolve(), Path(args.db).resolve()
        if target == db_path or target.parent == db_path.parent and target.name in {
                db_path.name + "-wal", db_path.name + "-shm"}:
            raise SystemExitWith(2, "--output must not overwrite the database or its sidecars")
        if repo_root == target or repo_root in target.parents:
            raise SystemExitWith(2, f"--output must stay outside the repository ({repo_root})")

    conn = open_readonly(args.db)
    try:
        audit.verdicts = check_schema(conn)
        audit.lease_columns = table_columns(conn, "goldbach_leases")
        if not audit.verdicts:
            audit.alert("verdicts_absent", "info", "verdicts table unavailable; premise proof cross-checks skipped")
        with conn:
            audit_graph(audit, conn, counts)
    except sqlite3.Error as exc:
        raise SystemExitWith(2, f"database error while auditing: {exc}") from exc
    finally:
        conn.close()

    audit.alerts.sort(key=lambda a: (SEVERITY_ORDER[a["severity"]], a["rule"]))
    db_name = Path(args.db).name
    report = render_json(audit, db_name, counts) if args.json else render_text(audit, db_name, counts)
    if args.output:
        Path(args.output).write_text(report + "\n", encoding="utf-8")
    else:
        sys.stdout.write(report + "\n")
    return 1 if audit.errors or audit.warnings or (
        UNVERIFIED_EXIT_CODES and any(a["severity"] == "unverified" for a in audit.alerts)) else 0


def audit_graph(audit, conn, counts):
    audit.descriptors = {}
    for task_id, body in conn.execute("SELECT id, descriptor FROM cut_tasks"):
        audit.cut_ids.add(task_id)
        counts["cut_tasks"] += 1
        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            audit.descriptors[task_id] = None
            audit.alert("descriptor_json", "error", "descriptor is not valid JSON", task=task_id)
        else:
            if isinstance(data, dict):
                audit.descriptors[task_id] = data
            else:
                # Keep the partial-audit policy: a non-object descriptor is a
                # malformed task, not an audit-wide failure, and downstream
                # checks must not receive a list/scalar as a mapping.
                audit.descriptors[task_id] = None
                audit.alert("descriptor_json", "error", "descriptor is not a JSON object", task=task_id)
    audit_states(audit, conn, counts)
    audit_premises(audit, conn, counts)
    audit_adoption(audit)
    audit_live_shape(audit, conn, counts)
    audit_identity(audit)
    audit_openings(audit, conn)
    audit_leases(audit, conn, counts)
    audit_assemblies(audit, conn, counts)
    audit_provenance(audit)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExitWith as exc:
        print(f"audit_cut_graph: {exc.message}", file=sys.stderr)
        sys.exit(exc.code)
