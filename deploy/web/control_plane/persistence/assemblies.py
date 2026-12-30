"""Assembly readiness, queueing and locks for dependent tasks."""
from __future__ import annotations

import json
import secrets
import time
from typing import Any

from .. import policy


class AssemblyMixin:
    def _assembly_target_blocked_locked(self, target_id: str, *, max_unmerged_retries: int = 5) -> bool:
        """Return True if an assembly target is already active, accepted, or genuinely rejected.

        Historical/transient rejections caused solely by CI v4 Merge Train lag
        (`is not merged in main branch`) remain eligible for re-enqueueing once premises merge.
        """
        rows = self._conn.execute(
            "SELECT state, stage, result_json FROM jobs WHERE kind='assembly' AND target_id=?",
            (target_id,),
        ).fetchall()
        unmerged_rejections = 0
        for row in rows:
            st = str(row["state"] or "")
            if st in ("queued", "running"):
                return True
            if st == "completed":
                stage = str(row["stage"] or "")
                res_raw = str(row["result_json"] or "")
                if stage == "rejected" and "is not merged in main branch" in res_raw.lower():
                    unmerged_rejections += 1
                    continue
                return True
        return unmerged_rejections >= max_unmerged_retries

    def unarchived_verified_modules(self, modules: list[str], *, max_age_s: int = 1800) -> set[str]:
        """Return subset of `modules` recently verified in `verified_proofs` without an archived commit SHA.

        Only considers proofs verified within `max_age_s` seconds so historical rows missing
        `archived_commit_sha` (e.g. from archive conflicts or older migrations) never permanently
        block assembly; CI v4's `main` branch remains the authoritative check on dispatch.
        """
        clean = sorted({str(m).strip() for m in modules if str(m).strip()})
        if not clean:
            return set()
        placeholders = ",".join("?" for _ in clean)
        cutoff = int(time.time()) - max(0, int(max_age_s))
        with self._read_core(short=True) as db:
            rows = db.execute(
                f"""
                SELECT module FROM verified_proofs
                WHERE module IN ({placeholders})
                  AND (archived_commit_sha IS NULL OR archived_commit_sha = '')
                  AND verified_at >= ?
                """,
                (*clean, cutoff),
            ).fetchall()
        return {str(r["module"]) for r in rows}

    def _check_ready_assemblies_locked(self, solved_task_id: str, now: int) -> None:
        reds = self._conn.execute(
            """
            SELECT DISTINCT r.*
            FROM reductions r
            JOIN reduction_premises p ON p.reduction_id = r.id
            WHERE r.state = 'live' AND p.child_task_id = ?
            """,
            (solved_task_id,),
        ).fetchall()
        for red in reds:
            premises = self._conn.execute(
                """
                SELECT p.position, t.id, t.module, t.status,
                       t.resolved_module, t.resolved_sha256, t.resolved_decl
                FROM reduction_premises p JOIN tasks t ON t.id = p.child_task_id
                WHERE p.reduction_id = ? ORDER BY p.position
                """,
                (red["id"],),
            ).fetchall()
            if not premises or not all(p["status"] == "proved" for p in premises):
                continue
            if self._assembly_target_blocked_locked(red["id"]):
                continue

            parent = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (red["parent_id"],)).fetchone()
            if not parent or parent["status"] != "open":
                continue

            cut_proof = self._conn.execute(
                "SELECT entry_sha256, decl_name FROM verified_proofs WHERE module = ?", (red["module"],)
            ).fetchone()
            cut_decl = (red["decl_name"] or (cut_proof["decl_name"] if cut_proof else "") or red["module"]).strip()
            cut_sha = cut_proof["entry_sha256"] if cut_proof else ""

            asm_mod, asm_file = policy.assembly_module_for(red["id"])
            # Import the ACTUAL resolved certified modules (e.g. Assembly... for nested cuts, not unproduced Task...!)
            ordered_imports: list[str] = [red["module"]]
            premise_entries: list[dict[str, Any]] = []
            premise_terms: list[str] = []
            for p in premises:
                actual_mod = p["resolved_module"] or p["module"]
                actual_sha = p["resolved_sha256"] or ""
                actual_decl = (p["resolved_decl"] or actual_mod).strip()
                if actual_mod not in ordered_imports:
                    ordered_imports.append(actual_mod)
                premise_entries.append({
                    "id": p["id"],
                    "module": actual_mod,
                    "sha256": actual_sha,
                    "decl": actual_decl,
                })
                premise_terms.append(actual_decl)

            parent_stmt_imports = [
                str(m).strip() for m in json.loads(parent["imports_json"] or "[]") if str(m).strip()
            ]
            for m in parent_stmt_imports:
                if m not in ordered_imports:
                    ordered_imports.append(m)

            verify_policy = json.loads(parent["metadata_json"] or "{}").get("verification") or {}
            assembly_imports = ordered_imports
            if "without-mathlib" not in verify_policy.get("flags", []):
                assembly_imports = ["Mathlib", *ordered_imports]
            imports_block = "\n".join(f"import {m}" for m in assembly_imports)
            asm_source = (
                f"{imports_block}\n\n"
                f"-- Auto-assembled from {red['module']} and {len(premise_entries)} verified premises\n"
                f"theorem {asm_mod} : ({parent['statement']}) :=\n"
                f"  {cut_decl} {' '.join(premise_terms)}\n"
            )
            job_id = "job_" + secrets.token_hex(12)
            payload = {
                "reduction_id": red["id"],
                "task_id": parent["id"],
                "parent_id": parent["id"],
                "kind": "prove",
                "module": asm_mod,
                "entry_file": asm_file,
                "cut_module": red["module"],
                "cut_sha256": cut_sha,
                "cut_decl": cut_decl,
                "imports": ordered_imports,
                "statement_imports": parent_stmt_imports,
                "premises": premise_entries,
                "statement": parent["statement"],
                "statement_sha256": parent["statement_sha256"],
                "sources": {asm_file: asm_source},
                **({"verification": verify_policy} if verify_policy else {}),
            }
            asm_backend = self.current_dispatch_mode()
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id, "assembly", red["desk"], red["id"], "standard", asm_backend,
                    json.dumps(payload, ensure_ascii=False), "queued", "queued", now,
                ),
            )

    def enqueue_legacy_assembly_job(
        self,
        *,
        desk: str,
        parent_id: str,
        legacy_run: int,
        plan_hash: str,
        module: str,
        entry_file: str,
        statement: str,
        statement_sha256: str,
        cut_module: str,
        premises: list[dict[str, Any]],
        imports: list[str],
        source: str,
    ) -> str | None:
        """Idempotently queue a CI assembly job for a completed legacy Desk reduction."""
        target_key = f"legacy_asm:{desk}:{legacy_run}:{plan_hash[:16]}"
        now = int(time.time())
        with self._tx(catalogue=False):
            parent = self._conn.execute(
                "SELECT status, imports_json, metadata_json FROM tasks WHERE id = ?", (parent_id,),
            ).fetchone()
            if not parent or parent["status"] != "open":
                return None
            if self._assembly_target_blocked_locked(target_key):
                return None
            parent_stmt_imports = [
                str(m).strip() for m in json.loads(parent["imports_json"] or "[]") if str(m).strip()
            ]
            verify_policy = json.loads(parent["metadata_json"] or "{}").get("verification") or {}
            if "without-mathlib" in verify_policy.get("flags", []):
                source = source.removeprefix("import Mathlib\n")
            job_id = "job_" + secrets.token_hex(12)
            payload = {
                "legacy_assembly": True,
                "legacy_run": int(legacy_run),
                "plan_hash": plan_hash,
                "desk": desk,
                "task_id": parent_id,
                "parent_id": parent_id,
                "kind": "prove",
                "module": module,
                "entry_file": entry_file,
                "cut_module": cut_module,
                "imports": imports,
                "statement_imports": parent_stmt_imports,
                "premises": premises,
                "statement": statement,
                "statement_sha256": statement_sha256,
                "sources": {entry_file: source},
                **({"verification": verify_policy} if verify_policy else {}),
            }
            asm_backend = self.current_dispatch_mode()
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id,
                    "assembly",
                    desk,
                    target_key,
                    "grh",
                    asm_backend,
                    json.dumps(payload, ensure_ascii=False),
                    "queued",
                    "queued",
                    now,
                ),
            )
            return job_id

    def get_task_desk(self, task_id: str, *, allow_reserved: bool = False) -> str | None:
        """Return a live task's desk, optionally including reserve tasks and desks.

        Public callers keep the existing visibility fence. The submission route may
        opt into reserve visibility after authenticating the submit scope so that a
        known task ID remains answerable while its task or desk is hidden.
        """
        visibility_clause = (
            "t.visibility IN ('public', 'reserve') AND d.visibility IN ('public', 'reserve')"
            if allow_reserved
            else "t.visibility='public' AND d.visibility='public'"
        )
        with self._read_core(short=True) as db:
            row = db.execute(
                f"""SELECT t.desk FROM tasks t JOIN desks d ON d.slug=t.desk
                    WHERE t.id=? AND {visibility_clause}""", (task_id,)
            ).fetchone()
        return str(row["desk"]) if row else None

    def _active_assembly_rows_on(self, db: Any, desk: str | None, *, ids_only: bool = False):
        columns = "id" if ids_only else "id, desk, payload_json"
        scope = " AND desk = ?" if desk else ""
        return db.execute(
            f"SELECT {columns} FROM jobs WHERE kind = 'assembly'{scope} "
            "AND state IN ('queued', 'running') ORDER BY id ASC",
            (desk,) if desk else (),
        ).fetchall()

    def _active_assembly_rows_locked(self, desk: str | None, *, ids_only: bool = False):
        return self._active_assembly_rows_on(self._conn, desk, ids_only=ids_only)

    def active_assembly_job_ids(self, desk: str) -> tuple[str, ...]:
        with self._read_core(short=True) as db:
            rows = self._active_assembly_rows_on(db, desk, ids_only=True)
        return tuple(str(row["id"]) for row in rows)

    def _active_assembly_jobs_on(self, db: Any, desk: str | None = None) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for r in self._active_assembly_rows_on(db, desk):
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            parent_id = str(payload.get("parent_id") or payload.get("task_id") or "").strip()
            out.append((str(r["id"]), str(r["desk"] or ""), parent_id))
        return out

    def _active_assembly_jobs_locked(self, desk: str | None = None) -> list[tuple[str, str, str]]:
        return self._active_assembly_jobs_on(self._conn, desk)

    def active_assembly_jobs(self, desk: str | None = None) -> list[tuple[str, str, str]]:
        with self._read_core(short=True) as db:
            return self._active_assembly_jobs_on(db, desk)

    def _native_assembly_locked_tasks_on(self, db: Any, desk: str, parent_ids: set[str]) -> dict[str, str]:
        """Return {locked_task_id: assembling_parent_id} for native control-plane reductions."""
        locked: dict[str, str] = {pid: pid for pid in parent_ids if pid}
        if not locked:
            return {}
        dyn_ids = {
            str(r["id"])
            for r in db.execute(
                "SELECT id FROM tasks WHERE desk = ? AND depth > 0", (desk,)
            ).fetchall()
        }
        if not dyn_ids:
            return locked
        live_edges: dict[str, list[str]] = {}
        for r in db.execute(
            """
            SELECT r.parent_id, rp.child_task_id
            FROM reductions r
            JOIN reduction_premises rp ON rp.reduction_id = r.id
            WHERE r.desk = ? AND r.state = 'live'
            """,
            (desk,),
        ).fetchall():
            live_edges.setdefault(str(r["parent_id"]), []).append(str(r["child_task_id"]))
        if not live_edges:
            return locked

        reachable_now: set[str] = set()
        stack = [p for p in live_edges if p not in dyn_ids]
        while stack:
            node = stack.pop()
            if node in reachable_now:
                continue
            reachable_now.add(node)
            stack.extend(live_edges.get(node, ()))

        reachable_after: set[str] = set()
        stack = [p for p in live_edges if p not in dyn_ids and p not in parent_ids]
        while stack:
            node = stack.pop()
            if node in reachable_after:
                continue
            reachable_after.add(node)
            if node in parent_ids:
                continue
            stack.extend(live_edges.get(node, ()))

        newly_inactive = (dyn_ids & reachable_now) - reachable_after
        if not newly_inactive:
            return locked

        for pid in sorted(parent_ids):
            seen: set[str] = set()
            q = list(live_edges.get(pid, ()))
            while q:
                node = q.pop()
                if node in seen:
                    continue
                seen.add(node)
                if node in newly_inactive and node not in locked:
                    locked[node] = pid
                q.extend(live_edges.get(node, ()))
        return locked

    def _native_assembly_locked_tasks_locked(self, desk: str, parent_ids: set[str]) -> dict[str, str]:
        return self._native_assembly_locked_tasks_on(self._conn, desk, parent_ids)

    def native_assembly_locked_tasks(self, desk: str, parent_ids: set[str]) -> dict[str, str]:
        with self._read_core(short=True) as db:
            return self._native_assembly_locked_tasks_on(db, desk, parent_ids)
