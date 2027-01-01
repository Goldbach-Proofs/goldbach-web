"""Advisory report assembly (schema advisory-eq/report@2).

Report vocabulary. `check_level` is exactly one of:

  exact          layer 0: byte-identical statement text (production register()
                 reuses the task via by_statement for these)
  token-pattern  layer 0: statements differ only where register()'s numeric
                 token filter masks digits (hint; can conflate x^2<=4 vs x^3<=4)
  defeq          layer 2: kernel-checked Iff.rfl probe passed; definitional
                 equality of the elaborated premises (stronger than iff)
  iff-proved     layer 3: kernel-checked iff artifact exists; logical
                 equivalence, replayable from the referenced .lean file
  unknown        everything else; `detail.reason` says why, and is one of the
                 keys of `_REASONS` below: not-defeq (layer 2
                 probe mismatch, not a proof of inequality), probe-failed (searcher found
                 nothing), tool-failed (no usable Lean diagnostic),
                 axiom-report-missing, axiom-report-ambiguous,
                 axiom-list-malformed, unexpected-axiom, artifact-mismatch,
                 parse-failed, resource-limit, timeout,
                 subprocess-timeout, signal-kill,
                 unsafe-embedding, sorry-detected, sandbox-failed,
                 tool-unavailable, environment-mismatch, skipped-cap

A pair passing both probes is `defeq` and references the defeq artifact.

The CLI finalizes status after checking fixture expectations. Every row gains a `proof_success` bool
(True only for a kernel-verified defeq/iff-proved row; byte-identical and
hint rows are never proofs); the top level gains `process_success`,
`coverage_complete`, `audit_success` and a `coverage` dict. `audit_success`
is strict and scoped: non-empty report, clean process, complete coverage,
OS isolation enabled, and a positive proof with artifact for every selected
non-same-text target -- it claims nothing about the whole library or about
the upstream data's authenticity.

Production records (`production_records`, new in report@2) are a separate,
clearly non-Lean section. A manifest may carry production's own recorded cut
outcomes (e.g. `reason: duplicate_cut`, exported from the desk's reductions
ledger); the tool restates them verbatim and never computes or approximates
`duplicate_cut` itself. A production record is not an equivalence claim.

Reports contain task ids, statements and production run ids only; no
contributor, PR, head or lease data. Reports are not written to the catalogue
and never influence cut acceptance.
"""

import datetime as _dt
import hashlib
import json

from . import REPORT_SCHEMA, VERSION, NORMALIZER_VERSION, PROBE_VERSION


def utc_now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def statement_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_report_header(env, limits):
    """env: {lean_version, mathlib_manifest_sha256, ...}; limits: dict."""
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": utc_now_iso(),
        "checker": {
            "advisory_version": VERSION,
            "normalizer_version": NORMALIZER_VERSION,
            "probe_version": PROBE_VERSION,
            **env,
        },
        "resource_limits": dict(limits),
        "disclaimer": (
            "Advisory only. Not part of register(); never blocks a cut; never "
            "merges or rewrites tasks; never reports non-equivalence. "
            "verified equivalence claims are exactly the kernel-checked "
            "defeq/iff-proved rows, replayable from their proof_artifact. "
            "production_records restate production's own ledger entries; they "
            "are not computed by this tool and are not equivalence claims."
        ),
    }


PRODUCTION_RECORD_NOTE = (
    "restated from the production reductions ledger supplied by the manifest; "
    "NOT computed or approximated by this tool, and NOT a Lean equivalence "
    "claim. The authoritative duplicate_cut decision remains register()'s "
    "(same parent + same premise task-id set as a live run)."
)


def production_record(parent_id, run):
    """One row in the report's non-Lean production_records section.

    The record is echoed verbatim; the tool performs no comparison here. A
    manifest that does not carry production data produces no rows, which is
    why absence of a `duplicate_cut` record never means "not a duplicate".
    """
    return {
        "parent_task_id": parent_id,
        "run_id": run.get("run_id"),
        "state": run.get("state"),
        "reason": run.get("reason"),
        "premise_task_ids": list(run.get("premise_task_ids") or []),
        "source": "production-register",
        "note": PRODUCTION_RECORD_NOTE,
    }


def pair_level(defeq_result, iff_result):
    """Choose the check level and reason for a pair from its two probes.

    defeq_result/iff_result: outcome dicts from lean_probe.run_probe, or None
    when the probe was not run. A passing probe settles the level: `defeq`
    when the layer-2 probe passed (the stronger layer), else `iff-proved`
    when the layer-3 probe passed. Both failed stays `unknown`. When both
    probes failed, the reason is the one that must not be masked: an infra
    failure, timeout, or budget exhaustion on either probe outranks a
    layer-2 `not-defeq` observation, which says nothing about logical
    equivalence. Ties keep the historical defeq-first order.
    """
    defeq_ok = bool(defeq_result) and defeq_result["outcome"] == "ok"
    iff_ok = bool(iff_result) and iff_result["outcome"] == "ok"

    def reason(result):
        if result is None:
            return "skipped-cap"
        outcome = result["outcome"]
        if outcome == "ok":
            return None
        if outcome == "failed":
            # Distinguishing parse failures from probe failures is done by the
            # caller, which knows the statement line spans; run_check maps it.
            return result.get("reason") or "probe-failed"
        return result.get("reason") or outcome

    if defeq_ok:
        return "defeq", None
    if iff_ok:
        return "iff-proved", None
    return "unknown", _preferred_reason(reason(defeq_result), reason(iff_result))


# Failure reasons ranked by how much they tell a reader about the run. Lower
# wins when the two probes disagree; unknown reasons rank below everything so
# the defeq-first fallback is preserved.
_REASON_PRIORITY = {
    "sandbox-failed": 0, "tool-unavailable": 0, "environment-mismatch": 0,
    "subprocess-timeout": 1, "signal-kill": 1, "timeout": 1,
    "resource-limit": 2,
    "parse-failed": 3, "unsafe-embedding": 3,
    "tool-failed": 0, "artifact-mismatch": 0,
    "axiom-report-missing": 0, "axiom-report-ambiguous": 0,
    "axiom-list-malformed": 0, "unexpected-axiom": 2,
    "not-defeq": 4, "probe-failed": 4, "sorry-detected": 4,
}


def _preferred_reason(first, second):
    """Of two failure reasons, surface the one that must not be masked.

    A layer-2 `not-defeq` observation is only a reflexivity mismatch;
    the premises may still be logically equivalent. When the other probe
    reports an infrastructure failure, a timeout, budget exhaustion, or a
    parse refusal, that is the actionable state (the check did not complete)
    and must win. Equal-rank reasons keep the historical defeq-first order.
    """
    if second is None:
        return first
    if first is None:
        return second
    if _REASON_PRIORITY.get(second, 5) < _REASON_PRIORITY.get(first, 5):
        return second
    return first


def pair_row(parent_id, relation, id_i, id_j, level, reason, statement_i,
             statement_j, artifact=None, extra=None):
    row = {
        "parent_task_id": parent_id,
        "relation": relation,  # premise-vs-premise | premise-vs-ancestor | premise-vs-parent
        "child_ids": [id_i, id_j],
        "check_level": level,
        "statement_sha256": [statement_digest(statement_i), statement_digest(statement_j)],
        "proof_artifact": artifact,
        "explanation": _explain(level, reason, relation),
    }
    if reason:
        row["detail"] = {"reason": reason}
    if extra:
        row["detail"] = {**row.get("detail", {}), **extra}
    return row


_EXPLAIN = {
    "exact": "byte-identical statement text; production register() reuses the same task (by_statement)",
    "token-pattern": ("statements differ only in digit tokens under the numeric token filter "
                      "(mirrors register() numeric_pattern); hint only, numbers may be load-bearing"),
    "defeq": "kernel-checked defeq probe (Iff.rfl on elaborated premises) passed",
    "iff-proved": ("kernel-checked iff artifact exists; logical equivalence proven, replayable via "
                   "`lake env lean <artifact>` against the pinned toolchain"),
    "unknown": ("no equivalence established; this row is not a non-equivalence verdict"),
}

_REASONS = {
    "not-defeq": "Lean reported a type mismatch for Iff.rfl; the premises may still be logically equivalent",
    "probe-failed": "the probe did not yield a proof; nothing concluded either way",
    "tool-failed": "the process failed without a usable Lean diagnostic",
    "axiom-report-missing": "no axiom evidence for the generated theorem",
    "axiom-report-ambiguous": "multiple axiom reports; cannot certify the generated theorem",
    "axiom-list-malformed": "the theorem axiom report was incomplete or malformed",
    "unexpected-axiom": "a proof relied on an axiom outside the accepted set",
    "artifact-mismatch": "the generated proof file was missing or changed during execution",
    "parse-failed": ("premise text failed to elaborate in the pinned environment (unknown "
                     "identifier, missing import, type error, or unsafe text); nothing concluded"),
    "resource-limit": ("probe exhausted its heartbeat/recursion budget; rerun with higher limits "
                       "(the pair stays unchecked, not non-equivalent)"),
    "timeout": "probe exceeded its time/heartbeat budget; rerun with higher limits",
    "unsafe-embedding": ("premise text was refused (multi-line input, comment markers, sorry, "
                         "attributes, or a Lean command keyword); nothing was executed"),
    "sorry-detected": "probe compiled only by way of `sorry`/`admit`; treated as unproven",
    "sandbox-failed": ("the probe sandbox could not apply its mounts or limits; infrastructure "
                       "failure, no Lean verdict"),
    "tool-unavailable": ("the configured Lean command could not be started; infrastructure "
                         "failure, no Lean verdict"),
    "environment-mismatch": ("the pair has incompatible imports or probe settings; "
                             "no shared Lean environment was assumed"),
    "skipped-cap": "pair not checked: resource cap or manifest opt-out",
    "subprocess-timeout": "probe process was killed at the configured timeout",
    "signal-kill": "probe process was killed by a signal",
}


def _explain(level, reason, relation):
    base = _EXPLAIN[level]
    if reason and reason in _REASONS:
        base += f"; {relation}: {_REASONS[reason]}"
    return base


# --------------------------------------------------------------------------- #
# Report status: per-row proof_success, process/coverage/audit flags
# --------------------------------------------------------------------------- #

PROOF_LEVELS = frozenset({"defeq", "iff-proved"})
HINT_LEVELS = frozenset({"exact", "token-pattern"})
# A pair whose probe hit any of these was not checked to a verdict.
INFRA_REASONS = frozenset({"sandbox-failed", "tool-unavailable", "tool-failed",
                           "artifact-mismatch", "environment-mismatch", "axiom-report-missing",
                           "axiom-report-ambiguous", "axiom-list-malformed"})
TIMEOUT_REASONS = frozenset({"timeout", "subprocess-timeout", "signal-kill"})
NONTERMINAL_REASONS = frozenset({"parse-failed", "resource-limit", "unexpected-axiom",
                                 "unsafe-embedding"})

COVERAGE_SCOPE = (
    "selected non-same-text comparison targets; byte-identical (exact) and "
    "digit-mask hint rows are not targets and are never counted"
)


def _row_probe_reasons(row):
    """All observable per-pair failure signals, one row counted once.

    Returns (has_probe, reasons). ``has_probe`` is False when no probe ran
    for this pair (skipped-cap, environment-mismatch, or a layers-0/1-only
    run). Reasons come from both probe dicts and the row-level reason; a
    probe with outcome ``timeout`` contributes the canonical timeout bucket
    key, so a pair is counted once even when both probes timed out. Probe
    dicts are optional -- an unknown row may carry only a reason.
    """
    detail = row.get("detail") or {}
    reasons = set()
    has_probe = False
    for label in ("defeq_probe", "iff_probe"):
        probe = detail.get(label)
        if not probe:
            continue
        has_probe = True
        if probe.get("outcome") == "timeout":
            reasons.add("subprocess-timeout")
        if probe.get("reason"):
            reasons.add(probe["reason"])
    if detail.get("reason"):
        reasons.add(detail["reason"])
    return has_probe, reasons


def _row_state(row, has_probe, reasons):
    """Exclusive per-pair state for the coverage counts.

    ``proved`` -- a positive kernel-verified proof (defeq or iff-proved)
    settled the pair; a failure on the *other* probe (e.g. defeq ok, iff
    timeout) does not demote it, but stays visible in the coverage counts.
    ``complete-unproven`` -- the check ran to a terminal, non-proof outcome
    (not-defeq, probe-failed, sorry-detected, rejected user proof).
    ``timeout`` / ``infra-failed`` / ``incomplete`` -- no verdict, and the
    check did not complete (interruption, infrastructure failure, or a
    non-terminal outcome such as parse-failed or resource-limit).
    ``skipped`` -- no probe ran at all.
    """
    if row["check_level"] in PROOF_LEVELS:
        return "proved" if row["proof_success"] else "incomplete"
    if not has_probe:
        return "skipped"
    if reasons & INFRA_REASONS:
        return "infra-failed"
    if reasons & TIMEOUT_REASONS:
        return "timeout"
    if reasons & NONTERMINAL_REASONS:
        return "incomplete"
    return "complete-unproven"


def finalize_report(report, *, lean_enabled, target_count):
    """Write the status fields into a report in place; returns the report.

    Every row gains ``proof_success`` (bool): True only for a positive
    kernel-verified proof (check_level defeq or iff-proved); byte-identical
    and hint rows are never proofs and carry no probe.

    The top level gains:

    process_success   True when no tool/infra failure and no fixture
                      mismatch were observed. A plain ``unknown`` row
                      (not-defeq, probe-failed, timeout, parse-failed,
                      skipped-cap, ...) is not a process failure.
    coverage_complete True when Lean was enabled, the report holds one pair
                      row per selected target (len(pair rows) ==
                      target_count), and every target reached a terminal
                      verdict. False on skipped/truncated, interrupted,
                      budget-exhausted, parse-failed, environment-mismatch
                      or infra-failed targets.
    audit_success     Strict and scoped: non-empty report with at least one
                      pair row, process_success, coverage_complete, OS
                      isolation enabled (resource_limits.sandbox.mode ==
                      "bubblewrap"), and every selected non-same-text target
                      with a positive proof and a proof_artifact. It claims
                      nothing about the whole library or the upstream data's
                      authenticity.
    coverage          dict: selection scope, per-pair counts (each pair
                      counted at most once per bucket), and the timeout /
                      infra / skipped / incomplete tallies.

    ``target_count`` is the total number of selected non-same-text
    comparison targets for this run, including incompatible and skipped
    ones; it is the denominator for the coverage counts.
    """
    target_count = int(target_count)
    if target_count < 0:
        raise ValueError("target_count must be non-negative")

    rows = report.get("pairs") or []
    for row in rows:
        level = row["check_level"]
        label = "defeq_probe" if level == "defeq" else "iff_probe"
        winner = row.get("detail", {}).get(label, {})
        row["proof_success"] = bool(
            lean_enabled and level in PROOF_LEVELS and row.get("proof_artifact")
            and winner.get("outcome") == "ok" and winner.get("exit_code") == 0
        )

    pair_rows = [row for row in rows if row["check_level"] not in HINT_LEVELS]
    states = []
    timed_out = infra_rows = 0
    process_ok = True
    for row in pair_rows:
        has_probe, reasons = _row_probe_reasons(row)
        states.append(_row_state(row, has_probe, reasons))
        if reasons & TIMEOUT_REASONS:
            timed_out += 1
        if reasons & INFRA_REASONS:
            process_ok = False
            infra_rows += 1
    expectation = report.get("expectation_check")
    if expectation is not None and (expectation.get("fail") or not expectation.get("pass")
                                    or any(state == "skipped" for state in states)):
        process_ok = False
    process_success = process_ok

    proved = sum(state == "proved" for state in states)
    complete_unproven = sum(state == "complete-unproven" for state in states)
    coverage = {
        "scope": COVERAGE_SCOPE,
        "target_count": target_count,
        "checked": proved + complete_unproven,
        "proved": proved,
        "unproven": target_count - proved,
        "timeout": timed_out,
        "infra_failed": infra_rows,
        "skipped": states.count("skipped") + max(0, target_count - len(states)),
        "incomplete": max(target_count, len(states)) - proved - complete_unproven,
    }
    report["coverage"] = coverage

    coverage_complete = (
        bool(lean_enabled)
        and len(pair_rows) == target_count
        and coverage["incomplete"] == 0
    )
    report["coverage_complete"] = coverage_complete

    audit_success = (
        bool(rows)
        and bool(pair_rows)
        and bool(lean_enabled)
        and process_success
        and coverage_complete
        and (report.get("resource_limits") or {}).get("sandbox", {}).get("mode")
        == "bubblewrap"
        and all(row.get("proof_success") and row.get("proof_artifact")
                for row in pair_rows)
    )
    report["process_success"] = process_success
    report["audit_success"] = audit_success
    return report


def write_report(report, path):
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path


def render_text(report, max_rows=40):
    """Short human-readable digest for CI logs.

    When finalize_report has run, the digest leads with the honest status:
    process_success / coverage_complete / audit_success and the coverage
    counts, so a green CI job is not mistaken for a successful audit.
    The digest never affects cut acceptance, and audit_success
    claims nothing about the whole library or the upstream data.
    """
    lines = [
        f"advisory-eq report (schema {report['schema']})",
        f"  checker: {json.dumps(report['checker'], sort_keys=True)}",
        f"  limits:  {json.dumps(report['resource_limits'], sort_keys=True)}",
    ]
    if "process_success" in report:
        lines.append(
            f"  status: process_success={report['process_success']} "
            f"coverage_complete={report['coverage_complete']} "
            f"audit_success={report['audit_success']}"
        )
    coverage = report.get("coverage")
    if coverage:
        lines.append(
            "  coverage: " + " ".join(
                f"{key}={coverage.get(key)}" for key in (
                    "target_count", "checked", "proved", "unproven",
                    "timeout", "infra_failed", "skipped", "incomplete"))
        )
    rows = report.get("pairs", [])
    counts = {}
    for row in rows:
        counts[row["check_level"]] = counts.get(row["check_level"], 0) + 1
    lines.append(f"  pairs: {len(rows)} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    records = report.get("production_records") or []
    if records:
        duplicates = sum(1 for record in records if record.get("reason") == "duplicate_cut")
        lines.append(f"  production records: {len(records)} "
                     f"(duplicate_cut={duplicates}); restated, not computed by this tool")
    for row in rows[:max_rows]:
        artifact = f" artifact={row['proof_artifact']}" if row["proof_artifact"] else ""
        reason = row.get("detail", {}).get("reason", "")
        proof = f" proof={int(row['proof_success'])}" if "proof_success" in row else ""
        lines.append(
            f"  [{row['check_level']}{('/' + reason) if reason else ''}] "
            f"{row['relation']} {row['parent_task_id']} {' x '.join(row['child_ids'])}"
            f"{artifact}{proof}"
        )
    if len(rows) > max_rows:
        lines.append(f"  ... {len(rows) - max_rows} more rows in the JSON report")
    expectation = report.get("expectation_check")
    if expectation:
        lines.append(
            "  fixture expectations: "
            f"pass={expectation.get('pass')} fail={expectation.get('fail')} "
            "(mismatches set process_success=false; never a cut verdict)"
        )
        for entry in expectation.get("mismatches", []):
            lines.append(f"    MISMATCH case={entry['case']} "
                         f"expected={entry['expected']} got={entry['got']}")
    lines.append("  advisory only: these rows do not affect cut acceptance, task "
                 "identity, credits, or proof assembly")
    return "\n".join(lines)
