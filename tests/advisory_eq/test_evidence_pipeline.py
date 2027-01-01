"""Exercise the full reporting path with controlled Lean process transcripts.

These tests check orchestration, not mathematics. The real fixture matrix
checks the same contract on the pinned Lean toolchain.
"""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from deploy.advisory_eq import MANIFEST_SCHEMA, run_check, sandbox


class EvidencePipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lean = self.root / "lean"
        self.lean.mkdir()
        self.manifest = self.root / "manifest.json"
        self.probes = self.root / "probes"
        self.out = self.root / "report.json"
        self.parent = {
            "parent_task_id": "P", "imports": ["Init"],
            "candidates": [{"task_id": "a", "statement": "True"},
                           {"task_id": "b", "statement": "(True)"}],
            "explicit_pairs": [["a", "b"]],
        }
        self.argv = ["--manifest", str(self.manifest), "--lean-dir", str(self.lean),
                     "--probe-dir", str(self.probes), "--out", str(self.out),
                     "--sandbox-memory-mb", "0"]

    def check_run(self, transcript, *options):
        doc = {"schema": MANIFEST_SCHEMA, "parents": [self.parent]}
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        calls = []

        def invoke(argv, **kwargs):
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, "Lean (version 4.36.0)", "")
            path = Path(argv[-1])
            calls.append((path, argv))
            self.assertIn("import Init\n", path.read_text(encoding="utf-8"))
            code, output = transcript(path)
            return subprocess.CompletedProcess(argv, code, output, "")

        with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=True), \
                mock.patch.object(subprocess, "run", side_effect=invoke), redirect_stdout(io.StringIO()):
            code = run_check.run([*self.argv, *options])
        return code, json.loads(self.out.read_text(encoding="utf-8")), calls

    def test_audited_artifact_is_the_actual_winning_probe(self):
        def ok(path):
            name = "adv_defeq" if path.name.endswith("-defeq.lean") else "adv_iff"
            return 0, f"'{name}' does not depend on any axioms\n"

        code, report, calls = self.check_run(ok)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        row, = report["pairs"]
        self.assertEqual(row["check_level"], "defeq")
        path = self.probes / row["proof_artifact"]
        self.assertEqual(path, calls[0][0])
        self.assertIn("#print axioms adv_defeq", path.read_text(encoding="utf-8"))
        self.assertEqual(row["proof_artifact_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(report["provenance"]["manifest_sha256"],
                         hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        for source, argv in calls:
            self.assertIn(["--ro-bind", str(source), str(source)],
                          [argv[i:i + 3] for i in range(len(argv))])
            self.assertNotIn(str(self.probes), argv)
        self.assertEqual(row["detail"]["defeq_probe"]["theorem"], "adv_defeq")
        self.assertEqual(row["detail"]["defeq_probe"]["axioms"], [])
        self.assertTrue(row["proof_success"])
        self.assertTrue(report["coverage_complete"])
        self.assertTrue(report["process_success"])
        self.assertTrue(report["audit_success"])

    def test_missing_evidence_does_not_survive_a_warm_cache(self):
        self.parent["explicit_pairs"] = [{"pair": ["a", "b"], "iff_proof": "exact Iff.rfl"}]
        options = ("--cache-file", str(self.root / "cache.json"))
        _, warm, _ = self.check_run(lambda _: (0, "'adv_iff' depends on axioms: [propext]"), *options)
        self.assertEqual(warm["pairs"][0]["check_level"], "iff-proved")
        for flags in (options, ()):
            with self.subTest(cache=bool(flags)):
                _, report, calls = self.check_run(lambda _: (0, ""), *flags)
                self.assertEqual(len(calls), 1)
                row, = report["pairs"]
                self.assertEqual(row["check_level"], "unknown")
                self.assertIsNone(row["proof_artifact"])
                self.assertFalse(row["proof_success"])
                self.assertFalse(report["audit_success"])
                self.assertFalse(report["coverage_complete"])

    def test_only_a_single_complete_clean_theorem_report_is_acceptable(self):
        self.parent["explicit_pairs"] = [{"pair": ["a", "b"], "iff_proof": "exact Iff.rfl"}]
        good = "'adv_iff' does not depend on any axioms"
        for output in (good + " (partial)", "note: " + good, "error: error from tool\n" + good,
                       good + "\n'other' depends on axioms: [extra]",
                       good + "\n'adv_iff' depends on axioms: [truncated",
                       "'adv_iff' depends on axioms: [propext, propext]"):
            with self.subTest(output=output):
                _, report, _ = self.check_run(lambda _: (0, output))
                row, = report["pairs"]
                self.assertEqual(row["check_level"], "unknown")
                self.assertFalse(row["proof_success"])
                self.assertFalse(report["coverage_complete"])

    def test_missing_or_changed_artifact_cannot_be_reported_as_proof(self):
        def changed(path):
            path.write_text("-- no longer the probe\n", encoding="utf-8")
            name = "adv_defeq" if path.name.endswith("-defeq.lean") else "adv_iff"
            return 0, f"'{name}' does not depend on any axioms\n"

        _, report, _ = self.check_run(changed)
        row, = report["pairs"]
        self.assertEqual(row["check_level"], "unknown")
        self.assertEqual(row["detail"]["reason"], "artifact-mismatch")
        self.assertIsNone(row["proof_artifact"])
        self.assertFalse(report["audit_success"])

    def _defeq_mismatch_at(self, path, line):
        """Calibrated Lean 4.36 Iff.rfl mismatch, located at an absolute path."""
        return (f"{path}:{line}:44: error: Type mismatch\n  Iff.rfl\nhas type\n"
                "  ?m.1 ↔ ?m.1\nbut is expected to have type\n"
                "  adv_left ↔ adv_right\n")

    def _defeq_probe_line(self, path):
        lines = path.read_text(encoding="utf-8").splitlines()
        return next(i for i, s in enumerate(lines, 1) if s.startswith("theorem adv_defeq"))

    def _probe_path(self, path):
        """Absolute synthetic probe path with exactly three segments.

        Three segments is the shortest shape the scrubber treats as a path, so
        two files in the same directory differ ONLY in the segment a collapsing
        scrubber overwrites.
        """
        return f"/advprobe/probeart/{path.name}"

    def _raw_probe_needles(self, path):
        """Every raw text a stored transcript must not leak back out."""
        synthetic = self._probe_path(path)
        return [synthetic, synthetic.rsplit("/", 1)[1], "advprobe", "probeart",
                str(path), path.name, path.stem]

    def test_same_file_print_axioms_companion_stays_a_defeq_observation(self):
        # The generated `#print axioms adv_defeq` sits two lines below the
        # theorem in the SAME file: that companion is the mismatch's own
        # fallout, so the pair keeps its not-defeq observation — the row stays
        # unknown and this is explicitly not an infrastructure failure.
        def transcript(path):
            if path.name.endswith("-iff.lean"):
                return 1, f"{self._probe_path(path)}:13:2: error: unsolved goals\n"
            line = self._defeq_probe_line(path)
            probe = self._probe_path(path)
            return 1, (self._defeq_mismatch_at(probe, line)
                       + f"{probe}:{line + 2}:14: error: unknown constant 'adv_defeq'\n")

        _, report, _ = self.check_run(transcript)
        row, = [r for r in report["pairs"] if r["check_level"] not in ("exact", "token-pattern")]
        defeq = row["detail"]["defeq_probe"]
        self.assertEqual(row["check_level"], "unknown")
        self.assertEqual(defeq["reason"], "not-defeq")
        self.assertEqual(row["detail"]["reason"], "not-defeq")
        self.assertTrue(report["process_success"])
        self.assertFalse(report["audit_success"])
        self.assertIn("<path>", defeq["output"])

    def test_foreign_file_companion_is_a_tool_failure_not_a_defeq_observation(self):
        # Same diagnostic shape, but the second error comes from a DIFFERENT
        # file at the same depth. Sanitizing must keep the two files
        # distinguishable: fold both onto one placeholder and the evidence gate
        # reads a foreign diagnostic as its own print fallout.
        def transcript(path):
            if path.name.endswith("-iff.lean"):
                return 1, f"{self._probe_path(path)}:13:2: error: unsolved goals\n"
            line = self._defeq_probe_line(path)
            other = self._probe_path(path).replace("-defeq.lean", "-other.lean")
            return 1, (self._defeq_mismatch_at(self._probe_path(path), line)
                       + f"{other}:{line + 2}:14: error: unknown constant 'adv_defeq'\n")

        _, report, _ = self.check_run(transcript)
        row, = [r for r in report["pairs"] if r["check_level"] not in ("exact", "token-pattern")]
        defeq = row["detail"]["defeq_probe"]
        self.assertEqual(defeq["outcome"], "failed")
        self.assertEqual(defeq["reason"], "tool-failed")
        self.assertEqual(row["check_level"], "unknown")
        self.assertEqual(row["detail"]["reason"], "tool-failed")
        self.assertFalse(report["process_success"])
        self.assertFalse(report["coverage_complete"])

    def test_report_and_cache_hold_no_raw_probe_path(self):
        # The sanitized copy is what reaches disk: neither the report nor the
        # diagnostic cache may carry the probe's absolute path or its segments.
        cache_file = self.root / "cache.json"
        # Keep the defeq probe in play (no user-supplied proof) so its sanitized
        # output is what the report and the cache store.
        self.parent["explicit_pairs"] = [["a", "b"]]

        def transcript(path):
            if path.name.endswith("-iff.lean"):
                return 1, f"{self._probe_path(path)}:13:2: error: unsolved goals\n"
            line = self._defeq_probe_line(path)
            probe = self._probe_path(path)
            return 1, (self._defeq_mismatch_at(probe, line)
                       + f"{probe}:{line + 2}:14: error: unknown constant 'adv_defeq'\n")

        _, report, calls = self.check_run(transcript, "--cache-file", str(cache_file))
        defeq_path, = [path for path, _ in calls if path.name.endswith("-defeq.lean")]
        needles = self._raw_probe_needles(defeq_path) + [str(self.probes.resolve())]
        row, = [r for r in report["pairs"] if r["check_level"] not in ("exact", "token-pattern")]
        stored = row["detail"]["defeq_probe"]["output"]
        self.assertIn("<path>", stored)
        for label, payload in (("report.json", self.out), ("cache.json", cache_file)):
            with self.subTest(label=label):
                text = payload.read_text(encoding="utf-8")
                for needle in needles:
                    self.assertNotIn(needle, text, f"{label} leaks {needle}")

    def test_failure_needs_the_exact_diagnostic_and_a_normal_lean_exit(self):
        mismatch = ("error: Type mismatch\n  Iff.rfl\nhas type\n  ?m.1 ↔ ?m.1\n"
                    "but is expected to have type\n  adv_left ↔ adv_right\n")
        for code, prefix, suffix in ((1, "error: unrelated\n", ""), (1, "", "error: another failure\n"),
                                     (1, "", "x" * 5000 + "\nf.lean:12:0: error: more\n"),
                                     (125, "", ""), (1, "", "uncaught exception: internal error\n")):
            with self.subTest(code=code, prefix=prefix, length=len(suffix)):
                def failure(path):
                    if path.name.endswith("-iff.lean"):
                        return 1, "f.lean:12:0: error: unsolved goals\n"
                    lines = path.read_text(encoding="utf-8").splitlines()
                    line = next(i for i, s in enumerate(lines, 1) if s.startswith("theorem adv_defeq"))
                    return code, f"f.lean:{line}:44: {prefix}{mismatch}{suffix}"

                _, report, _ = self.check_run(failure)
                row, = report["pairs"]
                self.assertEqual(row["check_level"], "unknown")
                self.assertNotEqual(row["detail"]["defeq_probe"]["reason"], "not-defeq")
                self.assertFalse(report["coverage_complete"])

    def test_cap_records_the_unchecked_target_without_executing_it(self):
        code, report, calls = self.check_run(lambda _: self.fail("unexpected probe"), "--max-pairs", "0")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])
        self.assertEqual(report["pairs"][0]["detail"]["reason"], "skipped-cap")
        self.assertTrue(report["process_success"])
        self.assertFalse(report["coverage_complete"])
        self.assertFalse(report["audit_success"])

    def test_rejected_manifest_run_never_starts_lean_even_for_version(self):
        self.manifest.write_text(json.dumps({"schema": MANIFEST_SCHEMA, "parents": [self.parent]}),
                                 encoding="utf-8")
        with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=False), \
                mock.patch.object(subprocess, "run") as invoke:
            self.assertEqual(run_check.run(self.argv), 2)
        invoke.assert_not_called()
        self.assertFalse(self.probes.exists())
