"""Regression tests for lean_probe.classify_output.

`not-defeq` is a mathematical observation only when the layer-2 probe shows
its exact evidence: a single `error` diagnostic on the designated probe line,
carrying the real Lean 4.36 `Iff.rfl` type-mismatch shape whose expected type
is `adv_left ↔ adv_right` (calibrated against the archived production output
in .tmp/g545-history/advisory-report.json, fixture-10). Everything else that
merely lacks an error on the statement lines — empty output, unrelated or
mislocated errors, mixed errors, unknown text, tool exceptions, truncated
diagnostics — is a failed probe, not a non-defeq verdict.

Run from the repository root:
    python -m unittest tests.advisory_eq.test_classification
"""

import unittest

from deploy.advisory_eq import lean_probe

SPANS = [(6, 6), (7, 7)]  # adv_left on line 6, adv_right on line 7
PROBE_LINE = 9            # `theorem adv_defeq ... := Iff.rfl`

# Verbatim shape of the real Lean 4.36 diagnostic (report.json:209 and the
# historical unit test). The file path is sanitized (`/<path>/...`) in stored
# reports; classification must not depend on it.
DEFEQ_MISMATCH = (
    "f.lean:9:44: error: Type mismatch\n"
    "  Iff.rfl\n"
    "has type\n"
    "  ?m.1 ↔ ?m.1\n"
    "but is expected to have type\n"
    "  adv_left ↔ adv_right\n"
)


def defeq(output, probe_line=PROBE_LINE):
    return lean_probe.classify_output(output, SPANS, probe_line, kind="defeq")


class DefeqEvidenceGateTests(unittest.TestCase):
    """kind="defeq": only the precise mismatch shape is a not-defeq observation."""

    def test_calibrated_mismatch_is_not_defeq(self):
        # Positive control: the real 4.36 shape on the probe line.
        self.assertEqual(defeq(DEFEQ_MISMATCH), "not-defeq")

    def test_sanitized_path_and_error_code_shape_is_not_defeq(self):
        # Report-stored output carries sanitized absolute paths; some Lean
        # releases annotate the error name after `error`.
        output = ("/<path>/<path>/pair-x-defeq.lean:9:44: "
                  "error(lean.typeMismatch): Type mismatch\n"
                  "  Iff.rfl\nhas type\n  ?m.1 ↔ ?m.1\n"
                  "but is expected to have type\n  adv_left ↔ adv_right\n")
        self.assertEqual(defeq(output), "not-defeq")

    def test_windows_drive_letter_path_is_not_defeq(self):
        output = (r"D:\tmp\pair-x-defeq.lean:9:44: error: Type mismatch"
                  "\n  Iff.rfl\nhas type\n  ?m.1 ↔ ?m.1\n"
                  "but is expected to have type\n  adv_left ↔ adv_right\n")
        self.assertEqual(defeq(output), "not-defeq")

    def test_trailing_sorryAx_info_line_does_not_change_the_verdict(self):
        # The generator appends `#print axioms adv_defeq`; a dependency notice
        # (info/warning, not error) after the mismatch must not derail
        # classification — in the bare form and in Lean's located form.
        bare = DEFEQ_MISMATCH + "\n'adv_defeq' depends on axioms: [propext, sorryAx]\n"
        self.assertEqual(defeq(bare), "not-defeq")
        located = (DEFEQ_MISMATCH +
                   "f.lean:12:0: info: 'adv_defeq' depends on axioms: [propext, sorryAx]\n")
        self.assertEqual(defeq(located), "not-defeq")
        warn = (DEFEQ_MISMATCH +
                "f.lean:11:44: warning: declaration uses 'sorry'\n")
        self.assertEqual(defeq(warn), "not-defeq")

    def test_statement_line_warning_does_not_block_not_defeq(self):
        # A warning (not an error) on a statement line is noise; the pair
        # elaborated and the defeq check genuinely failed.
        output = ("f.lean:6:0: warning: declaration uses 'sorry'\n" + DEFEQ_MISMATCH)
        self.assertEqual(defeq(output), "not-defeq")


class DefeqConservativeTests(unittest.TestCase):
    """kind="defeq": every shape short of the calibrated evidence is probe-failed."""

    def test_empty_output_is_probe_failed(self):
        # No diagnostics at all means the probe did not say anything; a probe
        # failure is not a mathematical conclusion.
        self.assertEqual(defeq(""), "probe-failed")
        self.assertEqual(defeq("   \n\n"), "probe-failed")

    def test_unrelated_post_statement_error_is_probe_failed(self):
        self.assertEqual(defeq("f.lean:9:12: error: unknown identifier 'foo'"),
                         "probe-failed")
        self.assertEqual(defeq("f.lean:11:2: error: tactic 'rfl' failed"),
                         "probe-failed")

    def test_error_on_wrong_line_is_probe_failed(self):
        # The only post-statement error is not on the designated probe line.
        self.assertEqual(defeq("f.lean:10:2: error: unsolved goals\n⊢ adv_defeq"),
                         "probe-failed")

    def test_mismatch_without_location_is_probe_failed(self):
        # Text that mentions Iff.rfl but is not a located diagnostic.
        self.assertEqual(defeq("some note about Iff.rfl only"), "probe-failed")

    def test_truncated_mismatch_body_is_probe_failed(self):
        # sanitize_output can cut the body; without the full has-type /
        # expected-type pair the shape is unproven.
        self.assertEqual(defeq(DEFEQ_MISMATCH.split("has type")[0] + "has"),
                         "probe-failed")

    def test_mixed_errors_at_probe_line_are_probe_failed(self):
        output = (DEFEQ_MISMATCH + "f.lean:9:44: error: something else broke\n")
        self.assertEqual(defeq(output), "probe-failed")

    def test_expected_side_must_name_both_defs(self):
        # Same shape but the goal is not `adv_left ↔ adv_right` (e.g. both
        # sides the same premise): not the calibrated evidence.
        self.assertEqual(defeq(DEFEQ_MISMATCH.replace(
            "  adv_left ↔ adv_right", "  adv_left ↔ adv_left")), "probe-failed")
        self.assertEqual(defeq(DEFEQ_MISMATCH.replace(
            "  adv_left ↔ adv_right", "  adv_right ↔ adv_left")), "probe-failed")
        self.assertEqual(defeq(DEFEQ_MISMATCH.replace(
            "  adv_left ↔ adv_right", "  adv_left ↔ True")), "probe-failed")

    def test_actual_side_metavarids_must_match(self):
        # `?m.1 ↔ ?m.2` is not the `Iff ?m ?m` shape of Iff.rfl.
        self.assertEqual(defeq(DEFEQ_MISMATCH.replace(
            "  ?m.1 ↔ ?m.1", "  ?m.1 ↔ ?m.2")), "probe-failed")

    def test_extra_post_statement_error_line_is_probe_failed(self):
        # A second, non-companion located error elsewhere after the statements
        # makes the output ambiguous even though the mismatch is present.
        # (The one tolerated post-probe error is the `#print axioms adv_defeq`
        # unknown-constant consequence — see DefeqPrintAxiomsCompanionTests.)
        output = (DEFEQ_MISMATCH +
                  "f.lean:12:0: error: unknown identifier 'bar'\n")
        self.assertEqual(defeq(output), "probe-failed")

    def test_parse_failed_precedence_is_preserved(self):
        # An error at/before the statement lines outranks everything else.
        self.assertEqual(defeq("f.lean:7:33: error: Unknown identifier `foo`\n"
                               + DEFEQ_MISMATCH), "parse-failed")

    def test_budget_markers_precede_the_gate(self):
        for marker in ("maximum heartbeats exceeded",
                       "maximum recursion depth has been reached"):
            self.assertEqual(defeq(DEFEQ_MISMATCH + marker), "resource-limit")
        self.assertEqual(defeq(DEFEQ_MISMATCH + "deterministic timeout"), "timeout")


class DefeqPrintAxiomsCompanionTests(unittest.TestCase):
    """The generated `#print axioms adv_defeq` tail must not mask the mismatch.

    The generator appends `#print axioms adv_defeq` after the theorem. When the
    `Iff.rfl` check fails the constant is never declared, so that command
    emits its own located error (`unknown constant/identifier 'adv_defeq'`)
    **after** the probe line. That companion is part of the same failure
    story and must keep yielding the precise not-defeq observation — while
    any other second error stays conservative probe-failed.
    """

    def test_unknown_constant_print_axioms_companion_stays_not_defeq(self):
        # Real 4.36 wording: #print axioms resolves through the constant
        # table, so an undeclared adv_defeq is an `unknown constant` error.
        output = (DEFEQ_MISMATCH +
                  "f.lean:11:14: error: unknown constant 'adv_defeq'\n")
        self.assertEqual(defeq(output), "not-defeq")

    def test_unknown_identifier_companion_variant_stays_not_defeq(self):
        output = (DEFEQ_MISMATCH +
                  "f.lean:11:14: error: unknown identifier `adv_defeq`\n")
        self.assertEqual(defeq(output), "not-defeq")

    def test_companion_with_error_code_annotation_stays_not_defeq(self):
        output = (DEFEQ_MISMATCH +
                  "f.lean:11:14: error(lean.unknownConstant): "
                  "unknown constant 'adv_defeq'\n")
        self.assertEqual(defeq(output), "not-defeq")

    def test_second_unrelated_error_after_probe_line_is_probe_failed(self):
        output = (DEFEQ_MISMATCH +
                  "f.lean:11:14: error: unknown constant 'adv_whatever'\n")
        self.assertEqual(defeq(output), "probe-failed")

    def test_companion_before_probe_line_is_probe_failed(self):
        # The companion can only come from the `#print` line, which sits
        # **after** the theorem; the same message before the probe line is
        # not explainable by the generated file and refuses the observation.
        output = ("f.lean:8:0: error: unknown constant 'adv_defeq'\n"
                  + DEFEQ_MISMATCH)
        self.assertEqual(defeq(output), "probe-failed")

    def test_companion_must_be_the_generated_print_command(self):
        companion = "f.lean:11:14: error: unknown constant 'adv_defeq'\n"
        for line in (companion.replace("f.lean", "other.lean"),
                     companion.replace(":11:", ":12:"),
                     companion.replace(":14:", ":0:"),
                     companion + companion, companion + "error: more\n"):
            with self.subTest(line=line):
                self.assertEqual(defeq(DEFEQ_MISMATCH + line), "probe-failed")

    def test_companion_alone_without_mismatch_is_probe_failed(self):
        # Print-axioms fallout only, no calibrated Iff.rfl mismatch: nothing
        # was observed about the pair.
        output = "f.lean:11:14: error: unknown constant 'adv_defeq'\n"
        self.assertEqual(defeq(output), "probe-failed")


class IffClassificationUnchangedTests(unittest.TestCase):
    """kind="iff": the layer-3 searcher keeps its mapping untouched."""

    def test_post_statement_errors_stay_probe_failed(self):
        self.assertEqual(
            lean_probe.classify_output("f.lean:13:2: error: unsolved goals", SPANS, 9),
            "probe-failed")
        # An empty iff output was already probe-failed; the gate must not
        # leak not-defeq into layer 3.
        self.assertEqual(lean_probe.classify_output("", SPANS, 9), "probe-failed")
        self.assertEqual(
            lean_probe.classify_output(DEFEQ_MISMATCH, SPANS, 9), "probe-failed")

    def test_statement_errors_stay_parse_failed(self):
        self.assertEqual(lean_probe.classify_output(
            "f.lean:6:0: error: unknown identifier 'foo'", SPANS, 9), "parse-failed")

    def test_budget_markers_stay_distinguishable(self):
        self.assertEqual(lean_probe.classify_output(
            "maximum heartbeats exceeded", SPANS, 9), "resource-limit")


if __name__ == "__main__":
    unittest.main()
