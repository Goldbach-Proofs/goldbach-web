"""Import-policy tests for trusted ResearchSupport.Numerics modules."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import policy  # noqa: E402


class NumericsImportPolicyTests(unittest.TestCase):
    def _allowed(self, module: str) -> bool:
        return policy.is_import_allowed(
            module,
            task_imports=set(),
            verified_modules=set(),
            bundle_modules=set(),
        )

    def test_numerics_modules_are_allowed_without_task_or_verified_registration(self) -> None:
        modules = (
            "ResearchSupport.Numerics.PsiBethe",
            "ResearchSupport.Numerics.ButheTable1",
            "ResearchSupport.Numerics.ApPsiBmor",
            "ResearchSupport.Numerics.ApPsiBmorSqrt",
            "ResearchSupport.Numerics.BmorPerQ",
            "ResearchSupport.Numerics.BklnwTable8",
            "ResearchSupport.Numerics.Sub.DeepModule",
        )
        for module in modules:
            with self.subTest(module=module):
                self.assertTrue(self._allowed(module))

    def test_numerics_prefix_does_not_admit_lookalikes_or_unregistered_modules(self) -> None:
        modules = (
            "ResearchSupport.Numerics",
            "ResearchSupport.NumericsX",
            "ResearchSupport.NumericsX.PsiBethe",
            "ResearchSupport.NumericsOther.PsiBethe",
            "ResearchSupport.NumericsExtra",
            "ResearchSupport.PsiBethe",
            "Conjectures.Unregistered",
        )
        for module in modules:
            with self.subTest(module=module):
                self.assertFalse(self._allowed(module))

    def test_static_guard_accepts_numerics_import_and_exports_prefix(self) -> None:
        entry = "lean/Conjectures/Cuts/TaskExample.lean"
        source = (
            "import Mathlib.NumberTheory.Chebyshev\n"
            "import ResearchSupport.Numerics.PsiBethe\n"
            "theorem Conjectures.Cuts.TaskExample : True := trivial\n"
        ).encode("utf-8")
        result = policy.static_guard_files(
            {entry: source},
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )
        self.assertTrue(result["ok"], result["errors"])
        self.assertIn("ResearchSupport.Numerics.PsiBethe", result["imports"])

        doc = policy.export_policy_document("0" * 64)
        self.assertIn("ResearchSupport.Numerics.", doc["always_allowed_import_prefixes"])


if __name__ == "__main__":
    unittest.main()
