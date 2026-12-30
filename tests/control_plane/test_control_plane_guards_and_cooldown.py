"""Unit tests for zero-FP static guards and per-task 1h consecutive compile_error soft cooldown."""

from __future__ import annotations

import hashlib
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


from deploy.web.control_plane import policy  # noqa: E402
from deploy.web.control_plane.store import PlatformStore, StoreError  # noqa: E402


class StaticGuardBoundsTest(unittest.TestCase):
    def test_frozen_topological_closure_is_entry_header_only(self) -> None:
        entry = "lean/Conjectures/Goldbach/TestGuard.lean"
        stmt = "by\n  exact ∀ s : Set ℝ, _root_.closure s = _root_.closure s"
        header = f"theorem Conjectures.Goldbach.TestGuard : ({stmt}) := by"
        source = f"import Mathlib\n\n{header}\n  intro s\n  rfl\n"

        def guard(src, *, statement=stmt, kind="prove", helper=None):
            files = {entry: src.encode() if isinstance(src, str) else src}
            if helper:
                files[entry[:-5] + "/Aux.lean"] = helper.encode()
            return policy.static_guard_files(
                files, entry_file=entry, kind=kind, task_statement=statement,
                task_imports=[], verified_modules=set(),
            )

        self.assertTrue(guard(source)["ok"])
        self.assertTrue(guard(source.replace(" : (by", " : ¬ (by"), kind="refute")["ok"])
        self.assertFalse(guard(source, statement="")["ok"])
        self.assertFalse(guard(source, kind="cut")["ok"])
        with TemporaryDirectory() as tmp:
            path = Path(tmp, "proof.lean")
            padded = source.replace("\n\n", "\n-- " + "x" * 65490 + "\n")
            path.write_bytes(padded.encode())
            self.assertTrue(guard(path)["ok"])
            self.assertEqual(path.read_bytes(), padded.encode())
        for invalid in (
            source.replace("TestGuard", "Other"),
            source.replace("Set ℝ", "Set ℚ"),
            source.replace(":= by", ":= byx"),
            source + "example : True := by exact _root_.True.intro\n",
            source + "#check Nat\n",
            source + "theorem extra : True := by sorry\n",
            source + header,
            f"import Mathlib\n/- {header} -/\ntheorem x : True := by trivial\n",
            source.replace("  rfl", "  exact Eq.refl (_root_.closure s)"),
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(guard(invalid)["ok"])
        for name in ("closureAux", "closure'", "closure.foo", "IO", "other"):
            bad = stmt.replace("closure", name)
            self.assertFalse(guard(source.replace(stmt, bad), statement=bad)["ok"])
        with_helper = source.replace("import Mathlib", "import Mathlib\nimport Conjectures.Goldbach.TestGuard.Aux")
        errors = guard(with_helper, helper=source)["errors"]
        self.assertTrue(any("Aux.lean: forbidden" in e for e in errors), errors)

    def _guard(self, src: str) -> dict:
        entry = "lean/Conjectures/Goldbach/TestGuard.lean"
        return policy.static_guard_files(
            {entry: src.encode("utf-8")},
            entry_file=entry,
            kind="prove",
            task_imports=[],
            verified_modules=set(),
        )

    def test_set_option_bounds(self) -> None:
        self.assertTrue(
            self._guard("import Mathlib\nset_option maxHeartbeats 0 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertTrue(
            self._guard("import Mathlib\nset_option maxHeartbeats 1000000000 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option maxHeartbeats 1000000001 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option maxRecDepth 0 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertTrue(
            self._guard("import Mathlib\nset_option maxRecDepth 2000000 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option maxRecDepth 2000001 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option synthInstance.maxHeartbeats 0 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option synthInstance.maxSize 0 in\ntheorem t : True := trivial\n")["ok"]
        )
        self.assertFalse(
            self._guard("import Mathlib\nset_option synthInstance.maxSize 2049 in\ntheorem t : True := trivial\n")["ok"]
        )

    def test_tactic_bomb_and_comment_stripping(self) -> None:
        bad = self._guard(
            "import Mathlib\n"
            "theorem t (n : Nat) : True := by\n"
            "  interval_cases n <;> try decide\n"
        )
        self.assertFalse(bad["ok"])
        self.assertTrue(any("proof-bomb" in e for e in bad["errors"]))

        good_kernel = self._guard(
            "import Mathlib\n"
            "theorem t (n : Nat) : True := by\n"
            "  interval_cases n <;> try decide +kernel\n"
        )
        self.assertTrue(good_kernel["ok"], good_kernel["errors"])

        good_comment = self._guard(
            "import Mathlib\n"
            "-- interval_cases n <;> try decide\n"
            "/- outer /- fin_cases x <;> try decide -/ inner -/\n"
            "theorem t : True := trivial\n"
        )
        self.assertTrue(good_comment["ok"], good_comment["errors"])


class CompileErrorSoftCooldownTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        self.store = PlatformStore(root)
        self.actor = self.store.ensure_actor("alice", display_name="alice")
        self.actor_dict = {"actor_id": self.actor["id"], "handle": "alice", "scopes": ["submit"]}
        self.admin_dict = {"actor_id": self.actor["id"], "handle": "alice", "scopes": ["submit", "publish"]}
        now = int(time.time())
        with self.store._tx():
            for tid, mod, rel in (
                ("L-goldbach-t1", "Conjectures.Goldbach.T1", "lean/Conjectures/Goldbach/T1.lean"),
                ("L-goldbach-t2", "Conjectures.Goldbach.T2", "lean/Conjectures/Goldbach/T2.lean"),
            ):
                self.store._conn.execute(
                    """
                    INSERT INTO tasks(
                        id, desk, route_id, module, file, statement, statement_sha256,
                        imports_json, depends_on_json, origin, depth, status, points_base,
                        opened_at, created_at, updated_at
                    ) VALUES (?, 'goldbach', 'default', ?, ?, 'True', 'sha', '[]', '[]', 'dynamic', 0, 'open', 10, ?, ?, ?)
                    """,
                    (tid, mod, rel, now, now, now),
                )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_prepare_and_submit_qualified_closure(self) -> None:
        task_id = "L-goldbach-t1"
        stmt = "∀ s : Set ℝ, _root_.closure s = _root_.closure s"
        digest = hashlib.sha256(stmt.encode()).hexdigest()
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE tasks SET statement = ?, statement_sha256 = ? WHERE id = ?", (stmt, digest, task_id)
            )
        target = self.store.prepare_task_target(task_id)
        self.assertEqual(target["statement_sha256"], digest)
        proof = target["template"].replace("  sorry", "  intro s\n  rfl")
        self.assertIn(f"({stmt}) := by", proof)

        def submit(src):
            return self.store.create_submission(
                task_id=task_id, kind="prove", actor=self.actor_dict,
                files={target["target_file"]: src.encode()},
            )

        with self.assertRaises(StoreError) as ctx:
            submit(proof.replace("  rfl", "  exact Eq.refl (_root_.closure s)"))
        self.assertEqual(ctx.exception.code, "static_guard_failed")
        self.assertTrue(submit(proof))

    def _insert_sub(self, sub_id: str, task_id: str, state: str, diag: str, ts: int, *, error_code: str = "") -> None:
        with self.store._tx():
            self.store._conn.execute(
                """
                INSERT INTO submissions(
                    id, desk, task_id, kind, module, entry_file, actor_id, handle,
                    bundle_sha256, file_count, total_bytes, files_json, state,
                    diagnostic, created_at, finished_at
                ) VALUES (?, 'goldbach', ?, 'prove', 'Conjectures.Goldbach.T1', 'lean/Conjectures/Goldbach/T1.lean',
                          ?, 'alice', 'deadbeef', 1, 10, '[]', ?, ?, ?, ?)
                """,
                (sub_id, task_id, self.actor["id"], state, diag, ts - 5, ts),
            )
            if error_code:
                self.store._conn.execute(
                    """
                    INSERT INTO jobs(
                        id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                        payload_json, state, stage, result_json, created_at, finished_at
                    ) VALUES (?, 'verify', 'goldbach', ?, ?, 'standard', 'v4', '{}', 'completed', 'rejected', ?, ?, ?)
                    """,
                    (f"job_{sub_id}", sub_id, self.actor["id"], json.dumps({"error_code": error_code}), ts - 5, ts),
                )

    def _submit(self, task_id: str, actor: dict) -> dict:
        entry = f"lean/Conjectures/Goldbach/{'T1' if task_id == 'L-goldbach-t1' else 'T2'}.lean"
        return self.store.create_submission(
            task_id=task_id,
            kind="prove",
            files={entry: b"import Mathlib\ntheorem t : True := trivial\n"},
            actor=actor,
        )

    def test_cooldown_tiers_scope_reset_and_exemptions(self) -> None:
        now = int(time.time())
        # 9 consecutive compile_errors -> still allowed
        for i in range(9):
            self._insert_sub(f"sub_ce_{i}", "L-goldbach-t1", "rejected", "[compile_error] type mismatch", now - 60 + i)
        # Non-compile_error rejections (timeout/OOM/goal_mismatch) must NOT trigger cooldown
        self._insert_sub("sub_to", "L-goldbach-t1", "rejected", "[compile_timeout] timed out", now - 20)
        self._insert_sub("sub_oom", "L-goldbach-t1", "rejected", "[oom_killed] OOM", now - 15)
        self._submit("L-goldbach-t1", self.actor_dict)

        # 10th consecutive compile_error -> 10 min (600s) cooldown on L-goldbach-t1
        self._insert_sub("sub_ce_9", "L-goldbach-t1", "rejected", "[compile_error] unknown ident", now - 10)
        with self.assertRaises(StoreError) as cm:
            self._submit("L-goldbach-t1", self.actor_dict)
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.code, "task_compile_error_cooldown")
        self.assertEqual(cm.exception.details["cooldown_seconds"], 600)
        self.assertGreater(cm.exception.details["retry_after_seconds"], 500)

        # Different task L-goldbach-t2 is NOT blocked for the same actor!
        self._submit("L-goldbach-t2", self.actor_dict)

        # Publish/admin scopes are exempt!
        self._submit("L-goldbach-t1", self.admin_dict)

        # 12th consecutive compile_error -> escalates to 20 min (1200s) cooldown
        self._insert_sub("sub_ce_10", "L-goldbach-t1", "rejected", "plain diag", now - 5, error_code="compile_error")
        self._insert_sub("sub_ce_11", "L-goldbach-t1", "rejected", "[compile_error] err", now - 2)
        with self.assertRaises(StoreError) as cm2:
            self._submit("L-goldbach-t1", self.actor_dict)
        self.assertEqual(cm2.exception.status, 429)
        self.assertEqual(cm2.exception.details["cooldown_seconds"], 1200)

        # An accepted submission resets the streak immediately!
        self._insert_sub("sub_acc", "L-goldbach-t1", "accepted", "", now)
        self._submit("L-goldbach-t1", self.actor_dict)


if __name__ == "__main__":
    unittest.main()
