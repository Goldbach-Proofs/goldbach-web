"""Keep new test modules visible to the runners in ops/check.sh."""

import ast
import unittest
from importlib.util import resolve_name

from tests import DEPLOY, ROOT

TESTS = ROOT / "tests"


class RepositoryLayoutTests(unittest.TestCase):
    def test_python_discovery_can_reach_each_suite(self):
        for module in TESTS.rglob("test_*.py"):
            with self.subTest(module=module.relative_to(ROOT)):
                folder = module.parent
                while folder != ROOT:
                    self.assertTrue(folder.name.isidentifier(), folder)
                    self.assertTrue(
                        (folder / "__init__.py").is_file(),
                        f"unittest discovery needs {folder.relative_to(ROOT)}/__init__.py",
                    )
                    folder = folder.parent

    def test_shared_helpers_live_outside_discovered_test_modules(self):
        suites = {".".join(path.relative_to(ROOT).with_suffix("").parts) for path in TESTS.rglob("test_*.py")}
        for path in TESTS.rglob("*.py"):
            package = ".".join(path.parent.relative_to(ROOT).parts)
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    targets = {item.name for item in node.names}
                elif isinstance(node, ast.ImportFrom):
                    base = resolve_name("." * node.level + (node.module or ""), package)
                    targets = {base, *(f"{base}.{item.name}" for item in node.names)}
                else:
                    continue
                self.assertFalse(
                    targets & suites, f"{path.relative_to(ROOT)}:{node.lineno} imports a test suite"
                )

    def test_node_suites_match_the_runner_globs(self):
        for module in TESTS.rglob("*.test.*"):
            with self.subTest(module=module.relative_to(ROOT)):
                self.assertEqual(module.parent, TESTS / "frontend")
                self.assertIn(module.suffix, (".cjs", ".mjs"))

    def test_deploy_contains_no_test_suites(self):
        for pattern in ("test_*.py", "*.test.cjs", "*.test.mjs"):
            self.assertEqual(list(DEPLOY.rglob(pattern)), [], "Move test suites into tests/")
