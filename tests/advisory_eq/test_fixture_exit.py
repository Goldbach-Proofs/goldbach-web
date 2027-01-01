"""Exit-code contract for run_check.

These tests pin the *status of the run*, never a mathematical verdict:

  0  a finished manifest run (unknown rows included), or a fixture matrix whose
     every expectation was genuinely met;
  1  a fixture expectation mismatch -- with or without --strict-fixtures and
     with or without --no-lean -- or a fixture run that could not finish
     (capped, tool absent, sandbox died) masquerading as green, or a row that
     reached no verdict (a timeout or a non-terminal outcome such as
     parse-failed) that no explicit expect_reason pinned;
  2  bad CLI input, or a manifest that refuses to start unisolated.

No Lean is required: the end-to-end cases use --no-lean or a mocked probe, and
the truncation/anti-masquerade cases drive _check_expectations / _fixture_exit_code
directly with synthetic reports.

Run from the repository root:
  python -m unittest tests.advisory_eq.test_fixture_exit
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.advisory_eq import report as report_mod
from deploy.advisory_eq import run_check


def _row(parent, id_i, id_j, level, reason=None):
    return report_mod.pair_row(parent, "premise-vs-parent", id_i, id_j,
                               level, reason, "P", "Q")


class ManifestExitTests(unittest.TestCase):
    """A manifest run is advisory: unknown rows never fail the process."""

    def test_manifest_no_lean_exits_zero_even_all_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "m.json"
            manifest.write_text(json.dumps({
                "schema": "advisory-eq/manifest@1",
                "parents": [{"parent_task_id": "L-x",
                             "candidates": [
                                 {"task_id": "L-x-1", "statement": "True"},
                                 {"task_id": "L-x-2", "statement": "False"}]}],
            }), encoding="utf-8")
            out = Path(tmp) / "report.json"
            code = run_check.run(["--manifest", str(manifest), "--no-lean",
                                  "--out", str(out),
                                  "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 0)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotIn("expectation_check", report)

    def test_manifest_sandbox_refusal_still_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "m.json"
            manifest.write_text(json.dumps({
                "schema": "advisory-eq/manifest@1",
                "parents": [{"parent_task_id": "L-x",
                             "candidates": [{"task_id": "L-x-1", "statement": "True"}]}],
            }), encoding="utf-8")
            with mock.patch.object(run_check.sandbox_mod.BubblewrapSandbox,
                                   "available", return_value=False):
                code = run_check.run(["--manifest", str(manifest),
                                      "--out", str(Path(tmp) / "report.json"),
                                      "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 2)


class FixtureExitCodeUnitTests(unittest.TestCase):
    """_fixture_exit_code on synthetic finished runs (no CLI, no Lean)."""

    def test_clean_fixture_matrix_exits_zero(self):
        report = {"pairs": [_row("fixture-01", "a", "b", "exact"),
                            _row("fixture-02", "c", "d", "defeq")],
                  "expectation_check": {"pass": 2, "fail": 0, "mismatches": []}}
        self.assertEqual(run_check._fixture_exit_code(report), 0)

    def test_mismatch_exits_one(self):
        report = {"pairs": [_row("fixture-02", "c", "d", "unknown", "not-defeq")],
                  "expectation_check": {"pass": 0, "fail": 1,
                                        "mismatches": [{"case": "02"}]}}
        self.assertEqual(run_check._fixture_exit_code(report), 1)

    def test_empty_expectation_set_is_not_a_pass(self):
        # pass == 0 and fail == 0: there was nothing to check, which must not
        # read as a green matrix (an emptied/edited-out fixture file).
        report = {"pairs": [],
                  "expectation_check": {"pass": 0, "fail": 0, "mismatches": []}}
        self.assertEqual(run_check._fixture_exit_code(report), 1)

    def test_capped_run_not_a_green_matrix(self):
        # Expectations that happen to match, but the run was truncated: a
        # skipped-cap row means some pairs were never probed.
        report = {"pairs": [_row("fixture-05", "e", "f", "unknown", "skipped-cap")],
                  "expectation_check": {"pass": 1, "fail": 0, "mismatches": []}}
        self.assertEqual(run_check._fixture_exit_code(report), 1)

    def test_tool_failure_not_a_green_matrix(self):
        report = {"pairs": [_row("fixture-06", "g", "h", "unknown", "tool-unavailable")],
                  "expectation_check": {"pass": 1, "fail": 0, "mismatches": []}}
        self.assertEqual(run_check._fixture_exit_code(report), 1)

    def test_success_on_one_layer_does_not_hide_a_broken_tool(self):
        row = _row("fixture-02", "a", "b", "defeq")
        row["detail"] = {"defeq_probe": {"outcome": "ok", "exit_code": 0},
                         "iff_probe": {"outcome": "failed", "reason": "tool-failed"}}
        report = {"pairs": [row], "expectation_check": {"pass": 1, "fail": 0, "mismatches": []}}
        run_check.report_mod.finalize_report(report, lean_enabled=True, target_count=1)
        self.assertFalse(report["process_success"])
        self.assertEqual(run_check._fixture_exit_code(report), 1)

    def test_sandbox_failure_not_a_green_matrix(self):
        report = {"pairs": [_row("fixture-07", "i", "j", "unknown", "sandbox-failed")],
                  "expectation_check": {"pass": 1, "fail": 0, "mismatches": []}}
        self.assertEqual(run_check._fixture_exit_code(report), 1)


class ExpectationAntiMasqueradeTests(unittest.TestCase):
    """A bare `unknown` expectation means the probe ran and told us nothing."""

    def _doc(self, reason=None):
        fixture = {"case": "99", "expect_level": "unknown"}
        if reason:
            fixture["expect_reason"] = reason
        return {"fixtures": [fixture]}

    def test_skipped_cap_does_not_satisfy_bare_unknown(self):
        report = {"pairs": [_row("fixture-99", "a", "b", "unknown", "skipped-cap")]}
        check = run_check._check_expectations(self._doc(), report)
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)

    def test_tool_unavailable_does_not_satisfy_bare_unknown(self):
        report = {"pairs": [_row("fixture-99", "a", "b", "unknown", "tool-unavailable")]}
        check = run_check._check_expectations(self._doc(), report)
        self.assertEqual(check["fail"], 1)

    def test_sandbox_failed_does_not_satisfy_bare_unknown(self):
        report = {"pairs": [_row("fixture-99", "a", "b", "unknown", "sandbox-failed")]}
        check = run_check._check_expectations(self._doc(), report)
        self.assertEqual(check["fail"], 1)

    def test_real_unknown_still_satisfies_bare_unknown(self):
        report = {"pairs": [_row("fixture-99", "a", "b", "unknown", "probe-failed")]}
        check = run_check._check_expectations(self._doc(), report)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)

    def test_missing_rows_never_pass(self):
        # Expectation present but no rows for the case: the check did not happen.
        report = {"pairs": []}
        check = run_check._check_expectations(self._doc(), report)
        self.assertEqual(check["fail"], 1)

    def test_pinned_reason_still_matches_explicitly(self):
        # When a reason IS requested, skipped-cap is a legitimate match (the
        # cap is the expected outcome); the guard only bites on bare unknown.
        doc = {"fixtures": [{"case": "99", "expect_level": "unknown",
                             "expect_reason": "skipped-cap"}]}
        report = {"pairs": [_row("fixture-99", "a", "b", "unknown", "skipped-cap")]}
        check = run_check._check_expectations(doc, report)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)


class UnfinishedRowAntiMasqueradeTests(unittest.TestCase):
    """A row that reached no verdict is not a completed check.

    A bare `unknown` expectation means "the probe ran and told us nothing", so
    a row whose reason shows the probe never reached a verdict -- a timeout
    (``timeout``, ``subprocess-timeout``, ``signal-kill``) or a non-terminal
    outcome (``parse-failed``, ``resource-limit``, ``unexpected-axiom``,
    ``unsafe-embedding``) -- must not satisfy it either. Such a reason is only
    legitimate where a case pins it with an explicit ``expect_reason`` (the
    fixture matrix does: case 08 a 1 s budget, 07/21/22 parse failures, 12-17
    embedding refusals, 23 a recursion budget). Any other unfinished row is
    recorded in ``expectation_check.unpinned_unfinished`` as its index in
    ``report["pairs"]`` and exits 1, because the matrix is then not genuinely
    green even where another row happened to satisfy the expectation.
    """

    def _bare_unknown_doc(self, case="99"):
        return {"fixtures": [{"case": case, "expect_level": "unknown"}]}

    def _finish(self, doc, rows):
        """Expectation check plus the exit code that follows from it."""
        check = run_check._check_expectations(doc, {"pairs": rows})
        code = run_check._fixture_exit_code(
            {"pairs": rows, "expectation_check": check})
        return check, code

    def _only_row_check(self, reason, level="unknown"):
        return self._finish(self._bare_unknown_doc(),
                            [_row("fixture-99", "a", "b", level, reason)])

    # -- (i) an unfinished row cannot satisfy a bare `unknown` expectation -- #

    def test_bare_unknown_with_timeout_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("timeout")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_subprocess_timeout_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("subprocess-timeout")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_signal_kill_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("signal-kill")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_parse_failed_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("parse-failed")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_resource_limit_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("resource-limit")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_unexpected_axiom_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("unexpected-axiom")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    def test_bare_unknown_with_unsafe_embedding_row_is_a_mismatch_and_exits_one(self):
        check, code = self._only_row_check("unsafe-embedding")
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [0])
        self.assertEqual(code, 1)

    # -- (ii) another row satisfying the case does not excuse the unfinished -- #

    def test_absorbed_case_still_exits_one_when_an_unfinished_row_is_unpinned(self):
        # not-defeq satisfies the bare `unknown`, so the case passes; the
        # timeout row reached no verdict and nothing pinned it, so the matrix
        # is not green.
        rows = [_row("fixture-99", "a", "b", "unknown", "not-defeq"),
                _row("fixture-99", "a", "c", "unknown", "timeout")]
        check, code = self._finish(self._bare_unknown_doc(), rows)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check.get("unpinned_unfinished"), [1])
        self.assertEqual(code, 1)

    def test_unpinned_unfinished_indices_are_ascending_across_cases(self):
        # Indices are positions in report["pairs"], reported in ascending order
        # no matter which case each unfinished row belongs to.
        doc = {"fixtures": [{"case": "99", "expect_level": "unknown"},
                            {"case": "98", "expect_level": "unknown"}]}
        rows = [_row("fixture-99", "a", "b", "unknown", "not-defeq"),
                _row("fixture-99", "a", "c", "unknown", "timeout"),
                _row("fixture-98", "d", "e", "unknown", "resource-limit")]
        check, code = self._finish(doc, rows)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check.get("unpinned_unfinished"), [1, 2])
        self.assertEqual(code, 1)

    # -- (iii) guards: pinned unfinished reasons and terminal unknowns work -- #

    def _pinned(self, reason):
        doc = {"fixtures": [{"case": "99", "expect_level": "unknown",
                             "expect_reason": reason}]}
        return self._finish(doc, [_row("fixture-99", "a", "b", "unknown", reason)])

    def test_pinned_timeout_case_still_passes_and_exits_zero(self):
        # The shape of fixture case 08: a 1 s budget is the expected outcome.
        check, code = self._pinned("timeout")
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished") or [], [])
        self.assertEqual(code, 0)

    def test_pinned_resource_limit_case_still_passes_and_exits_zero(self):
        # The shape of case 23.
        check, code = self._pinned("resource-limit")
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished") or [], [])
        self.assertEqual(code, 0)

    def test_pinned_parse_failed_case_still_passes_and_exits_zero(self):
        # The shape of cases 07/21/22.
        check, code = self._pinned("parse-failed")
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished") or [], [])
        self.assertEqual(code, 0)

    def test_pinned_unsafe_embedding_case_still_passes_and_exits_zero(self):
        # The shape of cases 12-17.
        check, code = self._pinned("unsafe-embedding")
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished") or [], [])
        self.assertEqual(code, 0)

    def test_pinned_pair_expectation_does_not_excuse_another_pair(self):
        # Per-pair pins keep working: the pinned parse-failed pair is fine, the
        # sibling pair that timed out reached no verdict and nothing pinned it.
        doc = {"fixtures": [{"case": "99", "expect_pairs": [
            {"ids": ["a", "b"], "level": "unknown", "reason": "parse-failed"}]}]}
        rows = [_row("fixture-99", "a", "b", "unknown", "parse-failed"),
                _row("fixture-99", "a", "c", "unknown", "timeout")]
        check, code = self._finish(doc, rows)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished"), [1])
        self.assertEqual(code, 1)

    def test_explicit_reason_still_matches_only_that_reason(self):
        # Explicit pins stay exact: a pinned parse-failed is not satisfied by a
        # timeout row.
        doc = {"fixtures": [{"case": "99", "expect_level": "unknown",
                             "expect_reason": "parse-failed"}]}
        check, code = self._finish(doc, [_row("fixture-99", "a", "b", "unknown",
                                              "timeout")])
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check["fail"], 1)
        self.assertEqual(code, 1)

    def test_terminal_unknown_reasons_still_satisfy_bare_unknown(self):
        # not-defeq / probe-failed / sorry-detected are completed checks that
        # reached no equivalence: a bare `unknown` still absorbs them, and with
        # every case satisfied the matrix stays green.
        rows = [_row("fixture-99", "a", "b", "unknown", "not-defeq"),
                _row("fixture-99", "a", "c", "unknown", "probe-failed"),
                _row("fixture-99", "a", "d", "unknown", "sorry-detected")]
        check, code = self._finish(self._bare_unknown_doc(), rows)
        self.assertEqual(check["pass"], 1)
        self.assertEqual(check["fail"], 0)
        self.assertEqual(check.get("unpinned_unfinished") or [], [])
        self.assertEqual(code, 0)

    def test_exit_code_tolerates_a_report_without_the_new_key(self):
        # Synthetic finished reports (and older writers) carry no
        # unpinned_unfinished key: absent means "nothing unpinned".
        report = {"pairs": [_row("fixture-01", "a", "b", "exact")],
                  "expectation_check": {"pass": 1, "fail": 0, "mismatches": []}}
        self.assertNotIn("unpinned_unfinished", report["expectation_check"])
        self.assertEqual(run_check._fixture_exit_code(report), 0)


class FixtureNoLeanEndToEndTests(unittest.TestCase):
    """Built-in fixture matrix through the CLI, no Lean (the reported repro)."""

    def _run(self, extra):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            code = run_check.run(["--fixtures", "--no-lean", "--out", str(out),
                                  "--probe-dir", str(Path(tmp) / "probes"), *extra])
            written = out.is_file()
            report = json.loads(out.read_text(encoding="utf-8"))
            # Existence is captured here: the temp dir is gone once we return.
            return code, written, report

    def test_default_no_lean_mismatch_exits_one_report_written(self):
        code, written, report = self._run([])
        self.assertEqual(code, 1)
        self.assertTrue(written)
        self.assertGreater(report["expectation_check"]["fail"], 0)
        self.assertFalse(report["process_success"])
        self.assertFalse(report["coverage_complete"])
        self.assertFalse(report["audit_success"])
        counts = report["coverage"]
        self.assertGreater(counts["target_count"], 0)
        self.assertEqual(counts["target_count"], counts["skipped"])
        self.assertEqual(counts["checked"], 0)
        # Lean-level cases are not settled by layers 0/1.
        self.assertNotIn("defeq", {row["check_level"] for row in report["pairs"]})

    def test_strict_no_lean_exits_one_too(self):
        code_default, written_default, report_default = self._run([])
        code_strict, written_strict, report_strict = self._run(["--strict-fixtures"])
        # --strict-fixtures is accepted for compatibility and changes nothing:
        # same exit code and same expectation_check as the default run.
        self.assertEqual(code_strict, 1)
        self.assertEqual(code_strict, code_default)
        self.assertTrue(written_strict)
        self.assertEqual(report_strict["expectation_check"],
                         report_default["expectation_check"])


class BadCliInputTests(unittest.TestCase):
    """Nonsensical CLI values exit 2 before any work is attempted."""

    def _expect2(self, argv):
        with tempfile.TemporaryDirectory() as tmp:
            base = ["--fixtures", "--no-lean", "--out", str(Path(tmp) / "r.json"),
                    "--probe-dir", str(Path(tmp) / "probes")]
            with self.assertRaises(SystemExit) as ctx:
                run_check.run(base + argv)
            self.assertEqual(ctx.exception.code, 2)

    def test_negative_max_pairs(self):
        self._expect2(["--max-pairs", "-1"])

    def test_negative_timeout(self):
        self._expect2(["--timeout", "-5"])

    def test_zero_timeout(self):
        self._expect2(["--timeout", "0"])

    def test_negative_jobs(self):
        self._expect2(["--jobs", "-2"])

    def test_zero_jobs(self):
        self._expect2(["--jobs", "0"])

    def test_negative_sandbox_memory(self):
        self._expect2(["--sandbox-memory-mb", "-1"])

    def test_non_integer_max_pairs(self):
        self._expect2(["--max-pairs", "many"])

    def test_max_pairs_zero_is_valid(self):
        # 0 is not bad input (it means "probe none"); it runs and, as a fixture
        # run, exits 1 because the Lean cases were capped away -- not 2.
        with tempfile.TemporaryDirectory() as tmp:
            code = run_check.run(["--fixtures", "--no-lean", "--max-pairs", "0",
                                  "--out", str(Path(tmp) / "r.json"),
                                  "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
