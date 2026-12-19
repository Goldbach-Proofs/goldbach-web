"""Structural caching must not reuse a caller's live claim counts or previous publication."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch

from deploy.web import graph


class Desk:
    def __init__(self, **edges):
        self.gaps = {i: {"id": i, "depends_on": deps} for i, deps in edges.items()}


class LiveGraphTests(unittest.TestCase):
    def test_simultaneous_first_reads_share_one_build_and_retry_after_failure(self):
        desks = {"first": Desk(a=[], b=["a"])}
        cache = graph.LiveGraphCache(7)
        with patch.object(graph, "build_live_graph_index", side_effect=ValueError):
            with self.assertRaises(ValueError):
                cache.get(desks, {})
        original = graph.build_live_graph_index
        started, resume, ready = Event(), Event(), Barrier(8, timeout=10)

        def build(*args):
            started.set()
            self.assertTrue(resume.wait(10))
            return original(*args)

        def read():
            ready.wait()
            return cache.get(desks, {})

        with patch.object(graph, "build_live_graph_index", side_effect=build) as run, ThreadPoolExecutor(8) as pool:
            tasks = [pool.submit(read) for _ in range(8)]
            try:
                self.assertTrue(started.wait(10))
            finally:
                resume.set()
            results = [f.result(10) for f in tasks]
            run.assert_called_once()
        self.assertTrue(all(r is results[0] for r in results))
        self.assertEqual(graph.query_live_graph_summary(results[0])["stats"]["verified_imports_count"], 7)

    def test_replaced_desk_and_changed_generation_rebuild_with_equal_node_counts(self):
        one, two = Desk(a=[], b=["a"]), Desk(a=["b"], b=[])
        cache = graph.LiveGraphCache()
        self.assertIsNone(cache.get({}, {}))
        before = cache.get({"one": one}, {})
        self.assertIs(before, cache.get({"one": one}, {}))
        after = cache.get({"one": two}, {})
        self.assertEqual(graph.query_live_graph_summary(before)["hubs"][0]["id"], "a")
        self.assertEqual(graph.query_live_graph_summary(after)["hubs"][0]["id"], "b")
        two.gaps["a"]["depends_on"] = []
        refresh = cache.get({"one": two}, {two: 1})
        self.assertEqual(refresh["edge_count"], 0)
        self.assertEqual(after["edge_count"], 1)

    def test_repeated_summaries_reuse_order_but_refresh_visible_counts(self):
        desks = {"one": Desk(a=[], z=[], b=["a"]), "two": Desk(c=["a"], d=["c"])}
        index = graph.build_live_graph_index(desks)
        overlay = Mock(return_value={"active_claims": 8})
        graph.query_live_subgraph(index, "a")
        self.assertEqual(index["rankings"], {})
        graph.query_live_graph_summary(index, desk="one")
        graph.query_live_graph_summary(index)
        with patch.object(graph, "sorted", create=True, side_effect=AssertionError("unexpected sort")):
            first = graph.query_live_graph_summary(index, desk="one", limit=1, live_overlay=overlay)
            self.assertEqual(first["stats"]["node_count"], 3)
            self.assertEqual(first["stats"]["connected_nodes"], 2)
            overlay.assert_called_once_with("a", "one")
            first["desks"].clear()
            first["hubs"][0]["plain_statement"]["zh"] = "changed"
            overlay.return_value = {"active_claims": 2}
            live = graph.query_live_graph_summary(index, live_overlay=overlay)
            self.assertEqual(live["hubs"][0]["active_claims"], 2)
            self.assertEqual(len(live["desks"]), 2)
            self.assertNotEqual(live["hubs"][0]["plain_statement"]["zh"], "changed")
            self.assertEqual(graph.query_live_graph_summary(index, desk="unknown")["hubs"], [])
            self.assertEqual(set(index["rankings"]), {"one", None})
