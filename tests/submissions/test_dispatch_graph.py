"""Correctness checks for static lemma retirement and cross-desk readiness."""

from collections import Counter
import random
import unittest

from deploy import reductions


class DispatchGraphTests(unittest.TestCase):
    def test_deep_chain_does_not_use_the_python_call_stack(self):
        n = 6000
        chain = {i: {"role": "lemma", "depends_on": [i-1] if i else []} for i in range(n)}
        chain[n] = {"role": "target", "depends_on": [n-1]}
        index = reductions.DependencyIndex(chain)
        self.assertEqual(reductions.superseded_static_tasks(chain, {n}, global_dependents=index),
                         set(range(n)))
        queries = Counter()

        def proved(key):
            queries[key] += 1
            return key == n

        self.assertTrue(reductions.is_static_task_superseded(
            0, chain, proved, lambda _: False, global_dependents=index))
        self.assertEqual(queries, Counter(range(n+1)))
        self.assertFalse(reductions.superseded_static_tasks(chain, {n}, refuted_ids={n}, global_dependents=index))

    def test_only_follow_relevant_edges_and_never_retire_a_cycle_by_itself(self):
        local = {"a": {"role": "lemma", "depends_on": ["b"]}}
        whole = {**local, "b": {"role": "lemma", "depends_on": ["a"]},
                 "result": {"role": "target", "depends_on": ["b", "b"]},
                 "unrelated": {"role": "lemma"}}
        index = reductions.DependencyIndex(whole)
        self.assertEqual(index["b"], ["a", "result"])
        opts = {"global_gaps": whole, "global_dependents": index}
        visited = set()
        self.assertFalse(reductions.is_static_task_superseded(
            "a", local, lambda x: x == "result", lambda x: visited.add(x), **opts))
        self.assertNotIn("unrelated", visited)
        self.assertFalse(reductions.superseded_static_tasks(local, {"result"}, **opts))
        self.assertEqual(reductions.superseded_static_tasks(local, {"b"}, **opts), {"a"})

    def test_prepared_edges_do_not_freeze_live_evidence(self):
        gaps = {
            "p": {"role": "lemma"},
            "b": {"role": "conditional", "depends_on": ["p"]},
            "q": {"role": "target", "static_reductions": [{"bridge": "b", "inputs": ["p"]}]},
        }
        index = reductions.DependencyIndex(gaps)
        opts = {"global_gaps": gaps, "global_dependents": index}
        self.assertFalse(reductions.superseded_static_tasks(gaps, {"b"}, **opts))
        self.assertEqual(reductions.superseded_static_tasks(gaps, {"q"}, **opts), {"p"})
        local = {**gaps, "q": {**gaps["q"], "refutation": {"status": "verified"}}}
        self.assertFalse(reductions.superseded_static_tasks(local, {"q"}, **opts))
        self.assertEqual(reductions.task_dispatch_metrics(gaps, {"p", "b"}, **opts)["q"]["near_assembly_score"],
                         1200)
        self.assertEqual(reductions.task_dispatch_metrics(
            gaps, {"p", "b"}, refuted_ids={"p"}, **opts)["q"]["near_assembly_score"], 0)
        self.assertEqual(reductions.task_dispatch_metrics(
            gaps, set(), live_cuts={"q": [["p"]]}, **opts)["q"]["readiness"], "awaiting_premises")

    def test_random_terminal_graphs_match_simple_fixed_point(self):
        rng = random.Random(81)
        for _ in range(120):
            size = rng.randrange(3, 25)
            gaps = {i: {"role": rng.choice(["target", "lemma", "lemma", "lemma"]),
                        "depends_on": rng.sample(range(size), rng.randrange(4))}
                    for i in range(size)}
            resolved = {i for i in gaps if rng.random() < 0.4}
            refuted = {i for i in gaps if rng.random() < 0.15}
            remaining = {i for i in gaps if i not in resolved | refuted and gaps[i]["role"] == "lemma"}
            downstream = {i: {j for j, g in gaps.items() if i != j and i in g["depends_on"]}
                          for i in remaining}
            retired = set()
            while True:
                ready = {i for i in remaining if downstream[i] and downstream[i] <= (resolved - refuted) | retired}
                if not ready:
                    break
                remaining -= ready
                retired.update(ready)
            self.assertEqual(reductions.superseded_static_tasks(gaps, resolved, refuted_ids=refuted), retired)
