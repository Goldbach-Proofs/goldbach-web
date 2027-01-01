"""Regression tests for context-aware hint pairing (advisory-eq).

These tests pin the pairing contract that the hint rows, the hint probe pairs
and the cross-parent environment-mismatch channel must jointly satisfy:

- a pair is registered at most once across hint rows / probe pairs /
  incompatible pairs (dedup);
- `exact` qualifies byte identity only and never depends on the environment:
  one row per byte-identical digest group, numeric variants still pair with
  every member of the group (token-pattern) instead of being dropped with it;
- same-parent pairs inherit the parent's ordered imports and probe config;
- cross-parent pairs are compared only when their effective environments
  match (an omitted `imports` field and `imports=[]` both mean Mathlib,
  exactly as lean_probe renders them; the probe config is part of the
  environment);
- environment mismatches become independent `unknown` / `environment-mismatch`
  rows, never a Mathlib-defaulted probe, and appear in layers 0/1 reports too;
- the same task id may occur under several parents (same id, same text); the
  comparison context is the co-occurring parent, never a later-write
  overwrite;
- the environment key holds the values that actually take effect during a
  probe (`_probe_pair` defaults `max_heartbeats` / `max_rec_depth` to the
  lean_probe constants and falls back to the CLI `--timeout` when a parent
  spells no `timeout_seconds`), not the raw manifest `probe` dict. Both
  compatibility judgments -- the hint stage and the cross-parent join -- must
  derive from that one key with the same CLI timeout.

Run from the repository root:
  python -m unittest tests.advisory_eq.test_hint_context
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.advisory_eq import lean_probe, run_check
from deploy.advisory_eq import manifest as manifest_mod
from deploy.advisory_eq import sandbox as sandbox_mod


def manifest(parents):
    return {"schema": manifest_mod.MANIFEST_SCHEMA, "parents": parents}


def parent(pid, candidates, **extra):
    return {"parent_task_id": pid,
            "candidates": [{"task_id": tid, "statement": text}
                           for tid, text in candidates],
            **extra}


def three_way_manifest(heartbeats=None, rec_depth=None):
    """A three-parent manifest built to differ only in spelled-out probe bounds.

    P spells no `probe` block, Q spells the probe defaults out plus a
    `timeout_seconds` equal to the CLI default, R overrides only
    `timeout_seconds`. The statements are digit-masked variants, so every pair
    reaches the cross-parent channel and the effective environment alone
    decides comparability. `heartbeats` / `rec_depth` let a case move Q off the
    default bound to check the boundary still isolates.
    """
    hb = (lean_probe.DEFAULT_MAX_HEARTBEATS if heartbeats is None else heartbeats)
    rd = (lean_probe.DEFAULT_MAX_REC_DEPTH if rec_depth is None else rec_depth)
    return manifest([
        parent("P", [("x", "0 = 0")], imports=["Init"]),
        parent("Q", [("y", "1 = 1")], imports=["Init"],
               probe={"max_heartbeats": hb,
                      "max_rec_depth": rd,
                      "timeout_seconds": run_check.DEFAULT_TIMEOUT}),
        parent("R", [("z", "2 = 2")], imports=["Init"],
               probe={"timeout_seconds": 45}),
    ])


class HintContextTests(unittest.TestCase):
    def test_numeric_variants_pair_with_every_exact_group_member(self):
        doc = manifest([parent("P", [("c1", "x^2 ≤ 4"), ("c2", "x^2 ≤ 4"),
                                     ("c3", "x^3 ≤ 4")])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [sorted(row["child_ids"]) for row in rows
                 if row["check_level"] == "exact"]
        tokens = [sorted(row["child_ids"]) for row in rows
                  if row["check_level"] == "token-pattern"]
        # The exact group settles c1/c2; the numeric variant is not dropped
        # with the group and pairs with both members.
        self.assertEqual(exact, [["c1", "c2"]])
        self.assertEqual(tokens, [["c1", "c3"], ["c2", "c3"]])
        self.assertEqual(sorted(probe_pairs),
                         [("P", "c1", "c3"), ("P", "c2", "c3")])
        self.assertEqual(incompatible, [])

    def test_each_pair_registered_once_across_all_channels(self):
        doc = manifest([parent("P", [("c1", "x^2 ≤ 4"), ("c2", "x^2 ≤ 4"),
                                     ("c3", "x^3 ≤ 4"), ("c4", "x^4 ≤ 4")])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        row_keys = [(row["parent_task_id"], frozenset(row["child_ids"]))
                    for row in rows]
        probe_keys = [(pid, frozenset((a, b))) for pid, a, b in probe_pairs]
        self.assertEqual(len(row_keys), len(set(row_keys)))
        self.assertEqual(len(probe_pairs), len(set(probe_keys)))
        # Token-pattern rows are also probed (the probe may upgrade the
        # verdict); exact rows are settled at layer 0 and never probed.
        exact_keys = [(row["parent_task_id"], frozenset(row["child_ids"]))
                      for row in rows if row["check_level"] == "exact"]
        self.assertEqual(set(exact_keys) & set(probe_keys), set())
        self.assertEqual(incompatible, [])
        all_keys = set(row_keys) | set(probe_keys)
        self.assertEqual(len(all_keys), 6)  # all pairs of {c1..c4}

    def test_whitespace_variant_is_probe_only_not_a_hint_row(self):
        doc = manifest([parent("P", [("c1", "∀ n : ℕ, n + 0 = n"),
                                     ("c2", "∀ n : ℕ,  n + 0 = n")])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(rows, [])
        self.assertEqual(sorted(probe_pairs), [("P", "c1", "c2")])
        self.assertEqual(incompatible, [])

    def test_relation_priority_matches_docs_section_5(self):
        # Cap consumption follows docs §5: parent, ancestor, explicit, hints.
        ordered = [name for name, _rank in sorted(run_check.RELATION_PRIORITY.items(),
                                                  key=lambda item: item[1])]
        self.assertEqual(ordered, ["premise-vs-parent", "premise-vs-ancestor",
                                   "explicit-pair", "premise-vs-premise"])

    def test_same_parent_pair_inherits_ordered_imports_and_probe(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0"), ("c2", "n ≥ 1")],
                               imports=["Mathlib", "Init"],
                               probe={"timeout_seconds": 30})])
        _rows, probe_pairs, _incompatible = run_check.collect_hints(doc)
        joined = run_check.join_hint_pairs([], probe_pairs, doc)
        self.assertEqual(len(joined), 1)
        pair = joined[0]
        self.assertEqual(pair["parent_task_id"], "P")
        self.assertEqual(pair["relation"], "premise-vs-premise")
        self.assertEqual(pair["ids"], ["c1", "c2"])
        self.assertEqual(pair["imports"], ["Mathlib", "Init"])
        self.assertEqual(pair["probe"], {"timeout_seconds": 30})

    def test_cross_parent_label_is_also_a_legal_manifest_id(self):
        doc = manifest([parent("P", [("a", "n ≥ 0"), ("b", "n ≥ 1")], imports=["Mathlib"]),
                        parent("cross-parent", [("a", "n ≥ 0"), ("b", "n ≥ 1")], imports=["Init"])])
        manifest_mod.parse_manifest(doc)
        _, hints, incompatible = run_check.collect_hints(doc)
        self.assertEqual(incompatible, [])
        pairs = run_check.join_hint_pairs([], hints, doc)
        self.assertCountEqual([(p["parent_task_id"], p["imports"]) for p in pairs],
                              [("P", ["Mathlib"]), ("cross-parent", ["Init"])])

    def test_hint_pair_already_covered_by_manifest_pair_not_duplicated(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0"), ("c2", "n ≥ 1")])])
        lean_pairs = [{
            "relation": "explicit-pair", "parent_task_id": "P",
            "ids": ["c1", "c2"], "statements": ["n ≥ 0", "n ≥ 1"],
            "imports": [], "probe": {}, "iff_proof": None,
        }]
        joined = run_check.join_hint_pairs(lean_pairs, [("P", "c1", "c2")], doc)
        self.assertEqual([pair["relation"] for pair in joined],
                         ["explicit-pair"])

    def test_cross_parent_same_effective_env_allows_comparison(self):
        doc = manifest([parent("P", [("c1", "True")]),
                        parent("Q", [("q1", "True")], imports=["Mathlib"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [row for row in rows if row["check_level"] == "exact"]
        self.assertEqual([sorted(row["child_ids"]) for row in exact],
                         [["c1", "q1"]])
        self.assertEqual(exact[0]["parent_task_id"], "cross-parent")
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [])

    def test_cross_parent_imports_mismatch_is_environment_mismatch(self):
        # Byte identity is exact regardless of environment; a non-identical
        # masked match is where the environment decides comparability.
        doc = manifest([parent("P", [("c1", "n ≥ 0")], imports=["Mathlib"]),
                        parent("Q", [("q1", "n ≥ 1")], imports=["Init"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(rows, [])
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [("c1", "q1")])
        mismatch = run_check.environment_mismatch_rows(incompatible, doc)
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0]["check_level"], "unknown")
        self.assertEqual(mismatch[0]["detail"]["reason"], "environment-mismatch")
        self.assertEqual(mismatch[0]["parent_task_id"], "cross-parent")
        self.assertEqual(sorted(mismatch[0]["child_ids"]), ["c1", "q1"])
        self.assertTrue(mismatch[0]["detail"].get("hinted"))

    def test_cross_parent_imports_order_mismatch_is_incompatible(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0")], imports=["A", "B"]),
                        parent("Q", [("q1", "n ≥ 1")], imports=["B", "A"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(rows, [])
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [("c1", "q1")])

    def test_cross_parent_probe_config_mismatch_is_incompatible(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0")],
                               probe={"timeout_seconds": 30}),
                        parent("Q", [("q1", "n ≥ 1")],
                               probe={"timeout_seconds": 60})])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(rows, [])
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [("c1", "q1")])

    def test_omitted_probe_equals_empty_probe(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0")]),
                        parent("Q", [("q1", "n ≥ 1")], probe={})])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        tokens = [row for row in rows if row["check_level"] == "token-pattern"]
        self.assertEqual([sorted(row["child_ids"]) for row in tokens],
                         [["c1", "q1"]])
        self.assertEqual(sorted(probe_pairs), [("cross-parent", "c1", "q1")])
        self.assertEqual(incompatible, [])

    def test_empty_imports_list_equals_mathlib_default(self):
        # lean_probe renders [] as `import Mathlib`, so an omitted imports
        # field and imports=[] are the same effective environment.
        doc = manifest([parent("P", [("c1", "n ≥ 0")]),
                        parent("Q", [("q1", "n ≥ 1")], imports=[])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        tokens = [row for row in rows if row["check_level"] == "token-pattern"]
        self.assertEqual([sorted(row["child_ids"]) for row in tokens],
                         [["c1", "q1"]])
        self.assertEqual(tokens[0]["parent_task_id"], "cross-parent")
        self.assertEqual(sorted(probe_pairs), [("cross-parent", "c1", "q1")])
        self.assertEqual(incompatible, [])

    def test_omitted_empty_and_explicit_mathlib_imports_are_equal(self):
        # Three-way: an omitted imports field, imports=[] and imports=["Mathlib"]
        # are one effective environment, so every cross-parent pair is comparable.
        doc = manifest([parent("P", [("a", "n ≥ 0")]),
                        parent("Q", [("b", "n ≥ 1")], imports=[]),
                        parent("R", [("c", "n ≥ 2")], imports=["Mathlib"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(len(probe_pairs), 3)
        self.assertEqual({pid for pid, _a, _b in probe_pairs}, {"cross-parent"})
        self.assertEqual(incompatible, [])
        self.assertEqual(len(rows), 3)  # one token-pattern row per cross pair

    def test_effective_env_compares_effective_probe_values_not_raw_dict(self):
        # The key must hold the values _probe_pair actually applies: omitted
        # bounds fall back to the lean_probe defaults and the CLI timeout, so a
        # spelled-out default equals an omitted field (the raw `probe` dict
        # comparison decided otherwise).
        bare = parent("P", [("c1", "n ≥ 0")], imports=["Init"])
        spelled = parent("Q", [("c2", "n ≥ 1")], imports=["Init"],
                         probe={"max_heartbeats": lean_probe.DEFAULT_MAX_HEARTBEATS,
                                "max_rec_depth": lean_probe.DEFAULT_MAX_REC_DEPTH,
                                "timeout_seconds": run_check.DEFAULT_TIMEOUT})
        self.assertEqual(run_check._effective_env(bare),
                         run_check._effective_env(spelled))
        # The timeout slot is the run's actual CLI timeout, so two CLI values
        # partition the same manifest differently.
        self.assertNotEqual(run_check._effective_env(bare, 45),
                            run_check._effective_env(bare))
        # Non-default bounds stay isolated whatever the CLI timeout is.
        hb = parent("R", [("c3", "n ≥ 2")], imports=["Init"],
                    probe={"max_heartbeats": lean_probe.DEFAULT_MAX_HEARTBEATS + 1000})
        self.assertNotEqual(run_check._effective_env(bare),
                            run_check._effective_env(hb))
        rd = parent("S", [("c4", "n ≥ 3")], imports=["Init"],
                    probe={"max_rec_depth": 64})
        self.assertNotEqual(run_check._effective_env(bare),
                            run_check._effective_env(rd))

    def test_three_way_default_check_fixture_partitions_by_cli_timeout(self):
        # Three parents differing only in how the probe bounds are spelled: an
        # omitted probe (P), the defaults spelled out with timeout=DEFAULT_TIMEOUT
        # (Q) and a timeout=45 override (R).
        doc = three_way_manifest()
        # An existing call without the new argument means the CLI default, so
        # P's omitted timeout is DEFAULT_TIMEOUT = Q's spelled one: only x/y
        # share an environment.
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(sorted(probe_pairs), [("cross-parent", "x", "y")])
        self.assertEqual(sorted(incompatible), [("x", "z"), ("y", "z")])
        tokens = [sorted(row["child_ids"]) for row in rows
                  if row["check_level"] == "token-pattern"]
        self.assertEqual(tokens, [["x", "y"]])
        # Under `--timeout 45` the omitted timeout means 45: only x/z match.
        _rows45, probe45, incompatible45 = run_check.collect_hints(doc, 45)
        self.assertEqual(sorted(probe45), [("cross-parent", "x", "z")])
        self.assertEqual(sorted(incompatible45), [("x", "y"), ("y", "z")])
        # Non-default heartbeat / recursion bounds keep the parent they belong
        # to isolated whatever the CLI timeout is: no pair naming y is ever
        # probed, because Q's bound differs from P's and R's defaults.
        for off_default in ({"heartbeats": lean_probe.DEFAULT_MAX_HEARTBEATS + 1000},
                            {"rec_depth": 64}):
            doc_off = three_way_manifest(**off_default)
            _r, pairs, mismatched = run_check.collect_hints(doc_off)
            self.assertEqual(pairs, [])
            self.assertEqual(sorted(mismatched), [("x", "y"), ("x", "z"), ("y", "z")])
            _r, pairs45, mismatched45 = run_check.collect_hints(doc_off, 45)
            self.assertEqual(sorted(pairs45), [("cross-parent", "x", "z")])
            self.assertEqual(sorted(mismatched45), [("x", "y"), ("y", "z")])

    def test_join_and_hint_stage_share_one_compatibility_judgment(self):
        doc = three_way_manifest()
        # The hint stage admits x/y under the CLI default timeout; the
        # cross-parent join re-checks with the same timeout, must not raise,
        # and the joined pair keeps the context parent's RAW probe content
        # (None -> {}), never a rewrite to the comparison key.
        _rows, probe_pairs, _incompatible = run_check.collect_hints(doc)
        self.assertEqual(sorted(probe_pairs), [("cross-parent", "x", "y")])
        joined = run_check.join_hint_pairs([], probe_pairs, doc)
        self.assertEqual([(pair["parent_task_id"], pair["ids"]) for pair in joined],
                         [("cross-parent", ["x", "y"])])
        self.assertEqual(joined[0]["probe"], {})
        self.assertEqual(joined[0]["imports"], ["Init"])
        # The same manifest is partitioned differently under `--timeout 45`.
        _rows45, probe45, _inc45 = run_check.collect_hints(doc, 45)
        self.assertEqual(sorted(probe45), [("cross-parent", "x", "z")])
        # The two judgments must agree: a join consulted with a timeout the
        # hint stage did not use is a disagreement, and the guard fires
        # (ManifestError) instead of silently probing under one parent's bounds.
        with self.assertRaises(manifest_mod.ManifestError):
            run_check.join_hint_pairs([], probe45, doc)
        with self.assertRaises(manifest_mod.ManifestError):
            run_check.join_hint_pairs([], probe_pairs, doc, 45)

    def test_byte_identical_cross_parent_is_exact_regardless_of_environment(self):
        # exact qualifies byte identity only: differing environments never
        # downgrade a byte-identical pair.
        doc = manifest([parent("P", [("c1", "True")], imports=["Mathlib"]),
                        parent("Q", [("q1", "True")], imports=["Init"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [row for row in rows if row["check_level"] == "exact"]
        self.assertEqual([sorted(row["child_ids"]) for row in exact],
                         [["c1", "q1"]])
        self.assertEqual(exact[0]["parent_task_id"], "cross-parent")
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [])

    def test_two_disjoint_exact_groups_in_one_parent_stay_separate(self):
        # A=A and B=B are two byte-identical groups in one parent; they only
        # share a digit-masked pattern, so A and B are never merged into one
        # exact row and never marked exact with each other.
        doc = manifest([parent("P", [("a1", "x^2 ≤ 4"), ("a2", "x^2 ≤ 4"),
                                     ("b1", "x^3 ≤ 4"), ("b2", "x^3 ≤ 4")])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [sorted(row["child_ids"]) for row in rows
                 if row["check_level"] == "exact"]
        tokens = [sorted(row["child_ids"]) for row in rows
                  if row["check_level"] == "token-pattern"]
        self.assertEqual(exact, [["a1", "a2"], ["b1", "b2"]])
        self.assertEqual(tokens, [["a1", "b1"], ["a1", "b2"],
                                  ["a2", "b1"], ["a2", "b2"]])
        self.assertEqual(sorted(probe_pairs),
                         [("P", "a1", "b1"), ("P", "a1", "b2"),
                          ("P", "a2", "b1"), ("P", "a2", "b2")])
        self.assertEqual(incompatible, [])

    def test_same_parent_hint_target_keeps_context_auto_and_explicit(self):
        # A whitespace variant is auto-selected as a probe target; the pair
        # must inherit the full parent context (ordered imports + probe
        # config) both without and with explicit_pairs, and listing the pair
        # explicitly must not create a second target.
        imports = ["Conjectures.Fixtures"]
        probe = {"max_heartbeats": 12345, "timeout_seconds": 7}
        for explicit in (False, True):
            extra = {"imports": imports, "probe": probe}
            if explicit:
                extra["explicit_pairs"] = [["A", "B"]]
            with self.subTest(explicit=explicit):
                doc = manifest([parent("P", [("A", "1 = 1"), ("B", "1  = 1")],
                                       **extra)])
                manifest_mod.parse_manifest(doc)
                rows, probe_pairs, incompatible = run_check.collect_hints(doc)
                self.assertEqual(rows, [])
                self.assertEqual(probe_pairs, [("P", "A", "B")])
                self.assertEqual(incompatible, [])
                lean_pairs = run_check._probeable_pairs(
                    run_check.collect_lean_pairs(doc))
                joined = run_check.join_hint_pairs(lean_pairs, probe_pairs, doc)
                self.assertEqual(len(joined), 1)
                pair = joined[0]
                self.assertEqual(pair["parent_task_id"], "P")
                self.assertEqual(pair["relation"],
                                 "explicit-pair" if explicit else "premise-vs-premise")
                self.assertEqual(pair["ids"], ["A", "B"])
                self.assertEqual(pair["imports"], imports)
                self.assertEqual(pair["probe"], probe)

    def test_cross_parent_review_pair_is_incompatible_not_probed(self):
        # The same two candidates split across parents with different
        # effective environments: no probe target, an incompatible pair row,
        # and join_hint_pairs leaves the empty probe list alone.
        doc = manifest([parent("P", [("A", "1 = 1")], imports=["Init"]),
                        parent("Q", [("B", "1  = 1")],
                               imports=["Conjectures.Fixtures"])])
        manifest_mod.parse_manifest(doc)
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(rows, [])
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [("A", "B")])
        self.assertEqual(run_check.join_hint_pairs([], probe_pairs, doc), [])

    def test_exact_duplicate_does_not_swallow_whitespace_variant(self):
        # A and C are byte-identical (exact), B is a whitespace variant of
        # both: exact stays [A, C], and B is still paired with both A and C
        # at the fingerprint layer; the exact pair (A, C) is never probed.
        doc = manifest([parent("P", [("A", "1 = 1"), ("B", "1  = 1"),
                                     ("C", "1 = 1")])])
        manifest_mod.parse_manifest(doc)
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [row["child_ids"] for row in rows
                 if row["check_level"] == "exact"]
        self.assertEqual(exact, [["A", "C"]])
        self.assertEqual(sorted(probe_pairs),
                         [("P", "A", "B"), ("P", "B", "C")])
        self.assertEqual(incompatible, [])
        joined = run_check.join_hint_pairs([], probe_pairs, doc)
        targets = [(pair["parent_task_id"], tuple(pair["ids"]))
                   for pair in joined]
        self.assertEqual(sorted(targets),
                         [("P", ("A", "B")), ("P", ("B", "C"))])
        self.assertTrue(any("B" in pair["ids"] for pair in joined))
        self.assertNotIn(("P", ("A", "C")), targets)

    def test_candidate_pair_relation_scoped_to_its_own_parent(self):
        # The ancestor set that names a hint row's relation belongs to THAT
        # row's parent. A is P's candidate and Q's ancestor; P's candidate pair
        # A/B must stay `premise-vs-premise` no matter what Q declares, because
        # the probe target join_hint_pairs enqueues for (P, A, B) is always
        # labelled `premise-vs-premise`. Q's own row A/C keeps
        # `premise-vs-ancestor`: per-parent scoping must not lose a real
        # ancestor relation. C is a digit-masked twin of A so the Q-side group
        # exists at all (a literal `True` shares no masked pattern with
        # `1 = 1`).
        p_only = manifest([parent("P", [("A", "1 = 1"), ("B", "2 = 2")])])
        p_plus_q = manifest([
            parent("P", [("A", "1 = 1"), ("B", "2 = 2")]),
            parent("Q", [("C", "3 = 3")],
                   ancestors=[{"task_id": "A", "statement": "1 = 1"}]),
        ])
        for label, doc in (("P only", p_only), ("P + Q", p_plus_q)):
            manifest_mod.parse_manifest(doc)
            with self.subTest(doc=label):
                rows, _probe_pairs, _incompatible = run_check.collect_hints(doc)
                relations = {(row["parent_task_id"], tuple(sorted(row["child_ids"]))):
                             row["relation"] for row in rows
                             if row["check_level"] == "token-pattern"}
                self.assertEqual(relations[("P", ("A", "B"))], "premise-vs-premise")
                if label == "P + Q":
                    self.assertEqual(relations[("Q", ("A", "C"))], "premise-vs-ancestor")

    def test_candidate_pair_relation_independent_of_parent_order(self):
        # Swapping P and Q must not move P's A/B row off
        # `premise-vs-premise`: the mislabel came from a document-order
        # independent global union of every parent's ancestors.
        forward = manifest([
            parent("P", [("A", "1 = 1"), ("B", "2 = 2")]),
            parent("Q", [("C", "3 = 3")],
                   ancestors=[{"task_id": "A", "statement": "1 = 1"}]),
        ])
        swapped = manifest(list(reversed(forward["parents"])))
        relations = []
        for doc in (forward, swapped):
            manifest_mod.parse_manifest(doc)
            rows, _probe_pairs, _incompatible = run_check.collect_hints(doc)
            relations.append({(row["parent_task_id"], tuple(sorted(row["child_ids"]))):
                              row["relation"] for row in rows
                              if row["check_level"] == "token-pattern"})
        self.assertEqual(relations[0], relations[1])
        self.assertEqual(relations[0][("P", ("A", "B"))], "premise-vs-premise")
        self.assertEqual(relations[0][("Q", ("A", "C"))], "premise-vs-ancestor")

    def test_pair_under_two_parents_keeps_one_probe_per_parent(self):
        # The same id pair co-occurs under P and Q (same ids, same texts).
        # Each parent provides its own comparison context: P's hint must not
        # swallow Q's, and the choice must not depend on traversal order.
        doc = manifest([parent("P", [("m", "n ≥ 0"), ("n", "n ≥ 1")],
                               imports=["Mathlib"]),
                        parent("Q", [("m", "n ≥ 0"), ("n", "n ≥ 1")],
                               imports=["Init"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        self.assertEqual(sorted((row["parent_task_id"], sorted(row["child_ids"]))
                                for row in rows
                                if row["check_level"] == "token-pattern"),
                         [("P", ["m", "n"]), ("Q", ["m", "n"])])
        self.assertEqual(sorted(probe_pairs),
                         [("P", "m", "n"), ("Q", "m", "n")])
        self.assertEqual(incompatible, [])
        joined = run_check.join_hint_pairs([], probe_pairs, doc)
        by_parent = {pair["parent_task_id"]: pair for pair in joined}
        self.assertEqual(sorted(by_parent), ["P", "Q"])
        self.assertEqual(by_parent["P"]["imports"], ["Mathlib"])
        self.assertEqual(by_parent["Q"]["imports"], ["Init"])

    def test_same_id_multiple_parents_uses_cooccurring_parent(self):
        # b appears in P and in the LATER parent Q; the byte-identical group
        # is reported once (exact is environment-independent text identity),
        # and the pair never enters the lean/incompatible channels. The row
        # names "cross-parent" because the group spans two parents — exactly
        # the original per-digest-group shape, not a traversal-order guess.
        doc = manifest([parent("P", [("a", "x = 0"), ("b", "x = 0")],
                               imports=["Mathlib"]),
                        parent("Q", [("b", "x = 0")], imports=["Init"])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [row for row in rows if row["check_level"] == "exact"]
        self.assertEqual([sorted(row["child_ids"]) for row in exact],
                         [["a", "b"]])
        self.assertEqual(exact[0]["parent_task_id"], "cross-parent")
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [])

    def test_same_id_same_text_across_parents_is_not_double_reported(self):
        # G: same id, same text, multiple contexts. b's text occurs under P
        # and Q; the byte-identical group lists each id once (never compared
        # with itself) and produces a single row.
        doc = manifest([parent("P", [("a", "x = 0"), ("b", "x = 0")]),
                        parent("Q", [("b", "x = 0"), ("c", "x = 0")])])
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [(row["parent_task_id"], sorted(row["child_ids"]))
                 for row in rows if row["check_level"] == "exact"]
        self.assertEqual(exact, [("cross-parent", ["a", "b", "c"])])
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [])


class CrossParentIdCollisionTests(unittest.TestCase):
    """A real parent id may legally be spelled "cross-parent".

    The synthetic cross-parent context must be a distinct internal identity,
    never the display label: with a real parent literally named "cross-parent"
    in the manifest, the label lookups the pre-57f3c387-2 code used would
    silently give synthetic rows that parent's scoped ancestor set and turn
    relation labels / probe routing into a function of an unrelated third
    parent's NAME. Every test here builds one manifest with R under a plain
    id and one with R renamed to "cross-parent" and requires the reports for
    P/Q (and their pairs) to be identical.
    """

    @staticmethod
    def _manifests(r_id, b_statement="2 = 2"):
        # P carries ancestor A and candidate C (byte-identical to A's text, so
        # C/A settles exact under P); Q carries B (digit-masked twin of A/B, so
        # the cross A/B pair exists at token-pattern); R is the third parent
        # whose only role is to carry the id under test. Ancestors are declared
        # with sha256 digests as the loader requires them.
        digest = run_check.report_mod.statement_digest
        ancestor = [{"task_id": "A", "statement": "1 = 1",
                     "statement_sha256": digest("1 = 1")}]
        parents = [
            {"parent_task_id": "P", "candidates": [
                {"task_id": "C", "statement": "1 = 1",
                 "statement_sha256": digest("1 = 1")}],
             "ancestors": ancestor},
            parent("Q", [("B", b_statement)]),
            parent(r_id, [("D", "False")]),
        ]
        return manifest(parents)

    def _relations(self, doc):
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        relations = {(row["parent_task_id"], tuple(sorted(row["child_ids"]))):
                     (row["check_level"], row["relation"]) for row in rows}
        return relations, probe_pairs, incompatible

    # -- A: relation labels must not depend on an unrelated parent's NAME -- #

    def test_relation_labels_stable_when_third_parent_is_named_cross_parent(self):
        # Statement shapes: A = C = "1 = 1" (P's ancestor and candidate),
        # B = "2 = 2" (Q's candidate, digit-masked twin of A), D = "False"
        # (shares no masked pattern with the others, so D never enters a
        # pair). The synthetic A/B row must read A through the UNION of all
        # ancestor sets (P carries A) and stay premise-vs-ancestor when R is
        # renamed "cross-parent" -- the pre-fix code looked the label up in
        # ancestors_by_parent, found R's empty set, and turned the row into
        # premise-vs-premise.
        plain = self._manifests("R")
        renamed = self._manifests("cross-parent")
        manifest_mod.parse_manifest(plain)
        manifest_mod.parse_manifest(renamed)
        for label, doc in (("R", plain), ("cross-parent", renamed)):
            with self.subTest(r_id=label):
                relations, _probe_pairs, _incompatible = self._relations(doc)
                # P's own row: C is byte-identical to P's ancestor A -> exact,
                # premise-vs-ancestor, scoped to P's ancestors only.
                self.assertEqual(relations[("P", ("A", "C"))],
                                 ("exact", "premise-vs-ancestor"))
                # Synthetic cross rows keep the union-ancestor semantics.
                self.assertEqual(relations[("cross-parent", ("A", "B"))],
                                 ("token-pattern", "premise-vs-ancestor"))
                self.assertEqual(relations[("cross-parent", ("B", "C"))],
                                 ("token-pattern", "premise-vs-premise"))
                # No row is keyed under the third parent's id: D shares no
                # masked pattern with A/B/C, whatever R is named. (Under the
                # rename the synthetic rows share the label, which is why
                # they are asserted explicitly above.)
                self.assertEqual([key for key in relations if key[0] == label]
                                 if label != "cross-parent" else [],
                                 [])

    def test_reports_identical_under_both_third_parent_ids(self):
        plain = self._manifests("R")
        renamed = self._manifests("cross-parent")
        manifest_mod.parse_manifest(plain)
        manifest_mod.parse_manifest(renamed)
        plain_rel, plain_pairs, plain_inc = self._relations(plain)
        renamed_rel, renamed_pairs, renamed_inc = self._relations(renamed)
        # D pairs with nothing, so the whole hint stage output is identical
        # under both third-parent ids -- relations, probe pairs, mismatches.
        self.assertEqual(plain_rel, renamed_rel)
        self.assertEqual(plain_pairs, renamed_pairs)
        self.assertEqual(plain_inc, renamed_inc)

    def test_synthetic_context_uses_union_of_all_ancestor_sets(self):
        # The synthetic cross-parent context keeps its documented ancestor
        # semantics: the union of every parent's ancestor set. Give Q an
        # ancestor and check the cross rows under both third-parent names.
        plain = self._manifests("R")
        renamed = self._manifests("cross-parent")
        for doc in (plain, renamed):
            doc["parents"][1]["ancestors"] = [
                {"task_id": "Z", "statement": "9 = 9",
                 "statement_sha256": run_check.report_mod.statement_digest("9 = 9")}]
            manifest_mod.parse_manifest(doc)
            relations, _probe_pairs, _incompatible = self._relations(doc)
            # A (ancestor of P), Z (ancestor of Q): both reach their rows via
            # the union; B and C belong to no ancestor set anywhere.
            self.assertEqual(relations[("P", ("A", "C"))],
                             ("exact", "premise-vs-ancestor"))
            self.assertEqual(relations[("Q", ("B", "Z"))],
                             ("token-pattern", "premise-vs-ancestor"))
            self.assertEqual(relations[("cross-parent", ("A", "B"))],
                             ("token-pattern", "premise-vs-ancestor"))
            self.assertEqual(relations[("cross-parent", ("A", "Z"))],
                             ("token-pattern", "premise-vs-ancestor"))
            self.assertEqual(relations[("cross-parent", ("B", "C"))],
                             ("token-pattern", "premise-vs-premise"))
            self.assertEqual(relations[("cross-parent", ("C", "Z"))],
                             ("token-pattern", "premise-vs-ancestor"))

    # -- B: token-pattern path (probe pairs / dedup) -- #

    def test_token_pattern_pairs_stable_when_third_parent_is_named_cross_parent(self):
        plain = self._manifests("R")
        renamed = self._manifests("cross-parent")
        manifest_mod.parse_manifest(plain)
        manifest_mod.parse_manifest(renamed)
        _plain_rel, plain_pairs, _plain_inc = self._relations(plain)
        _renamed_rel, renamed_pairs, _renamed_inc = self._relations(renamed)
        # The synthetic A/B and B/C pairs are enqueued once each under the
        # display label in both manifests; no duplicate, no loss, and the
        # renamed third parent contributes no pair of its own (D pairs with
        # nothing), so the probe targets are identical too.
        self.assertEqual(plain_pairs, [("cross-parent", "A", "B"),
                                       ("cross-parent", "B", "C")])
        self.assertEqual(renamed_pairs, [("cross-parent", "A", "B"),
                                         ("cross-parent", "B", "C")])
        for pairs in (plain_pairs, renamed_pairs):
            self.assertEqual(len(pairs), len(set(pairs)))

    def test_token_pattern_rows_and_probes_under_both_ids(self):
        # Full wiring: same manifest, both third-parent names, --no-lean run.
        # D pairs with nothing, so the two reports must be byte-identical.
        plain = self._manifests("R")
        renamed = self._manifests("cross-parent")
        manifest_mod.parse_manifest(plain)
        manifest_mod.parse_manifest(renamed)
        with tempfile.TemporaryDirectory() as tmp:
            reports = []
            for doc in (plain, renamed):
                path = Path(tmp) / f"manifest-{len(reports)}.json"
                path.write_text(json.dumps(doc), encoding="utf-8")
                out = Path(tmp) / f"report-{len(reports)}.json"
                code = run_check.run(["--manifest", str(path), "--no-lean",
                                      "--out", str(out),
                                      "--probe-dir", str(Path(tmp) / "probes")])
                self.assertEqual(code, 0)
                reports.append(json.loads(out.read_text(encoding="utf-8")))
        self.assertEqual(reports[0]["pairs"], reports[1]["pairs"])

    # -- C: exact digest branch spanning parents -- #

    def test_exact_cross_parent_stable_when_third_parent_is_named_cross_parent(self):
        # B becomes byte-identical to A/C: the digest group spans P and Q and
        # takes the multi-parent exact branch, whose synthetic context must
        # also survive a real parent named "cross-parent". One row for the
        # whole group (A is P's ancestor -> premise-vs-ancestor via the
        # union; the pre-fix code looked up the label, found R's empty
        # ancestor set, and downgraded the row to premise-vs-premise).
        plain = self._manifests("R", b_statement="1 = 1")
        renamed = self._manifests("cross-parent", b_statement="1 = 1")
        manifest_mod.parse_manifest(plain)
        manifest_mod.parse_manifest(renamed)
        for label, doc in (("R", plain), ("cross-parent", renamed)):
            with self.subTest(r_id=label):
                relations, probe_pairs, incompatible = self._relations(doc)
                self.assertEqual(relations[("cross-parent", ("A", "B", "C"))],
                                 ("exact", "premise-vs-ancestor"))
                # exact never probes and never conflicts.
                self.assertEqual(probe_pairs, [])
                self.assertEqual(incompatible, [])
                if label != "cross-parent":
                    # No row is keyed under the third parent's id when it is
                    # not itself the label (under the rename the one exact
                    # row shares the label, asserted above).
                    self.assertEqual([key for key in relations
                                      if key[0] == label], [])

    def test_real_cross_parent_id_recognizes_its_own_ancestors(self):
        # A parent literally named "cross-parent" must still behave as a real
        # parent: its own scoped ancestor set names its rows' relations, and
        # its id is never confused with the synthetic context.
        digest = run_check.report_mod.statement_digest
        doc = manifest([
            {"parent_task_id": "P", "candidates": [
                {"task_id": "C", "statement": "1 = 1",
                 "statement_sha256": digest("1 = 1")}]},
            {"parent_task_id": "cross-parent", "candidates": [
                {"task_id": "B", "statement": "2 = 2",
                 "statement_sha256": digest("2 = 2")}],
             "ancestors": [{"task_id": "A", "statement": "1 = 1",
                            "statement_sha256": digest("1 = 1")}]},
        ])
        manifest_mod.parse_manifest(doc)
        relations, probe_pairs, incompatible = self._relations(doc)
        # The same-parent row inside the real "cross-parent" parent keeps
        # that parent id and reads A through ITS ancestor set
        # (premise-vs-ancestor), exactly as it would under any other name.
        self.assertEqual(relations[("cross-parent", ("A", "B"))],
                         ("token-pattern", "premise-vs-ancestor"))
        # The group A/C spans P and the real parent -> synthetic context
        # (union ancestors = {A} -> premise-vs-ancestor); B/C is a synthetic
        # token-pattern row.
        self.assertEqual(relations[("cross-parent", ("A", "C"))],
                         ("exact", "premise-vs-ancestor"))
        self.assertEqual(relations[("cross-parent", ("B", "C"))],
                         ("token-pattern", "premise-vs-premise"))
        self.assertEqual(probe_pairs, [("cross-parent", "A", "B"),
                                       ("cross-parent", "B", "C")])
        self.assertEqual(incompatible, [])
        # The real parent's own pair joins under that parent's context (its
        # id is present in parents_by_pid), not the synthetic one.
        joined = run_check.join_hint_pairs([], probe_pairs, doc)
        self.assertEqual([pair["parent_task_id"] for pair in joined],
                         ["cross-parent", "cross-parent"])
        self.assertEqual(joined[0]["imports"], [])

    def test_join_routes_synthetic_and_real_cross_parent_id_apart(self):
        # Same-shape manifests: one with a synthetic cross-parent pair, one
        # with a real parent named "cross-parent". join_hint_pairs must probe
        # the synthetic pair under the co-occurring parents' shared effective
        # environment and the real pair under its own parent -- never mix them
        # up because both are spelled "cross-parent" at the boundary.
        synthetic = manifest([parent("P", [("a", "n ≥ 0")], imports=["Init"]),
                              parent("Q", [("b", "n ≥ 1")], imports=["Init"])])
        real = manifest([parent("cross-parent", [("a", "n ≥ 0"), ("b", "n ≥ 1")],
                                imports=["Mathlib"])])
        for doc in (synthetic, real):
            manifest_mod.parse_manifest(doc)
        synthetic_pairs = run_check.collect_hints(synthetic)[1]
        real_pairs = run_check.collect_hints(real)[1]
        self.assertEqual(synthetic_pairs, [("cross-parent", "a", "b")])
        self.assertEqual(real_pairs, [("cross-parent", "a", "b")])
        joined_syn = run_check.join_hint_pairs([], synthetic_pairs, synthetic)
        joined_real = run_check.join_hint_pairs([], real_pairs, real)
        # Same display label, different inherited context: the synthetic pair
        # carries the co-occurring parents' Init environment; the real pair
        # carries its own parent's Mathlib.
        self.assertEqual(joined_syn[0]["parent_task_id"], "cross-parent")
        self.assertEqual(joined_syn[0]["imports"], ["Init"])
        self.assertEqual(joined_real[0]["parent_task_id"], "cross-parent")
        self.assertEqual(joined_real[0]["imports"], ["Mathlib"])

    def test_join_synthetic_pair_ignores_unrelated_cross_parent_named_parent(self):
        # The combined shape: a real parent named "cross-parent" coexists with
        # a synthetic cross pair from two OTHER parents. Existence of that id
        # must not hand the synthetic pair the real parent's environment: the
        # synthetic pair inherits the co-occurring parents' shared effective
        # environment (P/Q default Mathlib here, R spells Init).
        doc = manifest([parent("P", [("a", "n ≥ 0")]),
                        parent("Q", [("b", "n ≥ 1")]),
                        parent("cross-parent", [("d", "False")], imports=["Init"])])
        manifest_mod.parse_manifest(doc)
        pairs = run_check.collect_hints(doc)[1]
        self.assertEqual(pairs, [("cross-parent", "a", "b")])
        joined = run_check.join_hint_pairs([], pairs, doc)
        self.assertEqual(joined[0]["parent_task_id"], "cross-parent")
        # P's context (omitted imports -> Mathlib at render time), never R's
        # explicit Init.
        self.assertEqual(joined[0]["imports"], [])
        self.assertEqual(joined[0]["probe"], {})

    def test_real_cross_parent_dedup_against_manifest_pair_survives_rename(self):
        # A hint pair inside a real parent named "cross-parent" that is also
        # an explicit_pairs entry under that same parent must not duplicate:
        # the co-occurrence discriminator keeps that pair label-keyed, so the
        # manifest-pair coverage dedup still sees it.
        doc = manifest([parent("cross-parent", [("a", "n ≥ 0"), ("b", "n ≥ 1")],
                               imports=["Mathlib"], explicit_pairs=[["a", "b"]])])
        manifest_mod.parse_manifest(doc)
        lean_pairs = run_check._probeable_pairs(run_check.collect_lean_pairs(doc))
        pairs = run_check.collect_hints(doc)[1]
        self.assertEqual(pairs, [("cross-parent", "a", "b")])
        joined = run_check.join_hint_pairs(lean_pairs, pairs, doc)
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0]["relation"], "explicit-pair")
        self.assertEqual(joined[0]["parent_task_id"], "cross-parent")


class RunWiringTests(unittest.TestCase):
    def run_no_lean(self, doc, extra_args=()):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(json.dumps(doc), encoding="utf-8")
            out = Path(tmp) / "report.json"
            code = run_check.run(["--manifest", str(manifest_path),
                                  "--no-lean", "--out", str(out),
                                  "--probe-dir", str(Path(tmp) / "probes"),
                                  *extra_args])
            self.assertEqual(code, 0)
            return json.loads(out.read_text(encoding="utf-8"))

    def test_no_lean_report_carries_environment_mismatch_rows(self):
        doc = manifest([parent("P", [("c1", "n ≥ 0")], imports=["Mathlib"]),
                        parent("Q", [("q1", "n ≥ 1")], imports=["Init"])])
        report = self.run_no_lean(doc)
        mismatch = [row for row in report["pairs"]
                    if row.get("detail", {}).get("reason") == "environment-mismatch"]
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0]["check_level"], "unknown")
        self.assertEqual(sorted(mismatch[0]["child_ids"]), ["c1", "q1"])

    def run_probed_unisolated(self, doc):
        """Run the full probe pipeline with mocked Lean and no OS sandbox."""
        calls = []

        def fake_run(_cmd, path, timeout, cwd=None, sandbox=None):
            calls.append({"path": Path(path),
                          "text": Path(path).read_text(encoding="utf-8"),
                          "timeout": timeout, "sandbox": sandbox})
            if str(path).endswith("-defeq.lean"):
                return {"outcome": "ok", "reason": None, "exit_code": 0,
                        "output": "", "duration_s": 0.01}
            return {"outcome": "failed", "reason": "probe-failed",
                    "exit_code": 1, "output": "error", "duration_s": 0.01}

        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(json.dumps(doc), encoding="utf-8")
            out = Path(tmp) / "report.json"
            with mock.patch.object(sandbox_mod.BubblewrapSandbox, "available",
                                   return_value=False), \
                    mock.patch.object(run_check, "_lean_version",
                                      return_value="Lean (test fixture)"), \
                    mock.patch.object(lean_probe, "run_probe", side_effect=fake_run):
                code = run_check.run(["--manifest", str(manifest_path),
                                      "--allow-unisolated-lean",
                                      "--out", str(out),
                                      "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 0)
        return calls

    def test_probe_files_use_same_parent_imports_and_probe_budget(self):
        # The written defeq/iff files carry the parent's import and heartbeat
        # budget and run_probe gets the parent's timeout, for both the
        # auto-selected and the explicit-pair target (one pair, no duplicate).
        for explicit in (False, True):
            extra = {"imports": ["Conjectures.Fixtures"],
                     "probe": {"max_heartbeats": 12345, "timeout_seconds": 7}}
            if explicit:
                extra["explicit_pairs"] = [["A", "B"]]
            doc = manifest([parent("P", [("A", "1 = 1"), ("B", "1  = 1")],
                                   **extra)])
            manifest_mod.parse_manifest(doc)
            with self.subTest(explicit=explicit):
                calls = self.run_probed_unisolated(doc)
                self.assertEqual(len(calls), 2)
                self.assertTrue(calls[0]["path"].name.endswith("-defeq.lean"))
                self.assertTrue(calls[1]["path"].name.endswith("-iff.lean"))
                for call in calls:
                    self.assertIsNone(call["sandbox"])
                    self.assertEqual(call["timeout"], 7)
                    self.assertIn("import Conjectures.Fixtures", call["text"])
                    self.assertIn("set_option maxHeartbeats 12345", call["text"])

    def test_no_lean_report_has_no_duplicate_pair_rows(self):
        doc = manifest([parent("P", [("c1", "x^2 ≤ 4"), ("c2", "x^2 ≤ 4"),
                                     ("c3", "x^3 ≤ 4")])])
        report = self.run_no_lean(doc)
        pair_keys = [frozenset(row["child_ids"]) for row in report["pairs"]]
        self.assertEqual(len(pair_keys), len(set(pair_keys)))

    def _wiring_partition(self, extra_args, want_hint, want_mismatch):
        # Real `run --no-lean --timeout N` wiring on the three-parent manifest:
        # one token-pattern row for the compatible pair, independent
        # environment-mismatch rows for the other two, and all three counted
        # as targets. run() feeds args.timeout to BOTH compatibility
        # judgments (hint stage + cross-parent join), so a divergent wiring
        # surfaces here as a raise, not a silent re-label.
        report = self.run_no_lean(three_way_manifest(), extra_args)
        hints = [sorted(row["child_ids"]) for row in report["pairs"]
                 if row["check_level"] == "token-pattern"]
        mismatch = [sorted(row["child_ids"]) for row in report["pairs"]
                    if row.get("detail", {}).get("reason") == "environment-mismatch"]
        self.assertEqual(hints, [want_hint])
        self.assertEqual(sorted(mismatch), sorted(want_mismatch))
        self.assertEqual(report["coverage"]["target_count"], 3)

    def test_wiring_default_cli_timeout_only_x_y_compatible(self):
        self._wiring_partition(["--timeout", str(run_check.DEFAULT_TIMEOUT)], ["x", "y"],
                               [["x", "z"], ["y", "z"]])

    def test_wiring_timeout_45_only_x_z_compatible(self):
        self._wiring_partition(["--timeout", "45"], ["x", "z"],
                               [["x", "y"], ["y", "z"]])


if __name__ == "__main__":
    unittest.main()
