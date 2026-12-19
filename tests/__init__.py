"""Shared paths for the repository's unittest suites."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
FIXTURES = ROOT / "tests" / "fixtures"


def enable_deploy_imports() -> None:
    """Match direct script execution for tests that use web, desk or server."""
    path = str(DEPLOY)
    if path not in sys.path:
        sys.path.insert(0, path)
