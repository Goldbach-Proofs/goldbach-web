"""Input manifest: a batch of statements grouped by parent task.

A manifest names the statements an advisory check should consider; it never
comes from this tool's own judgment. For cut premises the natural source is a
maintainer's desk/database dump assembled into this shape (see
docs/advisory-eq.md, "Feeding real cuts"). Statements are untrusted text and
are validated only for safe embedding (single-line, no command keywords; see
lean_probe.py); Lean probes on a manifest require the OS sandbox
(sandbox.py), never just these text checks.

Schema "advisory-eq/manifest@1":
{
  "schema": "advisory-eq/manifest@1",
  "parents": [
    {
      "parent_task_id": "L-...",            # required, printable [A-Za-z0-9._-]
      "statement": "P",                     # optional, enables premise-vs-parent pairs
      "ancestors": [                        # optional, enables premise-vs-ancestor pairs
        {"task_id": "L-...", "statement": "A"}
      ],
      "candidates": [                       # required, >= 1; the cut premises to review
        {"task_id": "L-...", "statement": "C1"}
      ],
      "production_runs": [                  # optional, restated verbatim; never recomputed
        {"run_id": 123, "state": "surplus", "reason": "duplicate_cut",
         "premise_task_ids": ["L-...", "L-..."]}
      ]
    }
  ]
}

`production_runs` is how a desk dump can carry production's *own* recorded cut
outcomes into the report (for example `reason: duplicate_cut`). The tool does
not recompute or approximate those decisions: the register() logic stays the
only authority, and these records are rendered in a separate, clearly
non-Lean report section. Omitting the field means "no production data",
never "no duplicate".
"""

import json
import re

from . import MANIFEST_SCHEMA

_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
# Production ledger labels (state/reason) are short machine strings; never
# free text, never contributor data.
_LABEL_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
MAX_STATEMENT_LENGTH = 2000  # mirrors register()/validate_children
MAX_PRODUCTION_RUNS = 50


class ManifestError(ValueError):
    """The manifest is malformed; nothing was checked."""


def _validate_statement(text, where):
    if not isinstance(text, str):
        raise ManifestError(f"{where}: statement must be a string")
    if not text.strip():
        raise ManifestError(f"{where}: statement must not be empty")
    if len(text) > MAX_STATEMENT_LENGTH:
        raise ManifestError(f"{where}: statement longer than {MAX_STATEMENT_LENGTH} chars")


def _validate_id(value, where):
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ManifestError(f"{where}: bad task id {value!r}")
    return value


def _validate_entry(entry, where):
    if not isinstance(entry, dict):
        raise ManifestError(f"{where}: entry must be an object")
    return entry


def _validate_production_runs(group, where):
    """Optional verbatim production records; validated, never interpreted.

    The advisory tool must not re-derive production's duplicate_cut decision,
    so this validator deliberately accepts only the record shape it will
    restate: a run id plus production's own machine labels and premise task
    ids. Any free-form or contributor text is rejected.
    """
    runs = group.get("production_runs")
    if runs is None:
        return
    if not isinstance(runs, list):
        raise ManifestError(f"{where}.production_runs must be a list")
    if len(runs) > MAX_PRODUCTION_RUNS:
        raise ManifestError(
            f"{where}.production_runs has more than {MAX_PRODUCTION_RUNS} entries")
    for pos, run in enumerate(runs, 1):
        rwhere = f"{where}.production_runs[{pos - 1}]"
        _validate_entry(run, rwhere)
        run_id = run.get("run_id")
        if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id < 0:
            raise ManifestError(f"{rwhere}.run_id must be a non-negative integer")
        for key in ("state", "reason"):
            value = run.get(key)
            if value is not None and (not isinstance(value, str)
                                      or not _LABEL_RE.match(value)):
                raise ManifestError(f"{rwhere}.{key} must be a short machine label")
        ids = run.get("premise_task_ids")
        if ids is not None:
            if not isinstance(ids, list):
                raise ManifestError(f"{rwhere}.premise_task_ids must be a list")
            if len(ids) > 8:
                raise ManifestError(f"{rwhere}.premise_task_ids has too many ids")
            for idpos, task_id in enumerate(ids, 1):
                _validate_id(task_id, f"{rwhere}.premise_task_ids[{idpos - 1}]")


def _validate_grouping(group, where):
    imports = group.get("imports", [])
    if not isinstance(imports, list) or any(not isinstance(m, str) for m in imports):
        raise ManifestError(f"{where}: imports must be a list of module name strings")
    if any(not re.match(r"\A[A-Z][A-Za-z0-9_.]*\Z", m) for m in imports):
        raise ManifestError(f"{where}: imports entries must be Lean module names")
    probe = group.get("probe")
    if probe is not None:
        if not isinstance(probe, dict):
            raise ManifestError(f"{where}: probe must be an object")
        bounds = {"timeout_seconds": (1, 600), "max_heartbeats": (100, 10_000_000),
                  "max_rec_depth": (32, 10_000)}
        for key, (low, high) in bounds.items():
            if key in probe:
                value = probe[key]
                if not isinstance(value, int) or isinstance(value, bool) \
                        or not low <= value <= high:
                    raise ManifestError(
                        f"{where}.probe.{key} must be an int in [{low}, {high}]")
    explicit = group.get("explicit_pairs")
    if explicit is not None:
        if not isinstance(explicit, list):
            raise ManifestError(f"{where}: explicit_pairs must be a list")
        for epos, entry in enumerate(explicit, 1):
            ewhere = f"{where}.explicit_pairs[{epos - 1}]"
            if isinstance(entry, list):
                entry = {"pair": entry}
            if not isinstance(entry, dict) or not isinstance(entry.get("pair"), list) \
                    or len(entry["pair"]) != 2 \
                    or any(not isinstance(v, str) for v in entry["pair"]):
                raise ManifestError(f"{ewhere}: pair must be [task_id, task_id]")
            proof = entry.get("iff_proof")
            if proof is not None and (not isinstance(proof, str) or not proof.strip()):
                raise ManifestError(f"{ewhere}: iff_proof must be a non-empty string")


def load_manifest(path):
    """Load and validate a manifest file. Returns the parsed document."""
    with open(path, "r", encoding="utf-8") as handle:
        try:
            doc = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"{path}: not valid JSON: {exc}") from None
    return parse_manifest(doc, source=str(path))


def parse_manifest(doc, source="<manifest>"):
    """Validate an already-parsed manifest document."""
    if not isinstance(doc, dict):
        raise ManifestError(f"{source}: top level must be an object")
    if doc.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"{source}: schema must be {MANIFEST_SCHEMA!r}")
    parents = doc.get("parents")
    if not isinstance(parents, list) or not parents:
        raise ManifestError(f"{source}: parents must be a non-empty list")
    seen_ids = set()
    for pos, parent in enumerate(parents, 1):
        where = f"{source}: parents[{pos - 1}]"
        _validate_entry(parent, where)
        pid = _validate_id(parent.get("parent_task_id"), f"{where}.parent_task_id")
        if pid in seen_ids:
            raise ManifestError(f"{where}: duplicate parent_task_id {pid!r}")
        seen_ids.add(pid)
        candidates = parent.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ManifestError(f"{where}: candidates must be a non-empty list")
        seen_children = set()
        for cpos, cand in enumerate(candidates, 1):
            cwhere = f"{where}.candidates[{cpos - 1}]"
            _validate_entry(cand, cwhere)
            cid = _validate_id(cand.get("task_id"), f"{cwhere}.task_id")
            if cid in seen_children:
                raise ManifestError(f"{cwhere}: duplicate task_id {cid!r} within parent")
            seen_children.add(cid)
            _validate_statement(cand.get("statement"), f"{cwhere}.statement")
        for key in ("statement", "ancestors"):
            if key in parent and parent[key] is not None:
                if key == "statement":
                    _validate_statement(parent[key], f"{where}.{key}")
                else:
                    if not isinstance(parent[key], list):
                        raise ManifestError(f"{where}.ancestors must be a list")
                    for apos, anc in enumerate(parent[key], 1):
                        awhere = f"{where}.ancestors[{apos - 1}]"
                        _validate_entry(anc, awhere)
                        _validate_id(anc.get("task_id"), f"{awhere}.task_id")
                        _validate_statement(anc.get("statement"), f"{awhere}.statement")
        _validate_grouping(parent, where)
        _validate_production_runs(parent, where)
    return doc


def iter_statements(doc):
    """Yield (item_id, statement) for every statement in the manifest."""
    for parent in doc["parents"]:
        pid = parent["parent_task_id"]
        if parent.get("statement"):
            yield pid, parent["statement"]
        for anc in parent.get("ancestors") or []:
            yield anc["task_id"], anc["statement"]
        for cand in parent["candidates"]:
            yield cand["task_id"], cand["statement"]


def iter_production_runs(doc):
    """Yield (parent_task_id, production run record) pairs verbatim."""
    for parent in doc["parents"]:
        for run in parent.get("production_runs") or []:
            yield parent["parent_task_id"], run


def load_fixture_manifest():
    """The built-in fixture matrix as a manifest document (see fixtures/)."""
    from pathlib import Path

    fixture_path = Path(__file__).parent / "fixtures" / "fixtures.json"
    with open(fixture_path, "r", encoding="utf-8") as handle:
        doc = json.load(handle)
    return parse_manifest(doc, source=str(fixture_path)), doc


def fixture_expectations(doc):
    """Extract {case: {level, reason, pairs}} from the fixture document.

    A case may state a single `expect_level` (any row under the case parent
    matches) or explicit `expect_pairs`, which pins one expectation to each
    unordered task-id pair -- needed when a case deliberately mixes outcomes
    (e.g. an exact duplicate and a scope-changing pair under one parent).
    """
    out = {}
    for fixture in doc.get("fixtures", []):
        case = fixture["case"]
        entry = {"level": fixture.get("expect_level"),
                 "reason": fixture.get("expect_reason"),
                 "pairs": []}
        for pos, want in enumerate(fixture.get("expect_pairs") or [], 1):
            if not isinstance(want, dict):
                raise ManifestError(
                    f"fixtures[{case}].expect_pairs[{pos - 1}] must be an object")
            ids = want.get("ids")
            if not isinstance(ids, list) or len(ids) != 2 \
                    or any(not isinstance(v, str) for v in ids):
                raise ManifestError(
                    f"fixtures[{case}].expect_pairs[{pos - 1}].ids must be [id, id]")
            level = want.get("level")
            if not isinstance(level, str) or not level:
                raise ManifestError(
                    f"fixtures[{case}].expect_pairs[{pos - 1}].level is required")
            entry["pairs"].append({"ids": ids, "level": level,
                                   "reason": want.get("reason")})
        if entry["level"] or entry["pairs"]:
            out[case] = entry
    return out
