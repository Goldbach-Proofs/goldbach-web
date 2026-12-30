"""Status-field tests for report.finalize_report (process/coverage/audit).

Run from the repository root:
  python -m unittest tests.advisory_eq.test_status
"""

import unittest

from deploy.advisory_eq import report as report_mod

S1 = "∀ n : ℕ, n + 0 = n"
S2 = "∀ m : ℕ, m + 0 = m"


def probe(outcome, reason=None):
    """One probe dict as the runtime supplies it: outcome/reason plus the
    recorded environment and kernel facts."""
    return {"outcome": outcome, "reason": reason, "exit_code": 0,
            "sandbox": "bubblewrap", "duration_s": 0.1,
            "theorem": "adv_iff", "axioms": ["propext"]}


def make_row(level, reason=None, *, defeq=None, iff=None, artifact=None):
    """A pair row like run_check emits, with optional probe details."""
    row = report_mod.pair_row("P", "premise-vs-premise", "a", "b", level, reason,
                              S1, S2, artifact=artifact)
    detail = {}
    if defeq is not None:
        detail["defeq_probe"] = defeq
    if iff is not None:
        detail["iff_probe"] = iff
    if detail:
        row["detail"] = {**row.get("detail", {}), **detail}
    return row


def hint_row(level):
    return {"parent_task_id": "P", "relation": "premise-vs-premise",
            "child_ids": ["a", "b"], "check_level": level,
            "statement_sha256": ["x", "y"], "proof_artifact": None,
            "explanation": "hint"}


def base_report(rows, *, sandbox="bubblewrap", expectation=None):
    report = report_mod.make_report_header(
        {"lean_version": "Lean (version 4.36.0)", "mathlib_manifest_sha256": "abc"},
        {"max_pairs": 10})
    report["resource_limits"]["sandbox"] = {"mode": sandbox, "note": None, "limits": None}
    report["pairs"] = rows
    if expectation is not None:
        report["expectation_check"] = expectation
    return report


def finalize(report, *, lean_enabled=True, target_count=None):
    if target_count is None:
        target_count = sum(1 for row in report["pairs"]
                           if row["check_level"] not in report_mod.HINT_LEVELS)
    return report_mod.finalize_report(report, lean_enabled=lean_enabled,
                                      target_count=target_count)


class PairLevelPrecedenceTests(unittest.TestCase):
    """Both-probes-failed: infra/timeout/resource-limit must not be masked
    by a layer-2 not-defeq (which only rules out definitional equality)."""

    def test_timeout_is_not_masked_by_not_defeq(self):
        defeq = probe("failed", "not-defeq")
        iff = probe("timeout", "subprocess-timeout")
        self.assertEqual(report_mod.pair_level(defeq, iff),
                         ("unknown", "subprocess-timeout"))
        self.assertEqual(report_mod.pair_level(iff, defeq),
                         ("unknown", "subprocess-timeout"))

    def test_infra_outranks_everything(self):
        for reason in ("sandbox-failed", "tool-unavailable", "environment-mismatch"):
            defeq = probe("failed", "not-defeq")
            iff = probe("failed", reason)
            self.assertEqual(report_mod.pair_level(defeq, iff)[1], reason)
            self.assertEqual(report_mod.pair_level(iff, defeq)[1], reason)

    def test_resource_limit_and_parse_are_not_masked(self):
        for reason in ("resource-limit", "parse-failed", "unsafe-embedding"):
            defeq = probe("failed", "not-defeq")
            iff = probe("failed", reason)
            self.assertEqual(report_mod.pair_level(defeq, iff)[1], reason)

    def test_equal_rank_keeps_defeq_first(self):
        defeq = probe("failed", "not-defeq")
        iff = probe("failed", "probe-failed")
        self.assertEqual(report_mod.pair_level(defeq, iff),
                         ("unknown", "not-defeq"))
        self.assertEqual(report_mod.pair_level(iff, defeq),
                         ("unknown", "probe-failed"))

    def test_pass_precedence_and_skipped_cap_unchanged(self):
        ok = probe("ok")
        self.assertEqual(report_mod.pair_level(ok, probe("failed", "not-defeq")),
                         ("defeq", None))
        self.assertEqual(report_mod.pair_level(probe("failed", "not-defeq"), ok),
                         ("iff-proved", None))
        self.assertEqual(report_mod.pair_level(None, None),
                         ("unknown", "skipped-cap"))


class ProofSuccessTests(unittest.TestCase):
    def test_hint_and_exact_rows_are_never_proofs(self):
        report = finalize(base_report([hint_row("exact"), hint_row("token-pattern")]),
                          target_count=0)
        self.assertEqual([row["proof_success"] for row in report["pairs"]],
                         [False, False])

    def test_kernel_verified_rows_are_proofs(self):
        report = finalize(base_report([
            make_row("defeq", None, defeq=probe("ok"),
                     iff=probe("failed", "probe-failed"), artifact="d.lean"),
            make_row("iff-proved", None, defeq=probe("failed", "not-defeq"),
                     iff=probe("ok"), artifact="i.lean"),
        ]), target_count=2)
        self.assertEqual([row["proof_success"] for row in report["pairs"]],
                         [True, True])

    def test_unknown_rows_are_not_proofs(self):
        report = finalize(base_report([make_row(
            "unknown", "not-defeq", defeq=probe("failed", "not-defeq"),
            iff=probe("failed", "probe-failed"))]), target_count=1)
        self.assertFalse(report["pairs"][0]["proof_success"])

    def test_user_proof_row_with_only_iff_probe(self):
        report = finalize(base_report(
            [make_row("iff-proved", None, iff=probe("ok"), artifact="u.lean")]),
            target_count=1)
        self.assertTrue(report["pairs"][0]["proof_success"])


class CoverageTests(unittest.TestCase):
    def test_mixed_report_counts_each_pair_once(self):
        rows = [
            make_row("defeq", None, defeq=probe("ok"),
                     iff=probe("failed", "probe-failed"), artifact="d.lean"),
            make_row("iff-proved", None, defeq=probe("failed", "not-defeq"),
                     iff=probe("ok"), artifact="i.lean"),
            make_row("unknown", "not-defeq", defeq=probe("failed", "not-defeq"),
                     iff=probe("failed", "probe-failed")),
            make_row("unknown", "subprocess-timeout",
                     defeq=probe("failed", "not-defeq"),
                     iff=probe("timeout", "subprocess-timeout")),
            make_row("unknown", "skipped-cap"),
            make_row("unknown", "parse-failed", defeq=probe("failed", "parse-failed"),
                     iff=probe("failed", "parse-failed")),
        ]
        report = finalize(base_report(rows), target_count=6)
        cov = report["coverage"]
        self.assertEqual(cov["target_count"], 6)
        self.assertEqual(cov["proved"], 2)
        self.assertEqual(cov["checked"], 3)      # proved + one complete-unproven
        self.assertEqual(cov["unproven"], 4)
        self.assertEqual(cov["timeout"], 1)
        self.assertEqual(cov["infra_failed"], 0)
        self.assertEqual(cov["skipped"], 1)
        self.assertEqual(cov["incomplete"], 3)   # timeout + skipped + parse
        self.assertIn("not targets", cov["scope"])

    def test_both_probes_timeout_count_the_pair_once(self):
        rows = [make_row("unknown", "subprocess-timeout",
                         defeq=probe("timeout", "subprocess-timeout"),
                         iff=probe("timeout", "signal-kill"))]
        report = finalize(base_report(rows), target_count=1)
        self.assertEqual(report["coverage"]["timeout"], 1)
        self.assertEqual(report["coverage"]["incomplete"], 1)

    def test_defeq_ok_iff_timeout_is_proved_but_recorded(self):
        rows = [make_row("defeq", None, defeq=probe("ok"),
                         iff=probe("timeout", "subprocess-timeout"),
                         artifact="d.lean")]
        report = finalize(base_report(rows), target_count=1)
        self.assertTrue(report["pairs"][0]["proof_success"])
        cov = report["coverage"]
        self.assertEqual(cov["proved"], 1)
        self.assertEqual(cov["timeout"], 1)
        self.assertEqual(cov["incomplete"], 0)
        self.assertTrue(report["coverage_complete"])

    def test_rejected_user_proof_is_a_completed_unproven(self):
        rows = [make_row("unknown", "sorry-detected",
                         iff=probe("sorry", "sorry-detected"))]
        report = finalize(base_report(rows), target_count=1)
        cov = report["coverage"]
        self.assertEqual(cov["checked"], 1)
        self.assertEqual(cov["proved"], 0)
        self.assertTrue(report["coverage_complete"])
        self.assertFalse(report["audit_success"])

    def test_disabled_or_missing_targets_do_not_disappear_from_counts(self):
        report = finalize(base_report([hint_row("exact")]), lean_enabled=False, target_count=3)
        self.assertEqual(report["coverage"]["skipped"], 3)
        self.assertEqual(report["coverage"]["incomplete"], 3)
        self.assertEqual(report["coverage"]["checked"], 0)

    def test_missing_evidence_cannot_complete_a_check(self):
        for reason in ("artifact-mismatch", "axiom-report-missing", "axiom-report-ambiguous",
                       "axiom-list-malformed", "unexpected-axiom", "tool-failed"):
            with self.subTest(reason=reason):
                row = make_row("unknown", reason, iff=probe("failed", reason))
                report = finalize(base_report([row]))
                self.assertFalse(report["coverage_complete"])
                self.assertFalse(report["audit_success"])
                self.assertEqual(report["coverage"]["checked"], 0)

    def test_claim_without_positive_probe_is_not_a_proof(self):
        for evidence in (None, probe("failed", "resource-limit")):
            row = make_row("defeq", defeq=evidence, artifact="d.lean")
            report = finalize(base_report([row]))
            self.assertFalse(row["proof_success"])
            self.assertFalse(report["audit_success"])
            self.assertFalse(report["coverage_complete"])

    def test_unproven_uses_target_count_denominator(self):
        report = finalize(base_report([make_row("unknown", "skipped-cap")]),
                          target_count=5)
        cov = report["coverage"]
        self.assertEqual(cov["unproven"], 5)
        self.assertEqual(cov["checked"], 0)


class ProcessSuccessTests(unittest.TestCase):
    def test_plain_unknowns_are_not_process_failures(self):
        rows = [
            make_row("unknown", "not-defeq", defeq=probe("failed", "not-defeq"),
                     iff=probe("failed", "probe-failed")),
            make_row("unknown", "subprocess-timeout",
                     defeq=probe("timeout", "subprocess-timeout"),
                     iff=probe("timeout", "subprocess-timeout")),
            make_row("unknown", "parse-failed", defeq=probe("failed", "parse-failed"),
                     iff=probe("failed", "parse-failed")),
            make_row("unknown", "resource-limit",
                     defeq=probe("failed", "resource-limit"),
                     iff=probe("failed", "resource-limit")),
            make_row("unknown", "skipped-cap"),
        ]
        report = finalize(base_report(rows), target_count=5)
        self.assertTrue(report["process_success"])

    def test_infra_reasons_fail_the_process(self):
        for reason in ("sandbox-failed", "tool-unavailable"):
            rows = [make_row("unknown", reason, defeq=probe("failed", reason),
                             iff=probe("failed", reason))]
            report = finalize(base_report(rows), target_count=1)
            self.assertFalse(report["process_success"], reason)

    def test_environment_mismatch_fails_the_process(self):
        # Runtime contract: an environment-mismatch row carries no probes.
        report = finalize(base_report([make_row("unknown", "environment-mismatch")]),
                          target_count=1)
        self.assertFalse(report["process_success"])
        self.assertEqual(report["coverage"]["skipped"], 1)

    def test_fixture_mismatch_fails_the_process(self):
        report = base_report([], expectation={"pass": 1, "fail": 1, "mismatches": []})
        report_mod.finalize_report(report, lean_enabled=True, target_count=0)
        self.assertFalse(report["process_success"])

    def test_fixture_pass_keeps_the_process_clean(self):
        report = base_report([], expectation={"pass": 2, "fail": 0, "mismatches": []})
        report_mod.finalize_report(report, lean_enabled=True, target_count=0)
        self.assertTrue(report["process_success"])


class CoverageCompleteTests(unittest.TestCase):
    def test_all_targets_proved(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean"),
                make_row("iff-proved", None, iff=probe("ok"), artifact="i.lean")]
        report = finalize(base_report(rows), target_count=2)
        self.assertTrue(report["coverage_complete"])

    def test_complete_unproven_still_completes_coverage(self):
        rows = [make_row("unknown", "not-defeq", defeq=probe("failed", "not-defeq"),
                         iff=probe("failed", "probe-failed"))]
        report = finalize(base_report(rows), target_count=1)
        self.assertTrue(report["coverage_complete"])

    def test_lean_disabled_is_incomplete(self):
        report = finalize(base_report([]), lean_enabled=False, target_count=0)
        self.assertFalse(report["coverage_complete"])

    def test_truncation_interruption_parse_env_all_incomplete(self):
        rows = [
            make_row("unknown", "skipped-cap"),
            make_row("unknown", "subprocess-timeout",
                     defeq=probe("timeout", "subprocess-timeout"),
                     iff=probe("timeout", "subprocess-timeout")),
            make_row("unknown", "parse-failed", defeq=probe("failed", "parse-failed"),
                     iff=probe("failed", "parse-failed")),
            make_row("unknown", "environment-mismatch"),
            make_row("unknown", "resource-limit",
                     defeq=probe("failed", "resource-limit"),
                     iff=probe("failed", "resource-limit")),
        ]
        report = finalize(base_report(rows), target_count=5)
        self.assertFalse(report["coverage_complete"])

    def test_fewer_rows_than_targets_is_incomplete(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean")]
        report = finalize(base_report(rows), target_count=2)
        self.assertFalse(report["coverage_complete"])


class AuditSuccessTests(unittest.TestCase):
    def test_full_green_audit(self):
        rows = [
            make_row("defeq", None, defeq=probe("ok"), artifact="pair-x-defeq.lean"),
            make_row("iff-proved", None, iff=probe("ok"), artifact="pair-y-iff.lean"),
        ]
        report = finalize(base_report(rows), target_count=2)
        self.assertTrue(report["audit_success"])

    def test_empty_report_is_not_an_audit(self):
        report = finalize(base_report([]), target_count=0)
        self.assertFalse(report["audit_success"])

    def test_hints_only_is_not_an_audit(self):
        report = finalize(base_report([hint_row("exact"), hint_row("token-pattern")]),
                          target_count=0)
        self.assertFalse(report["audit_success"])

    def test_lean_disabled_is_not_an_audit(self):
        report = finalize(base_report([]), lean_enabled=False, target_count=0)
        self.assertFalse(report["audit_success"])

    def test_unproven_target_fails_the_audit(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean"),
                make_row("unknown", "not-defeq", defeq=probe("failed", "not-defeq"),
                         iff=probe("failed", "probe-failed"))]
        report = finalize(base_report(rows), target_count=2)
        self.assertFalse(report["audit_success"])

    def test_proved_row_without_artifact_fails_the_audit(self):
        report = finalize(base_report(
            [make_row("defeq", None, defeq=probe("ok"))]), target_count=1)
        self.assertFalse(report["audit_success"])

    def test_isolation_is_required(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean")]
        report = finalize(base_report(rows, sandbox="none"), target_count=1)
        self.assertFalse(report["audit_success"])
        report = base_report(rows)
        del report["resource_limits"]["sandbox"]
        report_mod.finalize_report(report, lean_enabled=True, target_count=1)
        self.assertFalse(report["audit_success"])

    def test_incomplete_coverage_fails_the_audit(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean"),
                make_row("unknown", "skipped-cap")]
        report = finalize(base_report(rows), target_count=2)
        self.assertFalse(report["audit_success"])

    def test_infra_failure_fails_the_audit(self):
        rows = [make_row("unknown", "sandbox-failed",
                         defeq=probe("failed", "sandbox-failed"),
                         iff=probe("failed", "sandbox-failed"))]
        report = finalize(base_report(rows), target_count=1)
        self.assertFalse(report["audit_success"])


class EnvironmentMismatchTests(unittest.TestCase):
    def test_reason_is_documented_and_explained(self):
        self.assertIn("incompatible imports or probe settings",
                      report_mod._REASONS["environment-mismatch"])
        self.assertIn("incompatible imports or probe settings",
                      report_mod._explain("unknown", "environment-mismatch",
                                          "premise-vs-premise"))

    def test_reason_only_row_is_skipped_and_blocks_everything(self):
        report = finalize(base_report([make_row("unknown", "environment-mismatch")]),
                          target_count=1)
        self.assertEqual(report["coverage"]["skipped"], 1)
        self.assertEqual(report["coverage"]["incomplete"], 1)
        self.assertFalse(report["process_success"])
        self.assertFalse(report["coverage_complete"])
        self.assertFalse(report["audit_success"])


class RenderTextTests(unittest.TestCase):
    def test_status_coverage_lines_and_proof_markers(self):
        rows = [
            make_row("defeq", None, defeq=probe("ok"),
                     iff=probe("timeout", "subprocess-timeout"), artifact="d.lean"),
            make_row("unknown", "skipped-cap"),
            hint_row("exact"),
        ]
        report = finalize(base_report(rows), target_count=2)
        text = report_mod.render_text(report)
        self.assertIn("status: process_success=True coverage_complete=False "
                      "audit_success=False", text)
        self.assertIn("coverage: target_count=2 checked=1 proved=1 unproven=1 "
                      "timeout=1", text)
        self.assertIn("proof=1", text)
        self.assertIn("proof=0", text)

    def test_unfinalized_report_renders_without_status_lines(self):
        text = report_mod.render_text(base_report([hint_row("exact")]))
        self.assertNotIn("status:", text)
        self.assertNotIn("coverage:", text)
        self.assertNotIn("proof=", text)

    def test_fixture_mismatch_copy_is_precise(self):
        report = base_report([], expectation={"pass": 0, "fail": 1, "mismatches": [
            {"case": "01", "expected": "unknown", "got": ["defeq"]}]})
        text = report_mod.render_text(report)
        self.assertIn("mismatches set process_success=false; never a cut verdict",
                      text)


class FinalizeContractTests(unittest.TestCase):
    def test_mutates_and_returns_the_report(self):
        report = base_report(
            [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean")])
        returned = report_mod.finalize_report(report, lean_enabled=True, target_count=1)
        self.assertIs(returned, report)
        for key in ("process_success", "coverage_complete", "audit_success", "coverage"):
            self.assertIn(key, report)

    def test_second_call_is_stable(self):
        rows = [make_row("defeq", None, defeq=probe("ok"), artifact="d.lean"),
                make_row("unknown", "skipped-cap")]
        report = finalize(base_report(rows), target_count=2)
        first = (report["process_success"], report["coverage_complete"],
                 report["audit_success"], report["coverage"])
        report_mod.finalize_report(report, lean_enabled=True, target_count=2)
        second = (report["process_success"], report["coverage_complete"],
                  report["audit_success"], report["coverage"])
        self.assertEqual(first, second)

    def test_negative_target_count_is_rejected(self):
        with self.assertRaises(ValueError):
            report_mod.finalize_report(base_report([]), lean_enabled=True,
                                       target_count=-1)


if __name__ == "__main__":
    unittest.main()
