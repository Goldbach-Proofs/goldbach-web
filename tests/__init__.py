"""Shared paths for the repository's unittest suites."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
FIXTURES = ROOT / "tests" / "fixtures"
