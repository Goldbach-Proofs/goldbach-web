"""Orchestrator for the advisory equivalence lint.

Usage:
  python -m deploy.advisory_eq.run_check --manifest cuts.json --out report.json
  python -m deploy.advisory_eq.run_check --fixtures --out report.json   # fixture matrix
  python -m deploy.advisory_eq.run_check --manifest cuts.json --no-lean  # layers 0/1 only

Exit codes (a status of the run, never a mathematical verdict):

  0  the run did everything it was asked to do and, with fixtures, every
     expectation matched. A manifest run reaches 0 even when every row came
     back `unknown` -- `unknown` is an observation, not a failure.
  1  a `--fixtures` run whose matrix is not genuinely green: an expectation
     mismatch, an empty/edited-out expectation set, a Lean stage that could
     not finish (tool absent, sandbox died, pairs capped away) leaving rows no
     bare `unknown` expectation may absorb, or a row that reached no verdict --
     a timeout or a non-terminal stop such as `parse-failed` -- that no case
     pinned with an explicit `expect_reason`. Any `--fixtures` run does this,
     with or without `--strict-fixtures` (kept for compatibility, now a no-op)
     and with or without `--no-lean`. A `--manifest` run never takes this path:
     unknown rows there stay advisory and exit 0.
  2  bad CLI input (a negative --max-pairs / --sandbox-memory-mb, or a
     non-positive --timeout / --jobs), or a manifest that refuses to start
     without OS isolation.

Exits 0 and 1 always write the report and print the digest first, so a failing
run is still the evidence for why it failed. Exit 2 prints an error message
only and writes no report: the run refused to start (a manifest that will not
load, or a manifest probe run without OS isolation) or argparse rejected the
CLI input before any report existed. A green fixture
matrix is not a mathematical audit: it shows the lint behaves as designed on
hand-built cases, and says nothing about the cuts a manifest describes.

Lean probes on a manifest run inside an OS sandbox (sandbox.py). If bubblewrap
is unavailable, a manifest run refuses to start (exit 2) unless
--allow-unisolated-lean is passed explicitly; --no-lean avoids the issue
entirely.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from deploy.advisory_eq import VERSION, NORMALIZER_VERSION, PROBE_VERSION
from deploy.advisory_eq import fingerprints, lean_probe, manifest as manifest_mod, report as report_mod
from deploy.advisory_eq import sandbox as sandbox_mod

DEFAULT_TIMEOUT = 120
DEFAULT_MAX_PAIRS = 200
DEFAULT_JOBS = 4
MAX_JOBS = 8
DEFAULT_SANDBOX_MEMORY_MB = 8192
TIMEOUT_REASONS = report_mod.TIMEOUT_REASONS
# docs §5 pair selection priority: premise-vs-parent, premise-vs-ancestor,
# explicit_pairs, then hint pairs (premise-vs-premise).
RELATION_PRIORITY = {
    "premise-vs-parent": 0,
    "premise-vs-ancestor": 1,
    "explicit-pair": 2,
    "premise-vs-premise": 3,
}
# A cap or infrastructure failure is not a fixture's expected `unknown`.
NON_VERDICT_REASONS = report_mod.INFRA_REASONS | {"skipped-cap"}
# A probe that timed out or stopped on a non-terminal outcome never reached a
# verdict either, so it cannot stand in for the completed-but-inconclusive
# check a bare `unknown` expectation describes. Only an explicit `expect_reason`
# makes one of these reasons the expected outcome (fixtures 07/08/12-17/21-23).
UNFINISHED_REASONS = report_mod.TIMEOUT_REASONS | report_mod.NONTERMINAL_REASONS


def _pos_int(name):
    """argparse type factory: strictly positive ints; anything else exits 2."""
    def check(value):
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be an integer, got {value!r}")
        if number < 1:
            raise argparse.ArgumentTypeError(f"{name} must be >= 1, got {number}")
        return number
    return check


def _nonneg_int(name):
    """argparse type factory: non-negative ints; anything else exits 2."""
    def check(value):
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be an integer, got {value!r}")
        if number < 0:
            raise argparse.ArgumentTypeError(f"{name} must be >= 0, got {number}")
        return number
    return check


# --------------------------------------------------------------------------- #
# Layer 0 / layer 1 hint rows
# --------------------------------------------------------------------------- #

# Identity sentinel for the SYNTHETIC cross-parent hint context. A real
# `parent_task_id` may legally be spelled "cross-parent" (manifest ids allow
# hyphens), so the synthetic context must never be a string: identity on this
# sentinel separates it from every real parent id in each internal decision
# (ancestor scoping, relation naming, dedup keys, probe-pair routing). Only
# the boundaries that produce report data (`_hint_row`, `join_hint_pairs`,
# `environment_mismatch_rows`) translate it back to the public label below;
# the report schema itself is unchanged.
_CROSS_PARENT = object()
_CROSS_PARENT_LABEL = "cross-parent"


def _hint_pair_ids(probe_pairs):
    """Public probe-pair triples from collect_hints' internal contexts.

    Callers consume (parent_task_id, id_i, id_j) triples; translate the
    sentinel back to its display label at this boundary so the public shape of
    probe_pair_ids is unchanged while internal identity stays unambiguous.
    """
    return [(_CROSS_PARENT_LABEL if context is _CROSS_PARENT else context, id_i, id_j)
            for context, id_i, id_j in probe_pairs]


def _hint_row(context, ids, statements, level, relation):
    return {
        "parent_task_id": _CROSS_PARENT_LABEL if context is _CROSS_PARENT else context,
        "relation": relation,
        "child_ids": list(ids),
        "check_level": level,
        "statement_sha256": [report_mod.statement_digest(statements[i]) for i in ids],
        "proof_artifact": None,
        "explanation": report_mod._EXPLAIN[level],
    }


def _relation_for(ids, context, ancestor_ids):
    """Name the relation a hint group expresses.

    Ids come from candidates, ancestors and the parent itself (a premise equal
    to its parent is a finding too), so an exact group is not always
    premise-vs-premise. The synthetic cross-parent context has no parent of
    its own, so it never names a premise-vs-parent row -- not even when a
    statement id is literally spelled "cross-parent"; only a real parent
    context (its manifest id) can.
    """
    if context is not _CROSS_PARENT and context in ids:
        return "premise-vs-parent"
    if any(item_id in ancestor_ids for item_id in ids):
        return "premise-vs-ancestor"
    return "premise-vs-premise"


def _effective_env(parent, timeout=DEFAULT_TIMEOUT):
    """The environment a parent's statements are elaborated in.

    Both sides of a pair are elaborated in ONE environment (docs §4, layer 2:
    the parent's `imports`, `Mathlib` by default, and its `probe` bounds), so
    compatibility must compare the effective environment, not merely the raw
    manifest field. lean_probe._prelude renders an empty import list as
    `import Mathlib`, so an omitted `imports` field and `imports=[]` are the
    same environment as an explicit ["Mathlib"].

    The probe half of the key holds the values `_probe_pair` actually applies
    -- `max_heartbeats` / `max_rec_depth` default to the lean_probe constants
    and `timeout_seconds` falls back to the run's CLI timeout (argparse default
    `DEFAULT_TIMEOUT`) -- so an omitted bound, `probe={}` and the bound spelled
    out are one environment. The parent's raw `probe` dict is never rewritten:
    it still rides through to the probe stage, which re-applies the same
    defaults. `timeout` is the caller's CLI timeout so both compatibility
    judgments partition a manifest the same way.
    """
    imports = tuple(parent.get("imports") or ())
    probe = parent.get("probe") or {}
    effective = {
        "max_heartbeats": probe.get("max_heartbeats", lean_probe.DEFAULT_MAX_HEARTBEATS),
        "max_rec_depth": probe.get("max_rec_depth", lean_probe.DEFAULT_MAX_REC_DEPTH),
        "timeout_seconds": probe.get("timeout_seconds", timeout),
    }
    return (imports or ("Mathlib",), tuple(sorted(effective.items())))


def _occurrences(doc):
    """Yield (parent, item_id) for every statement occurrence.

    The same task id may legitimately appear under several parents ("same id,
    same text, multiple contexts"); each (parent, id) occurrence keeps its
    own identity, so a later parent never overwrites an earlier one.
    """
    for parent in doc["parents"]:
        ids = []
        if parent.get("statement"):
            ids.append(parent["parent_task_id"])
        for anc in parent.get("ancestors") or []:
            ids.append(anc["task_id"])
        for cand in parent["candidates"]:
            ids.append(cand["task_id"])
        for item_id in ids:
            yield parent, item_id


def _parent_of(doc):
    """Map every statement task id to its parent(s), in document order."""
    occurrences = {}
    for parent, item_id in _occurrences(doc):
        occurrences.setdefault(item_id, []).append(parent)
    return occurrences


def _cross_parent_context(occurrences, id_i, id_j, timeout=DEFAULT_TIMEOUT):
    """Resolve the parent context for a synthetic cross-parent hint.

    Only ever consulted for `_CROSS_PARENT` triples (identity, not label).
    A pair that co-occurs under a real parent named "cross-parent" was
    registered under that parent, not here; the guard below keeps such an id
    from shadowing the synthetic context even if a caller builds triples by
    hand.
    """
    left, right = occurrences[id_i], occurrences[id_j]
    # collect_hints emits a triple per shared parent. A real parent with
    # this name must retain its own imports even if another parent came first.
    for parent in left:
        if parent["parent_task_id"] == _CROSS_PARENT_LABEL and parent in right:
            return parent
    # A synthetic cross-parent hint was selected only if every context agrees.
    if len({_effective_env(parent, timeout) for parent in left + right}) != 1:
        raise manifest_mod.ManifestError("incompatible hint reached the Lean stage")
    return left[0]


def collect_hints(doc, timeout=DEFAULT_TIMEOUT):
    """Layer 0 + layer 1 hint rows and the pairs they enqueue.

    Returns (rows, probe_pair_ids, incompatible_pairs). probe_pair_ids are
    (parent_task_id, id_i, id_j) triples in the existing public shape, where
    synthetic cross-parent hints carry the display label "cross-parent";
    inside collect_hints(and inside join_hint_pairs on the way back in) those
    hints are keyed by the `_CROSS_PARENT` sentinel, never by that string, so
    a real manifest parent id spelled "cross-parent" cannot shadow them. The
    same id pair co-occurring under two parents is kept once per parent with
    that parent's context, so the join stage never has to guess a context from
    traversal order. All
    statements (candidates, ancestors and the parent itself) participate: a
    premise byte-identical to its parent is itself a finding.

    Registration is per pair with fixed priority (exact text > plain
    fingerprint > numeric mask): every statement participates in all three
    groupings, a pair keeps the strongest level that matches it, and is
    registered once per (parent, pair). Numeric variants of an exact group
    member are therefore still paired with every member, never dropped with
    the group. `exact` qualifies byte identity only, never depends on the
    environment, and never participates in Lean. Same-parent pairs are
    registered before cross-parent ones (the shared parent is the stronger
    context, and a cross-parent combination of a pair that co-occurs under
    one parent is absorbed by that same-parent registration); cross-parent
    pairs are compared only when all their occurrence environments match, and
    mismatches are returned in `incompatible_pairs` as independent
    (id_i, id_j) tuples for the caller to record as
    `unknown` / `environment-mismatch` rows — never silently defaulted to
    Mathlib.

    `timeout` is the run's CLI probe timeout: a parent that spells no
    `probe.timeout_seconds` is elaborated under it, so it is part of the
    effective environment the cross-parent comparison keys on. It defaults to
    `DEFAULT_TIMEOUT`, the argparse default, so existing callers are unchanged.
    """
    rows, probe_pairs, incompatible_pairs = [], [], []
    seen = set()
    exact_pairs = set()
    same_parent_pairs = set()
    cross_done = set()
    occs = list(_occurrences(doc))
    by_id = {item_id: text for item_id, text in manifest_mod.iter_statements(doc)}
    # Ancestors are scoped per parent: a candidate pair under P is only
    # premise-vs-ancestor when one of its ids is P's own ancestor, never
    # because another parent Q carries that id as an ancestor. The synthetic
    # cross-parent context is keyed by the `_CROSS_PARENT` sentinel, never by
    # a string, so a real parent id spelled "cross-parent" cannot shadow it.
    ancestors_by_parent = {p["parent_task_id"]: {a["task_id"] for a in p.get("ancestors") or []}
                           for p in doc["parents"]}

    def ancestors_for(context):
        if context is _CROSS_PARENT:
            # The synthetic cross-parent context has no parent entry of its
            # own: every parent's ancestors are candidates for its label.
            return set().union(*ancestors_by_parent.values()) if ancestors_by_parent else set()
        # A real parent context (its manifest id, whatever it is spelled):
        # only that parent's own scoped ancestor set.
        return ancestors_by_parent[context]

    def emit(level, pair, context):
        ids = sorted(pair)
        if level in ("exact", "token-pattern"):
            rows.append(_hint_row(context, ids, by_id, level,
                                  _relation_for(ids, context, ancestors_for(context))))
        if level != "exact":
            probe_pairs.append((context, ids[0], ids[1]))

    def register_same_parent(level, id_i, id_j, parent):
        if id_i == id_j:
            return
        pair = frozenset((id_i, id_j))
        if pair in exact_pairs:
            return
        key = (parent["parent_task_id"], pair)
        if key in seen:
            return
        seen.add(key)
        same_parent_pairs.add(pair)
        emit(level, pair, parent["parent_task_id"])

    def register_cross(level, pair, combos):
        if pair in exact_pairs or pair in same_parent_pairs:
            # Settled at exact, or already registered under a co-occurring
            # parent (same text, same environment): a cross-parent
            # combination adds no comparison.
            return
        if pair in cross_done:
            return
        cross_done.add(pair)
        envs = {_effective_env(parent, timeout) for combo in combos for parent in combo}
        if len(envs) == 1:
            key = (_CROSS_PARENT, pair)
            if key in seen:
                return
            seen.add(key)
            emit(level, pair, _CROSS_PARENT)
        else:
            key = ("incompatible", pair)
            if key in seen:
                return
            seen.add(key)
            id_i, id_j = sorted(pair)
            incompatible_pairs.append((id_i, id_j))

    def register_group(members, level):
        # Same-parent pairs first (stronger context), then cross-parent ones.
        by_parent = {}
        for parent, item_id in members:
            by_parent.setdefault(parent["parent_task_id"], []).append((parent, item_id))
        for pid in sorted(by_parent):
            bucket = by_parent[pid]
            for a in range(len(bucket)):
                for b in range(a + 1, len(bucket)):
                    register_same_parent(level, bucket[a][1], bucket[b][1],
                                         bucket[a][0])
        cross_by_pair = {}
        pids = sorted(by_parent)
        for a in range(len(pids)):
            for b in range(a + 1, len(pids)):
                for parent_a, id_a in by_parent[pids[a]]:
                    for parent_b, id_b in by_parent[pids[b]]:
                        if id_a == id_b:
                            continue
                        pair = frozenset((id_a, id_b))
                        cross_by_pair.setdefault(pair, []).append((parent_a, parent_b))
        for pair, combos in sorted(cross_by_pair.items(),
                                   key=lambda item: sorted(item[0])):
            register_cross(level, pair, combos)

    # Layer 0: byte-identical groups. One exact row per digest group
    # (original shape), environment-independent; the group's pairs are
    # settled here and never probed.
    digest_groups = {}
    for parent, item_id in occs:
        digest_groups.setdefault(report_mod.statement_digest(by_id[item_id]),
                                 []).append((parent, item_id))
    for _digest, members in sorted(digest_groups.items()):
        if len(members) < 2:
            continue
        ids, seen_ids = [], set()
        occurrence_parents = set()
        for parent, item_id in members:
            occurrence_parents.add(parent["parent_task_id"])
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            ids.append(item_id)
        if len(ids) < 2:
            continue
        # The row's context is the union of all occurrence parents of the
        # group's ids: a single real parent when the group lives entirely
        # under it (looked up by its true id), otherwise the synthetic
        # cross-parent sentinel (never the first parent by traversal, never
        # a label string a real manifest id could shadow).
        parents = sorted(occurrence_parents)
        context = parents[0] if len(parents) == 1 else _CROSS_PARENT
        rows.append(_hint_row(context, ids, by_id, "exact",
                              _relation_for(ids, context, ancestors_for(context))))
        for a in range(len(ids)):
            for b in range(a + 1, len(ids)):
                exact_pairs.add(frozenset((ids[a], ids[b])))

    # Layer 1 (and the masked layer 0 variant): plain fingerprint first
    # (probe-only hints), then numeric mask (token-pattern rows + probes).
    # Per-pair priority: pairs settled at exact or plain fingerprint are
    # skipped by the mask pass.
    fp_groups = {}
    for parent, item_id in occs:
        fp_groups.setdefault(fingerprints.normalize(by_id[item_id])[0],
                             []).append((parent, item_id))
    for _fp, members in sorted(fp_groups.items()):
        register_group(members, "fingerprint")
    mask_groups = {}
    for parent, item_id in occs:
        mask_groups.setdefault(fingerprints.token_fingerprint(by_id[item_id]),
                               []).append((parent, item_id))
    for _fp, members in sorted(mask_groups.items()):
        register_group(members, "token-pattern")
    return rows, _hint_pair_ids(probe_pairs), incompatible_pairs


def environment_mismatch_rows(incompatible_pairs, doc):
    """Independent unknown rows for cross-parent pairs whose effective
    environments differ.

    These pairs are never probed under a guessed environment (no silent
    Mathlib default); the rows are hint-stage findings present in layers 0/1
    reports as well, and count as unchecked targets in the coverage
    section. `hinted` marks the row as originating from the hint stage.
    """
    stmt_by_id = {item_id: text for item_id, text in manifest_mod.iter_statements(doc)}
    rows = []
    for id_i, id_j in incompatible_pairs:
        rows.append(report_mod.pair_row(
            _CROSS_PARENT_LABEL, "premise-vs-premise", id_i, id_j,
            "unknown", "environment-mismatch", stmt_by_id[id_i], stmt_by_id[id_j],
            extra={"hinted": True}))
    return rows


def join_hint_pairs(lean_pairs, hint_pair_ids, doc, timeout=DEFAULT_TIMEOUT):
    """Merge hint pairs into the lean stage with their inherited contexts.

    hint_pair_ids are the (parent_task_id, id_i, id_j) triples returned by
    collect_hints: a real parent id or the display label "cross-parent" for a
    synthetic hint. The synthetic label is converted back to the `_CROSS_PARENT`
    sentinel before any routing decision. The two are told apart by
    CO-OCCURRENCE -- a pair that appears under a real parent named
    "cross-parent" keeps that parent as its context (and its id for the dedup
    key), while every other label-keyed pair is synthetic; a real
    "cross-parent" parent elsewhere in the document never swallows synthetic
    routing. Dedup is per (context, pair), so the same id pair
    co-occurring under two parents yields one probe per parent with that
    parent's ordered imports/probe config — never guessed from traversal order.
    Cross-parent pairs were enqueued only under one identical effective
    environment, so either parent's config is the same. Manifest pairs keep
    their docs §5 priority; a hint pair already covered by a manifest pair
    under the same parent is not duplicated. Environment mismatches never
    reach this list (collect_hints routes them to incompatible_pairs; run()
    records them separately).

    `timeout` must be the same CLI timeout collect_hints was given: the
    cross-parent re-check below keys on the effective environment, so a
    different value here would make the two compatibility judgments disagree.
    """
    parents_by_pid = {parent["parent_task_id"]: parent for parent in doc["parents"]}
    occurrences = _parent_of(doc)
    stmt_by_id = {item_id: text for item_id, text in manifest_mod.iter_statements(doc)}
    seen = {(pair["parent_task_id"], frozenset(pair["ids"])) for pair in lean_pairs}
    out = list(lean_pairs)
    for label, id_i, id_j in hint_pair_ids:
        # The label "cross-parent" is the synthetic hint's display value; a
        # real parent with that id is distinguished by CO-OCCURRENCE (the
        # pair appearing under that parent), never by the id's existence in
        # the manifest -- a real "cross-parent" parent elsewhere in the
        # document must not swallow the synthetic routing.
        cooccurring = any(parent in occurrences[id_i] and parent in occurrences[id_j]
                          and parent["parent_task_id"] == _CROSS_PARENT_LABEL
                          for parent in occurrences[id_i])
        context = (_CROSS_PARENT
                   if label == _CROSS_PARENT_LABEL and not cooccurring else label)
        key = (context, frozenset((id_i, id_j)))
        if key in seen:
            continue
        seen.add(key)
        if context is _CROSS_PARENT:
            parent = _cross_parent_context(occurrences, id_i, id_j, timeout)
        else:
            parent = parents_by_pid[context]
        out.append({
            "relation": "premise-vs-premise",
            "parent_task_id": label,
            "ids": [id_i, id_j],
            "statements": [stmt_by_id[id_i], stmt_by_id[id_j]],
            "imports": list(parent.get("imports", [])),
            "probe": dict(parent.get("probe") or {}),
            "iff_proof": None,
        })
    return out


def collect_lean_pairs(doc):
    """Pairs the lean stage must check: premise-vs-parent, premise-vs-ancestor,
    and manifest explicit_pairs (with optional user-supplied iff proofs).

    A manifest may re-list the same candidate / ancestor / explicit entry with
    the same text (manifest.py allows it: a desk dump can reference one premise
    from several cut rows). Each repeat used to append its own pair, so the same
    comparison was counted once per repeat in `target_count` and consumed that
    many `--max-pairs` slots, crowding a different target out of the run.

    Requests are therefore deduplicated stably, keeping the first occurrence in
    document order, on the identity of what is being asked: the parent context,
    the relation, the ORDERED pair of task ids, and the user-supplied iff proof.
    Statements need not be in the key — id binding is manifest-global (one id
    names exactly one text, `_bind_statement` rejects a re-bind at load time) —
    so same parent plus same ordered ids already means the same two statements.
    Anything that differs on a key component stays a separate target: a
    different parent (its own imports/probe context), a different relation (a
    different question about the same ids), a reversed pair (the ordered ids are
    the request), or a different iff proof.
    """
    pairs = []
    enqueued = set()

    def enqueue(relation, pid, ids, statements, parent, iff_proof):
        key = (pid, relation, tuple(ids), iff_proof)
        if key in enqueued:
            return
        enqueued.add(key)
        pairs.append({
            "relation": relation, "parent_task_id": pid,
            "ids": list(ids),
            "statements": list(statements),
            "imports": parent.get("imports", []),
            "probe": parent.get("probe", {}),
            "iff_proof": iff_proof,
        })

    for parent in doc["parents"]:
        pid = parent["parent_task_id"]
        parent_stmt = parent.get("statement")
        for cand in parent["candidates"]:
            if parent_stmt:
                enqueue("premise-vs-parent", pid, (cand["task_id"], pid),
                        (cand["statement"], parent_stmt), parent, None)
            for anc in parent.get("ancestors") or []:
                enqueue("premise-vs-ancestor", pid, (cand["task_id"], anc["task_id"]),
                        (cand["statement"], anc["statement"]), parent, None)
        for entry in parent.get("explicit_pairs") or []:
            if isinstance(entry, list):
                entry = {"pair": entry}
            id_i, id_j = entry["pair"]
            stmt = {c["task_id"]: c["statement"] for c in parent["candidates"]}
            if parent.get("statement"):
                stmt[pid] = parent["statement"]
            for anc in parent.get("ancestors") or []:
                stmt[anc["task_id"]] = anc["statement"]
            if id_i not in stmt or id_j not in stmt:
                raise manifest_mod.ManifestError(
                    f"parent {pid}: explicit_pair references unknown task id "
                    f"({id_i!r}, {id_j!r})")
            enqueue("explicit-pair", pid, (id_i, id_j), (stmt[id_i], stmt[id_j]),
                    parent, entry.get("iff_proof"))
    return pairs


def _probeable_pairs(pairs):
    """Drop byte-identical pairs: layer 0 already settled them at `exact`.

    They are reported by the hint rows; probing them could only restate
    `Iff.rfl` and would list the same pair twice.
    """
    return [pair for pair in pairs if pair["statements"][0] != pair["statements"][1]]


# --------------------------------------------------------------------------- #
# Lean stage
# --------------------------------------------------------------------------- #

# Directories/suffixes that are never part of the local source signature.
_SOURCE_EXCLUDE_DIRS = {".lake", ".git", ".venv", "__pycache__", "node_modules"}
_SOURCE_SUFFIXES = {".lean", ".leanignore", ".json", ".toml", ".yaml", ".yml"}
_SOURCE_NAMES = {"lakefile.lean", "lakefile.toml", "lean-toolchain"}


def _local_source_digest(lean_dir):
    """Lightweight summary of the local Lean project source/config.

    Hashes lean-toolchain, the lakefile(s), lake-manifest.json and every
    .lean/config file under lean_dir, streaming each file through
    hashlib.file_digest. Build/dependency trees (.lake, .git, ...) are pruned
    from the walk in place — never scanned, never capped — and symlinked
    directories are not traversed (os.walk default) and symlinked files are
    skipped, so only real in-project sources contribute. This catches edits to
    the project's own sources/config so a cache written against different
    sources is not reused; it is deliberately NOT a claim that the whole
    environment is captured (external toolchains and linked libraries are
    outside the digest).
    """
    root = Path(lean_dir) if lean_dir else None
    if root is None or not root.is_dir():
        return {"sha256": None, "files": 0}
    hasher = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames
                             if name not in _SOURCE_EXCLUDE_DIRS)
        for name in sorted(filenames):
            if name not in _SOURCE_NAMES and Path(name).suffix not in _SOURCE_SUFFIXES:
                continue
            path = Path(dirpath) / name
            if path.is_symlink():
                continue  # linked content lives outside the project's own sources
            rel = path.relative_to(root).as_posix()
            try:
                with open(path, "rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except OSError:
                digest = "unreadable"
            hasher.update(f"{rel}\0{digest}\n".encode("utf-8"))
            count += 1
    return {"sha256": hasher.hexdigest(), "files": count}


class EnvInfo:
    """Versions and hashes forming the cache key (never trusted from cache)."""

    def __init__(self, lean_cmd, lean_dir):
        self.lean_cmd = list(lean_cmd)
        self.lean_dir = Path(lean_dir) if lean_dir else None
        self.lean_version = _lean_version(self.lean_cmd, self.lean_dir)
        self.mathlib_manifest_sha256 = None
        manifest_path = (self.lean_dir or Path(".")) / "lake-manifest.json"
        if manifest_path.is_file():
            self.mathlib_manifest_sha256 = hashlib.sha256(
                manifest_path.read_bytes()).hexdigest()
        self.local_source = _local_source_digest(self.lean_dir)

    def as_dict(self):
        return {
            "lean_version": self.lean_version,
            "lean_command": " ".join(self.lean_cmd),
            "mathlib_manifest_sha256": self.mathlib_manifest_sha256,
            "local_source_sha256": self.local_source["sha256"],
            "local_source_files": self.local_source["files"],
        }


def _lean_version(lean_cmd, lean_dir):
    try:
        proc = subprocess_run_version(lean_cmd, lean_dir)
        for line in proc.splitlines():
            if "version" in line:
                return line.strip()
        return (proc.strip().splitlines() or ["unknown"])[0]
    except Exception as exc:  # noqa: BLE001 - report, never crash the lint
        return f"unavailable ({exc.__class__.__name__})"


def subprocess_run_version(lean_cmd, lean_dir):
    proc = subprocess.run([*lean_cmd, "--version"], cwd=str(lean_dir) if lean_dir else None,
                          capture_output=True, text=True, timeout=60, check=False)
    return proc.stdout or proc.stderr


class PairCache:
    """JSON cache keyed by the full environment + pair content.

    Diagnostic only: probe helpers re-run every pair on
    every invocation and never read an outcome back from here — the file just
    records what fresh runs produced. Entries are still loaded under the old
    invalidation contract — valid whole-run only when lean version, local
    source digest, Mathlib manifest hash, checker, normalizer and probe
    versions all match — so a cache written against different
    sources/environment is discarded, and a corrupt file loads as empty
    instead of crashing the run. Flushes are lock-guarded and atomic (unique
    tmp file + os.replace), safe against concurrent worker flushes and
    interrupted writes.
    """

    def __init__(self, path, env_dict):
        self.path = Path(path) if path else None
        self.data = {}
        if self.path and self.path.is_file():
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                entries = stored.get("entries", {}) if isinstance(stored, dict) else {}
                if isinstance(stored, dict) and stored.get("env") == env_dict and \
                        stored.get("versions") == _versions() and \
                        isinstance(entries, dict):
                    self.data = entries
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                self.data = {}
        self.env = env_dict
        self._lock = threading.Lock()

    @staticmethod
    def key(kind, stmt_i, stmt_j, imports, probe_cfg, iff_proof):
        # imports keep their order: the generated probe file pastes them in
        # list order, so a reordered import list is a different probe.
        blob = json.dumps([kind, stmt_i, stmt_j, list(imports), probe_cfg, iff_proof],
                          ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key):
        with self._lock:
            return self.data.get(key)

    def put(self, key, value):
        with self._lock:
            self.data[key] = value

    def flush(self):
        if not self.path:
            return
        with self._lock:
            payload = json.dumps({
                "diagnostic": "probe outcomes are re-checked on every run; "
                              "this file records those runs, it is not a "
                              "verdict source",
                "env": self.env, "versions": _versions(), "entries": self.data,
            }, ensure_ascii=False, indent=1)
            tmp = self.path.with_name(
                self.path.name + f".tmp.{os.getpid()}.{uuid.uuid4().hex}")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(str(tmp), str(self.path))


def _versions():
    return {"advisory": VERSION, "normalizer": NORMALIZER_VERSION, "probe": PROBE_VERSION}


def _artifact_relpath(path, probe_dir):
    """Report-safe artifact path relative to the probe dir, else None.

    Artifacts must stay inside the designated output directory: a path that
    resolves outside (or is absolute after relpath, e.g. another drive on
    Windows) is never written into the report.
    """
    try:
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(probe_dir))
    except ValueError:
        return None
    if os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep):
        return None
    return rel


def _probe_pair(pair, args, env, cache, probe_dir, probe_sandbox):
    """Run both probes for one pair; returns (defeq_result, iff_result, artifact, key).

    The cache is diagnostic-only: both probes run unconditionally and the fresh
    results are the verdict, even when a disk entry claims otherwise (a
    forged, stale, or wrong-environment cache can never short-circuit a pair).
    """
    stmt_i, stmt_j = pair["statements"]
    probe_cfg = pair["probe"] or {}
    max_heartbeats = probe_cfg.get("max_heartbeats", lean_probe.DEFAULT_MAX_HEARTBEATS)
    max_rec_depth = probe_cfg.get("max_rec_depth", lean_probe.DEFAULT_MAX_REC_DEPTH)
    timeout = probe_cfg.get("timeout_seconds", args.timeout)
    imports = pair["imports"]
    cache_key = PairCache.key("pair", stmt_i, stmt_j, imports,
                              {"hb": max_heartbeats, "rd": max_rec_depth,
                               "t": timeout}, pair["iff_proof"])

    try:
        info = lean_probe.write_probes(
            probe_dir, imports, stmt_i, stmt_j,
            max_heartbeats=max_heartbeats, max_rec_depth=max_rec_depth)
    except lean_probe.UnsafeEmbedding as exc:
        result = {"outcome": "failed", "reason": "unsafe-embedding", "exit_code": None,
                  "output": str(exc), "duration_s": 0.0}
        return result, dict(result, reason="unsafe-embedding"), None, cache_key

    defeq = lean_probe.run_probe(env.lean_cmd, info["defeq"]["path"], timeout,
                                 cwd=env.lean_dir, sandbox=probe_sandbox)
    iff = lean_probe.run_probe(env.lean_cmd, info["iff"]["path"], timeout,
                               cwd=env.lean_dir, sandbox=probe_sandbox)
    # Match pair_level's priority even when both probes succeeded.
    artifact = None
    for side, result in (("defeq", defeq), ("iff", iff)):
        if result["outcome"] == "ok":
            artifact = _artifact_relpath(info[side]["path"], probe_dir)
            result["source_sha256"] = info[side]["source_sha256"]
            break
    if defeq["outcome"] == "failed" and not defeq.get("reason"):
        defeq["reason"] = lean_probe.classify_output(
            defeq["output"], info["defeq"]["statement_spans"],
            info["defeq"]["probe_line"], kind="defeq")
        if defeq["reason"] == "probe-failed":
            # Unlike the bounded iff search, an unrecognized reflexivity
            # failure does not confirm that the check even ran to completion.
            defeq["reason"] = "tool-failed"
    if iff["outcome"] == "failed" and not iff.get("reason"):
        iff["reason"] = lean_probe.classify_output(
            iff["output"], info["iff"]["statement_spans"], info["iff"]["probe_line"])
    cache.put(cache_key, {"defeq": defeq, "iff": iff, "artifact": artifact})
    return defeq, iff, artifact, cache_key


def _user_iff_probe(pair, args, env, cache, probe_dir, probe_sandbox):
    """Layer 3 with a user-supplied iff proof (kernel checks it; never trusted).

    Cache-diagnostic semantics mirror _probe_pair: the probe file is written
    and run on every call; a disk entry never stands in for the kernel check.
    """
    stmt_i, stmt_j = pair["statements"]
    proof = pair["iff_proof"]
    probe_cfg = pair["probe"] or {}
    timeout = probe_cfg.get("timeout_seconds", args.timeout)
    cache_key = PairCache.key("user-iff", stmt_i, stmt_j, pair["imports"],
                              {"hb": probe_cfg.get("max_heartbeats",
                                                   lean_probe.DEFAULT_MAX_HEARTBEATS),
                               "rd": probe_cfg.get("max_rec_depth",
                                                   lean_probe.DEFAULT_MAX_REC_DEPTH),
                               "t": timeout}, proof)
    try:
        lean_probe.check_embeddable(stmt_i)
        lean_probe.check_embeddable(stmt_j)
        lean_probe.check_proof_embeddable(proof)
        text, spans, probe_line = _user_iff_file(pair["imports"], stmt_i, stmt_j, proof,
                                                 probe_cfg)
        key = lean_probe.pair_key(stmt_i, stmt_j, pair["imports"],
                                  probe_cfg.get("max_heartbeats"),
                                  probe_cfg.get("max_rec_depth"), proof)
        path = lean_probe.write_probe_file(probe_dir, key, "user-iff", text)
    except lean_probe.UnsafeEmbedding as exc:
        return ({"outcome": "failed", "reason": "unsafe-embedding", "exit_code": None,
                 "output": str(exc), "duration_s": 0.0,
                 "sandbox": probe_sandbox.name if probe_sandbox else "none"}, cache_key)
    result = lean_probe.run_probe(env.lean_cmd, path, timeout, cwd=env.lean_dir,
                                  sandbox=probe_sandbox)
    if result["outcome"] == "failed" and not result.get("reason"):
        result["reason"] = lean_probe.classify_output(result["output"], spans, probe_line)
    if result["outcome"] == "ok":
        result["artifact"] = _artifact_relpath(path, probe_dir)
        result["source_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache.put(cache_key, result)
    return result, cache_key


def _user_iff_file(imports, stmt_i, stmt_j, proof, probe_cfg):
    """Same layout as the iff probe, but the theorem body is the user's proof."""
    lines, physical = lean_probe._prelude(
        imports,
        probe_cfg.get("max_heartbeats", lean_probe.DEFAULT_MAX_HEARTBEATS),
        probe_cfg.get("max_rec_depth", lean_probe.DEFAULT_MAX_REC_DEPTH),
        "layer-3 user-supplied iff proof")
    spans, physical = lean_probe._statement_blocks(lines, physical, stmt_i, stmt_j)
    lines.append("")
    probe_line = physical + 2
    if not proof.strip():
        raise lean_probe.UnsafeEmbedding("proof has no content lines")
    lines.append(f"theorem {lean_probe.IFF_THEOREM} : adv_left ↔ adv_right := by")
    for proof_line in proof.splitlines():
        lines.append(f"  {proof_line}")
    # The kernel axiom set is part of the verdict: `admit` compiles without
    # Lean's syntax-based sorry warning, but leaves sorryAx in this list.
    lines += ["", f"#print axioms {lean_probe.IFF_THEOREM}"]
    return "\n".join(lines) + "\n", spans, probe_line


def _artifact_matches(probe_dir, artifact, expected):
    """Bind the reported proof to the original generated bytes, not just a name."""
    if not artifact or not expected or Path(artifact).name != artifact:
        return False
    path = probe_dir / artifact
    try:
        return (not path.is_symlink() and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest() == expected)
    except OSError:
        return False


def _result_row(pair, defeq, iff, artifact, probe_dir):
    user_proof = bool(pair.get("iff_proof"))
    if user_proof:
        level, reason = ("iff-proved", None) if iff["outcome"] == "ok" else (
            "unknown", iff.get("reason") or "probe-failed")
    else:
        level, reason = report_mod.pair_level(defeq, iff)
    digest = None
    if level in ("defeq", "iff-proved"):
        winner = defeq if level == "defeq" else iff
        digest = winner.get("source_sha256")
        if not _artifact_matches(probe_dir, artifact, digest):
            level, reason, artifact, digest = "unknown", "artifact-mismatch", None, None
    row = report_mod.pair_row(pair["parent_task_id"], pair["relation"], *pair["ids"],
                              level, reason, *pair["statements"], artifact=artifact)
    if digest:
        row["proof_artifact_sha256"] = digest
    detail = row.setdefault("detail", {})
    detail["imports"] = pair["imports"] or ["Mathlib"]
    if pair.get("probe"):
        detail["probe_config"] = dict(pair["probe"])
    if user_proof:
        detail["iff_proof"] = ("user-supplied, kernel-checked" if level == "iff-proved"
                               else "user-supplied, not verified")
    for label, result in (("defeq_probe", defeq), ("iff_probe", iff)):
        detail[label] = {k: result[k] for k in ("outcome", "reason", "exit_code", "duration_s",
                                               "sandbox", "theorem", "axioms") if k in result}
        if result["outcome"] not in ("ok", "skipped") and result.get("output"):
            detail[label]["output"] = result["output"][-1200:]
    return row


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def run(argv=None):
    args = _parse_args(argv)
    try:
        if args.manifest:
            doc, provenance = manifest_mod.load_manifest_with_provenance(args.manifest)
            fixture_doc = None
        else:
            doc, fixture_doc, provenance = manifest_mod.load_fixture_manifest_with_provenance()
    except (manifest_mod.ManifestError, OSError) as exc:
        print(f"advisory-eq: {exc}", file=sys.stderr)
        return 2

    probe_dir = Path(args.probe_dir).resolve()
    if not args.no_lean:
        # Reject unsupported runs before even invoking `lake env lean --version`.
        try:
            probe_policy = sandbox_mod.resolve_probe_policy(
                "manifest" if args.manifest else "fixtures",
                allow_unisolated=args.allow_unisolated_lean)
        except sandbox_mod.SandboxUnavailable as exc:
            print(f"advisory-eq: {exc}", file=sys.stderr)
            return 2
        if probe_policy.note:
            print(f"advisory-eq: {probe_policy.note}", file=sys.stderr)
        probe_dir.mkdir(parents=True, exist_ok=True)
        env = EnvInfo(args.lean_cmd.split(), Path(args.lean_dir).resolve() if args.lean_dir else None)
    else:
        env = None

    limits = {
        "timeout_seconds_per_probe": args.timeout,
        "max_pairs": args.max_pairs,
        "max_jobs": args.jobs,
        "max_heartbeats": lean_probe.DEFAULT_MAX_HEARTBEATS,
        "max_rec_depth": lean_probe.DEFAULT_MAX_REC_DEPTH,
    }
    production_records = [report_mod.production_record(parent_id, run)
                          for parent_id, run in manifest_mod.iter_production_runs(doc)]
    report = {**report_mod.make_report_header(
        env.as_dict() if env else {"lean_version": "not-run (layers 0/1 only)"},
        limits), "production_records": production_records, "pairs": []}

    report["provenance"] = provenance
    # Both compatibility judgments key on the same effective environment, so
    # both get the run's actual CLI timeout: a parent without an explicit
    # probe.timeout_seconds is elaborated under args.timeout.
    hint_rows, hint_pair_ids, incompatible_pairs = collect_hints(doc, args.timeout)
    report["pairs"].extend(hint_rows)
    report["pairs"].extend(environment_mismatch_rows(incompatible_pairs, doc))

    # Count the same targets even when Lean is disabled or the cap is zero.
    lean_pairs = _probeable_pairs(collect_lean_pairs(doc))
    lean_pairs = join_hint_pairs(lean_pairs, hint_pair_ids, doc, args.timeout)
    target_count = len(lean_pairs) + len(incompatible_pairs)

    def finish():
        if fixture_doc is not None:
            report["expectation_check"] = _check_expectations(fixture_doc, report)
        report_mod.finalize_report(report, lean_enabled=not args.no_lean, target_count=target_count)
        code = _fixture_exit_code(report)
        report_mod.write_report(report, Path(args.out))
        print(report_mod.render_text(report))
        return code

    if args.no_lean:
        return finish()

    probe_sandbox = sandbox_mod.build_sandbox(
        probe_policy, env.lean_dir, probe_dir,
        extra_ro=[Path.home() / ".elan"],
        memory_mb=args.sandbox_memory_mb or None)
    report["resource_limits"]["sandbox"] = {
        **probe_policy.as_dict(),
        "limits": probe_sandbox.describe(input_only=True) if probe_sandbox else None,
    }

    # Deterministic order (docs §5 priority), then cap. Over-cap pairs are
    # recorded as skipped.
    lean_pairs.sort(key=lambda p: (RELATION_PRIORITY.get(p["relation"], 99),
                                   p["statements"][0], p["statements"][1]))
    capped = lean_pairs[:args.max_pairs]
    cache = PairCache(args.cache_file, env.as_dict())

    def work(pair):
        if pair.get("iff_proof"):
            iff, cache_key = _user_iff_probe(pair, args, env, cache, probe_dir, probe_sandbox)
            defeq = {"outcome": "skipped", "reason": "user-proof-supplied"}
            return pair, defeq, iff, iff.get("artifact")
        defeq, iff, artifact, _key = _probe_pair(pair, args, env, cache, probe_dir, probe_sandbox)
        return pair, defeq, iff, artifact

    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(work, capped))
    finally:
        if probe_sandbox is not None:
            probe_sandbox.close()

    skipped_rows = []
    for pair in lean_pairs[args.max_pairs:]:
        skipped_rows.append(report_mod.pair_row(
            pair["parent_task_id"], pair["relation"], pair["ids"][0], pair["ids"][1],
            "unknown", "skipped-cap", pair["statements"][0], pair["statements"][1]))

    for pair, defeq, iff, artifact in results:
        report["pairs"].append(_result_row(pair, defeq, iff, artifact, probe_dir))
    report["pairs"].extend(skipped_rows)
    cache.flush()

    return finish()


def _fixture_exit_code(report):
    """Exit code for a finished run: 0 only when a fixture matrix truly passed.

    A manifest run keeps exiting 0 on `unknown` rows -- `unknown` is an
    observation about the statements, not a failed check. A `--fixtures` run
    is self-auditing, so anything short of every expectation genuinely met
    exits 1: a mismatch, an empty expectation set, or a row whose reason shows
    the pair was capped away or the tooling failed (the run was truncated or
    never really probed, which must not read as a green fixture matrix).
    Rows that reached no verdict -- a timeout or a non-terminal outcome such
    as `parse-failed` -- are the same kind of false green: they exit 1 through
    `expectation_check.unpinned_unfinished` unless some case pinned that exact
    reason. A report without that key (an older or synthetic check) reads as
    "nothing unpinned".
    `--strict-fixtures` no longer changes this; it is accepted for
    compatibility with existing callers.
    """
    check = report.get("expectation_check")
    if not check:
        return 0
    if check["fail"] or not check["pass"]:
        print(f"fixture expectations not met (pass={check['pass']} "
              f"fail={check['fail']}): exiting 1", file=sys.stderr)
        return 1
    blocked = sorted({row.get("detail", {}).get("reason") for row in report["pairs"]}
                     & NON_VERDICT_REASONS)
    if blocked:
        print(f"fixture run incomplete, pairs not checked ({', '.join(blocked)}): "
              "exiting 1", file=sys.stderr)
        return 1
    unpinned = check.get("unpinned_unfinished") or []
    if unpinned:
        print(f"fixture run incomplete, rows that reached no verdict and match no "
              f"expected reason (report pairs {', '.join(str(i) for i in unpinned)}): "
              "exiting 1", file=sys.stderr)
        return 1
    if report.get("process_success") is False:
        # The winning layer can prove a pair even if the other probe broke.
        print("fixture run had a probe infrastructure failure: exiting 1", file=sys.stderr)
        return 1
    return 0


def _check_expectations(fixture_doc, report):
    """Compare fixture expectations with achieved levels; never a Lean verdict.

    A case either names one expected level (any row under its parent may
    match) or pins expectations per unordered task-id pair. The per-pair form
    is required when one parent intentionally mixes outcomes, e.g. the
    witness-scope fixture (exact duplicate, weaker premise, free-variable
    premise) -- "some row was unknown" would not prove anything there.

    An expectation of bare `unknown` (no reason) means "the probes ran and told
    us nothing", so a row whose reason shows the pair was never checked
    (`skipped-cap`) or whose tooling failed (`tool-unavailable`,
    `sandbox-failed`) does not satisfy it: a cap or an infrastructure problem
    must not read as a passed case. Neither does a row that reached no verdict
    -- a timeout or a non-terminal stop such as `parse-failed`
    (`UNFINISHED_REASONS`): the check did not complete, which is a different
    observation from a completed check that concluded nothing. Such a reason is
    legitimate only where a case pins it explicitly (`expect_reason`), and only
    for the case that pinned it: every unfinished row that satisfies no
    explicit pin is recorded in `unpinned_unfinished`, as its ascending list of
    indices into `report["pairs"]`, and keeps the matrix from exiting 0. The key
    is absent when nothing is unpinned, so an unchanged matrix checks
    byte-identically.
    """
    expectations = manifest_mod.fixture_expectations(fixture_doc)
    mismatches, passed = [], 0
    # Rows that satisfied an expectation carrying an explicit reason: there the
    # unfinished reason IS the expected outcome, so it is not a coverage gap.
    pinned = set()
    # Reasons a bare `unknown` never absorbs: never checked, tooling broken,
    # or checked but never reaching a verdict.
    not_bare_unknown = NON_VERDICT_REASONS | UNFINISHED_REASONS

    def reason_of(row):
        reason = row.get("detail", {}).get("reason")
        return "timeout" if reason in TIMEOUT_REASONS else reason

    def matches(row, want_level, want_reason):
        if row["check_level"] != want_level:
            return False
        if want_reason:
            return reason_of(row) == want_reason
        return reason_of(row) not in not_bare_unknown

    for case, expected in sorted(expectations.items()):
        parent_id = f"fixture-{case}"
        rows = [(index, row) for index, row in enumerate(report["pairs"])
                if row["parent_task_id"] == parent_id]
        if expected["pairs"]:
            for want in expected["pairs"]:
                want_ids = sorted(want["ids"])
                want_reason = want.get("reason")
                got = [(index, row) for index, row in rows
                       if sorted(row["child_ids"]) == want_ids]
                hits = [index for index, row in got
                        if matches(row, want["level"], want_reason)]
                if want_reason:
                    # Every row that satisfies this pin is a countable one: the
                    # pin names the unfinished reason as the expected outcome.
                    pinned.update(hits)
                if hits:
                    passed += 1
                else:
                    mismatches.append({
                        "case": case,
                        "pair": want_ids,
                        "expected": want["level"]
                        + (f":{want['reason']}" if want.get("reason") else ""),
                        "got": [f"{row['check_level']}:{reason_of(row)}"
                                for _index, row in got]
                        or ["none"],
                    })
            continue
        want_level, want_reason = expected["level"], expected.get("reason")
        hits = [index for index, row in rows
                if matches(row, want_level, want_reason)]
        if want_reason:
            pinned.update(hits)
        if hits:
            passed += 1
        else:
            mismatches.append({
                "case": case,
                "expected": want_level + (f":{want_reason}" if want_reason else ""),
                "got": sorted({row["check_level"] for _index, row in rows}) or ["none"],
            })
    check = {"pass": passed, "fail": len(mismatches), "mismatches": mismatches}
    unfinished = [index for index, row in enumerate(report["pairs"])
                  if reason_of(row) in UNFINISHED_REASONS and index not in pinned]
    if unfinished:
        check["unpinned_unfinished"] = unfinished
    return check


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--manifest", help="input manifest JSON (schema advisory-eq/manifest@1)")
    group.add_argument("--fixtures", action="store_true",
                       help="run the built-in fixture matrix instead of a manifest")
    parser.add_argument("--out", default="advisory-report.json", help="report path")
    parser.add_argument("--probe-dir", default="advisory-probes", help="generated probe directory")
    parser.add_argument("--lean-dir", default="lean", help="directory holding lake-manifest.json")
    parser.add_argument("--lean-cmd", default="lake env lean", dest="lean_cmd",
                        help="command used to run one probe file")
    parser.add_argument("--no-lean", action="store_true", help="layers 0/1 only, no probes")
    parser.add_argument("--timeout", type=_pos_int("--timeout"), default=DEFAULT_TIMEOUT,
                        help=f"per-probe subprocess timeout (default {DEFAULT_TIMEOUT}s; must be >= 1)")
    parser.add_argument("--max-pairs", type=_nonneg_int("--max-pairs"), default=DEFAULT_MAX_PAIRS,
                        help=f"maximum probed pairs (default {DEFAULT_MAX_PAIRS}; must be >= 0)")
    parser.add_argument("--jobs", type=_pos_int("--jobs"), default=DEFAULT_JOBS,
                        help=f"parallel probes, capped at {MAX_JOBS} (default {DEFAULT_JOBS}; must be >= 1)")
    parser.add_argument("--cache-file", default=None,
                        help="diagnostic probe-outcome record: every pair is "
                             "re-probed on every run and the file is never read "
                             "back to short-circuit a probe; entries written "
                             "against a different environment fingerprint are "
                             "discarded on load")
    parser.add_argument("--strict-fixtures", action="store_true",
                        help="compatibility flag: a fixture mismatch already exits 1 "
                             "by default; this flag changes nothing")
    parser.add_argument("--allow-unisolated-lean", action="store_true",
                        help="DANGEROUS: run manifest probes without OS isolation when "
                             "bubblewrap is unavailable (untrusted statements can execute "
                             "code on this machine)")
    parser.add_argument("--sandbox-memory-mb", type=_nonneg_int("--sandbox-memory-mb"),
                        default=DEFAULT_SANDBOX_MEMORY_MB,
                        help="cgroup v2 memory cap for the probe sandbox "
                             f"(default {DEFAULT_SANDBOX_MEMORY_MB} MiB; 0 disables; "
                             "the report records whether it was actually enforced)")
    args = parser.parse_args(argv)
    args.jobs = max(1, min(args.jobs, MAX_JOBS))
    return args


if __name__ == "__main__":
    sys.exit(run())
