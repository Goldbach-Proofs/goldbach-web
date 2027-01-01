"""Unit tests for the advisory equivalence lint (stdlib only, no Lean needed).

The Lean-layer expectations are checked end to end by the fixture matrix in
CI (workflow advisory-eq.yml); these tests cover everything that must hold
without running Lean: normalizer stability, manifest validation, probe-file
generation, classification mapping, report semantics, and cache invalidation.

Run from the repository root: python -m unittest tests.advisory_eq.test_advisory_eq
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.advisory_eq import VERSION, NORMALIZER_VERSION, PROBE_VERSION
from deploy.advisory_eq import fingerprints, lean_probe, sandbox
from deploy.advisory_eq import manifest as manifest_mod
from deploy.advisory_eq import report as report_mod
from deploy.advisory_eq import run_check

ROOT = Path(__file__).resolve().parents[2]


class NormalizerTests(unittest.TestCase):
    def test_stable_and_versioned(self):
        a, rules_a = fingerprints.normalize("∀ n : ℕ, n + 0 = n")
        b, _ = fingerprints.normalize("∀ n : ℕ, n + 0 = n")
        self.assertEqual(a, b)
        self.assertEqual(rules_a, ())
        with self.assertRaises(ValueError):
            fingerprints.normalize("x", version="9.9.9")

    def test_whitespace_and_fullwidth(self):
        fp1, rules1 = fingerprints.normalize("∀ n : ℕ,   n + 0 = n")
        fp2, _ = fingerprints.normalize("∀ n : ℕ, n + 0 = n")
        self.assertEqual(fp1, fp2)
        self.assertIn("whitespace-collapse", rules1)
        fp3, rules3 = fingerprints.normalize("∀ n ： ℕ, n + 0 = n")
        self.assertEqual(fp3, fp2)
        self.assertIn("fullwidth-punct", rules3)

    def test_identifier_letters_are_never_folded(self):
        # NFKC would map ℝ to R; the normalizer must not.
        fp_re, _ = fingerprints.normalize("(0 : ℝ) < x")
        fp_r, _ = fingerprints.normalize("(0 : R) < x")
        self.assertNotEqual(fp_re, fp_r)

    def test_quantifier_order_is_not_grouped(self):
        exists_first = "∃ x : ℕ, ∀ y : ℕ, y + 1 ≤ x"
        forall_first = "∀ y : ℕ, ∃ x : ℕ, y + 1 ≤ x"
        self.assertNotEqual(fingerprints.normalize(exists_first)[0],
                            fingerprints.normalize(forall_first)[0])
        self.assertNotEqual(fingerprints.token_fingerprint(exists_first),
                            fingerprints.token_fingerprint(forall_first))

    def test_witness_scope_change_is_not_textually_equivalent(self):
        # One witness shared by both conjuncts vs two independent witnesses.
        # Same binder name and near-identical text, different propositions.
        shared = "∃ x : ℕ, x = 0 ∧ x = 1"
        split = "(∃ x : ℕ, x = 0) ∧ (∃ x : ℕ, x = 1)"
        self.assertNotEqual(fingerprints.normalize(shared)[0],
                            fingerprints.normalize(split)[0])
        self.assertNotEqual(fingerprints.token_fingerprint(shared),
                            fingerprints.token_fingerprint(split))
        self.assertEqual(fingerprints.group_by_fingerprint(
            [("a", shared), ("b", split)]), {})
        self.assertEqual(fingerprints.group_by_token_pattern(
            [("a", shared), ("b", split)]), {})

    def test_alpha_rename_is_left_to_the_lean_probe(self):
        # Layer 1 is deliberately conservative: binder renaming is never
        # guessed textually; the explicit pair goes to Lean instead.
        self.assertNotEqual(
            fingerprints.normalize("∃ x : ℕ, x = 0 ∧ x = 1")[0],
            fingerprints.normalize("∃ z : ℕ, z = 0 ∧ z = 1")[0])

    def test_token_pattern_mirrors_register_numeric_filter(self):
        self.assertEqual(fingerprints.token_pattern("x^2 ≤ 4"),
                         fingerprints.token_pattern("x^3 ≤ 4"))
        self.assertNotEqual(fingerprints.token_pattern("x^2 ≤ 4"),
                            fingerprints.token_pattern("x^2 ≤ 5 ≠ 4"))

    def test_grouping(self):
        items = [("a", "∀ n : ℕ, n + 0 = n"), ("b", "∀ n : ℕ,  n + 0 = n"),
                 ("c", "∀ n : ℕ, n + 1 = n"), ("d", "∀ n : ℕ, n + 2 = n")]
        exact = fingerprints.group_by_fingerprint(items)
        self.assertEqual(sorted(exact.values()), sorted([["a", "b"]]))
        # Raw masked groups keep every member (numeric variants included);
        # the caller applies exact > fingerprint > token-pattern per pair.
        masked = fingerprints.group_by_token_pattern(items)
        self.assertEqual(sorted(masked.values()), sorted([["a", "b", "c", "d"]]))


class ManifestTests(unittest.TestCase):
    def test_valid_manifest_roundtrip(self):
        doc = {"schema": manifest_mod.MANIFEST_SCHEMA,
               "parents": [{"parent_task_id": "L-x",
                            "candidates": [{"task_id": "L-x-1", "statement": "True"}],
                            "probe": {"timeout_seconds": 30},
                            "explicit_pairs": [["L-x-1", "L-x-1"]]}]}
        parsed = manifest_mod.parse_manifest(doc)
        self.assertEqual(parsed["parents"][0]["parent_task_id"], "L-x")

    def test_rejects_bad_schema_id_and_duplicates(self):
        def base(**kw):
            return {"schema": manifest_mod.MANIFEST_SCHEMA,
                    "parents": [{"parent_task_id": "L-x",
                                 "candidates": [{"task_id": "L-x-1", "statement": "True"}],
                                 **kw}]}

        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest({"schema": "wrong", "parents": []})
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(base(parent_task_id="bad id!"))
        doc = base(candidates=[{"task_id": "L-x-1", "statement": "True"},
                               {"task_id": "L-x-1", "statement": "False"}])
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_rejects_long_and_blank_statements(self):
        doc = {"schema": manifest_mod.MANIFEST_SCHEMA,
               "parents": [{"parent_task_id": "L-x", "candidates": [
                   {"task_id": "L-x-1", "statement": "x" * 2001}]}]}
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)
        doc["parents"][0]["candidates"][0]["statement"] = "   "
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_probe_bounds_and_explicit_pairs(self):
        good = {"schema": manifest_mod.MANIFEST_SCHEMA,
                "parents": [{"parent_task_id": "L-x",
                             "candidates": [{"task_id": "L-x-1", "statement": "True"}],
                             "probe": {"timeout_seconds": 0}}]}
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(good)
        good["parents"][0]["probe"] = {"timeout_seconds": 1}
        good["parents"][0]["explicit_pairs"] = [{"pair": ["L-x-1"], "iff_proof": "rfl"}]
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(good)

    def test_fixture_manifest_parses(self):
        doc, _ = manifest_mod.load_fixture_manifest()
        self.assertEqual(len(doc["parents"]), 26)

    def test_adversarial_fixtures_are_refused_before_lean(self):
        doc, _ = manifest_mod.load_fixture_manifest()
        adversarial = {f"fixture-{case}" for case in range(12, 18)}
        seen = 0
        for parent in doc["parents"]:
            if parent["parent_task_id"] not in adversarial:
                continue
            seen += 1
            for candidate in parent["candidates"]:
                if candidate["task_id"].endswith("-a"):
                    with self.assertRaises(lean_probe.UnsafeEmbedding):
                        lean_probe.check_embeddable(candidate["statement"])
        self.assertEqual(seen, 6)

    def test_production_runs_are_validated_not_interpreted(self):
        def base(runs):
            return {"schema": manifest_mod.MANIFEST_SCHEMA,
                    "parents": [{"parent_task_id": "L-x",
                                 "candidates": [{"task_id": "L-x-1",
                                                 "statement": "True"}],
                                 "production_runs": runs}]}

        good = [{"run_id": 3, "state": "surplus", "reason": "duplicate_cut",
                 "premise_task_ids": ["L-x-1"]}]
        parsed = manifest_mod.parse_manifest(base(good))
        self.assertEqual(list(manifest_mod.iter_production_runs(parsed))[0][1]["reason"],
                         "duplicate_cut")
        for bad in (
            {"run_id": -1},
            {"run_id": "3"},
            {"run_id": 3, "reason": "duplicate cut with spaces"},
            {"run_id": 3, "premise_task_ids": ["bad id!"]},
            {"run_id": 3, "premise_task_ids": "L-x-1"},
        ):
            with self.assertRaises(manifest_mod.ManifestError, msg=bad):
                manifest_mod.parse_manifest(base([bad]))


class ProbeGenerationTests(unittest.TestCase):
    STATEMENT = "∀ n : ℕ, n + 0 = n"

    def test_verbatim_embedding(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = lean_probe.write_probes(Path(tmp), ["Mathlib"],
                                           self.STATEMENT, "∀ m : ℕ, m + 0 = m")
            text = info["defeq"]["path"].read_text(encoding="utf-8")
            self.assertIn(f"def adv_left : Prop := ({self.STATEMENT})", text)
            self.assertIn("theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl", text)
            # Closed-proposition contract: an unknown identifier must be an
            # elaboration error, never an implicitly quantified variable.
            self.assertIn("set_option autoImplicit false", text)
            self.assertIn("set_option relaxedAutoImplicit false", text)
            iff_text = info["iff"]["path"].read_text(encoding="utf-8")
            self.assertIn("simp_all [adv_left, adv_right]", iff_text)
            # The compiled proof's axiom set is checked, not just the tactic
            # exit status: admit compiles without Lean's sorry warning.
            self.assertIn("#print axioms adv_iff", iff_text)
            # pair key is content-derived and stable, covering environment
            # and budgets as well as both statements; the kind is the suffix
            expected_key = lean_probe.pair_key(
                self.STATEMENT, "∀ m : ℕ, m + 0 = m", ["Mathlib"])
            self.assertEqual(info["key"], expected_key)
            self.assertEqual(info["defeq"]["path"].name, expected_key + "-defeq.lean")
            self.assertEqual(info["iff"]["path"].name, expected_key + "-iff.lean")

    def test_multiline_statements_are_refused(self):
        multiline = "∀ n : ℕ,\n  n + 0 = n"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(lean_probe.UnsafeEmbedding):
                lean_probe.write_probes(Path(tmp), [], multiline, "True")
        self.assertRaises(lean_probe.UnsafeEmbedding, lean_probe.check_embeddable, multiline)

    def test_user_proofs_may_be_multiline(self):
        proof = "  intro h\n  exact h"
        self.assertEqual(lean_probe.check_proof_embeddable(proof), proof)
        with self.assertRaises(lean_probe.UnsafeEmbedding):
            lean_probe.check_proof_embeddable("intro h -- hide the rest")

    def test_native_oracles_are_refused_in_user_proofs(self):
        # Not plain kernel proofs, and banned by the production guard too.
        for bad in ("native_decide", "bv_decide", "by sorry"):
            with self.assertRaises(lean_probe.UnsafeEmbedding, msg=bad):
                lean_probe.check_proof_embeddable(bad)

    def test_unsafe_embeddings_refused(self):
        for bad in (
            "a -- b",
            "a /- b",
            "by sorry",
            "native_decide",
            "#eval x",
            "#guard_msgs in True",
            "@[simp] True",
            # command keywords that run code in Lean core
            "(True) run_elab do pure ()",
            "True run_meta do pure ()",
            "True run_cmd do pure ()",
            "True run_tac do pure ()",
            "elab \"evil\" : term => pure ()",
            "macro \"evil\" : term => pure ()",
            "syntax \"evil\" : term",
            "set_option maxHeartbeats 1000000 in True",
            "True\nrun_elab do pure ()",
            "True\rrun_elab do pure ()",
            "True\x00",
        ):
            with self.assertRaises(lean_probe.UnsafeEmbedding, msg=bad):
                lean_probe.check_embeddable(bad)

    def test_benign_propositions_are_accepted(self):
        for good in (
            "∀ n : ℕ, n + 0 = n",
            "(2 : ℕ) ≤ 4 ∧ (4 : ℕ) ≤ 2",
            "∃ x : ℝ, ∀ y : ℝ, y ≤ max x y",
            "∀ p : ℕ → Prop, (∀ x, p x) → p 3",
            "True",
        ):
            self.assertEqual(lean_probe.check_embeddable(good), good)

    def test_injection_writes_nothing(self):
        # The refusal happens before any probe file exists, so nothing the
        # statement contains can ever reach Lean.
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            with self.assertRaises(lean_probe.UnsafeEmbedding):
                lean_probe.write_probes(probe_dir, [], "(True) run_elab do pure ()", "True")
            self.assertEqual(list(probe_dir.iterdir()), [])

    def test_classify_output(self):
        spans = [(6, 6), (7, 7)]
        # plain relative path
        self.assertEqual(lean_probe.classify_output(
            "f.lean:6:0: error: unknown identifier 'foo'", spans, 9), "parse-failed")
        # absolute Windows path with drive-letter colon
        self.assertEqual(lean_probe.classify_output(
            r"D:\tmp\pair-x-defeq.lean:7:30: error(lean.unknownIdentifier): Unknown identifier `q`",
            spans, 9), "parse-failed")
        # an error on a tactic line (not the theorem line) is still probe-failed
        self.assertEqual(lean_probe.classify_output(
            r"D:\tmp\pair-x-iff.lean:13:4: error: simp made no progress", spans, 9),
            "probe-failed")
        self.assertEqual(lean_probe.classify_output(
            "deterministic timeout", spans, 9), "timeout")

    def test_defeq_failure_after_statements_is_not_defeq(self):
        # Both statements elaborated; Iff.rfl failed. That is a precise
        # "not definitionally equal" observation (still not non-equivalence).
        mismatch = ("f.lean:9:44: error: Type mismatch\n  Iff.rfl\nhas type\n"
                    "  ?m.1 ↔ ?m.1\nbut is expected to have type\n"
                    "  adv_left ↔ adv_right\n")
        spans = [(6, 6), (7, 7)]
        self.assertEqual(lean_probe.classify_output(mismatch, spans, 9, kind="defeq"),
                         "not-defeq")
        # The same post-statement error in the layer-3 searcher file is a
        # failed search, not a defect of the statements.
        self.assertEqual(lean_probe.classify_output(mismatch, spans, 9), "probe-failed")
        # An error at a statement line wins over the post-statement failure.
        self.assertEqual(lean_probe.classify_output(
            "f.lean:6:33: error: Unknown identifier `foo`\n" + mismatch, spans, 9,
            kind="defeq"), "parse-failed")
        # A *warning* on a statement line must not be mistaken for an error:
        # this pair elaborated, it is just not defeq. The positive control
        # carries the full calibrated mismatch body (see test_classification
        # for every shape the gate must refuse).
        self.assertEqual(lean_probe.classify_output(
            "f.lean:6:0: warning: declaration uses 'sorry'\n" + mismatch,
            spans, 9, kind="defeq"), "not-defeq")
        # An incomplete fragment — a located error without the full has-type /
        # expected-type evidence — is a failed probe, never a not-defeq
        # observation (a probe failure is not a mathematical conclusion).
        self.assertEqual(lean_probe.classify_output(
            "f.lean:9:3: error: Type mismatch", spans, 9, kind="defeq"),
            "probe-failed")

    def test_resource_budget_failures_are_distinguishable(self):
        spans = [(6, 6), (7, 7)]
        for message in ("maximum heartbeats exceeded, you may want to increase "
                        "the 'maxHeartbeats' option",
                        "maximum recursion depth has been reached"):
            self.assertEqual(lean_probe.classify_output(message, spans, 9), "resource-limit")
            self.assertEqual(lean_probe.classify_output(
                message, spans, 9, kind="defeq"), "resource-limit")

    def test_report_level_precedence(self):
        ok = {"outcome": "ok", "reason": None}
        fail = {"outcome": "failed", "reason": "not-defeq"}
        self.assertEqual(report_mod.pair_level(ok, fail), ("defeq", None))
        self.assertEqual(report_mod.pair_level(fail, ok), ("iff-proved", None))
        level, reason = report_mod.pair_level(fail, fail)
        self.assertEqual((level, reason), ("unknown", "not-defeq"))
        level, reason = report_mod.pair_level(None, None)
        self.assertEqual((level, reason), ("unknown", "skipped-cap"))
        # a failed defeq probe is never a non-equivalence verdict
        self.assertIn("may still be logically equivalent",
                      report_mod._REASONS["not-defeq"])

    def test_report_header_carries_versions(self):
        header = report_mod.make_report_header(
            {"lean_version": "Lean (version 4.36.0)", "mathlib_manifest_sha256": "abc"},
            {"max_pairs": 1})
        self.assertEqual(header["schema"], report_mod.REPORT_SCHEMA)
        self.assertEqual(header["checker"]["advisory_version"], VERSION)
        self.assertEqual(header["checker"]["normalizer_version"], NORMALIZER_VERSION)
        self.assertEqual(header["checker"]["probe_version"], PROBE_VERSION)


class HintCollectionTests(unittest.TestCase):
    def doc(self, **extra):
        parent = {"parent_task_id": "P", "candidates": [
            {"task_id": "c1", "statement": "∀ n : ℕ, n + 0 = n"},
            {"task_id": "c2", "statement": "∀ n : ℕ, n + 0 = n"},  # byte-identical to c1
            {"task_id": "c3", "statement": "∀ n : ℕ, n + 1 = n"},
            {"task_id": "c4", "statement": "∀ n : ℕ, n + 2 = n"},
        ], **extra}
        return {"schema": manifest_mod.MANIFEST_SCHEMA, "parents": [parent]}

    def test_exact_and_token_pattern_rows(self):
        rows, probe_pairs, incompatible = run_check.collect_hints(self.doc())
        exact = [row for row in rows if row["check_level"] == "exact"]
        tokens = [row for row in rows if row["check_level"] == "token-pattern"]
        # Exact pairs are locked individually: c1/c2 is byte-identical, and the
        # numeric variants c3/c4 pair with every member of that group (never
        # dropped with it), at token-pattern.
        self.assertEqual([sorted(row["child_ids"]) for row in exact], [["c1", "c2"]])
        self.assertEqual([sorted(row["child_ids"]) for row in tokens],
                         [["c1", "c3"], ["c1", "c4"], ["c2", "c3"],
                          ["c2", "c4"], ["c3", "c4"]])
        # exact groups never go to the lean stage; masked matches do, each
        # hint pair carrying its parent's context
        self.assertEqual(sorted(probe_pairs),
                         [("P", "c1", "c3"), ("P", "c1", "c4"), ("P", "c2", "c3"),
                          ("P", "c2", "c4"), ("P", "c3", "c4")])
        self.assertEqual(incompatible, [])

    def test_whitespace_variant_is_probed_without_hint_row(self):
        doc = {"schema": manifest_mod.MANIFEST_SCHEMA, "parents": [
            {"parent_task_id": "P", "candidates": [
                {"task_id": "c1", "statement": "∀ n : ℕ, n + 0 = n"},
                {"task_id": "c2", "statement": "∀ n : ℕ,  n + 0 = n"}]}]}
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        # not byte-identical (no exact row); the normalized fingerprint matches,
        # so the pair is sent to the lean stage whose verdict replaces the hint
        self.assertEqual(rows, [])
        self.assertEqual(sorted(probe_pairs), [("P", "c1", "c2")])
        self.assertEqual(incompatible, [])

    def test_cross_parent_exact_reports_cross_parent(self):
        doc = self.doc()
        doc["parents"].append({"parent_task_id": "Q", "candidates": [
            {"task_id": "q1", "statement": "∀ n : ℕ, n + 0 = n"}]})
        rows, _, incompatible = run_check.collect_hints(doc)
        exact = [row for row in rows if row["check_level"] == "exact"]
        # One row per byte-identical digest group, all members listed.
        self.assertEqual(len(exact), 1)
        self.assertEqual(exact[0]["parent_task_id"], "cross-parent")
        self.assertEqual(sorted(exact[0]["child_ids"]), ["c1", "c2", "q1"])
        self.assertEqual(incompatible, [])

    def test_lean_pairs_cover_parent_ancestor_and_explicit(self):
        doc = self.doc(statement="True",
                       ancestors=[{"task_id": "A1", "statement": "False"}],
                       explicit_pairs=[["c1", "c2"], ["c1", "A1"]])
        pairs = run_check.collect_lean_pairs(doc)
        relations = [pair["relation"] for pair in pairs]
        # 4 candidates x parent, 4 candidates x ancestor, 2 explicit
        self.assertEqual(relations.count("premise-vs-parent"), 4)
        self.assertEqual(relations.count("premise-vs-ancestor"), 4)
        self.assertEqual(relations.count("explicit-pair"), 2)
        explicit = [pair for pair in pairs if pair["relation"] == "explicit-pair"]
        self.assertIn({"c1", "A1"}, [set(pair["ids"]) for pair in explicit])

    def test_explicit_pair_unknown_id_rejected(self):
        doc = self.doc(explicit_pairs=[["c1", "ghost"]])
        with self.assertRaises(manifest_mod.ManifestError):
            run_check.collect_lean_pairs(doc)

    def test_exact_parent_match_names_premise_vs_parent(self):
        doc = {"schema": manifest_mod.MANIFEST_SCHEMA, "parents": [
            {"parent_task_id": "P", "statement": "True",
             "candidates": [{"task_id": "c1", "statement": "True"}]}]}
        rows, probe_pairs, incompatible = run_check.collect_hints(doc)
        exact = [row for row in rows if row["check_level"] == "exact"]
        self.assertEqual([sorted(row["child_ids"]) for row in exact], [["P", "c1"]])
        self.assertEqual(exact[0]["relation"], "premise-vs-parent")
        self.assertEqual(probe_pairs, [])
        self.assertEqual(incompatible, [])


class ProbePipelineTests(unittest.TestCase):
    def pair(self, stmt_i="∀ n : ℕ, n + 0 = n", stmt_j="∀ m : ℕ, m + 0 = m",
             proof=None):
        return {"relation": "explicit-pair", "parent_task_id": "P",
                "ids": ["a", "b"], "statements": [stmt_i, stmt_j],
                "imports": [], "probe": {}, "iff_proof": proof}

    def test_byte_identical_pairs_are_settled_at_exact(self):
        kept = run_check._probeable_pairs([
            self.pair(), self.pair("True", "True"), self.pair("True", "False")])
        self.assertEqual(len(kept), 2)
        self.assertEqual([pair["statements"] for pair in kept],
                         [["∀ n : ℕ, n + 0 = n", "∀ m : ℕ, m + 0 = m"],
                          ["True", "False"]])

    def test_defeq_artifact_is_recorded_when_searcher_finds_nothing(self):
        # Acceptance rule: every verified (defeq) row is replayable. When the
        # bounded iff searcher fails, the defeq probe file is the artifact.
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            args = SimpleNamespace(timeout=10)
            env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
            cache = run_check.PairCache(None, {})

            def fake_run(_cmd, path, _timeout, cwd=None, sandbox=None):
                if str(path).endswith("-defeq.lean"):
                    return {"outcome": "ok", "reason": None, "exit_code": 0,
                            "output": "", "duration_s": 0.01}
                return {"outcome": "failed", "reason": None, "exit_code": 1,
                        "output": "p.lean:12:2: error: unsolved goals",
                        "duration_s": 0.01}

            with mock.patch.object(lean_probe, "run_probe", side_effect=fake_run):
                defeq, iff, artifact, _key = run_check._probe_pair(
                    self.pair(), args, env, cache, probe_dir, None)
            self.assertEqual(defeq["outcome"], "ok")
            self.assertEqual(iff["reason"], "probe-failed")
            expected_key = lean_probe.pair_key(
                "∀ n : ℕ, n + 0 = n", "∀ m : ℕ, m + 0 = m", [])
            self.assertEqual(artifact, expected_key + "-defeq.lean")
            self.assertTrue((probe_dir / artifact).is_file())
            self.assertIn("theorem adv_defeq", (probe_dir / artifact).read_text(encoding="utf-8"))

    def test_user_supplied_proof_is_embedded_under_by_and_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            args = SimpleNamespace(timeout=10)
            env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
            cache = run_check.PairCache(None, {})
            proof = "exact ⟨fun h => h, fun h => h⟩"
            with mock.patch.object(lean_probe, "run_probe", return_value={
                    "outcome": "ok", "reason": None, "exit_code": 0,
                    "output": "", "duration_s": 0.01}) as runner:
                result, _key = run_check._user_iff_probe(
                    self.pair("True", "1 = 1", proof), args, env, cache, probe_dir, None)
            text = (probe_dir / result["artifact"]).read_text(encoding="utf-8")
            self.assertIn("theorem adv_iff : adv_left ↔ adv_right := by", text)
            self.assertIn(proof, text)
            self.assertIn("#print axioms adv_iff", text)
            self.assertEqual(runner.call_count, 1)

    def test_sorry_in_user_proof_is_refused_before_lean(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(timeout=10)
            env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
            cache = run_check.PairCache(None, {})
            result, _key = run_check._user_iff_probe(
                self.pair("True", "1 = 1", "sorry"), args, env, cache,
                Path(tmp), None)
            self.assertEqual(result["reason"], "unsafe-embedding")


class RunProbeFailureTests(unittest.TestCase):
    def test_missing_tool_is_infrastructure_not_a_verdict(self):
        result = lean_probe.run_probe(["advisory-eq-no-such-lean-binary"], "x", 5)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "tool-unavailable")
        self.assertEqual(result["sandbox"], "none")

    def test_sandbox_limit_failure_is_not_a_verdict(self):
        class FakeSandbox:
            name = "bubblewrap"

            def command(self, argv, cwd=None, cpu_seconds=120):
                return [sys.executable, "-c",
                        "print('advisory-eq: cannot enforce CPU time limit')"
                        "\nraise SystemExit(125)"]

        result = lean_probe.run_probe(["lean", "x"], "x", 5, sandbox=FakeSandbox())
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "sandbox-failed")

    def test_sandbox_build_failure_is_not_a_verdict(self):
        class BrokenSandbox:
            name = "bubblewrap"

            def command(self, argv, cwd=None, cpu_seconds=120):
                raise RuntimeError("sandbox requires lean_dir /x to exist")

        result = lean_probe.run_probe(["lean", "x"], "x", 5, sandbox=BrokenSandbox())
        self.assertEqual(result["reason"], "sandbox-failed")

    def test_sorryax_in_the_axiom_set_is_not_a_verified_proof(self):
        # `admit` produces a sorry warning with backticks in Lean 4.36 and
        # `sorryAx` in the axiom print; either signal must reject it.
        script = [sys.executable, "-c",
                  "print(\"'adv_iff' depends on axioms: [sorryAx]\")\n"
                  "print(\"'adv_iff' does not depend on any axioms\")"]
        result = lean_probe.run_probe(script, "unused", 30)
        self.assertEqual(result["outcome"], "sorry")
        self.assertEqual(result["reason"], "sorry-detected")

    def test_sorry_warning_is_matched_in_both_quote_styles(self):
        for message in (
            "p.lean:11:8: warning: declaration uses `sorry`",
            "p.lean:11:8: warning: declaration uses 'sorry'",
        ):
            script = [sys.executable, "-c", f"print({message!r})"]
            result = lean_probe.run_probe(script, "unused", 30)
            self.assertEqual(result["outcome"], "sorry", msg=message)

    def test_axiom_free_proof_is_ok(self):
        script = [sys.executable, "-c",
                  "print(\"'adv_iff' depends on axioms: [propext, "
                  "Classical.choice, Quot.sound]\")"]
        result = lean_probe.run_probe(script, "unused", 30)
        self.assertEqual(result["outcome"], "ok")


class ExpectationTests(unittest.TestCase):
    def test_pair_level_expectations_pin_each_pair(self):
        report = {"pairs": [
            report_mod.pair_row("fixture-20", "premise-vs-parent", "fixture-20",
                                "fx20-c", "exact", None, "P", "P"),
            report_mod.pair_row("fixture-20", "premise-vs-parent", "fx20-a",
                                "fixture-20", "unknown", "parse-failed", "x = 0", "P"),
        ]}
        doc = {"fixtures": [{"case": "20", "expect_pairs": [
            {"ids": ["fx20-c", "fixture-20"], "level": "exact"},
            {"ids": ["fx20-a", "fixture-20"], "level": "unknown",
             "reason": "parse-failed"}]}]}
        self.assertEqual(run_check._check_expectations(doc, report),
                         {"pass": 2, "fail": 0, "mismatches": []})

    def test_pair_level_mismatch_is_reported_with_the_pair(self):
        report = {"pairs": [
            report_mod.pair_row("fixture-20", "premise-vs-parent", "fx20-a",
                                "fixture-20", "defeq", None, "x = 0", "P"),
        ]}
        doc = {"fixtures": [{"case": "20", "expect_pairs": [
            {"ids": ["fx20-a", "fixture-20"], "level": "unknown",
             "reason": "parse-failed"}]}]}
        check = run_check._check_expectations(doc, report)
        self.assertEqual(check["pass"], 0)
        self.assertEqual(check["fail"], 1)
        self.assertEqual(check["mismatches"][0]["pair"], ["fixture-20", "fx20-a"])
        self.assertIn("defeq", check["mismatches"][0]["got"][0])


class ArtifactPathTests(unittest.TestCase):
    def test_artifact_must_stay_inside_probe_dir(self):
        self.assertEqual(
            run_check._artifact_relpath("/tmp/probes/a.lean", "/tmp/probes"),
            "a.lean")
        self.assertIsNone(
            run_check._artifact_relpath("/tmp/other/a.lean", "/tmp/probes"))
        self.assertIsNone(
            run_check._artifact_relpath("/tmp/probes/../escape.lean", "/tmp/probes"))


class ProductionRecordTests(unittest.TestCase):
    def manifest(self, directory, runs):
        path = Path(directory) / "manifest.json"
        path.write_text(json.dumps({
            "schema": manifest_mod.MANIFEST_SCHEMA,
            "parents": [{"parent_task_id": "L-p",
                         "candidates": [{"task_id": "L-p-1", "statement": "True"}],
                         "production_runs": runs}],
        }), encoding="utf-8")
        return path

    def test_records_are_restated_in_a_separate_non_lean_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = [{"run_id": 12, "state": "surplus", "reason": "duplicate_cut",
                     "premise_task_ids": ["L-p-1"]}]
            out = Path(tmp) / "report.json"
            code = run_check.run(["--manifest", str(self.manifest(tmp, runs)),
                                  "--no-lean", "--out", str(out),
                                  "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 0)
            report = json.loads(out.read_text(encoding="utf-8"))
            records = report["production_records"]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["reason"], "duplicate_cut")
            self.assertEqual(records[0]["source"], "production-register")
            self.assertEqual(records[0]["premise_task_ids"], ["L-p-1"])
            # Clearly separated from Lean equivalence: no pair row carries the
            # production label, and the report says the record was not computed.
            self.assertTrue(all(row["check_level"] != "duplicate-cut"
                                for row in report["pairs"]))
            self.assertIn("NOT computed", records[0]["note"])
            self.assertIn("production records: 1",
                          report_mod.render_text(report))

    def test_absent_production_data_is_an_empty_section_not_a_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            run_check.run(["--manifest", str(self.manifest(tmp, [])),
                           "--no-lean", "--out", str(out),
                           "--probe-dir", str(Path(tmp) / "probes")])
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["production_records"], [])


class CacheTests(unittest.TestCase):
    def test_cache_invalidated_by_environment_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            env = {"lean_version": "v1", "mathlib_manifest_sha256": "m1"}
            cache = run_check.PairCache(path, env)
            cache.put("k", {"outcome": "ok", "reason": None})
            cache.flush()
            again = run_check.PairCache(path, env)
            self.assertIn("k", again.data)
            changed = run_check.PairCache(path, {**env, "lean_version": "v2"})
            self.assertEqual(changed.data, {})

    def test_cache_key_covers_pair_content_and_config(self):
        k1 = run_check.PairCache.key("pair", "A", "B", ["Mathlib"], {"t": 1}, None)
        k2 = run_check.PairCache.key("pair", "B", "A", ["Mathlib"], {"t": 1}, None)
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, run_check.PairCache.key(
            "pair", "A", "B", ["Mathlib"], {"t": 2}, None))
        self.assertNotEqual(k1, run_check.PairCache.key(
            "pair", "A", "B", ["Mathlib"], {"t": 1}, "rfl"))

    def test_cache_invalidated_by_checker_or_normalizer_version(self):
        # The plan requires the cache key to cover checker/normalizer/probe
        # versions as well as Lean and the Mathlib manifest hash. The cache
        # stores all versions and discards the whole file on any change.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            env = {"lean_version": "v1", "mathlib_manifest_sha256": "m1"}
            cache = run_check.PairCache(path, env)
            cache.put("k", {"outcome": "ok", "reason": None})
            cache.flush()
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["versions"], run_check._versions())
            for field in ("advisory", "normalizer", "probe"):
                tampered = json.loads(path.read_text(encoding="utf-8"))
                tampered["versions"][field] = "0.0.0-old"
                path.write_text(json.dumps(tampered), encoding="utf-8")
                self.assertEqual(run_check.PairCache(path, env).data, {},
                                 msg=f"{field} version change must invalidate")


class SandboxTests(unittest.TestCase):
    def make(self):
        return sandbox.BubblewrapSandbox(lean_dir=ROOT, probe_dir=ROOT / "probes")

    def test_command_unshares_and_mounts(self):
        probe = self.make()
        argv = probe.command(["lake", "env", "lean", "probe.lean"],
                             cwd=ROOT, cpu_seconds=60)
        self.assertEqual(argv[1], "-c")
        shell_name = Path(argv[0]).name.lower()
        self.assertIn(shell_name, ("bash", "bash.exe", "sh", "sh.exe"), argv[0])
        joined = " ".join(argv)
        for flag in ("--unshare-all", "--die-with-parent", "--new-session",
                     "--clearenv", "--tmpfs /tmp"):
            self.assertIn(flag, joined)
        # The host root is deliberately NOT mounted: a read-only mount of `/`
        # would still expose every host file readable by the invoking user.
        self.assertNotIn("--ro-bind / /", joined)
        self.assertIn(f"--ro-bind {probe.lean_dir}", joined)
        self.assertIn(f"--bind {probe.probe_dir}", joined)
        self.assertEqual(argv[-5:], ["--", "lake", "env", "lean", "probe.lean"])

    def test_environment_is_built_from_allowlist_only(self):
        probe = self.make()
        joined = " ".join(probe.command(["lean", "x.lean"]))
        # Whitelisted variables are set explicitly...
        for var in ("HOME", "TMPDIR", "PATH", "USER"):
            self.assertIn(f"--setenv {var}", joined)
        # ...and no host variable is passed through: --clearenv plus explicit
        # --setenv means the probe sees only what the allowlist permits.
        self.assertIn("--clearenv", joined)
        for leaked in ("AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN",
                       "SSH_AUTH_SOCK", "OPENAI_API_KEY", "HTTP_PROXY"):
            self.assertNotIn(leaked, joined)

    def test_home_and_tmpdir_are_throwaway(self):
        probe = self.make()
        argv = probe.command(["lean", "x.lean"])
        joined = " ".join(argv)
        self.assertIn("--setenv HOME /tmp/advisory-home", joined)
        self.assertIn("--setenv TMPDIR /tmp/advisory-home", joined)
        # The host home must never be *mounted*. Compare mount source paths
        # by path components, not substrings: on CI runners the trusted
        # lean checkout lives under $HOME (e.g. /home/runner/work/.../lean),
        # so a naive "--ro-bind /home/runner" substring match would falsely
        # flag that necessary, trusted mount as a host-home bind.
        home = Path.home().resolve()
        mount_sources = set()
        for i, token in enumerate(argv):
            if token in ("--bind", "--ro-bind", "--rw-bind"):
                if i + 1 < len(argv):
                    mount_sources.add(Path(argv[i + 1]).resolve())
        self.assertNotIn(home, mount_sources)

    def test_system_mounts_are_read_only_and_partial(self):
        probe = self.make()
        joined = " ".join(probe.command(["lean", "x.lean"]))
        if sys.platform.startswith("linux"):
            # On Linux the minimal system trees are mounted read-only.
            for path in ("/usr", "/etc"):
                self.assertIn(f"--ro-bind {path} {path}", joined)
        # Always true (every platform): only the trees that exist are mounted
        # and the whole host root is never bind-mounted — unrelated host paths
        # that used to leak through the whole-root bind stay absent.
        self.assertNotIn("--ro-bind / /", joined)
        self.assertNotIn("--ro-bind / ", joined)

    def test_elan_home_is_set_when_mounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            elan = Path(tmp) / ".elan"
            elan.mkdir()
            probe = sandbox.BubblewrapSandbox(lean_dir=ROOT, probe_dir=ROOT / "probes",
                                              extra_ro=[elan])
            joined = " ".join(probe.command(["lean", "x.lean"]))
            self.assertIn(f"--ro-bind {elan}", joined)
            self.assertIn(f"--setenv ELAN_HOME {elan}", joined)

    def test_elan_home_absent_without_mount(self):
        joined = " ".join(self.make().command(["lean", "x.lean"]))
        self.assertNotIn("ELAN_HOME", joined)

    def test_limits_cap_cpu_files_and_processes(self):
        probe = self.make()
        script = probe.command(["lean", "x.lean"], cpu_seconds=120)[2]
        self.assertIn("ulimit -t 150", script)  # cpu_seconds + grace
        # No virtual-memory cap: Lean mmaps many Mathlib oleans; a -v cap
        # breaks elaboration. RSS is bounded by the OS, not by ulimit -v.
        self.assertNotIn("ulimit -v", script)
        self.assertIn("ulimit -n", script)
        self.assertIn(f"ulimit -u {sandbox.DEFAULT_MAX_PROCESSES}", script)
        self.assertIn("ulimit -c 0", script)

    def test_policy_refuses_manifest_without_sandbox(self):
        with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=False):
            with self.assertRaises(sandbox.SandboxUnavailable):
                sandbox.resolve_probe_policy("manifest")
            fixtures = sandbox.resolve_probe_policy("fixtures")
            self.assertFalse(fixtures.sandboxed)
            self.assertIn("without OS isolation", fixtures.note)
            explicit = sandbox.resolve_probe_policy("manifest", allow_unisolated=True)
            self.assertFalse(explicit.sandboxed)
            self.assertIn("--allow-unisolated-lean", explicit.note)

    def test_policy_prefers_sandbox_when_available(self):
        with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=True):
            policy = sandbox.resolve_probe_policy("manifest")
            self.assertTrue(policy.sandboxed)
            self.assertIsNotNone(sandbox.build_sandbox(policy, ROOT, ROOT / "probes"))

    def test_missing_mounted_path_fails_closed(self):
        # A nonexistent lean_dir must not silently degrade to a broad mount.
        with self.assertRaises(sandbox.SandboxUnavailable):
            sandbox.BubblewrapSandbox(
                lean_dir=Path("/nonexistent/lean-checkout"),
                probe_dir=ROOT / "probes").command(["lean", "x.lean"])

    def _manifest(self, directory):
        path = Path(directory) / "manifest.json"
        path.write_text(json.dumps({
            "schema": manifest_mod.MANIFEST_SCHEMA,
            "parents": [{"parent_task_id": "L-x",
                         "candidates": [{"task_id": "L-x-1", "statement": "True"}]}],
        }), encoding="utf-8")
        return path

    def test_manifest_probes_refused_without_sandbox_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=False):
                code = run_check.run([
                    "--manifest", str(self._manifest(tmp)),
                    "--out", str(Path(tmp) / "report.json"),
                    "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 2)

    def test_layers_0_1_still_run_without_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sandbox.BubblewrapSandbox, "available", return_value=False):
                code = run_check.run([
                    "--manifest", str(self._manifest(tmp)),
                    "--no-lean",
                    "--out", str(Path(tmp) / "report.json"),
                    "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 0)
            report = json.loads((Path(tmp) / "report.json").read_text(encoding="utf-8"))
            self.assertNotIn("sandbox", report["resource_limits"])


class SanitizeOutputTests(unittest.TestCase):
    """Output scrubbing: a malicious diagnostic cannot grow or pollute reports."""

    def test_output_is_bounded(self):
        huge = "x" * 100_000
        out = lean_probe.sanitize_output(huge)
        self.assertLessEqual(len(out), lean_probe.MAX_OUTPUT_CHARS + 80)
        self.assertIn("[truncated", out)

    def test_short_output_passes_through(self):
        text = "f.lean:6:0: error: unknown identifier 'foo'"
        self.assertEqual(lean_probe.sanitize_output(text), text)

    def test_host_paths_are_redacted(self):
        text = "/home/maintainer/secret/keys.txt:1:0: error: boom"
        out = lean_probe.sanitize_output(text)
        self.assertNotIn("/home/maintainer/secret", out)
        self.assertIn("<path>", out)

    def test_path_traversal_is_flattened(self):
        text = "../../etc/shadow:2:0: error: nope"
        out = lean_probe.sanitize_output(text)
        self.assertNotIn("../..", out)

    def test_malicious_leak_of_canary_is_redacted(self):
        # The adversarial case: a probe that read a host file tries to echo it
        # through an error message. Two independent layers must both hold:
        #   1. the sandbox keeps the file unreadable (integration test below);
        #   2. even if text reached the output, host path layout is redacted
        #      so the report cannot confirm a host file path leaked.
        text = ("/home/maintainer/.ssh/id_rsa:1:0: error: "
                "leaked host credential layout")
        out = lean_probe.sanitize_output(text)
        self.assertNotIn(".ssh/id_rsa", out)
        self.assertIn("<path>", out)

    def test_distinct_paths_get_distinct_placeholders(self):
        # Distinct host paths must not fold onto one placeholder: the defeq
        # evidence gate compares diagnostic locations to tell the generated
        # `#print axioms` fallout (same file) from an unrelated second error.
        text = ("/home/leanuser/adv-pair-a-defeq.lean:9:44: error: Type mismatch\n"
                "/home/leanuser/adv-pair-b-defeq.lean:11:14: error: unknown constant")
        out = lean_probe.sanitize_output(text)
        first, second = out.splitlines()
        self.assertTrue(first.startswith("/<path>:"), first)
        self.assertTrue(second.startswith("/<path_2>:"), second)

    def test_repeated_path_keeps_one_placeholder(self):
        # The same original path is the same file: every occurrence inside one
        # call maps to the placeholder minted for its first appearance.
        path = "/home/leanuser/adv-pair-a-defeq.lean"
        out = lean_probe.sanitize_output(
            f"{path}:9:44: error: Type mismatch\n"
            f"{path}:11:14: error: unknown constant")
        self.assertEqual([line.split(":")[0] for line in out.splitlines()],
                         ["/<path>", "/<path>"])

    def test_placeholder_numbers_increase_per_new_path(self):
        out = lean_probe.sanitize_output("/a/one/x.lean:1:0: error\n"
                                         "/b/two/y.lean:2:0: error\n"
                                         "/c/three/z.lean:3:0: error")
        self.assertEqual(out.splitlines(), ["/<path>:1:0: error",
                                            "/<path_2>:2:0: error",
                                            "/<path_3>:3:0: error"])

    def test_no_raw_path_segment_survives(self):
        # Identity-preserving placeholders must not weaken the redaction: no
        # segment of any scrubbed path may reach the report.
        out = lean_probe.sanitize_output("/home/leanuser/adv-pair-a-defeq.lean:9:44: error\n"
                                         "/srv/build/adv-pair-b-defeq.lean:11:14: error")
        for segment in ("home", "leanuser", "adv-pair-a-defeq", "srv", "build",
                        "adv-pair-b-defeq"):
            self.assertNotIn(segment, out)
        self.assertIn("<path>", out)

    def test_run_probe_sanitizes(self):
        # The result dict is what reaches the report; a failed probe's raw
        # host paths must never survive into it.
        result = lean_probe.run_probe(
            [sys.executable, "-c",
             "print('/home/user/.ssh/id_rsa:1:0: error: boom')"],
            "unused", 30)
        self.assertNotIn("/home/user/.ssh", result["output"])


class NoLeanEndToEndTests(unittest.TestCase):
    def test_fixture_run_layers_0_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            code = run_check.run(["--fixtures", "--no-lean", "--out", str(out),
                                  "--probe-dir", str(Path(tmp) / "probes")])
            # A --fixtures run whose
            # expectations are not met exits 1 even without --strict-fixtures
            # and even under --no-lean; layers 0/1 cannot settle the Lean-level
            # expectations, so the run must not read as a green matrix. The
            # report is still written and carries every hint row below.
            self.assertEqual(code, 1)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["schema"], report_mod.REPORT_SCHEMA)
            self.assertIn("not-run", report["checker"]["lean_version"])
            # Production's duplicate_cut record is restated, separately.
            records = report["production_records"]
            self.assertEqual([record["reason"] for record in records], ["duplicate_cut"])
            self.assertEqual(records[0]["parent_task_id"], "fixture-01")
            exact = [row for row in report["pairs"] if row["check_level"] == "exact"]
            parents = {row["parent_task_id"] for row in exact}
            self.assertIn("fixture-01", parents)
            self.assertIn("fixture-11", parents)
            # layers 0/1 never produce a lean verdict on their own
            self.assertNotIn(
                "defeq", {row["check_level"] for row in report["pairs"]})

    def test_expectation_check_reports_skipped_probes_as_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.json"
            run_check.run(["--fixtures", "--no-lean", "--out", str(out),
                           "--probe-dir", str(Path(tmp) / "probes")])
            report = json.loads(out.read_text(encoding="utf-8"))
            check = report["expectation_check"]
            self.assertGreater(check["fail"], 0)  # probes were skipped: honestly missing


if __name__ == "__main__":
    unittest.main()
