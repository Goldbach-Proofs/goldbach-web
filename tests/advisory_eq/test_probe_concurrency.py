"""Concurrency and isolation guarantees for generated Lean probe files.

Regression tests for subtitle D / P0: one content key per (ordered imports,
budgets, probe version, both statements, user proof) plus a kind suffix; one
exclusive physical file per write ending in that kind suffix (`-defeq.lean`,
`-iff.lean`, `-user-iff.lean`) even on collision. Multiple threads hitting the
same key in the same directory must never overwrite each other's artifacts,
and different environments or proofs must never collide.
"""

import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.advisory_eq import lean_probe, run_check
from deploy.advisory_eq import PROBE_VERSION


class PairKeyTests(unittest.TestCase):
    A = "∀ n : ℕ, n + 0 = n"
    B = "∀ m : ℕ, m + 0 = m"
    PROOF = "exact ⟨fun h => h, fun h => h⟩"

    def test_ordered_imports_and_empty_equals_mathlib(self):
        base = lean_probe.pair_key(self.A, self.B)
        self.assertEqual(base, lean_probe.pair_key(self.A, self.B, []))
        self.assertEqual(base, lean_probe.pair_key(self.A, self.B, ["Mathlib"]))
        self.assertNotEqual(base, lean_probe.pair_key(self.A, self.B, ["Mathlib", "Init"]))
        self.assertNotEqual(base, lean_probe.pair_key(self.A, self.B, ["Init", "Mathlib"]))
        self.assertEqual(
            lean_probe.pair_key(self.A, self.B, ["Mathlib", "Init"]),
            lean_probe.pair_key(self.A, self.B, ["Mathlib", "Init"],
                                lean_probe.DEFAULT_MAX_HEARTBEATS,
                                lean_probe.DEFAULT_MAX_REC_DEPTH))
        self.assertEqual(base, lean_probe.pair_key(
            self.A, self.B, [], lean_probe.DEFAULT_MAX_HEARTBEATS,
            lean_probe.DEFAULT_MAX_REC_DEPTH))

    def test_budgets_version_statements_and_user_proof(self):
        base = lean_probe.pair_key(self.A, self.B)
        self.assertNotEqual(base, lean_probe.pair_key(self.A, self.B, max_heartbeats=100))
        self.assertNotEqual(base, lean_probe.pair_key(self.A, self.B, max_rec_depth=16))
        self.assertNotEqual(lean_probe.pair_key(self.A, self.B, max_heartbeats=100),
                            lean_probe.pair_key(self.A, self.B, max_heartbeats=200))
        self.assertNotEqual(lean_probe.pair_key(self.A, self.B, max_rec_depth=16),
                            lean_probe.pair_key(self.A, self.B, max_rec_depth=32))
        self.assertNotEqual(base, lean_probe.pair_key(self.B, self.A))
        self.assertNotEqual(base, lean_probe.pair_key(
            self.A, self.B, iff_proof=self.PROOF))
        self.assertNotEqual(lean_probe.pair_key(self.A, self.B, iff_proof=self.PROOF),
                            lean_probe.pair_key(self.A, self.B, iff_proof=self.PROOF + " "))
        with mock.patch.object(lean_probe, "PROBE_VERSION", PROBE_VERSION + "-next"):
            self.assertNotEqual(base, lean_probe.pair_key(self.A, self.B))

    def test_same_key_is_stable_across_calls(self):
        args = (self.A, self.B, ["Init", "Mathlib"], 1234, 256)
        self.assertEqual(lean_probe.pair_key(*args), lean_probe.pair_key(*args))


class ExclusiveProbeFileTests(unittest.TestCase):
    A = "∀ n : ℕ, n + 0 = n"
    B = "∀ m : ℕ, m + 0 = m"

    def test_default_filename_preferred_and_symlink_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Probe files live in a dedicated subdirectory; the symlink target
            # sits adjacent under the same temp root, so nothing with a fixed
            # name ever touches the system TEMP root.
            directory = Path(tmp) / "probes"
            directory.mkdir()
            key = lean_probe.pair_key(self.A, self.B)
            first = lean_probe.write_probe_file(directory, key, "iff", "first\n")
            self.assertEqual(first.name, key + "-iff.lean")
            self.assertEqual(first.read_text(encoding="utf-8"), "first\n")
            second = lean_probe.write_probe_file(directory, key, "iff", "second\n")
            self.assertNotEqual(second, first)
            # Collision token is inserted BEFORE the kind suffix, so any reader
            # keying on the `-iff.lean` ending still classifies it correctly.
            self.assertTrue(second.name.endswith("-iff.lean"), second.name)
            self.assertTrue(second.name.startswith(key + "-"), second.name)
            self.assertNotEqual(second.name, first.name)
            self.assertEqual(first.read_text(encoding="utf-8"), "first\n")
            self.assertEqual(second.read_text(encoding="utf-8"), "second\n")

            # A symlink at the default name must never be written through.
            first.unlink()
            outside = Path(tmp) / "outside-probe-target.lean"
            outside.write_text("untouched\n", encoding="utf-8")
            try:
                os.symlink(outside, directory / (key + "-iff.lean"))
            except OSError:
                if sys.platform == "win32":
                    # Creating a symlink needs Developer Mode or an elevated
                    # token; the write-through check cannot run without it.
                    self.skipTest("symlink creation is not available on this "
                                  "Windows host")
                raise  # a real failure on Linux/CI must fail, never skip
            linked = lean_probe.write_probe_file(directory, key, "iff", "third\n")
            self.assertNotEqual(linked.name, key + "-iff.lean")
            self.assertTrue(linked.name.endswith("-iff.lean"))
            self.assertEqual(outside.read_text(encoding="utf-8"), "untouched\n")
            self.assertEqual(linked.read_text(encoding="utf-8"), "third\n")

    def test_kinds_share_key_but_differ_only_by_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            key = lean_probe.pair_key(self.A, self.B)
            paths = {
                kind: lean_probe.write_probe_file(directory, key, kind, kind + "\n")
                for kind in ("defeq", "iff", "user-iff")
            }
            self.assertEqual(paths["defeq"].name, key + "-defeq.lean")
            self.assertEqual(paths["iff"].name, key + "-iff.lean")
            self.assertEqual(paths["user-iff"].name, key + "-user-iff.lean")
            for kind, path in paths.items():
                self.assertTrue(path.name.endswith(f"-{kind}.lean"))
                self.assertEqual(path.read_text(encoding="utf-8"), kind + "\n")

    def test_concurrent_same_key_creates_distinct_physical_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            key = lean_probe.pair_key(self.A, self.B)
            barrier = threading.Barrier(8)
            payloads = [f"payload-{i}\n" for i in range(8)]

            def writer(i):
                barrier.wait(timeout=10)
                path = lean_probe.write_probe_file(directory, key, "user-iff", payloads[i])
                return path, payloads[i]

            with ThreadPoolExecutor(max_workers=8) as pool:
                written = list(pool.map(writer, range(8)))
            names = [path.name for path, _ in written]
            self.assertEqual(len(set(names)), 8)
            self.assertTrue(all(name.endswith("-user-iff.lean") for name in names), names)
            for path, payload in written:
                self.assertEqual(path.read_text(encoding="utf-8"), payload)
            self.assertEqual(len(list(directory.iterdir())), 8)

    def test_concurrent_write_probes_same_key_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            barrier = threading.Barrier(6)

            def writer(_i):
                barrier.wait(timeout=10)
                return lean_probe.write_probes(
                    directory, ["Init"], self.A, self.B,
                    max_heartbeats=1000, max_rec_depth=64)

            with ThreadPoolExecutor(max_workers=6) as pool:
                infos = list(pool.map(writer, range(6)))
            self.assertEqual(len({info["defeq"]["path"].name for info in infos}), 6)
            self.assertEqual(len({info["iff"]["path"].name for info in infos}), 6)
            for info in infos:
                for side in ("defeq", "iff"):
                    path = info[side]["path"]
                    self.assertTrue(path.name.endswith(f"-{side}.lean"), path.name)
                    text = path.read_text(encoding="utf-8")
                    self.assertIn("set_option maxHeartbeats 1000", text)
                    self.assertIn("import Init", text)
                    self.assertNotIn("import Mathlib", text)
            self.assertEqual(len(list(directory.iterdir())), 12)

    def test_distinct_environments_produce_distinct_default_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            envs = [
                ([], 1000, 64),
                (["Mathlib"], 1000, 64),
                (["Init"], 1000, 64),
                ([], 2000, 64),
                ([], 1000, 65),
            ]
            paths = []
            for imports, hb, rd in envs:
                info = lean_probe.write_probes(directory, imports, self.A, self.B,
                                               max_heartbeats=hb, max_rec_depth=rd)
                paths.append(info["defeq"]["path"])
                self.assertTrue(info["defeq"]["path"].name.endswith("-defeq.lean"))
            self.assertEqual(len({p.name for p in paths}), len(envs))
            self.assertTrue(all(p.name.endswith("-defeq.lean") for p in paths))
            # [] and ["Mathlib"] are the same effective environment: the first
            # gets the default name, the second a collision-suffixed name, and
            # both keep their `-defeq.lean` ending.
            self.assertEqual(paths[0].name,
                             lean_probe.pair_key(self.A, self.B, ["Mathlib"],
                                                 1000, 64) + "-defeq.lean")
            self.assertNotEqual(paths[0], paths[1])
            self.assertTrue(paths[1].name.endswith("-defeq.lean"))


def _pair(stmt_i, stmt_j, imports=None, proof=None, probe=None):
    return {
        "relation": "explicit-pair", "parent_task_id": "P", "ids": ["a", "b"],
        "statements": [stmt_i, stmt_j], "imports": imports or [],
        "probe": probe or {}, "iff_proof": proof,
    }


class PipelineConcurrencyTests(unittest.TestCase):
    A = "∀ n : ℕ, n + 0 = n"
    B = "∀ m : ℕ, m + 0 = m"
    PROOF = "exact ⟨fun h => h, fun h => h⟩"

    def setUp(self):
        self.args = SimpleNamespace(timeout=10)
        self.env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)

    def test_probed_pairs_with_different_environments_keep_distinct_artifacts(self):
        pairs = [
            _pair(self.A, self.B),
            _pair(self.A, self.B, imports=["Mathlib"]),
            _pair(self.A, self.B, imports=["Init"]),
            _pair(self.A, self.B, probe={"max_heartbeats": 123}),
            _pair(self.A, self.B, probe={"max_rec_depth": 17}),
            _pair(self.B, self.A),
        ]
        seen = []

        def fake_run(_cmd, path, _timeout, cwd=None, sandbox=None):
            name = Path(path).name
            text = Path(path).read_text(encoding="utf-8")
            seen.append((name, text))
            if name.endswith("-defeq.lean"):
                return {"outcome": "ok", "reason": None, "exit_code": 0,
                        "output": "", "duration_s": 0.01}
            return {"outcome": "failed", "reason": "probe-failed", "exit_code": 1,
                    "output": "error", "duration_s": 0.01}

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(lean_probe, "run_probe", side_effect=fake_run):
                results = [run_check._probe_pair(
                    pair, self.args, self.env, run_check.PairCache(None, {}),
                    Path(tmp), None) for pair in pairs]
            artifacts = [res[2] for res in results]
            self.assertEqual(len(set(artifacts)), len(pairs))
            for artifact in artifacts:
                self.assertIsNotNone(artifact)
                self.assertTrue(artifact.endswith("-defeq.lean"), artifact)
                text = (Path(tmp) / artifact).read_text(encoding="utf-8")
                self.assertIn("theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl", text)
            # Every generated file was read by run_probe, and their contents
            # reflect their distinct environments/budgets.
            self.assertEqual(len(seen), len(pairs) * 2)
            self.assertTrue(all(name.endswith("-defeq.lean") or name.endswith("-iff.lean")
                                for name, _ in seen))
            contents = {text for _, text in seen}
            # The default-environment, explicit-Mathlib and reverse-order
            # pairs share probe files where their effective inputs agree;
            # all other environments/budgets are distinct.
            self.assertEqual(len(contents), len(pairs) * 2 - 2)
            self.assertTrue(any("import Init" in text for text in contents))
            self.assertTrue(any("set_option maxHeartbeats 123" in text for text in contents))
            self.assertTrue(any("set_option maxRecDepth 17" in text for text in contents))

    def test_barrier_parallel_pipeline_with_user_proof_and_repeated_same_key(self):
        # 8 threads: 3 user proofs (one repeated key) + 5 ordinary pairs
        # (two repeated keys). barrier counts only the first run_probe call
        # per thread (each pair calls run_probe twice for ordinary pairs).
        pairs = [
            _pair(self.A, self.B, proof=self.PROOF),
            _pair(self.A, self.B, proof=self.PROOF),
            _pair(self.A, self.B, proof=self.PROOF + " "),
            _pair(self.A, self.B, imports=["Init"]),
            _pair(self.A, self.B, imports=["Init", "Mathlib"]),
            _pair(self.A, self.B),
            _pair(self.A, self.B),
            _pair(self.B, self.A),
        ]
        barrier = threading.Barrier(len(pairs))
        seen = []
        synced = set()

        def fake_run(_cmd, path, _timeout, cwd=None, sandbox=None):
            name = Path(path).name
            text = Path(path).read_text(encoding="utf-8")
            seen.append((name, text))
            thread_id = threading.get_ident()
            if thread_id not in synced:
                synced.add(thread_id)
                barrier.wait(timeout=15)
            return {"outcome": "ok", "reason": None, "exit_code": 0,
                    "output": "", "duration_s": 0.01}

        def work(pair):
            cache = run_check.PairCache(None, {})
            if pair["iff_proof"]:
                result, _key = run_check._user_iff_probe(
                    pair, self.args, self.env, cache, probe_dir, None)
                return result["artifact"], result
            defeq, iff, artifact, _key = run_check._probe_pair(
                pair, self.args, self.env, cache, probe_dir, None)
            return artifact, defeq

        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            with mock.patch.object(lean_probe, "run_probe", side_effect=fake_run):
                with ThreadPoolExecutor(max_workers=len(pairs)) as pool:
                    results = list(pool.map(work, pairs))
            artifacts = [res[0] for res in results]
            self.assertEqual(len(set(artifacts)), len(pairs))
            self.assertTrue(all(a.endswith("-defeq.lean") or a.endswith("-user-iff.lean")
                                for a in artifacts), artifacts)
            for artifact, _ in results:
                text = (probe_dir / artifact).read_text(encoding="utf-8")
                self.assertIn("set_option autoImplicit false", text)
                self.assertIn(f"def adv_left : Prop := ({self.B})"
                              if artifact == artifacts[-1]
                              else f"def adv_left : Prop := ({self.A})", text)
            # Every user-proof file contains the exact proof it was written for,
            # and every defeq file the exact theorem line.
            user_files = [text for name, text in seen if name.endswith("-user-iff.lean")]
            self.assertEqual(len(user_files), 3)
            # PROOF is a substring of PROOF + " ", so count exact proof lines.
            self.assertEqual(sum(f"  {self.PROOF}\n" in text for text in user_files), 2)
            self.assertEqual(sum(f"  {self.PROOF} \n" in text for text in user_files), 1)
            defeq_files = [text for name, text in seen if name.endswith("-defeq.lean")]
            self.assertEqual(len(defeq_files), 5)
            self.assertTrue(all("theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl"
                                in text for text in defeq_files))
            iff_files = [text for name, text in seen
                         if name.endswith("-iff.lean") and not name.endswith("-user-iff.lean")]
            self.assertEqual(len(iff_files), 5)
            self.assertTrue(all("theorem adv_iff : adv_left ↔ adv_right := by"
                                in text for text in iff_files))
            self.assertEqual(len(list(probe_dir.iterdir())), len(seen))

    def test_defeq_artifact_preferred_when_both_succeed(self):
        pair = _pair(self.A, self.B)
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp)
            with mock.patch.object(lean_probe, "run_probe", return_value={
                    "outcome": "ok", "reason": None, "exit_code": 0,
                    "output": "", "duration_s": 0.01}) as runner:
                defeq, iff, artifact, _key = run_check._probe_pair(
                    pair, self.args, self.env, run_check.PairCache(None, {}),
                    probe_dir, None)
            self.assertEqual(defeq["outcome"], "ok")
            self.assertEqual(iff["outcome"], "ok")
            self.assertTrue(artifact.endswith("-defeq.lean"), artifact)
            self.assertEqual(runner.call_count, 2)
            self.assertIn("theorem adv_defeq",
                          (probe_dir / artifact).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
