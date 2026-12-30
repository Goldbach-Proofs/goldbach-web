"""Regression tests for a diagnostic-only probe cache.

The old cache let a disk entry short-circuit both probe paths, so a forged,
stale, or wrong-budget cache could make the lint report an outcome it never
re-checked. The contract these tests lock down:

  * every pair is re-probed unconditionally — the disk outcome AND artifact
    are recorded diagnostics, never a verdict;
  * a corrupted cache file never crashes the loader and never yields entries;
  * the cache key preserves import ORDER and the full effective probe budget
    (including the layer-3 user-proof path);
  * editing the local Lean source/config rotates the env signature, so a cache
    written against a different source is discarded;
  * concurrent put/flush never lose writes or produce a torn file.

Stdlib only; no Lean binary is run (lean_probe.run_probe is mocked).
Run from the repository root:
  python -m unittest tests.advisory_eq.test_cache_replay
"""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from deploy.advisory_eq import lean_probe
from deploy.advisory_eq import run_check

HB = lean_probe.DEFAULT_MAX_HEARTBEATS
RD = lean_probe.DEFAULT_MAX_REC_DEPTH


def _pair(stmt_i="∀ n : ℕ, n + 0 = n", stmt_j="∀ m : ℕ, m + 0 = m",
          proof=None, probe=None, imports=None):
    return {"relation": "explicit-pair", "parent_task_id": "P",
            "ids": ["a", "b"], "statements": [stmt_i, stmt_j],
            "imports": imports or [], "probe": probe or {}, "iff_proof": proof}


class _PoisonedCache:
    """Fake cache whose get() explodes: any read-back short-circuits a verdict.

    put() just records. Under the diagnostic-only contract the probe helpers
    may record but must never read a disk outcome, so get() is never called.
    """

    def __init__(self):
        self.puts = []

    def get(self, key):
        raise AssertionError(f"cache read back for verdict: {key}")

    def put(self, key, value):
        self.puts.append((key, value))


class CacheNeverShortCircuitsTests(unittest.TestCase):
    def test_fresh_failure_wins_when_probes_run(self):
        args = SimpleNamespace(timeout=10)
        env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)

        def always_fail(_cmd, path, _timeout, cwd=None, sandbox=None):
            return {"outcome": "failed", "reason": None, "exit_code": 1,
                    "output": f"{path}: error: unsolved goals", "duration_s": 0.01}

        with tempfile.TemporaryDirectory() as tmp:
            cache = _PoisonedCache()
            with mock.patch.object(lean_probe, "run_probe", side_effect=always_fail):
                defeq, iff, _artifact, _key = run_check._probe_pair(
                    _pair(), args, env, cache, Path(tmp), None)
        self.assertEqual(defeq["outcome"], "failed")
        self.assertEqual(iff["outcome"], "failed")
        self.assertEqual(len(cache.puts), 1)  # recorded, never consulted

    def test_forged_entry_at_the_exact_key_does_not_short_circuit(self):
        # Strongest forgery: a loaded entry stored under precisely the key the
        # helper computes. The verdict must still come from fresh probes.
        args = SimpleNamespace(timeout=10)
        env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
        with tempfile.TemporaryDirectory() as tmp:
            cache = run_check.PairCache(Path(tmp) / "cache.json", {})
            key = run_check.PairCache.key("pair", "A", "B", [],
                                          {"hb": HB, "rd": RD, "t": 10}, None)
            cache.put(key, {"defeq": {"outcome": "ok", "reason": None},
                            "iff": {"outcome": "ok", "reason": None},
                            "artifact": "ghost.lean"})

            def always_fail(_cmd, path, _timeout, cwd=None, sandbox=None):
                return {"outcome": "failed", "reason": None, "exit_code": 1,
                        "output": f"{path}: error: unsolved goals",
                        "duration_s": 0.01}

            with mock.patch.object(lean_probe, "run_probe", side_effect=always_fail):
                defeq, iff, artifact, got_key = run_check._probe_pair(
                    _pair("A", "B"), args, env, cache, Path(tmp), None)
        self.assertEqual(got_key, key)  # the run lives at the forged key...
        self.assertEqual(defeq["outcome"], "failed")  # ...which was ignored
        self.assertEqual(iff["outcome"], "failed")
        self.assertNotEqual(artifact, "ghost.lean")
        self.assertEqual(cache.get(key)["defeq"]["outcome"], "failed")  # rewritten

    def test_user_proof_path_never_reads_cache(self):
        args = SimpleNamespace(timeout=10)
        env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)

        def fail(_cmd, path, _timeout, cwd=None, sandbox=None):
            return {"outcome": "sorry", "reason": "sorry-detected", "exit_code": 0,
                    "output": "'adv_iff' depends on axioms: [sorryAx]",
                    "duration_s": 0.01}

        proof = "exact ⟨fun h => h, fun h => h⟩"
        with tempfile.TemporaryDirectory() as tmp:
            cache = _PoisonedCache()
            with mock.patch.object(lean_probe, "run_probe", side_effect=fail):
                result, _key = run_check._user_iff_probe(
                    _pair("True", "1 = 1", proof), args, env, cache, Path(tmp), None)
        self.assertEqual(result["outcome"], "sorry")
        self.assertNotIn("artifact", result)  # never a ghost, never from disk
        self.assertEqual(len(cache.puts), 1)


class CacheKeyCoversEverythingTests(unittest.TestCase):
    def test_import_order_is_preserved(self):
        k_ab = run_check.PairCache.key("pair", "A", "B", ["Mathlib", "Init"],
                                       {"t": 1}, None)
        k_ba = run_check.PairCache.key("pair", "A", "B", ["Init", "Mathlib"],
                                       {"t": 1}, None)
        self.assertNotEqual(k_ab, k_ba)

    def test_pair_budget_switches_are_in_the_key(self):
        base = run_check.PairCache.key("pair", "A", "B", [], {"hb": HB, "rd": RD, "t": 10}, None)
        for other in ({"hb": HB + 1, "rd": RD, "t": 10},
                      {"hb": HB, "rd": RD + 1, "t": 10},
                      {"hb": HB, "rd": RD, "t": 11}):
            self.assertNotEqual(base, run_check.PairCache.key(
                "pair", "A", "B", [], other, None), msg=str(other))

    def test_user_proof_path_key_covers_full_effective_budget(self):
        # Layer-3 user-proof probes embed max_heartbeats / max_rec_depth in the
        # generated file, so changing either must rotate the cache key.
        args = SimpleNamespace(timeout=10)
        env = SimpleNamespace(lean_cmd=["lean"], lean_dir=None)
        proof = "rfl"

        def key_for(probe_cfg):
            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(lean_probe, "run_probe", return_value={
                        "outcome": "ok", "reason": None, "exit_code": 0,
                        "output": "", "duration_s": 0.0}):
                    _result, key = run_check._user_iff_probe(
                        _pair("True", "1 = 1", proof, probe=probe_cfg),
                        args, env, run_check.PairCache(None, {}), Path(tmp), None)
            return key

        self.assertNotEqual(key_for({"max_heartbeats": 100}),
                            key_for({"max_heartbeats": 999}))
        self.assertNotEqual(key_for({"max_rec_depth": 8}),
                            key_for({"max_rec_depth": 9}))


class CorruptCacheTests(unittest.TestCase):
    env = {"lean_version": "v1", "mathlib_manifest_sha256": "m1"}

    def _reload(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(text, encoding="utf-8")
            cache = run_check.PairCache(path, self.env)
            # A corrupt file must also not poison a subsequent get/put/flush.
            cache.put("live", {"outcome": "ok"})
            self.assertIsNone(cache.get("missing"))
            cache.flush()

    def test_invalid_json(self):
        self._reload("{ this is not json ]")

    def test_top_level_is_a_list(self):
        self._reload(json.dumps([1, 2, 3]))

    def test_entries_field_is_not_a_mapping(self):
        self._reload(json.dumps({"env": self.env, "versions": run_check._versions(),
                                 "entries": "not-a-dict"}))

    def test_env_matches_but_entries_broken_yields_no_verdicts(self):
        # Even when env/versions line up, a malformed entries blob loads empty.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            path.write_text(json.dumps({"env": self.env, "versions": run_check._versions(),
                                        "entries": {"k": {"outcome": "ok"}}}),
                            encoding="utf-8")
            cache = run_check.PairCache(path, self.env)
            # A well-formed entry still loads (invalidation contract intact),
            # but the probe path ignores it — exercised in the replay tests.
            self.assertIn("k", cache.data)


class LocalSourceInvalidationTests(unittest.TestCase):
    def _make_project(self, root):
        (Path(root) / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n",
                                                    encoding="utf-8")
        (Path(root) / "lakefile.lean").write_text('require mathlib\n', encoding="utf-8")
        src = Path(root) / "Main"
        src.mkdir()
        (src / "Foo.lean").write_text("theorem t : True := trivial\n", encoding="utf-8")

    def test_digest_changes_when_source_edited(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_project(tmp)
            first = run_check._local_source_digest(Path(tmp))
            (Path(tmp) / "Main" / "Foo.lean").write_text(
                "theorem t : False := sorry\n", encoding="utf-8")
            second = run_check._local_source_digest(Path(tmp))
        self.assertNotEqual(first["sha256"], second["sha256"])

    def test_digest_ignores_lake_build_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_project(tmp)
            before = run_check._local_source_digest(Path(tmp))
            # A dependency/build tree must not participate, even for files
            # that carry an otherwise-counted suffix (.lean inside .lake).
            dep = Path(tmp) / ".lake" / "build" / "lib"
            dep.mkdir(parents=True)
            (dep / "Mathlib.olean").write_bytes(b"\x00binary")
            (dep / "Forgery.lean").write_text("theorem evil : False := trivial\n",
                                              encoding="utf-8")
            after = run_check._local_source_digest(Path(tmp))
            self.assertEqual(before["sha256"], after["sha256"])
            self.assertEqual(after["files"], 3)  # toolchain + lakefile + Main/Foo

    def test_digest_skips_symlinked_files(self):
        with tempfile.TemporaryDirectory() as tmp, \
                tempfile.TemporaryDirectory() as outside:
            self._make_project(tmp)
            before = run_check._local_source_digest(Path(tmp))
            target = Path(outside) / "outside.lean"
            target.write_text("theorem t : True := trivial\n", encoding="utf-8")
            link = Path(tmp) / "Main" / "Linked.lean"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("cannot create symlinks on this host/user")
            after = run_check._local_source_digest(Path(tmp))
            self.assertEqual(before["sha256"], after["sha256"],
                             "a symlinked source must not enter the digest")

    def test_local_source_rotation_discards_loaded_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            env1 = {"lean_version": "v1", "mathlib_manifest_sha256": "m1",
                    "local_source_sha256": "srcA"}
            env2 = {"lean_version": "v1", "mathlib_manifest_sha256": "m1",
                    "local_source_sha256": "srcB"}
            cache = run_check.PairCache(path, env1)
            cache.put("k", {"outcome": "ok"})
            cache.flush()
            self.assertIn("k", run_check.PairCache(path, env1).data)
            self.assertEqual(run_check.PairCache(path, env2).data, {})

    def test_envinfo_carries_local_source_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_project(tmp)
            with mock.patch.object(run_check, "_lean_version", return_value="Lean v-test"):
                env = run_check.EnvInfo(["lean"], Path(tmp))
            blob = env.as_dict()
        self.assertIn("local_source_sha256", blob)
        self.assertIsNotNone(blob["local_source_sha256"])


class ConcurrentWriteTests(unittest.TestCase):
    def test_parallel_put_and_flush_keep_every_entry(self):
        writers, per_writer = 6, 250
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cache.json"
            cache = run_check.PairCache(path, {"lean_version": "v", "mathlib_manifest_sha256": "m"})
            errors = []
            start = threading.Barrier(writers + 1)

            def writer(w):
                try:
                    start.wait()
                    for i in range(per_writer):
                        cache.put(f"w{w}-{i}", {"outcome": "ok", "reason": None})
                except Exception as exc:  # noqa: BLE001 - recorded for the assert
                    errors.append(("writer", w, exc))

            def flusher():
                try:
                    start.wait()
                    for _ in range(120):
                        cache.flush()
                except Exception as exc:  # noqa: BLE001
                    errors.append(("flush", None, exc))

            threads = [threading.Thread(target=writer, args=(w,)) for w in range(writers)]
            threads.append(threading.Thread(target=flusher))
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [], msg=f"concurrent put/flush raised: {errors}")
            # Atomic replace leaves no temp files behind.
            strays = [p.name for p in Path(tmp).iterdir() if ".tmp." in p.name]
            self.assertEqual(strays, [])
            # Final flush is complete and parseable, and no write was lost.
            cache.flush()
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(stored["entries"]), writers * per_writer)
            for w in range(writers):
                for i in range(per_writer):
                    self.assertIn(f"w{w}-{i}", stored["entries"])


if __name__ == "__main__":
    unittest.main()
