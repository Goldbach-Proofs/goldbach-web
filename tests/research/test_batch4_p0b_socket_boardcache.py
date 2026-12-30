"""Regression tests for Batch 4 P0-B:
- Raised Unix/HTTP socket listen backlog (512) in socket_server & runtime
- BoardCache SNAPSHOT_TTL jitter & stronger refresh coalescing defaults
- Preserving global_graph on soft verdict invalidations while clearing on structural invalidations
- Cold foreign three-DB desk guard in _dependency_nodes() avoiding foreground builds
"""

from __future__ import annotations

import ast
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import ROOT
from deploy.web import board


def _class_attr_values(rel_path: str, class_name: str, attr_name: str) -> list[object]:
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
    target_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    return [
        stmt.value.value
        for stmt in target_cls.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == attr_name for t in stmt.targets)
        and isinstance(stmt.value, ast.Constant)
    ]


class _StubDesk:
    def __init__(self, slug, gaps, *, three_db_lifecycle=None):
        self.slug = slug
        self.gaps = gaps
        self.three_db_lifecycle = three_db_lifecycle


class Batch4P0BSocketAndBoardCacheTests(unittest.TestCase):
    def test_socket_and_runtime_request_queue_size_raised_to_512(self):
        self.assertEqual(
            _class_attr_values("ops/compose/socket_server.py", "Gateway", "request_queue_size"),
            [512],
        )
        self.assertEqual(
            _class_attr_values("ops/runtime.py", "Server", "request_queue_size"),
            [512],
        )

    def test_board_cache_coalescing_and_ttl_jitter(self):
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_S, 10.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_MAX_S, 120.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_BUILD_MULT, 20.0)
        self.assertGreaterEqual(board.GLOBAL_GRAPH_TTL, 120.0)
        self.assertGreater(board.SNAPSHOT_TTL_JITTER, 0.0)

        samples = {round(board._snapshot_ttl_seconds(), 4) for _ in range(32)}
        self.assertGreater(len(samples), 1)
        lo = float(board.SNAPSHOT_TTL)
        hi = board.SNAPSHOT_TTL * (1.0 + board.SNAPSHOT_TTL_JITTER)
        for val in samples:
            self.assertGreaterEqual(val, lo)
            self.assertLessEqual(val, hi)

    def test_preserve_graph_flag_keeps_global_graph_while_default_invalidate_clears(self):
        cache = board.BoardCache()
        desk = _StubDesk("goldbach", {"L-1": {"id": "L-1", "depends_on": []}})
        desks = {"goldbach": desk}
        snap = {"gaps": [{"id": "L-1", "resolved": False}], "counts": {"accepted": 0, "published": 1}}
        cache.snapshots[desk] = (time.monotonic() + 300, snap, board.snapshot_meta(snap))

        g1 = board.global_graph_snapshot(cache, desks)
        self.assertIsNotNone(cache.global_graph)
        cached_before = cache.global_graph

        # preserve_graph=True soft-expires snapshot without tearing down global_graph.
        cache.invalidate(desk, verdicts=False, desks=desks, soft=True, preserve_graph=True)
        self.assertIs(cache.global_graph, cached_before)
        self.assertEqual(board.global_graph_snapshot(cache, desks), g1)

        # Default invalidate() still clears global_graph immediately for structural/verdict updates.
        cache.invalidate(desk, verdicts=True, desks=desks, soft=True)
        self.assertIsNone(cache.global_graph)

    def test_dependency_nodes_avoids_foreground_build_for_cold_foreign_three_db_desk(self):
        cache = board.BoardCache()
        local_desk = _StubDesk("goldbach", {"L-local": {"id": "L-local"}})
        cold_foreign = _StubDesk(
            "twin-primes",
            {
                "L-foreign-proved": {
                    "id": "L-foreign-proved",
                    "plain_statement": {"zh": "前置引理", "en": "Prereq"},
                    "route_id": "route-a",
                },
                "L-foreign-open": {
                    "id": "L-foreign-open",
                    "plain_statement": {"zh": "未证", "en": "Open"},
                },
            },
            three_db_lifecycle=object(),
        )
        cache.resolved_cache[cold_foreign] = (time.monotonic() + 60, {"L-foreign-proved"})
        app = SimpleNamespace(
            BOARD_CACHE=cache,
            TASK_ROUTE={},
            gap_desk=lambda gid: cold_foreign if gid.startswith("L-foreign-") else None,
            research_status=lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("must not trigger synchronous foreground snapshot build on cold foreign desk")
            ),
        )
        by_id = {
            "L-local": {
                "id": "L-local",
                "plain_statement": {"zh": "本地", "en": "Local"},
                "proved": False,
                "resolved": False,
                "route_id": "core",
            }
        }
        with patch.object(board, "trigger_background_refresh") as bg_refresh:
            nodes = board._dependency_nodes(
                app,
                ["L-local", "L-foreign-proved", "L-foreign-open"],
                local_desk,
                by_id,
            )

        bg_refresh.assert_called_once_with(app, cold_foreign)
        self.assertEqual(nodes["L-foreign-proved"]["problem"], "twin-primes")
        self.assertTrue(nodes["L-foreign-proved"]["proved"])
        self.assertTrue(nodes["L-foreign-proved"]["resolved"])
        self.assertEqual(nodes["L-foreign-proved"]["route_id"], "route-a")
        self.assertFalse(nodes["L-foreign-open"]["proved"])
        self.assertFalse(nodes["L-foreign-open"]["resolved"])
        self.assertEqual(cache.snapshot_foreground_builds, 0)


if __name__ == "__main__":
    unittest.main()
