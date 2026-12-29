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
  unknown        everything else; `detail.reason` says why: not-defeq (layer 2
                 probe failed -- NOT a non-equivalence verdict), probe-failed
                 (searcher found nothing), parse-failed, resource-limit,
                 timeout, unsafe-embedding, sorry-detected, sandbox-failed,
                 tool-unavailable, skipped-cap

Levels are per pair. For a pair that passes both layer 2 and layer 3 the level
is `defeq` and the iff artifact is still referenced; a `defeq` row whose layer
3 searcher found nothing references the defeq probe file instead, so every
kernel-verified row is replayable.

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
    when the probe was not run.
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
    return "unknown", reason(defeq_result) or reason(iff_result) or "skipped-cap"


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
    "not-defeq": ("defeq probe failed with no error on the statement lines: the propositions are "
                  "not definitionally equal; they may still be logically equivalent"),
    "probe-failed": ("bounded searcher did not find an iff proof; nothing concluded either way"),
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
    "skipped-cap": "pair not checked: resource cap or manifest opt-out",
    "subprocess-timeout": "probe process was killed at the configured timeout",
    "signal-kill": "probe process was killed by a signal",
}


def _explain(level, reason, relation):
    base = _EXPLAIN[level]
    if reason and reason in _REASONS:
        base += f"; {relation}: {_REASONS[reason]}"
    return base


def write_report(report, path):
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path


def render_text(report, max_rows=40):
    """Short human-readable digest for CI logs. Non-blocking: never a verdict."""
    lines = [
        f"advisory-eq report (schema {report['schema']})",
        f"  checker: {json.dumps(report['checker'], sort_keys=True)}",
        f"  limits:  {json.dumps(report['resource_limits'], sort_keys=True)}",
    ]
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
        lines.append(
            f"  [{row['check_level']}{('/' + reason) if reason else ''}] "
            f"{row['relation']} {row['parent_task_id']} {' x '.join(row['child_ids'])}{artifact}"
        )
    if len(rows) > max_rows:
        lines.append(f"  ... {len(rows) - max_rows} more rows in the JSON report")
    expectation = report.get("expectation_check")
    if expectation:
        lines.append(
            "  fixture expectations: "
            f"pass={expectation.get('pass')} fail={expectation.get('fail')} "
            f"(non-blocking; see report)"
        )
        for entry in expectation.get("mismatches", []):
            lines.append(f"    MISMATCH case={entry['case']} "
                         f"expected={entry['expected']} got={entry['got']}")
    lines.append("  advisory only: these rows do not affect cut acceptance, task "
                 "identity, credits, or proof assembly")
    return "\n".join(lines)
