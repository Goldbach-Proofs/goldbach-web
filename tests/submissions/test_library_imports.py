import unittest

from deploy.web.control_plane import policy


class LibraryImports(unittest.TestCase):
    def test_registered_only(self):
        path = "lean/Conjectures/Goldbach/Example.lean"
        def guard(mod):
            code = f"import {mod}\ntheorem Conjectures.Goldbach.Example : True := by trivial\n"
            return policy.static_guard_files({path: code.encode()}, entry_file=path, kind="prove",
                                             task_imports=[], verified_modules=set())
        for mod in ("TateCurvesTheta", "Iut4Sec1", "FormalSchemes", "AllEvenOnePlusFour",
                    "AnalyticNumberTheory", "BuchstabSwitching", "ResearchSupport.DeltaGln.NativeMain", "GaussianModel.Signature",
                    "AutomorphicForms.GeneralLinear.Proofs.RationalPlaces.Main", "Main"):
            result = guard(mod)
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["uses_grh"])
        self.assertFalse(guard("GaussianModel.Unknown")["ok"])
        self.assertFalse(guard("ResearchSupport.DeltaGln.Unknown")["ok"])
        self.assertFalse(guard("Mathlib")["uses_grh"])

    def test_cli_names_and_hint_coverage(self):
        doc = policy.export_policy_document("a" * 64)
        hints = doc["always_allowed_import_prefixes"]
        for module, name in policy.MODULES.items():
            hint = policy._library_hint(module)
            self.assertIn(hint, hints)
            self.assertIn(hint, doc["lean_libraries"][name]["imports"])
            self.assertTrue(module == hint or (hint.endswith(".") and module.startswith(hint)))
        self.assertIn("AllEvenOnePlusFour", hints)
        self.assertNotIn("ResearchSupport.", hints)
        self.assertFalse(policy.is_import_allowed(
            "AllEvenOnePlusFour.Unknown", task_imports=[], verified_modules=set(), bundle_modules=set()))
