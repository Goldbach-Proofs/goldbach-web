"""Axiom-audit tests: a zero exit code is not a certified proof.

Every shape of generated probe file ends with a `#print axioms` line naming the
one theorem that shape proves (`adv_defeq` for a `-defeq.lean` file, `adv_iff`
for `-iff.lean` / `-user-iff.lean`). `run_probe` accepts exit 0 only when
`audit_axioms` reads exactly one complete, unambiguous report for that theorem
whose axiom set fits the whitelist (`propext`, `Classical.choice`, `Quot.sound`,
the empty set included); anything else degrades to `unknown` with a stable
reason. These tests cover the reader, the gate, the generated shapes, the
generated-name isolation, and the red/green behaviour of both layers plus the
user-proof path — with fake Lean commands, so no toolchain is needed.

Run from the repository root:
  python -m unittest tests.advisory_eq.test_axiom_audit
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.advisory_eq import lean_probe
from deploy.advisory_eq import report as report_mod
from deploy.advisory_eq import run_check

STMT_A = "∀ n : ℕ, n + 0 = n"
STMT_B = "∀ m : ℕ, m + 0 = m"


def fake_lean(directory, body, name="fake-lean.py"):
    """A stand-in `lean`: it prints `body` on stdout and exits 0."""
    path = Path(directory) / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def run_probe_captured(body, path_suffix="-iff.lean"):
    """Run one probe against a fake Lean; returns the result dict."""
    with tempfile.TemporaryDirectory() as tmp:
        cmd = fake_lean(tmp, body)
        return lean_probe.run_probe(cmd, str(Path(tmp) / f"pair-x{path_suffix}"), 60)


def emit(*lines):
    """A fake Lean body that prints the given lines and exits 0."""
    printed = "\n".join(f"print({line!r})" for line in lines)
    return printed + "\n"


class AxiomReaderTests(unittest.TestCase):
    """audit_axioms: only one complete report about the audited theorem counts."""

    def test_whitelisted_set_is_accepted_in_order(self):
        out = "'adv_iff' depends on axioms: [propext, Classical.choice, Quot.sound]"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                         (["propext", "Classical.choice", "Quot.sound"], None))

    def test_axiom_free_report_is_accepted_as_empty(self):
        out = "'adv_defeq' does not depend on any axioms"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_defeq"), ([], None))

    def test_subset_of_the_whitelist_is_accepted(self):
        out = "'adv_iff' depends on axioms: [propext]"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"), (["propext"], None))

    def test_empty_brackets_are_accepted_as_empty(self):
        out = "'adv_iff' depends on axioms: []"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"), ([], None))

    def test_diagnostic_prefix_does_not_hinder_matching(self):
        out = ("p.lean:14:0: info: 'adv_iff' depends on axioms: "
               "[propext, Classical.choice, Quot.sound]")
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                         (["propext", "Classical.choice", "Quot.sound"], None))

    def test_no_report_at_all_is_refused(self):
        # The pre-fix hole: lean exits 0 having printed nothing, and the probe
        # was reported as a verified proof.
        self.assertEqual(lean_probe.audit_axioms("", "adv_iff"),
                         (None, "axiom-report-missing"))
        self.assertEqual(lean_probe.audit_axioms(
            "p.lean:1:0: warning: unused variable", "adv_defeq"),
            (None, "axiom-report-missing"))

    def test_report_about_another_declaration_is_refused(self):
        out = "'Foo.adv_iff' depends on axioms: [propext]"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                         (None, "axiom-report-missing"))
        self.assertEqual(lean_probe.audit_axioms(out, "Foo.adv_iff"),
                         (["propext"], None))

    def test_two_reports_about_the_same_theorem_are_ambiguous(self):
        # A user proof can log a forged line (dbg_trace); the fixed trailing
        # command always prints the real one, so a forgery makes the evidence
        # ambiguous rather than manufacturing a pass.
        out = ("'adv_iff' does not depend on any axioms\n"
               "'adv_iff' does not depend on any axioms")
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                         (None, "axiom-report-ambiguous"))

    def test_malformed_axiom_list_is_refused(self):
        for out in (
            "'adv_iff' depends on axioms: [propext, ",       # truncated by a kill
            "'adv_iff' depends on axioms: [propext [x]]",    # not a name list
            "'adv_iff' depends on axioms: [1 + 2]",          # not names
            "'adv_iff' depends on axioms: {propext}",        # wrong brackets
        ):
            self.assertEqual(lean_probe.audit_axioms(out, "adv_iff")[1],
                             "axiom-list-malformed", msg=out)

    def test_axiom_outside_the_whitelist_is_refused(self):
        for name in ("myFakeAxiom", "sorryAx", "propext.extra"):
            out = f"'adv_iff' depends on axioms: [{name}]"
            self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                             (None, "unexpected-axiom"), msg=name)
        out = "'adv_iff' depends on axioms: [propext, Classical.choice, Bogus]"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff"),
                         (None, "unexpected-axiom"))

    def test_truncated_text_is_not_read_as_a_complete_report(self):
        # The audit sees raw output, but even a raw fragment that stops inside
        # the list is refused rather than guessed at.
        out = "p.lean:14:0: info: 'adv_iff' depends on axioms: [propext"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff")[1],
                         "axiom-list-malformed")
        out = "p.lean:14:0: info: 'adv_iff' depends on axioms"
        self.assertEqual(lean_probe.audit_axioms(out, "adv_iff")[1],
                         "axiom-report-missing")

    def test_axiom_constants_are_the_three_kernel_axioms(self):
        self.assertEqual(lean_probe.ALLOWED_AXIOMS,
                         frozenset({"propext", "Classical.choice", "Quot.sound"}))
        self.assertEqual(lean_probe.DEFEQ_THEOREM, "adv_defeq")
        self.assertEqual(lean_probe.IFF_THEOREM, "adv_iff")


class TheoremNameMappingTests(unittest.TestCase):
    def test_defeq_file_audits_adv_defeq(self):
        self.assertEqual(lean_probe.theorem_for_probe("pair-abc-defeq.lean"),
                         "adv_defeq")
        self.assertEqual(lean_probe.theorem_for_probe(Path("/tmp/pair-abc-defeq.lean")),
                         "adv_defeq")

    def test_iff_and_user_iff_files_audit_adv_iff(self):
        self.assertEqual(lean_probe.theorem_for_probe("pair-abc-iff.lean"), "adv_iff")
        self.assertEqual(lean_probe.theorem_for_probe("pair-abc-user-iff.lean"),
                         "adv_iff")

    def test_unknown_name_falls_back_to_the_iff_shape_fail_closed(self):
        # run_probe only ever receives files this module wrote. A legacy path
        # ("unused") keeps the iff contract: it must still show an adv_iff
        # report, so a name we did not generate cannot pass quietly.
        self.assertEqual(lean_probe.theorem_for_probe("unused"), "adv_iff")
        self.assertEqual(lean_probe.theorem_for_probe("pair-abc.lean"), "adv_iff")


class RunProbeAuditGateTests(unittest.TestCase):
    """Exit 0 only becomes `ok` after the audit, and `ok` carries the evidence."""

    def test_readable_whitelisted_report_is_ok_with_fields(self):
        result = run_probe_captured(emit(
            "'adv_iff' depends on axioms: [propext, Classical.choice, Quot.sound]"))
        self.assertEqual(result["outcome"], "ok")
        self.assertIsNone(result["reason"])
        self.assertEqual(result["theorem"], "adv_iff")
        self.assertEqual(result["axioms"],
                         ["propext", "Classical.choice", "Quot.sound"])

    def test_silent_success_is_no_longer_verified(self):
        # RED before this change: exit 0 with no output was `outcome: ok`,
        # which the report turned into `defeq` / `iff-proved` with no evidence.
        result = run_probe_captured(emit())
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "axiom-report-missing")
        self.assertIsNone(result["axioms"])
        self.assertEqual(result["exit_code"], 0)
        # and the pair therefore stays unknown, never a verified level
        self.assertEqual(report_mod.pair_level(result, None),
                         ("unknown", "axiom-report-missing"))

    def test_custom_axiom_is_no_longer_verified(self):
        # RED before this change: any axiom set at all was accepted, so a
        # manifest import declaring its own axiom could "prove" anything.
        result = run_probe_captured(emit("'adv_iff' depends on axioms: [myBadAxiom]"))
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "unexpected-axiom")
        self.assertIsNone(result["axioms"])
        self.assertEqual(report_mod.pair_level(result, result),
                         ("unknown", "unexpected-axiom"))

    def test_ambiguous_report_is_refused(self):
        result = run_probe_captured(emit(
            "'adv_iff' does not depend on any axioms",
            "'adv_iff' does not depend on any axioms"))
        self.assertEqual((result["outcome"], result["reason"]),
                         ("failed", "axiom-report-ambiguous"))

    def test_defeq_shape_requires_the_defeq_report(self):
        # An iff report in a defeq probe file is not evidence about adv_defeq.
        result = run_probe_captured(
            emit("'adv_iff' does not depend on any axioms"), "-defeq.lean")
        self.assertEqual((result["outcome"], result["reason"]),
                         ("failed", "axiom-report-missing"))
        self.assertEqual(result["theorem"], "adv_defeq")
        ok = run_probe_captured(emit("'adv_defeq' does not depend on any axioms"),
                                "-defeq.lean")
        self.assertEqual(ok["outcome"], "ok")
        self.assertEqual(ok["axioms"], [])

    def test_sorry_detection_still_wins_over_the_audit(self):
        # admit: exit 0, sorryAx in the set. Kept as `sorry-detected` (a
        # different, more precise reason than a generic audit failure), and
        # never as a result carrying axioms.
        result = run_probe_captured(emit("'adv_iff' depends on axioms: [sorryAx]"))
        self.assertEqual(result["outcome"], "sorry")
        self.assertEqual(result["reason"], "sorry-detected")
        self.assertEqual(result["theorem"], "adv_iff")
        self.assertIsNone(result["axioms"])
        self.assertEqual(report_mod.pair_level(result, result),
                         ("unknown", "sorry-detected"))

    def test_sorry_warning_without_axiom_report_still_sorry(self):
        result = run_probe_captured(emit(
            "p.lean:11:8: warning: declaration uses `sorry`"))
        self.assertEqual((result["outcome"], result["reason"]),
                         ("sorry", "sorry-detected"))

    def test_nonzero_exit_still_fails_for_the_caller_to_classify(self):
        # A Lean failure must not be papered over with a synthetic result: the
        # caller classifies it (not-defeq / probe-failed / parse-failed).
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "failing-lean.py"
            path.write_text("print('p.lean:12:2: error: unsolved goals')\n"
                            "raise SystemExit(1)\n", encoding="utf-8")
            result = lean_probe.run_probe(
                [sys.executable, str(path)], str(Path(tmp) / "pair-x-iff.lean"), 60)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertIsNone(result.get("reason"))  # left to classify_output
        self.assertEqual(result["theorem"], "adv_iff")
        self.assertIsNone(result["axioms"])
        # the line-based classifier still owns this outcome, unchanged by F
        self.assertEqual(lean_probe.classify_output(
            result["output"], [(8, 8), (9, 9)], 11), "probe-failed")

    def test_axiom_free_user_proof_is_ok(self):
        # The exact Lean 4.36 wording, straight from src/Lean/Elab/Print.lean.
        result = run_probe_captured(emit(
            "'adv_iff' does not depend on any axioms"))
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["axioms"], [])

    def test_infrastructure_paths_carry_no_audit_fields(self):
        # tool-unavailable / sandbox-failed are reported before any audit; they
        # must not pretend to have checked a theorem.
        missing = lean_probe.run_probe(["advisory-eq-no-such-lean"], "pair-x-iff.lean", 5)
        self.assertEqual(missing["reason"], "tool-unavailable")
        self.assertNotIn("axioms", missing)


class ProbeShapeTests(unittest.TestCase):
    """Every generated shape proves one fixed theorem and prints its axioms."""

    def build(self, tmp, side):
        builder = {"defeq": lean_probe._defeq_probe, "iff": lean_probe._iff_probe}[side]
        text, _spans, probe_line = builder([], STMT_A, STMT_B, 1000, 64)
        path = Path(tmp) / f"pair-x-{side}.lean"
        path.write_text(text, encoding="utf-8", newline="\n")
        return text, path, probe_line

    def test_defeq_probe_audits_its_own_theorem(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, path, probe_line = self.build(tmp, "defeq")
            self.assertIn("theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl", text)
            self.assertIn("#print axioms adv_defeq", text)
            self.assertNotIn("#print axioms adv_iff", text)
            # the audit runs against the very theorem the row reports
            self.assertEqual(lean_probe.theorem_for_probe(path), "adv_defeq")
            self.assertEqual(text.splitlines()[probe_line - 1],
                             "theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl")

    def test_iff_probe_audits_its_own_theorem(self):
        with tempfile.TemporaryDirectory() as tmp:
            text, path, probe_line = self.build(tmp, "iff")
            self.assertIn("theorem adv_iff : adv_left ↔ adv_right := by", text)
            self.assertIn("#print axioms adv_iff", text)
            self.assertEqual(lean_probe.theorem_for_probe(path), "adv_iff")
            self.assertEqual(text.splitlines()[probe_line - 1],
                             "theorem adv_iff : adv_left ↔ adv_right := by")

    def test_write_probes_names_match_the_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = lean_probe.write_probes(Path(tmp), ["Mathlib"], STMT_A, STMT_B)
            for side, theorem in (("defeq", "adv_defeq"), ("iff", "adv_iff")):
                self.assertTrue(info[side]["path"].name.endswith(f"-{side}.lean"))
                self.assertEqual(lean_probe.theorem_for_probe(info[side]["path"]),
                                 theorem)
                text = info[side]["path"].read_text(encoding="utf-8")
                self.assertIn(f"#print axioms {theorem}", text)

    def test_probe_shape_change_bumps_the_probe_version(self):
        # PROBE_VERSION guards the result cache: a cached pre-audit `ok` must
        # never be replayed as verified evidence, and the version is part of the
        # cache validity check (`PairCache` discards the file when it changes).
        self.assertNotEqual(lean_probe.PROBE_VERSION, "1.2.1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            env = {"lean_version": "v1"}
            cache = run_check.PairCache(path, env)
            cache.put("k", {"defeq": {"outcome": "ok"}, "iff": {"outcome": "ok"}})
            cache.flush()
            old = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(old["versions"]["probe"], lean_probe.PROBE_VERSION)
            old["versions"]["probe"] = "1.2.1"  # a cache written before the audit
            path.write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(run_check.PairCache(path, env).data, {})


class UserProofTemplateTests(unittest.TestCase):
    """The user-proof file keeps the fixed theorem, and never invents a body."""

    def user_file(self, proof, **probe_cfg):
        return run_check._user_iff_file([], STMT_A, STMT_B, proof, probe_cfg)

    def test_fixed_theorem_and_axiom_line(self):
        text, _spans, probe_line = self.user_file("exact Iff.rfl")
        lines = text.splitlines()
        self.assertIn("theorem adv_iff : adv_left ↔ adv_right := by", lines)
        self.assertEqual(lines[-1], "#print axioms adv_iff")
        self.assertEqual(lines[probe_line - 1],
                         "theorem adv_iff : adv_left ↔ adv_right := by")
        self.assertEqual(lean_probe.theorem_for_probe("pair-x-user-iff.lean"),
                         "adv_iff")

    def test_multiline_proof_is_indented_under_the_theorem(self):
        text, _spans, _line = self.user_file("constructor\nexact Iff.rfl")
        body = text.splitlines()
        start = body.index("theorem adv_iff : adv_left ↔ adv_right := by")
        self.assertEqual(body[start + 1], "  constructor")
        self.assertEqual(body[start + 2], "  exact Iff.rfl")

    def test_no_synthesized_sorry_body(self):
        # The template used to write `sorry` when the proof had no lines: a
        # Lean failure after that point was a synthetic proof of this tool's
        # making, not the user's. A proof with no content is refused instead.
        with self.assertRaises(lean_probe.UnsafeEmbedding):
            self.user_file("\n\n")
        text, _spans, _line = self.user_file("admit")
        self.assertNotIn("sorry", text)

    def test_empty_proof_is_refused_before_the_file_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            args = SimpleNamespace(timeout=10)
            env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
            cache = run_check.PairCache(None, {})
            pair = {"relation": "explicit-pair", "parent_task_id": "P",
                    "ids": ["a", "b"], "statements": [STMT_A, STMT_B],
                    "imports": [], "probe": {}, "iff_proof": "   "}
            with mock.patch.object(lean_probe, "run_probe") as runner:
                result, _key = run_check._user_iff_probe(
                    pair, args, env, cache, probe_dir, None)
            self.assertEqual(result["reason"], "unsafe-embedding")
            runner.assert_not_called()  # nothing reached Lean
            self.assertEqual(list(probe_dir.iterdir()), [])

    def test_admit_in_a_user_proof_is_sorry_not_ok(self):
        # Lean compiles `admit` with exit 0; sorryAx in the report must reject
        # it before the whitelist check could ever accept the rest.
        with tempfile.TemporaryDirectory() as tmp:
            # The fake-lean script lives outside the probe dir so the probe-dir
            # inventory below counts probe files only.
            cmd = fake_lean(tmp, emit(
                "'adv_iff' depends on axioms: [sorryAx]"), name="fake-lean-sorry.py")
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            env = SimpleNamespace(lean_cmd=cmd, lean_dir=None)
            args = SimpleNamespace(timeout=30)
            pair = {"relation": "explicit-pair", "parent_task_id": "P",
                    "ids": ["a", "b"], "statements": [STMT_A, STMT_B],
                    "imports": [], "probe": {}, "iff_proof": "admit"}
            result, _key = run_check._user_iff_probe(
                pair, args, env, run_check.PairCache(None, {}), probe_dir, None)
            self.assertEqual(result["outcome"], "sorry")
            self.assertEqual(result["reason"], "sorry-detected")
            self.assertNotIn("artifact", result)
            # the file itself is the fixed shape, and it is never an artifact
            written = list(probe_dir.iterdir())
            self.assertEqual(len(written), 1)
            self.assertIn("#print axioms adv_iff",
                          written[0].read_text(encoding="utf-8"))

    def test_user_proof_with_a_foreign_axiom_is_refused_end_to_end(self):
        # The statement may not declare an axiom, but a manifest `import` can
        # bring one in: then a "proved" row would rest on an assumption nobody
        # agreed to, so the row must degrade to unknown.
        with tempfile.TemporaryDirectory() as tmp:
            cmd = fake_lean(tmp, emit(
                "'adv_iff' depends on axioms: [propext, myImportedAxiom]"))
            env = SimpleNamespace(lean_cmd=cmd, lean_dir=None)
            args = SimpleNamespace(timeout=30)
            pair = {"relation": "explicit-pair", "parent_task_id": "P",
                    "ids": ["a", "b"], "statements": [STMT_A, STMT_B],
                    "imports": ["Evil"], "probe": {},
                    "iff_proof": "exact ⟨fun _ => trivial, fun _ => trivial⟩"}
            result, _key = run_check._user_iff_probe(
                pair, args, env, run_check.PairCache(None, {}), Path(tmp), None)
            self.assertEqual(result["outcome"], "failed")
            self.assertEqual(result["reason"], "unexpected-axiom")
            self.assertNotIn("artifact", result)


class GeneratedNameIsolationTests(unittest.TestCase):
    """A statement may not refer to the names the probe itself declares."""

    def test_references_to_generated_declarations_are_refused(self):
        for bad in (
            "adv_left = True",
            "∀ x, adv_right",
            "adv_defeq",
            "adv_iff ↔ True",
            "(adv_left)",
            "True ∧ Classical.choice (adv_iff)",  # dotted access still counted
            "def adv_left : Prop := True",        # also a banned keyword
        ):
            with self.assertRaises(lean_probe.UnsafeEmbedding, msg=bad):
                lean_probe.check_embeddable(bad)

    def test_similar_binder_names_are_not_mistaken(self):
        # Only the exact generated names are reserved; a binder called `adv`
        # or `left` or `my_adv_left` is ordinary user text.
        for good in ("∀ adv : Prop, adv", "∀ left : Prop, left",
                     "∀ my_adv_left : Prop, my_adv_left",
                     "∀ advLeft : Prop, advLeft"):
            self.assertEqual(lean_probe.check_embeddable(good), good, msg=good)

    def test_generated_names_constant_covers_every_emitted_declaration(self):
        self.assertEqual(lean_probe.GENERATED_NAMES,
                         frozenset({"adv_left", "adv_right", "adv_defeq", "adv_iff"}))

    def test_write_probes_refuses_before_touching_the_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            with self.assertRaises(lean_probe.UnsafeEmbedding):
                lean_probe.write_probes(probe_dir, [], "adv_left = True", "True")
            self.assertEqual(list(probe_dir.iterdir()), [])

    def test_pair_with_self_referencing_statement_degrades_to_unknown(self):
        # The manifest path: an unsafe embedding is `unknown`, not a verdict,
        # and nothing was executed.
        with tempfile.TemporaryDirectory() as tmp:
            env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
            args = SimpleNamespace(timeout=10)
            pair = {"relation": "explicit-pair", "parent_task_id": "P",
                    "ids": ["a", "b"], "statements": ["adv_iff", "True"],
                    "imports": [], "probe": {}, "iff_proof": None}
            with mock.patch.object(lean_probe, "run_probe") as runner:
                defeq, iff, artifact, _key = run_check._probe_pair(
                    pair, args, env, run_check.PairCache(None, {}), Path(tmp), None)
            runner.assert_not_called()
            self.assertEqual(defeq["reason"], "unsafe-embedding")
            self.assertEqual(iff["reason"], "unsafe-embedding")
            self.assertIsNone(artifact)
            self.assertEqual(report_mod.pair_level(defeq, iff),
                             ("unknown", "unsafe-embedding"))


class BothLayersEndToEndTests(unittest.TestCase):
    """A fake Lean covering both layers at once: verified rows carry evidence."""

    # One Lean process checks one file and emits exactly one axiom report.
    VERIFIED = ("import sys\n"
                "if sys.argv[-1].endswith('-defeq.lean'):\n"
                "    print(\"'adv_defeq' does not depend on any axioms\")\n"
                "else:\n"
                "    print(\"'adv_iff' depends on axioms: [propext, Classical.choice, Quot.sound]\")\n")

    def pair(self, stmt_i=STMT_A, stmt_j=STMT_B):
        return {"relation": "explicit-pair", "parent_task_id": "P",
                "ids": ["a", "b"], "statements": [stmt_i, stmt_j],
                "imports": [], "probe": {}, "iff_proof": None}

    def probe(self, body, **pair_kw):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            cmd = fake_lean(tmp, body)
            env = SimpleNamespace(lean_cmd=cmd, lean_dir=None)
            args = SimpleNamespace(timeout=30)
            pair = dict(self.pair(**pair_kw))
            defeq, iff, artifact, _key = run_check._probe_pair(
                pair, args, env, run_check.PairCache(None, {}), probe_dir, None)
            return defeq, iff, artifact, probe_dir

    def test_verified_pair_reports_both_theorems_and_axioms(self):
        defeq, iff, artifact, _dir = self.probe(self.VERIFIED)
        self.assertEqual(defeq["outcome"], "ok")
        self.assertEqual(defeq["theorem"], "adv_defeq")
        self.assertEqual(defeq["axioms"], [])
        self.assertEqual(iff["outcome"], "ok")
        self.assertEqual(iff["theorem"], "adv_iff")
        self.assertEqual(iff["axioms"],
                         ["propext", "Classical.choice", "Quot.sound"])
        self.assertEqual(artifact,
                         lean_probe.pair_key(STMT_A, STMT_B) + "-defeq.lean")
        self.assertEqual(report_mod.pair_level(defeq, iff), ("defeq", None))

    def test_silent_lean_yields_no_verified_row_for_either_layer(self):
        defeq, iff, artifact, _dir = self.probe(emit())
        self.assertEqual({defeq["reason"], iff["reason"]}, {"axiom-report-missing"})
        self.assertIsNone(artifact)
        self.assertEqual(report_mod.pair_level(defeq, iff),
                         ("unknown", "axiom-report-missing"))

    def test_foreign_axiom_yields_no_verified_row(self):
        defeq, iff, artifact, _dir = self.probe(
            "import sys\n"
            "name = 'adv_defeq' if sys.argv[-1].endswith('-defeq.lean') else 'adv_iff'\n"
            "print(f\"'{name}' depends on axioms: [myBadAxiom]\")\n")
        self.assertEqual({defeq["reason"], iff["reason"]}, {"unexpected-axiom"})
        self.assertIsNone(artifact)

    def test_a_report_for_the_wrong_layer_does_not_verify_this_layer(self):
        # Only the iff report is printed: the defeq row has no evidence, so the
        # pair can never be labelled `defeq`; it degrades to the iff-proved
        # row whose artifact is the iff file the report actually audited.
        defeq, iff, artifact, _dir = self.probe(emit(
            "'adv_iff' does not depend on any axioms"))
        self.assertEqual(defeq["reason"], "axiom-report-missing")
        self.assertEqual(iff["outcome"], "ok")
        self.assertEqual(artifact,
                         lean_probe.pair_key(STMT_A, STMT_B) + "-iff.lean")
        self.assertEqual(report_mod.pair_level(defeq, iff), ("iff-proved", None))

    def test_resource_limit_and_parse_failures_keep_their_classification(self):
        # Nonzero exits are Lean's own verdicts; the audit never rewrites them.
        defeq, iff, _artifact, _dir = self.probe(
            "print('maximum heartbeats exceeded')\nraise SystemExit(1)")
        self.assertEqual(defeq["outcome"], "failed")
        self.assertEqual(iff["outcome"], "failed")


class OutputTracingTests(unittest.TestCase):
    """The sanitized, truncated copy is never what the audit reads."""

    def test_long_output_is_still_audited_from_the_raw_text(self):
        # The real report sits after 10k of filler: the captured output reaches
        # the audit whole, while the report copy stays bounded.
        body = "print('x' * 10000)\n" + emit(
            "'adv_iff' depends on axioms: [propext]")
        result = run_probe_captured(body)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["axioms"], ["propext"])
        self.assertLessEqual(len(result["output"]),
                             lean_probe.MAX_OUTPUT_CHARS + 200)
        self.assertIn("[truncated", result["output"])

    def test_filler_before_the_report_does_not_break_matching(self):
        body = "print('p.lean:1:0: warning: noise\\n' + 'y' * 500)\n" + emit(
            "'adv_iff' does not depend on any axioms")
        self.assertEqual(run_probe_captured(body)["outcome"], "ok")


class ReasonVocabularyTests(unittest.TestCase):
    """New reasons must not crash the report renderer."""

    def test_explain_tolerates_unknown_reasons(self):
        row = report_mod.pair_row("P", "explicit-pair", "a", "b", "unknown",
                                  "unexpected-axiom", STMT_A, STMT_B)
        self.assertEqual(row["detail"]["reason"], "unexpected-axiom")
        self.assertIn("not a non-equivalence verdict", row["explanation"])
        # render_text must survive a row whose reason has no explanation entry.
        report = {"schema": report_mod.REPORT_SCHEMA,
                  "checker": {}, "resource_limits": {}, "pairs": [row]}
        self.assertIn("unknown/unexpected-axiom",
                      report_mod.render_text(report))


if __name__ == "__main__":
    unittest.main()
