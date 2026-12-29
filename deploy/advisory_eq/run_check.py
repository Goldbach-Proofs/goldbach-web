"""Orchestrator for the advisory equivalence lint.

Usage:
  python -m deploy.advisory_eq.run_check --manifest cuts.json --out report.json
  python -m deploy.advisory_eq.run_check --fixtures --out report.json   # fixture matrix
  python -m deploy.advisory_eq.run_check --manifest cuts.json --no-lean  # layers 0/1 only

Everything here is advisory: the report is written to disk and printed as text;
exit code 0 means "the tool ran", not "the premises are equivalent". A nonzero
exit code signals an infrastructure problem (bad manifest, lean binary absent
when probes were requested), never a lint verdict.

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
TIMEOUT_REASONS = {"timeout", "subprocess-timeout", "signal-kill"}


# --------------------------------------------------------------------------- #
# Layer 0 / layer 1 hint rows
# --------------------------------------------------------------------------- #

def _hint_row(parent_id, ids, statements, level, relation):
    return {
        "parent_task_id": parent_id,
        "relation": relation,
        "child_ids": list(ids),
        "check_level": level,
        "statement_sha256": [report_mod.statement_digest(statements[i]) for i in ids],
        "proof_artifact": None,
        "explanation": report_mod._EXPLAIN[level],
    }


def _relation_for(ids, parent_id, ancestor_ids):
    """Name the relation a hint group expresses.

    Ids come from candidates, ancestors and the parent itself (a premise equal
    to its parent is a finding too), so an exact group is not always
    premise-vs-premise.
    """
    if parent_id in ids:
        return "premise-vs-parent"
    if any(item_id in ancestor_ids for item_id in ids):
        return "premise-vs-ancestor"
    return "premise-vs-premise"


def _parent_of(doc):
    mapping = {}
    for parent in doc["parents"]:
        pid = parent["parent_task_id"]
        if parent.get("statement"):
            mapping[pid] = pid
        for anc in parent.get("ancestors") or []:
            mapping[anc["task_id"]] = pid
        for cand in parent["candidates"]:
            mapping[cand["task_id"]] = pid
    return mapping


def collect_hints(doc):
    """Layer 0 + layer 1 rows. Exact > token-pattern; fingerprint groups only
    decide which pairs the lean stage probes.

    Returns (rows, probe_pair_ids). All statements (candidates, ancestors and
    the parent itself) participate in grouping: a premise byte-identical to its
    parent is itself a finding worth reporting.
    """
    rows, probe_pairs = [], []
    all_items = list(manifest_mod.iter_statements(doc))
    by_id = {item_id: text for item_id, text in all_items}
    parent_of = _parent_of(doc)
    ancestor_ids = {anc["task_id"]
                    for parent in doc["parents"]
                    for anc in parent.get("ancestors") or []}

    # Layer 0: byte-identical statement text (register() by_statement semantics).
    raw_groups = {}
    for item_id, text in all_items:
        raw_groups.setdefault(report_mod.statement_digest(text), []).append(item_id)
    exact_done = set()
    for _digest, ids in sorted(raw_groups.items()):
        if len(ids) < 2:
            continue
        parent_id = _common_parent(parent_of, ids)
        rows.append(_hint_row(parent_id, ids, by_id, "exact",
                              _relation_for(ids, parent_id, ancestor_ids)))
        exact_done.update(ids)

    # Layer 1 (and the masked layer 0 variant) over the remainder, grouped
    # globally; rows are split per parent so each row names one parent.
    remaining = [(i, t) for i, t in all_items if i not in exact_done]
    fp_groups = fingerprints.group_by_fingerprint(remaining)
    mask_groups = fingerprints.group_by_token_pattern(remaining)
    for _fp, ids in sorted(mask_groups.items()):
        for parent_id, member_ids in _split_by_parent(parent_of, ids):
            rows.append(_hint_row(parent_id, member_ids, by_id, "token-pattern",
                                  _relation_for(member_ids, parent_id, ancestor_ids)))
        _enqueue_pairs(probe_pairs, ids)
    # Textual-fingerprint matches are hints only; they never become a level.
    for _fp, ids in sorted(fp_groups.items()):
        _enqueue_pairs(probe_pairs, ids)
    return rows, probe_pairs


def _common_parent(parent_of, ids):
    parents = sorted({parent_of[i] for i in ids if i in parent_of})
    return parents[0] if len(parents) == 1 else "cross-parent"


def _split_by_parent(parent_of, ids):
    buckets = {}
    for item_id in ids:
        buckets.setdefault(parent_of.get(item_id, "?"), []).append(item_id)
    return sorted(buckets.items())


def _enqueue_pairs(probe_pairs, ids):
    ordered = sorted(ids)
    for a in range(len(ordered)):
        for b in range(a + 1, len(ordered)):
            probe_pairs.append((ordered[a], ordered[b]))


def collect_lean_pairs(doc):
    """Pairs the lean stage must check: premise-vs-parent, premise-vs-ancestor,
    and manifest explicit_pairs (with optional user-supplied iff proofs)."""
    pairs = []
    for parent in doc["parents"]:
        pid = parent["parent_task_id"]
        parent_stmt = parent.get("statement")
        for cand in parent["candidates"]:
            if parent_stmt:
                pairs.append({
                    "relation": "premise-vs-parent", "parent_task_id": pid,
                    "ids": [cand["task_id"], pid],
                    "statements": [cand["statement"], parent_stmt],
                    "imports": parent.get("imports", []),
                    "probe": parent.get("probe", {}),
                    "iff_proof": None,
                })
            for anc in parent.get("ancestors") or []:
                pairs.append({
                    "relation": "premise-vs-ancestor", "parent_task_id": pid,
                    "ids": [cand["task_id"], anc["task_id"]],
                    "statements": [cand["statement"], anc["statement"]],
                    "imports": parent.get("imports", []),
                    "probe": parent.get("probe", {}),
                    "iff_proof": None,
                })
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
            pairs.append({
                "relation": "explicit-pair", "parent_task_id": pid,
                "ids": [id_i, id_j],
                "statements": [stmt[id_i], stmt[id_j]],
                "imports": parent.get("imports", []),
                "probe": parent.get("probe", {}),
                "iff_proof": entry.get("iff_proof"),
            })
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

    def as_dict(self):
        return {
            "lean_version": self.lean_version,
            "lean_command": " ".join(self.lean_cmd),
            "mathlib_manifest_sha256": self.mathlib_manifest_sha256,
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

    Entries are reused only when lean version, Mathlib manifest hash, checker,
    normalizer and probe versions all match the current run; otherwise the
    whole cache is discarded (rechecked, never partially reused).
    """

    def __init__(self, path, env_dict):
        self.path = Path(path) if path else None
        self.data = {}
        if self.path and self.path.is_file():
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                if stored.get("env") == env_dict and \
                        stored.get("versions") == _versions():
                    self.data = stored.get("entries", {})
            except (json.JSONDecodeError, OSError):
                pass
        self.env = env_dict

    @staticmethod
    def key(kind, stmt_i, stmt_j, imports, probe_cfg, iff_proof):
        blob = json.dumps([kind, stmt_i, stmt_j, sorted(imports), probe_cfg, iff_proof],
                          ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value

    def flush(self):
        if not self.path:
            return
        self.path.write_text(json.dumps({
            "env": self.env, "versions": _versions(), "entries": self.data,
        }, ensure_ascii=False, indent=1), encoding="utf-8")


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
    """Run both probes for one pair; returns (defeq_result, iff_result, artifact)."""
    stmt_i, stmt_j = pair["statements"]
    probe_cfg = pair["probe"] or {}
    max_heartbeats = probe_cfg.get("max_heartbeats", lean_probe.DEFAULT_MAX_HEARTBEATS)
    max_rec_depth = probe_cfg.get("max_rec_depth", lean_probe.DEFAULT_MAX_REC_DEPTH)
    timeout = probe_cfg.get("timeout_seconds", args.timeout)
    imports = pair["imports"]
    cache_key = PairCache.key("pair", stmt_i, stmt_j, imports,
                              {"hb": max_heartbeats, "rd": max_rec_depth,
                               "t": timeout}, pair["iff_proof"])
    cached = cache.get(cache_key)
    if cached:
        return cached["defeq"], cached["iff"], cached.get("artifact"), cache_key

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
    if defeq["outcome"] == "failed" and not defeq.get("reason"):
        # A layer-2 failure after the statements elaborated is a precise
        # not-defeq observation, not a generic probe failure.
        defeq["reason"] = lean_probe.classify_output(
            defeq["output"], info["defeq"]["statement_spans"],
            info["defeq"]["probe_line"], kind="defeq")
    iff = lean_probe.run_probe(env.lean_cmd, info["iff"]["path"], timeout,
                               cwd=env.lean_dir, sandbox=probe_sandbox)
    artifact = None
    if iff["outcome"] == "ok":
        artifact = _artifact_relpath(info["iff"]["path"], probe_dir)
    if artifact is None and defeq["outcome"] == "ok":
        # Every verified row must be replayable: when the bounded searcher did
        # not produce an iff proof, the defeq probe itself is the artifact.
        artifact = _artifact_relpath(info["defeq"]["path"], probe_dir)
    if iff["outcome"] == "failed" and not iff.get("reason"):
        iff["reason"] = lean_probe.classify_output(
            iff["output"], info["iff"]["statement_spans"], info["iff"]["probe_line"])
    cache.put(cache_key, {"defeq": defeq, "iff": iff, "artifact": artifact})
    return defeq, iff, artifact, cache_key


def _user_iff_probe(pair, args, env, cache, probe_dir, probe_sandbox):
    """Layer 3 with a user-supplied iff proof (kernel checks it; never trusted)."""
    stmt_i, stmt_j = pair["statements"]
    proof = pair["iff_proof"]
    probe_cfg = pair["probe"] or {}
    timeout = probe_cfg.get("timeout_seconds", args.timeout)
    cache_key = PairCache.key("user-iff", stmt_i, stmt_j, pair["imports"],
                              {"t": timeout}, proof)
    cached = cache.get(cache_key)
    if cached:
        return cached, cache_key
    try:
        lean_probe.check_embeddable(stmt_i)
        lean_probe.check_embeddable(stmt_j)
        lean_probe.check_proof_embeddable(proof)
        text, spans, probe_line = _user_iff_file(pair["imports"], stmt_i, stmt_j, proof,
                                                 probe_cfg)
        key = lean_probe.pair_key(stmt_i, stmt_j) + "-user-iff"
        path = probe_dir / f"{key}.lean"
        path.write_text(text, encoding="utf-8", newline="\n")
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
    lines.append("theorem adv_iff : adv_left ↔ adv_right := by")
    for proof_line in proof.splitlines() or ["sorry"]:
        lines.append(f"  {proof_line}")
    # The kernel axiom set is part of the verdict: `admit` compiles without
    # Lean's syntax-based sorry warning, but leaves sorryAx in this list.
    lines += ["", "#print axioms adv_iff"]
    return "\n".join(lines) + "\n", spans, probe_line


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def run(argv=None):
    args = _parse_args(argv)
    if args.manifest:
        doc, fixture_doc = manifest_mod.load_manifest(args.manifest), None
    else:
        doc, fixture_doc = manifest_mod.load_fixture_manifest()

    probe_dir = Path(args.probe_dir).resolve()
    if not args.no_lean:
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

    hint_rows, hint_pair_ids = collect_hints(doc)
    report["pairs"].extend(hint_rows)

    if args.no_lean:
        if fixture_doc:
            report["expectation_check"] = _check_expectations(fixture_doc, report)
        report_mod.write_report(report, Path(args.out))
        print(report_mod.render_text(report))
        return 0

    # Untrusted manifest statements never reach Lean without OS isolation.
    try:
        probe_policy = sandbox_mod.resolve_probe_policy(
            "manifest" if args.manifest else "fixtures",
            allow_unisolated=args.allow_unisolated_lean)
    except sandbox_mod.SandboxUnavailable as exc:
        print(f"advisory-eq: {exc}", file=sys.stderr)
        return 2
    if probe_policy.note:
        print(f"advisory-eq: {probe_policy.note}", file=sys.stderr)
    probe_sandbox = sandbox_mod.build_sandbox(
        probe_policy, env.lean_dir, probe_dir,
        extra_ro=[Path.home() / ".elan"],
        memory_mb=args.sandbox_memory_mb or None)
    report["resource_limits"]["sandbox"] = {
        **probe_policy.as_dict(),
        "limits": probe_sandbox.describe() if probe_sandbox else None,
    }

    lean_pairs = collect_lean_pairs(doc)
    # Byte-identical pairs are settled at layer 0 by the hint rows above; they
    # are never probed (a probe could only restate `Iff.rfl`). This also keeps
    # a premise that literally repeats its parent from showing twice.
    lean_pairs = _probeable_pairs(lean_pairs)
    # Hint-group pairs join the lean stage, deduped against manifest pairs.
    stmt_by_id = {item_id: text for item_id, text in manifest_mod.iter_statements(doc)}
    relation_of = {}
    for pair in lean_pairs:
        relation_of[frozenset(pair["ids"])] = pair
    for id_i, id_j in hint_pair_ids:
        if frozenset((id_i, id_j)) in relation_of:
            continue
        lean_pairs.append({
            "relation": "premise-vs-premise",
            "parent_task_id": _common_parent(_parent_of(doc), [id_i, id_j]),
            "ids": [id_i, id_j],
            "statements": [stmt_by_id[id_i], stmt_by_id[id_j]],
            "imports": [], "probe": {}, "iff_proof": None,
        })

    # Deterministic order, then cap. Over-cap pairs are recorded as skipped.
    lean_pairs.sort(key=lambda p: (p["relation"], p["statements"][0], p["statements"][1]))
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
        if pair.get("iff_proof"):
            level = "iff-proved" if iff["outcome"] == "ok" else "unknown"
            reason = None if iff["outcome"] == "ok" else \
                iff.get("reason") or iff.get("outcome")
            row = report_mod.pair_row(
                pair["parent_task_id"], pair["relation"], pair["ids"][0], pair["ids"][1],
                level, reason, pair["statements"][0], pair["statements"][1],
                artifact=iff.get("artifact"))
            detail = row.setdefault("detail", {})
            detail["iff_proof"] = ("user-supplied, kernel-checked"
                                   if iff["outcome"] == "ok"
                                   else "user-supplied, rejected by the kernel check")
            detail["iff_probe"] = {"outcome": iff["outcome"],
                                   "duration_s": iff.get("duration_s")}
            if iff["outcome"] not in ("ok", "skipped") and iff.get("output"):
                detail["iff_probe"]["output"] = iff["output"][-1200:]
        else:
            level, reason = report_mod.pair_level(defeq, iff)
            if reason == "probe-failed" and defeq and defeq.get("reason"):
                reason = defeq["reason"]
            row = report_mod.pair_row(
                pair["parent_task_id"], pair["relation"], pair["ids"][0], pair["ids"][1],
                level, reason, pair["statements"][0], pair["statements"][1],
                artifact=artifact)
            extra = {}
            if pair.get("probe"):
                # The manifest may override the global defaults per parent;
                # echo the effective override so the row is self-describing.
                extra["probe_config"] = dict(pair["probe"])
            for label, result in (("defeq_probe", defeq), ("iff_probe", iff)):
                if result and result.get("outcome"):
                    extra[label] = {"outcome": result["outcome"],
                                    "duration_s": result.get("duration_s")}
                    if result["outcome"] not in ("ok", "skipped") and result.get("output"):
                        extra[label]["output"] = result["output"][-1200:]
            if extra:
                row["detail"] = {**row.get("detail", {}), **extra}
        report["pairs"].append(row)
    report["pairs"].extend(skipped_rows)
    cache.flush()

    if fixture_doc:
        report["expectation_check"] = _check_expectations(fixture_doc, report)
    report_mod.write_report(report, Path(args.out))
    print(report_mod.render_text(report))
    if report.get("expectation_check"):
        failed = report["expectation_check"]["fail"]
        if failed and args.strict_fixtures:
            print("expectation mismatch (strict mode): exiting 1")
            return 1
    return 0


def _check_expectations(fixture_doc, report):
    """Non-blocking comparison of fixture expectations with achieved levels.

    A case either names one expected level (any row under its parent may
    match) or pins expectations per unordered task-id pair. The per-pair form
    is required when one parent intentionally mixes outcomes, e.g. the
    witness-scope fixture (exact duplicate, weaker premise, free-variable
    premise) -- "some row was unknown" would not prove anything there.
    """
    expectations = manifest_mod.fixture_expectations(fixture_doc)
    mismatches, passed = [], 0

    def reason_of(row):
        reason = row.get("detail", {}).get("reason")
        return "timeout" if reason in TIMEOUT_REASONS else reason

    def matches(row, want_level, want_reason):
        if row["check_level"] != want_level:
            return False
        return not want_reason or reason_of(row) == want_reason

    for case, expected in sorted(expectations.items()):
        parent_id = f"fixture-{case}"
        rows = [row for row in report["pairs"]
                if row["parent_task_id"] == parent_id]
        if expected["pairs"]:
            for want in expected["pairs"]:
                want_ids = sorted(want["ids"])
                got = [row for row in rows if sorted(row["child_ids"]) == want_ids]
                if any(matches(row, want["level"], want.get("reason")) for row in got):
                    passed += 1
                else:
                    mismatches.append({
                        "case": case,
                        "pair": want_ids,
                        "expected": want["level"]
                        + (f":{want['reason']}" if want.get("reason") else ""),
                        "got": [f"{row['check_level']}:{reason_of(row)}" for row in got]
                        or ["none"],
                    })
            continue
        want_level, want_reason = expected["level"], expected.get("reason")
        if any(matches(row, want_level, want_reason) for row in rows):
            passed += 1
        else:
            mismatches.append({
                "case": case,
                "expected": want_level + (f":{want_reason}" if want_reason else ""),
                "got": sorted({row["check_level"] for row in rows}) or ["none"],
            })
    return {"pass": passed, "fail": len(mismatches), "mismatches": mismatches}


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
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"per-probe subprocess timeout (default {DEFAULT_TIMEOUT}s)")
    parser.add_argument("--max-pairs", type=int, default=DEFAULT_MAX_PAIRS,
                        help=f"maximum probed pairs (default {DEFAULT_MAX_PAIRS})")
    parser.add_argument("--jobs", type=int, default=DEFAULT_JOBS,
                        help=f"parallel probes, capped at {MAX_JOBS} (default {DEFAULT_JOBS})")
    parser.add_argument("--cache-file", default=None,
                        help="probe result cache (invalidated on any environment change)")
    parser.add_argument("--strict-fixtures", action="store_true",
                        help="exit 1 when fixture expectations mismatch (test mode only)")
    parser.add_argument("--allow-unisolated-lean", action="store_true",
                        help="DANGEROUS: run manifest probes without OS isolation when "
                             "bubblewrap is unavailable (untrusted statements can execute "
                             "code on this machine)")
    parser.add_argument("--sandbox-memory-mb", type=int,
                        default=DEFAULT_SANDBOX_MEMORY_MB,
                        help="cgroup v2 memory cap for the probe sandbox "
                             f"(default {DEFAULT_SANDBOX_MEMORY_MB} MiB; 0 disables; "
                             "the report records whether it was actually enforced)")
    args = parser.parse_args(argv)
    args.jobs = max(1, min(args.jobs, MAX_JOBS))
    return args


if __name__ == "__main__":
    sys.exit(run())
