import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web.board import BoardCache


class StatusBuildSlotsTests(unittest.TestCase):
    def test_status_build_allows_four_concurrent_renders(self):
        cache = BoardCache()
        acquired = [cache.status_build.acquire(blocking=False) for _ in range(4)]
        try:
            self.assertEqual(acquired, [True, True, True, True])
            self.assertFalse(cache.status_build.acquire(blocking=False))
        finally:
            for _ in range(sum(acquired)):
                cache.status_build.release()

    def test_status_build_releases_slots_when_a_render_raises(self):
        cache = BoardCache()
        for _ in range(4):
            with self.assertRaises(RuntimeError):
                with cache.status_build:
                    raise RuntimeError("render failed")
        self.assertTrue(cache.status_build.acquire(blocking=False))
        cache.status_build.release()
