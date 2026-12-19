"""Exercise the former HTTP stack only against the tests' disposable fixture databases."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops"))
import runtime

if __name__ == "__main__":
    runtime.request_handler = runtime.legacy_request_handler
    runtime.serve()
