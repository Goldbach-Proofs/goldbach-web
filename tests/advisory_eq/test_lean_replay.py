"""Opt-in checks on the actual pinned toolchain, in the Lean matrix job."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from deploy.advisory_eq import MANIFEST_SCHEMA, lean_probe, run_check, sandbox


@unittest.skipUnless(os.environ.get("ADVISORY_EQ_LEAN_DIR"), "requires the opt-in Lean matrix")
class LeanReplayTests(unittest.TestCase):
    def setUp(self):
        self.lean = Path(os.environ["ADVISORY_EQ_LEAN_DIR"]).resolve(strict=True)
        self.assertTrue(sandbox.BubblewrapSandbox.available(), "matrix requires working bubblewrap")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_kernel_acceptance_with_extra_axiom_is_not_a_verified_result(self):
        # A valid theorem *relative to* a custom axiom passes the kernel.
        # It must fail our stricter audit, not merely fail to elaborate.
        sb = sandbox.BubblewrapSandbox(self.lean, self.root, extra_ro=[Path.home() / ".elan"])
        self.addCleanup(sb.close)
        path = self.root / "extra-iff.lean"
        path.write_text("import Init\naxiom extra : False\n"
                        "theorem adv_iff : True ↔ False := ⟨fun _ => extra, fun _ => True.intro⟩\n"
                        "#print axioms adv_iff\n", encoding="utf-8", newline="\n")
        result = lean_probe.run_probe(["lake", "env", "lean"], path, 120, cwd=self.lean, sandbox=sb)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("'adv_iff' depends on axioms: [extra]", result["output"])
        self.assertEqual(result["outcome"], "failed", result)
        self.assertIn("axiom", result["reason"])

    def test_cache_modes_recheck_positive_negative_and_user_proof(self):
        # Two proofs of the same pair target different results. Their artifacts
        # and verdicts must not depend on thread scheduling or cache state.
        doc = {"schema": MANIFEST_SCHEMA, "parents": [{
            "parent_task_id": "P", "imports": ["Init"],
            "candidates": [{"task_id": "a", "statement": "True"},
                           {"task_id": "b", "statement": "(True)"},
                           {"task_id": "c", "statement": "False"}],
            "explicit_pairs": [["a", "b"], ["a", "c"],
                               {"pair": ["a", "b"], "iff_proof": "exact Iff.rfl"},
                               {"pair": ["a", "b"], "iff_proof": "admit"}],
        }]}
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(doc), encoding="utf-8")
        options = ["--cache-file", str(self.root / "cache.json")]
        previous = None
        for mode, flags in (("off", []), ("cold", options), ("warm", options)):
            with self.subTest(mode=mode):
                out = self.root / f"{mode}.json"
                probes = self.root / mode
                code = run_check.run(["--lean-dir", str(self.lean), "--manifest", str(manifest),
                                      "--probe-dir", str(probes), "--out", str(out), "--jobs", "4", *flags])
                self.assertEqual(code, 0)
                report = json.loads(out.read_text(encoding="utf-8"))
                results = []
                for row in report["pairs"]:
                    detail = row["detail"]
                    results.append((row["check_level"], detail.get("reason"), row["proof_success"]))
                    if row["proof_success"]:
                        data = (probes / row["proof_artifact"]).read_bytes()
                        self.assertEqual(hashlib.sha256(data).hexdigest(), row["proof_artifact_sha256"])
                self.assertCountEqual(results, [("defeq", None, True), ("iff-proved", None, True),
                                                ("unknown", "not-defeq", False),
                                                ("unknown", "sorry-detected", False)])
                self.assertEqual(len(list(probes.glob("*.lean"))), 6)
                if previous is not None:
                    self.assertEqual(results, previous)
                previous = results
