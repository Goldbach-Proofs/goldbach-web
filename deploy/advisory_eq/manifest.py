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

Optional binding fields (verified by the loader, never inferred):

- `statement_sha256` on a parent / candidate / ancestor entry must equal the
  sha256 of that entry's `statement` over its original UTF-8 bytes -- no
  normalization, no trimming. A wrong or malformed digest is a load error.
- `snapshot_sha256` at the top level is the maintainer's declared digest of
  the upstream dump this manifest was assembled from. The loader checks its
  format and reports it as UNVERIFIED in provenance: this tool never fetches,
  opens, or verifies the snapshot (or any other path named in the manifest).

Id binding is manifest-global: one task id names exactly one statement text
across all parents and roles, because run_check indexes statements by id --
two bindings for one id used to collapse to last-write-wins. Repeated
references to the same id and text stay allowed (context grouping is the
hint layer's job). Within one parent, unknown `probe` keys and
`explicit_pairs` referencing ids this parent does not carry statements for
are load errors, not report echoes.
"""

import hashlib
import json
import re
from pathlib import Path

from . import MANIFEST_SCHEMA

_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
# Production ledger labels (state/reason) are short machine strings; never
# free text, never contributor data.
_LABEL_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
# Supplied digests are lowercase hex sha256 -- no pretty-printed or
# uppercase-hash manifests silently becoming "some other encoding".
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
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


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_optional_digest(entry, key, where):
    """A supplied digest must be lowercase hex sha256; returns it or None."""
    value = entry.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        raise ManifestError(f"{where}.{key} must be a 64-char lowercase hex sha256")
    return value


def _verify_statement_digest(entry, statement, where, counter):
    """If the entry declares statement_sha256, it must bind the exact bytes.

    The comparison is over the statement's original UTF-8 encoding: neither
    whitespace nor the fingerprint normalizer gets a vote here. `counter` is
    the provenance stats dict, incremented so reports can say how much of the
    manifest was hash-confirmed rather than silently trusting the text.
    """
    declared = _check_optional_digest(entry, "statement_sha256", where)
    if declared is None:
        counter["statement_sha256_missing"] += 1
        return
    if declared != _digest(statement):
        raise ManifestError(
            f"{where}.statement_sha256 does not match the statement's "
            f"original UTF-8 bytes")
    counter["statement_sha256_verified"] += 1


def _bind_statement(bindings, task_id, text, where):
    """One id must map to one statement text across the whole manifest.

    run_check builds a by_id dict over iter_statements() output; without this
    check two parents (or a parent statement and a same-named candidate) could
    bind one id to two texts and the last write would silently win. Repeated
    bindings of the same text stay allowed.
    """
    previous = bindings.get(task_id)
    if previous is None:
        bindings[task_id] = text
    elif previous != text:
        raise ManifestError(
            f"{where}: task id {task_id!r} is bound to a different statement "
            f"elsewhere in the manifest (one id must name one statement)")


def _no_duplicate_keys(pairs):
    """json object_pairs_hook: duplicate keys are an error, not last-write-wins.

    A manifest with `{"statement": "A", "statement": "B"}` parses to one value
    under stock json.load; whichever survives changes the check outcome with
    no trace in the document. The manifest is an evidence input, so ambiguity
    is rejected at the parse boundary.
    """
    seen = set()
    for key, _value in pairs:
        if key in seen:
            raise ManifestError(f"duplicate JSON key {key!r} in one object")
        seen.add(key)
    return dict(pairs)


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


def _validate_grouping(group, where, local_ids):
    imports = group.get("imports", [])
    if not isinstance(imports, list) or any(not isinstance(m, str) for m in imports):
        raise ManifestError(f"{where}: imports must be a list of module name strings")
    if any(not re.match(r"\A[A-Z][A-Za-z0-9_.]*\Z", m) for m in imports):
        raise ManifestError(f"{where}: imports entries must be Lean module names")
    probe = group.get("probe")
    if probe is not None:
        if not isinstance(probe, dict):
            raise ManifestError(f"{where}: probe must be an object")
        # Only the keys run_check actually interprets are allowed: an unknown
        # key rides through into report rows verbatim as probe_config and must
        # not become an unvalidated channel from the manifest into the report.
        unknown = sorted(k for k in probe
                         if k not in ("timeout_seconds", "max_heartbeats",
                                      "max_rec_depth"))
        if unknown:
            raise ManifestError(
                f"{where}.probe has unknown key(s): {', '.join(repr(k) for k in unknown)}")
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
            # Every reference must resolve to a statement this parent carries.
            # collect_lean_pairs looks pair ids up inside one parent only, so a
            # ghost or cross-parent id is a dangling reference here -- caught
            # at load time, not deep inside the probe pipeline.
            for task_id in entry["pair"]:
                if task_id not in local_ids:
                    raise ManifestError(
                        f"{ewhere}: references task id {task_id!r} that this "
                        f"parent does not carry a statement for")
            proof = entry.get("iff_proof")
            if proof is not None and (not isinstance(proof, str) or not proof.strip()):
                raise ManifestError(f"{ewhere}: iff_proof must be a non-empty string")


def _read_manifest_bytes(path):
    """Read a manifest exactly once; return the raw bytes and decoded text.

    The bytes are hashed as-read (never re-serialized), so the recorded
    manifest_sha256 identifies this input document even where it is
    whitespace/encoding significant.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise ManifestError(f"{path}: cannot read manifest: {exc}") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError(f"{path}: manifest is not valid UTF-8: {exc}") from None
    return raw, text


def _parse_manifest_json(text, source):
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except ManifestError as exc:
        raise ManifestError(f"{source}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{source}: not valid JSON: {exc}") from None


def _provenance(raw, doc, stats):
    """Provenance record for one manifest read.

    manifest_sha256 covers the raw bytes exactly as read (once); the
    statement counters come from parse_manifest's stats; a declared
    snapshot_sha256 is reported UNVERIFIED -- this tool never fetches,
    opens, or compares anything the manifest merely names.
    """
    snapshot = doc.get("snapshot_sha256")
    provenance = {
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "statements": stats["statements"],
        "statement_sha256_verified": stats["statement_sha256_verified"],
        "statement_sha256_missing": stats["statement_sha256_missing"],
        "snapshot_sha256": snapshot,
        "snapshot_verification": "unverified" if snapshot else "absent",
    }
    if snapshot:
        provenance["snapshot_note"] = (
            "snapshot_sha256 is declared by the manifest as the digest of its "
            "upstream source dump; this tool never fetched, opened, or compared "
            "that snapshot -- the digest is recorded as supplied, unverified")
    return provenance


def load_manifest_with_provenance(path):
    """Load and validate a manifest; return (doc, provenance).

    Provenance records what the loader actually looked at: the sha256 of the
    manifest bytes as read (once), statement-hash coverage counts, and the
    declared snapshot digest -- marked unverified, because the snapshot itself
    is never touched. No path from inside the manifest is ever opened.
    """
    raw, text = _read_manifest_bytes(path)
    source = str(path)
    doc = _parse_manifest_json(text, source)
    stats = {"statements": 0, "statement_sha256_verified": 0,
             "statement_sha256_missing": 0}
    parse_manifest(doc, source=source, stats=stats)
    return doc, _provenance(raw, doc, stats)


def load_manifest(path):
    """Load and validate a manifest file. Returns the parsed document.

    Schema @1 entry point; unchanged shape for callers that do not need
    provenance. Use load_manifest_with_provenance() when a report must state
    which input bytes were checked against which digests.
    """
    doc, _prov = load_manifest_with_provenance(path)
    return doc


def parse_manifest(doc, source="<manifest>", stats=None):
    """Validate an already-parsed manifest document.

    `stats` (optional) receives statement-hash coverage counters so the
    provenance wrappers can report how much of the manifest is digest-bound
    without a second pass over the document.
    """
    if stats is None:
        stats = {"statements": 0, "statement_sha256_verified": 0,
                 "statement_sha256_missing": 0}
    if not isinstance(doc, dict):
        raise ManifestError(f"{source}: top level must be an object")
    if doc.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"{source}: schema must be {MANIFEST_SCHEMA!r}")
    # A declared upstream-snapshot digest is metadata this tool cannot act on:
    # it is format-checked here and labelled unverified in provenance. No
    # snapshot file is opened, downloaded, or compared -- only the manifest.
    snapshot = doc.get("snapshot_sha256")
    if snapshot is not None and (not isinstance(snapshot, str)
                                 or not _SHA256_RE.match(snapshot)):
        raise ManifestError(f"{source}: snapshot_sha256 must be a 64-char "
                            "lowercase hex sha256")
    parents = doc.get("parents")
    if not isinstance(parents, list) or not parents:
        raise ManifestError(f"{source}: parents must be a non-empty list")
    seen_ids = set()
    bindings = {}  # manifest-global task id -> statement text (one id, one text)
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
        seen_children = {}  # within-parent candidate id -> statement text
        local_ids = set()  # ids whose statement text this parent carries
        if parent.get("statement"):
            local_ids.add(pid)
        for cpos, cand in enumerate(candidates, 1):
            cwhere = f"{where}.candidates[{cpos - 1}]"
            _validate_entry(cand, cwhere)
            cid = _validate_id(cand.get("task_id"), f"{cwhere}.task_id")
            stmt = cand.get("statement")
            _validate_statement(stmt, f"{cwhere}.statement")
            # Re-listing the same candidate with the same text is allowed (a
            # desk dump may reference one premise from several cut rows);
            # re-listing it with different text is the collision run_check's
            # by_id dict used to swallow.
            if cid in seen_children and seen_children[cid] != stmt:
                raise ManifestError(
                    f"{cwhere}: duplicate task_id {cid!r} within parent bound "
                    f"to a different statement")
            seen_children[cid] = stmt
            stats["statements"] += 1
            _verify_statement_digest(cand, stmt, cwhere, stats)
            _bind_statement(bindings, cid, stmt, cwhere)
            local_ids.add(cid)
        for key in ("statement", "ancestors"):
            if key in parent and parent[key] is not None:
                if key == "statement":
                    _validate_statement(parent[key], f"{where}.{key}")
                    stats["statements"] += 1
                    _verify_statement_digest(parent, parent[key], where, stats)
                    _bind_statement(bindings, pid, parent[key], f"{where}.statement")
                else:
                    if not isinstance(parent[key], list):
                        raise ManifestError(f"{where}.ancestors must be a list")
                    for apos, anc in enumerate(parent[key], 1):
                        awhere = f"{where}.ancestors[{apos - 1}]"
                        _validate_entry(anc, awhere)
                        _validate_id(anc.get("task_id"), f"{awhere}.task_id")
                        stmt = anc.get("statement")
                        _validate_statement(stmt, f"{awhere}.statement")
                        stats["statements"] += 1
                        _verify_statement_digest(anc, stmt, awhere, stats)
                        _bind_statement(bindings, anc["task_id"], stmt, awhere)
                        local_ids.add(anc["task_id"])
        # A parent entry may carry statement_sha256 only alongside a statement;
        # an orphan digest would verify nothing while claiming to. An explicit
        # null counts as absent (same convention as optional run labels).
        if parent.get("statement_sha256") is not None \
                and parent.get("statement") is None:
            raise ManifestError(f"{where}.statement_sha256 requires a statement")
        _validate_grouping(parent, where, local_ids)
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


def load_fixture_manifest_with_provenance():
    """Fixture matrix as load_manifest_with_provenance(), with provenance.

    Returns (doc, fixture_doc, provenance). Both documents are the same object
    (the fixture file is one manifest that also carries its expectations);
    provenance describes the fixture file bytes as read once from disk.
    """
    fixture_path = Path(__file__).parent / "fixtures" / "fixtures.json"
    raw, text = _read_manifest_bytes(fixture_path)
    source = str(fixture_path)
    doc = _parse_manifest_json(text, source)
    stats = {"statements": 0, "statement_sha256_verified": 0,
             "statement_sha256_missing": 0}
    parse_manifest(doc, source=source, stats=stats)
    return doc, doc, _provenance(raw, doc, stats)


def load_fixture_manifest():
    """The built-in fixture matrix as a manifest document (see fixtures/).

    @1 entry point, unchanged for existing callers; provenance-aware code uses
    load_fixture_manifest_with_provenance().
    """
    return load_fixture_manifest_with_provenance()[:2]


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
