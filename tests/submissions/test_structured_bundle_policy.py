"""Unit tests for the 128 KiB per-file ceiling and structured bundle guardrails."""

from __future__ import annotations

import hashlib
import sys
import unittest

from tests import ROOT
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import policy  # noqa: E402
from deploy.web.desk.protocol import MAX_PROOF_FILE_BYTES, submission_files_digest, valid_folder_submission  # noqa: E402


class TestStructuredBundlePolicy(unittest.TestCase):
    def test_single_file_limit_is_128_kib(self) -> None:
        self.assertEqual(policy.MAX_FILE_BYTES, 128 * 1024)
        self.assertEqual(MAX_PROOF_FILE_BYTES, 128 * 1024)
        self.assertEqual(policy.MAX_SUBDIR_DEPTH, 3)

        doc = policy.export_policy_document("0" * 64)
        self.assertEqual(doc["max_file_bytes"], 128 * 1024)
        self.assertEqual(doc["max_subdir_depth"], 3)

    def test_rejects_monolithic_file_over_128_kib(self) -> None:
        entry = "lean/Conjectures/Goldbach/BigProof.lean"
        padding = "\n".join(f"-- pad {i:06d}" for i in range(12000))
        src = ("import Mathlib\ntheorem Conjectures.Goldbach.BigProof : True := trivial\n" + padding).encode("utf-8")
        self.assertGreater(len(src), 128 * 1024)

        res = policy.static_guard_files(
            {entry: src},
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertFalse(res["ok"])
        self.assertTrue(any("128 KiB" in e for e in res["errors"]), res["errors"])

    def test_accepts_structured_multi_file_bundle_over_128_kib_total(self) -> None:
        entry = "lean/Conjectures/Goldbach/SplitProof.lean"
        helper1 = "lean/Conjectures/Goldbach/SplitProof/PartA.lean"
        helper2 = "lean/Conjectures/Goldbach/SplitProof/Sub/PartB.lean"
        pad = ("-- " + "x" * 76 + "\n") * 1000  # ~80 KiB per file
        files = {
            helper1: (
                "import Mathlib\n" + pad + "lemma helperA : True := trivial\n"
            ).encode("utf-8"),
            helper2: (
                "import Mathlib\nimport Conjectures.Goldbach.SplitProof.PartA\n"
                + pad
                + "lemma helperB : True := helperA\n"
            ).encode("utf-8"),
            entry: (
                "import Mathlib\nimport Conjectures.Goldbach.SplitProof.Sub.PartB\n"
                "theorem Conjectures.Goldbach.SplitProof : True := helperB\n"
            ).encode("utf-8"),
        }
        self.assertGreater(sum(len(v) for v in files.values()), 128 * 1024)
        res = policy.static_guard_files(
            files,
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertTrue(res["ok"], res["errors"])

    def test_rejects_excessive_subdir_depth_cycle_and_unreachable(self) -> None:
        entry = "lean/Conjectures/Goldbach/TreeCheck.lean"
        deep = "lean/Conjectures/Goldbach/TreeCheck/A/B/C/D/Leaf.lean"
        res_deep = policy.static_guard_files(
            {
                entry: b"import Mathlib\nimport Conjectures.Goldbach.TreeCheck.A.B.C.D.Leaf\ntheorem Conjectures.Goldbach.TreeCheck : True := trivial\n",
                deep: b"import Mathlib\nlemma leaf : True := trivial\n",
            },
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertFalse(res_deep["ok"])
        self.assertTrue(any("depth" in e for e in res_deep["errors"]), res_deep["errors"])

        # Unreachable helper
        res_unreach = policy.static_guard_files(
            {
                entry: b"import Mathlib\ntheorem Conjectures.Goldbach.TreeCheck : True := trivial\n",
                "lean/Conjectures/Goldbach/TreeCheck/Orphan.lean": b"import Mathlib\nlemma orphan : True := trivial\n",
            },
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertFalse(res_unreach["ok"])
        self.assertTrue(any("unreachable" in e for e in res_unreach["errors"]), res_unreach["errors"])

        # Import cycle
        res_cycle = policy.static_guard_files(
            {
                entry: b"import Mathlib\nimport Conjectures.Goldbach.TreeCheck.A\ntheorem Conjectures.Goldbach.TreeCheck : True := trivial\n",
                "lean/Conjectures/Goldbach/TreeCheck/A.lean": b"import Mathlib\nimport Conjectures.Goldbach.TreeCheck.B\nlemma a : True := trivial\n",
                "lean/Conjectures/Goldbach/TreeCheck/B.lean": b"import Mathlib\nimport Conjectures.Goldbach.TreeCheck.A\nlemma b : True := trivial\n",
            },
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertFalse(res_cycle["ok"])
        self.assertTrue(any("cycle" in e for e in res_cycle["errors"]), res_cycle["errors"])

    def test_valid_folder_submission_enforces_128_kib_and_depth(self) -> None:
        entry = "lean/Conjectures/Goldbach/Demo.lean"
        helper = "lean/Conjectures/Goldbach/Demo/Helper.lean"
        sha = hashlib.sha256(b"x").hexdigest()

        ok_files = [
            {"bytes": 100, "path": entry, "sha256": sha},
            {"bytes": 128 * 1024, "path": helper, "sha256": sha},
        ]
        self.assertTrue(
            valid_folder_submission(
                {"files": ok_files, "kproof_sha256": None, "source_sha256": submission_files_digest(ok_files)},
                "prove",
                entry,
            )
        )

        too_big_files = [
            {"bytes": 100, "path": entry, "sha256": sha},
            {"bytes": 128 * 1024 + 1, "path": helper, "sha256": sha},
        ]
        self.assertFalse(
            valid_folder_submission(
                {"files": too_big_files, "kproof_sha256": None, "source_sha256": submission_files_digest(too_big_files)},
                "prove",
                entry,
            )
        )

        too_deep_files = [
            {"bytes": 100, "path": entry, "sha256": sha},
            {"bytes": 100, "path": "lean/Conjectures/Goldbach/Demo/A/B/C/D/Deep.lean", "sha256": sha},
        ]
        self.assertFalse(
            valid_folder_submission(
                {"files": too_deep_files, "kproof_sha256": None, "source_sha256": submission_files_digest(too_deep_files)},
                "prove",
                entry,
            )
        )

    def test_accepts_structured_multi_file_refute_bundle_across_server_and_cli(self) -> None:
        entry = "lean/Conjectures/Cuts/Refute0123456789abcdef01234567.lean"
        helper1 = "lean/Conjectures/Cuts/Refute0123456789abcdef01234567/Witness.lean"
        helper2 = "lean/Conjectures/Cuts/Refute0123456789abcdef01234567/Check/Verify.lean"
        pad = ("-- " + "r" * 76 + "\n") * 1000  # ~80 KiB per file
        files = {
            helper1: (
                "import Mathlib\n" + pad + "def witness : Nat := 0\n"
            ).encode("utf-8"),
            helper2: (
                "import Mathlib\nimport Conjectures.Cuts.Refute0123456789abcdef01234567.Witness\n"
                + pad
                + "lemma verify_witness : Not False := fun h => h\n"
            ).encode("utf-8"),
            entry: (
                "import Mathlib\nimport Conjectures.Cuts.Refute0123456789abcdef01234567.Check.Verify\n"
                "theorem Conjectures.Cuts.Refute0123456789abcdef01234567 : Not False := verify_witness\n"
            ).encode("utf-8"),
        }
        self.assertGreater(sum(len(v) for v in files.values()), 128 * 1024)

        # 1. Control-plane static guard accepts multi-file refute, still rejects multi-file cut.
        res = policy.static_guard_files(
            files,
            entry_file=entry,
            kind="refute",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertTrue(res["ok"], res["errors"])

        res_cut = policy.static_guard_files(
            files,
            entry_file=entry,
            kind="cut",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertFalse(res_cut["ok"])
        self.assertTrue(any("single Lean file" in e for e in res_cut["errors"]), res_cut["errors"])

        # 2. Desk folder submission protocol accepts multi-file refute, rejects mismatched kind or cut.
        manifest = [
            {"bytes": len(data), "path": path, "sha256": hashlib.sha256(data).hexdigest()}
            for path, data in sorted(files.items())
        ]
        body = {
            "kind": "refute",
            "files": manifest,
            "kproof_sha256": None,
            "source_sha256": submission_files_digest(manifest),
        }
        self.assertTrue(valid_folder_submission(body, "refute", entry))
        self.assertFalse(valid_folder_submission({**body, "kind": "prove"}, "refute", entry))
        self.assertFalse(valid_folder_submission({**body, "kind": "cut"}, "cut", entry))


if __name__ == "__main__":
    unittest.main()
