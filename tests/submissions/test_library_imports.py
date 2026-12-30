import unittest

from deploy.web.control_plane import policy


class LibraryImports(unittest.TestCase):
    def test_registered_only(self):
        path = "lean/Conjectures/Goldbach/Example.lean"
        def guard(mod):
            code = f"import {mod}\ntheorem Conjectures.Goldbach.Example : True := by trivial\n"
            return policy.static_guard_files({path: code.encode()}, entry_file=path, kind="prove",
                                             task_imports=[], verified_modules=set())
        for mod in ("ResearchSupport.DeltaGln.NativeMain", "GaussianModel.Signature",
                    "AutomorphicForms.GeneralLinear.Proofs.RationalPlaces.Main", "Main"):
            result = guard(mod)
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["uses_grh"])
        self.assertFalse(guard("GaussianModel.Unknown")["ok"])
        self.assertFalse(guard("ResearchSupport.DeltaGln.Unknown")["ok"])
        self.assertFalse(guard("Mathlib")["uses_grh"])
