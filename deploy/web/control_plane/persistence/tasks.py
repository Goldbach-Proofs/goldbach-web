"""Task catalogue, dependency validation, lifecycle and metadata."""
from __future__ import annotations

import graphlib
import json
import secrets
import sqlite3
import threading
import time
from typing import Any

from ... import battle_ratings, impact as impact_score
from .. import _task_batch, _task_reads, policy, task_ratings, verification
from ..errors import StoreError
from .tokens import DEFAULT_PRIORITY_QUEUE_LEVEL


class TaskMixin:
    def _validate_task_points_base(self, raw: Any, *, is_admin: bool = False) -> int:
        try:
            return policy.validate_task_points_base(raw, is_admin=is_admin)
        except PermissionError as exc:
            raise StoreError("forbidden", str(exc), status=403) from exc
        except ValueError as exc:
            raise StoreError("invalid_points_base", str(exc), status=400) from exc

    @staticmethod
    def _stamp_settled_meta(raw_meta: str | None, settled_at: int | None, *, clear: bool = False) -> str:
        try:
            meta = json.loads(raw_meta or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        if clear:
            meta.pop("settled_at", None)
        elif settled_at is not None and int(settled_at) > 0:
            meta.setdefault("settled_at", int(settled_at))
        return json.dumps(meta, ensure_ascii=False)

    @staticmethod
    def _calc_task_points(
        points_base: Any,
        opened_at: Any,
        status: str,
        updated_at: Any,
        now: int,
        *,
        settled_at: Any = None,
    ) -> int:
        base = int(points_base or 1)
        opened = int(opened_at or now)
        if status != "open":
            effective_now = int(settled_at or updated_at or opened)
        else:
            effective_now = now
        return max(1, base) + max(0, effective_now - opened) // _task_reads.POINT_STEP_SECONDS

    def _task_points(self, row: sqlite3.Row | dict[str, Any], now: int | None = None) -> int:
        now = now or int(time.time())
        keys = row.keys()
        status = row["status"] if "status" in keys else "open"
        updated_at = row["updated_at"] if "updated_at" in keys else None
        settled_at = None
        if status != "open":
            if "_settled_at" in keys and row["_settled_at"]:
                settled_at = row["_settled_at"]
            elif "_proof_verified_at" in keys and row["_proof_verified_at"]:
                settled_at = row["_proof_verified_at"]
            elif "metadata_json" in keys:
                raw_meta = row["metadata_json"] or ""
                if "settled_at" in raw_meta:
                    try:
                        val = json.loads(raw_meta).get("settled_at")
                        if isinstance(val, int) and val > 0:
                            settled_at = val
                    except (TypeError, ValueError, AttributeError):
                        pass
        return TaskMixin._calc_task_points(
            row["points_base"], row["opened_at"], status, updated_at, now, settled_at=settled_at,
        )

    @staticmethod
    def _task_readiness(rank: int) -> str:
        return ("ready", "deps_incomplete", "blocked_refuted")[rank]

    def _catalogue_features(self, db):
        # Standalone stores install both features in SCHEMA_SQL. Older migrated
        # cores may omit either, so probe them together on the existing reader.
        if self.three_db_lifecycle is None or getattr(self, "_catalogue_features_ready", False):
            return True, True
        tables = {r[0] for r in db.execute("""
            SELECT name FROM sqlite_master WHERE type='table' AND name IN
                ('task_hard_flags', 'actor_hard_flag_permissions', 'task_ratings')
        """)}
        flags = {"task_hard_flags", "actor_hard_flag_permissions"} <= tables
        ratings = "task_ratings" in tables
        if flags and ratings:
            self._catalogue_features_ready = True
        return flags, ratings

    def _hydrate_task(self, row: dict[str, Any], topologies, *, now: int | None = None) -> dict[str, Any]:
        if row["status"] == "open" and self.ci_closing(row["id"], row["statement_sha256"]):
            row = dict(row, status="closed", closed_reason="merged_pending_settlement")
        deps = json.loads(row["depends_on_json"] or "[]")
        imports = json.loads(row["imports_json"] or "[]")
        meta = json.loads(row["metadata_json"] or "{}")
        readiness = self._task_readiness(row["_readiness"])
        hard_flag = None
        if row.get("_flag_id") is not None:
            hard_flag = self.format_hard_flag_public(
                {key: row["_flag_" + key] for key in _task_reads.PUBLIC_FLAG_FIELDS},
                resolved=row["status"] in ("proved", "refuted"),
            )
        task_dict = {
            "id": row["id"],
            "desk": row["desk"],
            "route_id": row["route_id"],
            "module": row["module"],
            "file": row["file"],
            "statement": row["statement"],
            "statement_sha256": row["statement_sha256"],
            "origin": row["origin"],
            "parent_id": row["parent_id"],
            "depth": row["depth"],
            "status": row["status"],
            "visibility": row["visibility"] if "visibility" in row.keys() else "public",
            "closed_reason": row["closed_reason"],
            "points_base": max(1, int(row["points_base"] or 1)),
            "points": self._task_points(row, now),
            "opened_at": row["opened_at"],
            "depends_on": deps,
            "imports": imports,
            **({"proof_flags": meta["verification"]["flags"], "baseline_id": meta["verification"]["baseline_id"]}
               if meta.get("verification") else {}),
            "readiness": readiness,
            "plain_statement": meta.get("plain_statement", {}),
            "brief": meta.get("brief", {}),
            "source": meta.get("source", ""),
            "program": meta.get("program", ""),
            "role": meta.get("role", "lemma"),
            "challenge_only": bool(meta.get("challenge_only", False)),
            "author_handle": row["author_handle"],
            "lean_checked_at": row["lean_checked_at"],
            "resolved_module": row["resolved_module"],
            "resolved_sha256": row["resolved_sha256"],
            "resolved_decl": row["resolved_decl"],
            "canonical_submission_id": row["canonical_submission_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "hard_flag": hard_flag,
        }
        card = task_ratings.battle_input(row, meta)
        card["hard_flag"] = hard_flag
        if row["visibility"] == row["_desk_visibility"] == "public":
            card["rating_count"] = int(row.get("_rated", 0))
            task_dict["battle_rating"] = battle_ratings.rate_desk_task(
                card, row["desk"], topologies.get(row["desk"], ({}, {})),
            )
        else:
            # Operator-only tasks keep their standalone rating.
            task_dict["battle_rating"] = battle_ratings.rate_task(
                {**task_dict, "track": card["track"]}, desk_slug=row["desk"],
            )
        return task_dict

    def _battle_topology_cache_state(self):
        lock = getattr(self, "_battle_topology_lock", None)
        cache = getattr(self, "_battle_topology_cache", None)
        if lock is None or cache is None:
            return None, None
        return lock, cache

    def _load_public_battle_graph_on_conn(self, db, rows):
        desks = task_ratings.public_battle_desks(rows)
        if not desks:
            return ({}, [], {})
        lock, cache = self._battle_topology_cache_state()
        nested = getattr(self, "_tx_thread", None) == threading.get_ident()
        if nested or lock is None:
            return ({}, task_ratings.public_battle_rows_for_desks(db, desks), {})

        if hasattr(db, "pg"):
            ttl = float(getattr(self, "_battle_topology_pg_ttl_s", 10.0) or 0.0)
            start_epoch = getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0))
            now_mono = time.monotonic()
            cached = {}
            to_verify = []
            with lock:
                for desk in desks:
                    entry = cache.get(desk)
                    if (
                        entry is not None
                        and len(entry) >= 3
                        and ttl > 0.0
                        and now_mono - entry[2] < ttl
                    ):
                        cached[desk] = entry[1]
                    else:
                        to_verify.append(desk)
            if not to_verify:
                return (cached, [], {})
            fps = task_ratings.public_battle_fingerprints_pg(db, to_verify)
            missing = []
            verified_at = time.monotonic()
            with lock:
                epoch_unchanged = (
                    getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0)) == start_epoch
                )
                for desk in to_verify:
                    entry = cache.get(desk)
                    if entry is not None and entry[0] == fps[desk]:
                        if epoch_unchanged:
                            cache[desk] = (entry[0], entry[1], verified_at)
                        cached[desk] = entry[1]
                    else:
                        missing.append(desk)
            if not missing:
                return (cached, [], {})
            graph = task_ratings.public_battle_rows_for_desks(db, missing)
            # Re-check fingerprints under READ COMMITTED before marking entries
            # cacheable so a concurrent mutation between fingerprint and row read
            # cannot poison the shared topology cache.
            fps_after = task_ratings.public_battle_fingerprints_pg(db, missing)
            cacheable = {
                desk: (fps[desk], start_epoch, time.monotonic())
                for desk in missing
                if fps_after.get(desk) == fps[desk]
            }
            return (cached, graph, cacheable)

        if db is not getattr(self, "_conn", None):
            # Detached SQLite readers open fresh connections where PRAGMA data_version
            # starts at 1 every time; skip shared caching on those readers.
            return ({}, task_ratings.public_battle_rows_for_desks(db, desks), {})

        try:
            db_ver = int(db.execute("PRAGMA data_version").fetchone()[0])
            changes = int(getattr(db, "total_changes", 0) or 0)
        except (IndexError, TypeError, ValueError, sqlite3.Error):
            return ({}, task_ratings.public_battle_rows_for_desks(db, desks), {})
        token = ("sqlite", id(db), getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0)), changes, db_ver)
        cached = {}
        missing = []
        with lock:
            for desk in desks:
                entry = cache.get(desk)
                if entry is not None and entry[0] == token:
                    cached[desk] = entry[1]
                else:
                    missing.append(desk)
        if not missing:
            return (cached, [], {})
        graph = task_ratings.public_battle_rows_for_desks(db, missing)
        return (cached, graph, {desk: token for desk in missing})

    def _resolve_public_battle_topologies(self, plan):
        cached, graph, cacheable = plan
        if not graph and not cacheable:
            return cached
        built = task_ratings.public_battle_topologies(graph)
        topologies = dict(cached)
        for desk in cacheable:
            topologies.setdefault(desk, ({}, {}))
        topologies.update(built)
        lock, cache = self._battle_topology_cache_state()
        if lock is not None and cacheable:
            with lock:
                current_epoch = getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0))
                for desk, token in cacheable.items():
                    if isinstance(token, tuple) and len(token) == 3 and isinstance(token[0], tuple) and token[0][0] == "pg":
                        fp_token, start_epoch, checked_at = token
                        if start_epoch != current_epoch:
                            continue
                        cache[desk] = (fp_token, topologies[desk], checked_at)
                    else:
                        if token[0] == "sqlite" and token[2] != current_epoch:
                            continue
                        cache[desk] = (token, topologies[desk])
        return topologies

    def list_tasks(
        self,
        *,
        desk: str | None = None,
        status: str | None = "open",
        ready_only: bool = False,
        exclude_challenges: bool = False,
        sort: str = "points_desc",
        summary: bool = False,
        query: str | None = None,
        visibility: str = "public",
        can_view_reserve: bool = False,
        can_view_deleted: bool = False,
        limit: int = 50,
        offset: int = 0,
        use_ranked_cache: bool = False,
    ) -> dict[str, Any]:
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        sort_key = (sort or "points_desc").strip().lower()
        if sort_key not in _task_reads.VALID_SORTS:
            raise StoreError(
                "invalid_sort",
                f"sort must be one of: {', '.join(_task_reads.VALID_SORTS)}",
            )
        vis = visibility if can_view_reserve else "public"
        if vis not in ("public", "reserve", "all"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or all")
        clauses: list[str] = []
        params: list[Any] = []
        if desk:
            clauses.append("t.desk = ?")
            params.append(desk)
        if status and status != "all":
            clauses.append("t.status = ?")
            params.append(status)
        closing = self._ci_closing
        if status == "open" and closing:
            clauses.append("(t.id || ':' || t.statement_sha256) NOT IN (SELECT value FROM json_each(?))")
            params.append(json.dumps([k + ":" + v for k, v in closing.items()]))
        if vis == "public":
            clauses.append("t.visibility = 'public'")
            clauses.append("d.visibility = 'public'")
        elif vis == "reserve":
            clauses.append("(t.visibility = 'reserve' OR d.visibility = 'reserve')")
            clauses.append("d.visibility != 'deleted'")
        elif not can_view_deleted:
            clauses.append("d.visibility != 'deleted'")
        if query:
            q = f"%{query.strip()}%"
            clauses.append("(t.id LIKE ? OR t.statement LIKE ? OR t.metadata_json LIKE ?)")
            params.extend([q, q, q])
        now = int(time.time())
        open_only = status == "open"
        if (
            use_ranked_cache
            and vis == "public"
            and not query
            and callable(getattr(type(self), "get_cached_public_ranked_task_ids", None))
            and self._pg_task_read_cache_enabled()
            and float(getattr(self, "_task_ranked_ids_cache_ttl_s", 0.0) or 0.0) > 0.0
        ):
            norm_status = status if (status and status != "all") else "all"
            point_bucket = (
                now // _task_reads.POINT_STEP_SECONDS
                if sort_key in ("points_desc", "points_asc")
                else 0
            )
            closing_key = tuple(sorted(closing.items())) if (status == "open" and closing) else ()
            ranked_key = (
                desk,
                norm_status,
                ready_only,
                exclude_challenges,
                sort_key,
                point_bucket,
                closing_key,
            )
            counts, page_ids = self.get_cached_public_ranked_task_ids(
                ranked_key,
                offset=offset,
                limit=limit,
                loader=lambda fetch_limit: _task_reads.ranked_ids(
                    self,
                    clauses,
                    params,
                    ready_only=ready_only,
                    now=now,
                    offset=0,
                    limit=fetch_limit,
                    exclude_challenges=exclude_challenges,
                    sort=sort_key,
                    open_only=open_only,
                ),
            )
        else:
            counts, page_ids = _task_reads.ranked_ids(
                self,
                clauses,
                params,
                ready_only=ready_only,
                now=now,
                offset=offset,
                limit=limit,
                exclude_challenges=exclude_challenges,
                sort=sort_key,
                open_only=open_only,
            )
        result = {"total": counts.total, "limit": limit, "offset": offset, "tasks": []}
        if exclude_challenges:
            result["excluded_challenge_count"] = counts.excluded_challenge_count
        if not page_ids:
            return result

        # Recheck visibility, desk, status and search after ranking. A fresh
        # reader also sees external commits on SQLite's snapshot isolation.
        with self._read_core() as db:
            flags, ratings = (False, False) if summary else self._catalogue_features(db)
            rows = _task_reads.task_rows(
                db, clauses, params, page_ids=page_ids,
                flags=flags, ratings=ratings, summary=summary, desk=desk,
                exclude_challenges=exclude_challenges, open_only=open_only,
            )
            battle_plan = ({}, [], {}) if summary else self._load_public_battle_graph_on_conn(db, rows)
        topologies = {} if summary else self._resolve_public_battle_topologies(battle_plan)
        page = {row["id"]: dict(row) for row in rows}
        for task_id in page_ids:
            row = page.get(task_id)
            if row is None:
                continue
            if row["status"] == "open" and self.ci_closing(task_id, row["statement_sha256"]):
                if status == "open":
                    continue
                row.update(status="closed", closed_reason="merged_pending_settlement")
            if summary:
                result["tasks"].append({
                    "id": row["id"], "desk": row["desk"], "status": row["status"],
                    "statement_sha256": row["statement_sha256"], "updated_at": row["updated_at"],
                    "points": self._task_points(row, now),
                    "readiness": self._task_readiness(row["_readiness"]),
                    "challenge_only": bool(row.get("_challenge_only")),
                })
            else:
                result["tasks"].append(self._hydrate_task(row, topologies, now=now))
        return result

    def get_task(self, task_id: str, *, can_view_reserve: bool = True,
                 can_view_deleted: bool = True) -> dict[str, Any]:
        clauses = ["t.id=?"]
        if not can_view_reserve:
            clauses.extend(["t.visibility='public'", "d.visibility='public'"])
        elif not can_view_deleted:
            clauses.append("d.visibility!='deleted'")
        with self._read_core(short=True) as db:
            flags, ratings = self._catalogue_features(db)
            rows = _task_reads.task_rows(
                db, clauses, [task_id], flags=flags, ratings=ratings, detail=True,
            )
            if not rows:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            row = dict(rows[0])
            cuts = _task_reads.reductions(db, task_id) if row["_has_cuts"] else []
            has_proof = bool(row.get("resolved_module") or row["_proof_module"] is not None)
            impact_rec = (
                impact_score.task_impact(db, row["desk"], task_id, row["statement_sha256"])
                if has_proof else None
            )
            battle_plan = self._load_public_battle_graph_on_conn(db, rows)
        task = self._hydrate_task(row, self._resolve_public_battle_topologies(battle_plan))
        task["reductions"] = cuts
        task["verified_proof"] = (
            {key: row["_proof_" + key] for key in _task_reads.PROOF_FIELDS}
            if row["_proof_module"] is not None else None
        )
        if has_proof:
            task["impact"] = impact_rec
        return task

    def get_public_tasks(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Hydrate several public tasks in one catalogue read."""
        ids = list(dict.fromkeys(str(task_id) for task_id in task_ids if task_id))
        if not ids:
            return {}
        with self._read_core(short=True) as db:
            flags, ratings = self._catalogue_features(db)
            rows = _task_reads.task_rows(
                db, ["t.visibility='public'", "d.visibility='public'"], [],
                page_ids=ids, flags=flags, ratings=ratings, detail=True,
            )
            battle_plan = self._load_public_battle_graph_on_conn(db, rows)
        topologies = self._resolve_public_battle_topologies(battle_plan)
        now = int(time.time())
        return {row["id"]: self._hydrate_task(dict(row), topologies, now=now) for row in rows}

    def _check_desk_dag_locked(self, desk: str, overrides: dict[str, set[str]], *, allow_cross_desk: bool = False) -> None:
        # Isolated vertices cannot participate in a cycle. Keep all edges
        # (including disconnected cycles), plus any potential leaf referenced
        # by this batch so unknown-dependency checks stay exact.
        leaves = set().union(*overrides.values()) - overrides.keys()
        clauses = [] if allow_cross_desk else ["desk = ?"]
        params = [] if allow_cross_desk else [desk]
        if len(leaves) <= 500 and all("\0" not in dep for dep in leaves):
            edge_filter = "depends_on_json != '[]'"
            if leaves:
                edge_filter += " OR id IN (" + ",".join("?" for _ in leaves) + ")"
                params.extend(sorted(leaves))
            clauses.append(f"({edge_filter})")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        graph = {
            tid: set(json.loads(deps or "[]"))
            for tid, deps in self._conn.execute(f"SELECT id, depends_on_json FROM tasks{where}", params)
        }
        all_known = graph.keys() | overrides.keys()
        for tid, deps in overrides.items():
            for d in deps:
                if d not in all_known:
                    raise StoreError("unknown_dependency", f"{tid}: unknown depends_on {d!r} in desk {desk!r}")
                if d == tid:
                    raise StoreError("cyclic_dependency", f"{tid}: task cannot depend on itself")
            graph[tid] = set(deps)
        try:
            graphlib.TopologicalSorter(graph).prepare()
        except graphlib.CycleError as exc:
            raise StoreError("cyclic_dependency", f"dependency cycle detected: {exc}")

    def _validate_task_batch_locked(
        self, desk: str, items: list[dict[str, Any]], *, is_admin: bool = False, checked_draft: bool = False,
    ) -> list[dict[str, Any]]:
        desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (desk,)).fetchone()
        if not desk_row:
            raise StoreError("unknown_desk", f"unknown desk: {desk!r}", status=404)
        if desk_row["visibility"] == "deleted":
            raise StoreError("desk_deleted", f"desk {desk!r} has been removed", status=409)
        if not items or len(items) > 64:
            raise StoreError("invalid_batch", "tasks batch must contain 1..64 items")

        candidates = [_task_batch.Candidate.prepare(desk, raw) for raw in items]
        existing_ids: set[str] = set()
        existing_mods: set[str] = set()
        existing_files: set[str] = set()
        existing_stmts: dict[str, str] = {}
        for tid, module, path, digest in _task_batch.possible_conflicts(self._conn, candidates):
            existing_ids.add(tid)
            existing_mods.add(module.casefold())
            existing_files.add(path.casefold())
            existing_stmts[digest] = tid
        desk_settings = {} if checked_draft else verification.desk_settings(self.state_dir, desk)
        unverified = self._unverified_task_imports({m for c in candidates for m in c.imports})

        batch_ids: set[str] = set()
        batch_mods: set[str] = set()
        batch_files: set[str] = set()
        batch_stmts: set[str] = set()
        prepared: list[dict[str, Any]] = []

        for idx, raw in enumerate(items):
            candidate = candidates[idx]
            tid = candidate.task_id
            if not tid or len(tid) > 80 or not policy.TASK_ID_RE.fullmatch(tid):
                raise StoreError("invalid_task_id", f"item[{idx}]: invalid task id {tid!r}")
            if tid in existing_ids or tid in batch_ids:
                raise StoreError("duplicate_task_id", f"task id {tid!r} already exists", status=409)
            if candidate.location_error:
                raise StoreError("invalid_task_id", candidate.location_error)
            module, file_path = candidate.module, candidate.path
            if (
                module.casefold() in existing_mods
                or module.casefold() in batch_mods
                or file_path.casefold() in existing_files
                or file_path.casefold() in batch_files
            ):
                raise StoreError("duplicate_module", f"module/file collision for {tid!r} ({module})", status=409)

            stmt = candidate.statement
            stmt_errs = policy.check_statement_static(stmt)
            if stmt_errs:
                raise StoreError("invalid_statement", f"{tid}: " + "; ".join(stmt_errs))
            stmt_sha = candidate.digest
            if stmt_sha in existing_stmts:
                raise StoreError(
                    "duplicate_statement",
                    f"{tid}: identical statement already published as {existing_stmts[stmt_sha]}",
                    status=409,
                )
            if stmt_sha in batch_stmts:
                raise StoreError("duplicate_statement", f"{tid}: duplicate statement inside batch", status=409)

            imports = candidate.imports
            if checked_draft:
                verify_policy = raw["metadata"].get("verification") or {}
            else:
                try:
                    verify_policy = verification.task_policy(desk_settings, raw.get("proof_flags", []))
                except ValueError as exc:
                    raise StoreError("invalid_proof_flags", f"{tid}: {exc}") from exc
            baseline_modules = self._verification_baseline_modules(verify_policy.get("baseline_id", ""))
            core_only = "without-mathlib" in verify_policy.get("flags", [])
            for m in imports:
                if m in unverified and m not in baseline_modules and not (core_only and verification.is_core_import(m)):
                    raise StoreError("unverified_import", f"{tid}: import {m!r} is not in verified-imports.json")

            deps = [str(d).strip() for d in (raw.get("depends_on") or []) if str(d).strip()]
            item_vis = str(raw.get("visibility") or "public").strip().lower()
            if item_vis not in ("public", "reserve"):
                raise StoreError("invalid_visibility", f"{tid}: visibility must be 'public' or 'reserve'")
            raw_meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            raw_role = raw.get("role") if raw.get("role") is not None else raw_meta.get("role")
            item_role = str(raw_role or "lemma").strip().lower()
            if item_role not in ("lemma", "target", "conditional", "endpoint"):
                raise StoreError("invalid_role", f"{tid}: role must be lemma, target, conditional, or endpoint")
            raw_challenge = raw.get("challenge_only") if "challenge_only" in raw else raw_meta.get("challenge_only")
            if raw_challenge is not None and not isinstance(raw_challenge, bool):
                raise StoreError("invalid_challenge_only", f"{tid}: challenge_only must be a boolean")
            item_challenge_only = bool(raw_challenge) if raw_challenge is not None else False
            plain_stmt = raw.get("plain_statement")
            if not isinstance(plain_stmt, dict) or not (plain_stmt.get("zh") or plain_stmt.get("en")):
                meta_plain = raw_meta.get("plain_statement")
                if isinstance(meta_plain, dict) and (meta_plain.get("zh") or meta_plain.get("en")):
                    plain_stmt = meta_plain
                elif not isinstance(plain_stmt, dict):
                    plain_stmt = {"zh": raw.get("zh", ""), "en": raw.get("en", "")}
            brief_val = raw.get("brief")
            if not isinstance(brief_val, dict):
                meta_brief = raw_meta.get("brief")
                brief_val = meta_brief if isinstance(meta_brief, dict) else {"zh": raw.get("brief_zh", ""), "en": raw.get("brief_en", "")}
            source_val = raw.get("source") if "source" in raw else raw_meta.get("source", "")
            program_val = raw.get("program") if "program" in raw else raw_meta.get("program", "")
            points_base = self._validate_task_points_base(raw.get("points_base"), is_admin=is_admin)
            batch_ids.add(tid)
            batch_mods.add(module.casefold())
            batch_files.add(file_path.casefold())
            batch_stmts.add(stmt_sha)
            item_meta: dict[str, Any] = {
                "plain_statement": plain_stmt,
                "brief": brief_val,
                "source": str(source_val or "").strip(),
                "program": str(program_val or "").strip(),
                "role": item_role,
            }
            if verify_policy:
                item_meta["verification"] = verify_policy
            if item_challenge_only:
                item_meta["challenge_only"] = True
            prepared.append(
                {
                    "id": tid,
                    "desk": desk,
                    "route_id": str(raw.get("route_id") or raw.get("track") or "default").strip(),
                    "visibility": item_vis,
                    "module": module,
                    "file": file_path,
                    "statement": stmt,
                    "statement_sha256": stmt_sha,
                    "depends_on": deps,
                    "imports": imports,
                    "points_base": points_base,
                    "metadata": item_meta,
                }
            )

        self._check_desk_dag_locked(
            desk,
            {p["id"]: set(p["depends_on"]) for p in prepared},
            allow_cross_desk=is_admin,
        )
        return prepared

    def _insert_validated_tasks_locked(
        self,
        desk: str,
        prepared: list[dict[str, Any]],
        *,
        author_handle: str,
        origin: str = "dynamic",
        lean_checked_at: int | None = None,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        created: list[dict[str, Any]] = []
        for item in prepared:
            vis = str(item.get("visibility") or "public")
            self._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, status, visibility, points_base, opened_at, depends_on_json, imports_json,
                    metadata_json, author_handle, lean_checked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item["id"],
                    desk,
                    item["route_id"],
                    item["module"],
                    item["file"],
                    item["statement"],
                    item["statement_sha256"],
                    origin,
                    "open",
                    vis,
                    item["points_base"],
                    now,
                    json.dumps(item["depends_on"]),
                    json.dumps(item["imports"]),
                    json.dumps(item["metadata"], ensure_ascii=False),
                    author_handle,
                    lean_checked_at,
                    now,
                    now,
                ),
            )
            self._audit_locked(
                "task.create",
                author_handle,
                item["id"],
                {
                    "module": item["module"],
                    "origin": origin,
                    "visibility": vis,
                    "points_base": item["points_base"],
                },
            )
            created.append(
                {
                    "id": item["id"],
                    "module": item["module"],
                    "file": item["file"],
                    "visibility": vis,
                    "points_base": item["points_base"],
                }
            )
        return created

    def create_tasks(
        self,
        *,
        desk: str,
        items: list[dict[str, Any]],
        actor: dict[str, Any],
        skip_lean_check: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Validate new tasks; either publish immediately (skip_lean_check) or enqueue check_statement job."""
        is_admin = "admin" in (actor.get("scopes") or ())
        with self._tx():
            prepared = self._validate_task_batch_locked(desk, items, is_admin=is_admin)
            if dry_run:
                return {"ok": True, "dry_run": True, "validated": len(prepared), "tasks": prepared}
            if any(item["metadata"].get("verification") for item in prepared):
                if skip_lean_check or self.current_dispatch_mode() != "v4":
                    raise StoreError("verification_policy_requires_ci", "proof flags require CI v4 statement verification")
            if skip_lean_check:
                created = self._insert_validated_tasks_locked(
                    desk, prepared, author_handle=actor["handle"], origin="dynamic", lean_checked_at=None
                )
                return {"status": "published", "tasks": created}

            job_id = "job_" + secrets.token_hex(12)
            now = int(time.time())
            ci_backend = self.current_dispatch_mode()
            payload = {
                "desk": desk,
                "allow_cross_desk": is_admin,
                "priority": DEFAULT_PRIORITY_QUEUE_LEVEL,
                "statements": [
                    {"id": p["id"], "statement": p["statement"], "imports": p["imports"],
                     **({"verification": p["metadata"]["verification"]} if p["metadata"].get("verification") else {})}
                    for p in prepared
                ],
            }
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id, "check_statement", desk, job_id, actor["actor_id"],
                    "statement", ci_backend, json.dumps(payload, ensure_ascii=False), "queued", "queued", now,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO pending_task_drafts(job_id, desk, actor_id, handle, tasks_json, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (job_id, desk, actor["actor_id"], actor["handle"], json.dumps(prepared, ensure_ascii=False), now),
            )
            return {"status": "checking", "job_id": job_id, "count": len(prepared), "ci_backend": ci_backend}

    def update_task_metadata(
        self,
        task_id: str,
        patch: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        forbidden = {"id", "module", "file", "statement", "statement_sha256"} & set(patch.keys())
        if forbidden:
            raise StoreError("immutable_fields", f"frozen fields cannot be edited: {sorted(forbidden)}")
        admin_only_fields = {"desk", "route_id", "program", "visibility", "points_base"} & set(patch.keys())
        if admin_only_fields and not is_admin:
            raise StoreError(
                "forbidden",
                f"moving tasks or changing framework/visibility ({sorted(admin_only_fields)}) requires admin scope",
                status=403,
            )
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed" and not is_admin:
                raise StoreError("forbidden", "editing seed tasks requires admin scope", status=403)

            old_desk = row["desk"]
            old_desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (old_desk,)).fetchone()
            old_desk_vis = str(old_desk_row["visibility"]) if old_desk_row else "public"
            new_desk = old_desk
            new_desk_vis = old_desk_vis
            if "desk" in patch:
                cand_desk = str(patch["desk"]).strip()
                if cand_desk and cand_desk != old_desk:
                    drow = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (cand_desk,)).fetchone()
                    if not drow:
                        raise StoreError("unknown_desk", f"unknown target desk: {cand_desk!r}", status=404)
                    if drow["visibility"] == "deleted":
                        raise StoreError("desk_deleted", f"target desk {cand_desk!r} has been removed", status=409)
                    new_desk = cand_desk
                    new_desk_vis = str(drow["visibility"])

            meta = json.loads(row["metadata_json"] or "{}")
            if "proof_flags" in patch or "baseline_id" in patch:
                raise StoreError("immutable_verification_policy", "proof flags and baseline are frozen at publication")
            if new_desk != old_desk and (meta.get("verification") or verification.desk_settings(self.state_dir, new_desk)):
                raise StoreError("immutable_verification_policy", "a task with a frozen verification policy cannot change desks")
            route_id = row["route_id"]
            visibility = row["visibility"]
            points_base = int(row["points_base"] or 1)
            imports = json.loads(row["imports_json"] or "[]")
            deps = json.loads(row["depends_on_json"] or "[]")
            if new_desk != old_desk:
                if self.three_db_lifecycle is not None:
                    self._check_task_idle_locked(task_id)
                meta.setdefault("moved_from_desk", old_desk)
                meta["desk_overridden"] = True
            if "route_id" in patch:
                route_id = str(patch["route_id"]).strip() or "default"
                if row["origin"] == "seed":
                    meta["route_overridden"] = True
            if "visibility" in patch:
                vis = str(patch["visibility"]).strip().lower()
                if vis not in ("public", "reserve"):
                    raise StoreError("invalid_visibility", "visibility must be 'public' or 'reserve'")
                if self.three_db_lifecycle is not None and visibility != vis:
                    self._check_task_idle_locked(task_id)
                visibility = vis
            if "points_base" in patch:
                if row["status"] in ("proved", "refuted"):
                    raise StoreError(
                        "task_already_settled",
                        f"cannot change points_base on settled task {task_id!r} (status={row['status']})",
                        status=409,
                    )
                points_base = self._validate_task_points_base(patch["points_base"], is_admin=is_admin)
            if "plain_statement" in patch:
                meta["plain_statement"] = patch["plain_statement"]
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "brief" in patch:
                meta["brief"] = patch["brief"]
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "source" in patch:
                meta["source"] = str(patch["source"]).strip()
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "program" in patch:
                meta["program"] = str(patch["program"]).strip()
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "role" in patch:
                new_role = str(patch["role"]).strip().lower()
                if new_role not in ("lemma", "target", "conditional", "endpoint"):
                    raise StoreError("invalid_role", "role must be lemma, target, conditional, or endpoint")
                meta["role"] = new_role
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "challenge_only" in patch:
                new_challenge = patch["challenge_only"]
                if not isinstance(new_challenge, bool):
                    raise StoreError("invalid_challenge_only", "challenge_only must be a boolean")
                meta["challenge_only"] = new_challenge
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "imports" in patch:
                new_imports = [str(m).strip() for m in patch["imports"] if str(m).strip()]
                if meta.get("verification") and new_imports != imports:
                    raise StoreError("immutable_verification_policy", "verification imports are frozen at publication")
                unverified = self._unverified_task_imports(
                    set(new_imports) - self._verification_baseline_modules(
                        (meta.get("verification") or {}).get("baseline_id", "")
                    )
                )
                for m in new_imports:
                    if m in unverified:
                        raise StoreError("unverified_import", f"import {m!r} is not verified")
                imports = new_imports
                if row["origin"] == "seed":
                    meta["imports_overridden"] = True
            if "depends_on" in patch or new_desk != old_desk:
                new_deps = [str(d).strip() for d in (patch["depends_on"] if "depends_on" in patch else deps) if str(d).strip()]
                self._check_desk_dag_locked(new_desk, {task_id: set(new_deps)}, allow_cross_desk=(new_desk != old_desk or is_admin))
                deps = new_deps
                if "depends_on" in patch and row["origin"] == "seed":
                    meta["deps_overridden"] = True
            now = int(time.time())
            if row["status"] != "open" and row["updated_at"]:
                meta.setdefault("settled_at", int(row["updated_at"]))
            reset_opened = (
                row["status"] == "open"
                and visibility == "public"
                and (
                    row["visibility"] == "reserve"
                    or (old_desk_vis == "reserve" and new_desk_vis == "public")
                )
            )
            new_opened_at = now if reset_opened else row["opened_at"]
            self._conn.execute(
                """
                UPDATE tasks
                SET desk=?, route_id=?, visibility=?, points_base=?, opened_at=?, imports_json=?, depends_on_json=?, metadata_json=?, updated_at=?
                WHERE id=?
                """,
                (new_desk, route_id, visibility, points_base, new_opened_at, json.dumps(imports), json.dumps(deps), json.dumps(meta, ensure_ascii=False), now, task_id),
            )
            if reset_opened:
                self._sync_task_opening_locked(new_desk, task_id, new_opened_at)
            action = "task.move" if new_desk != old_desk else "task.update"
            detail = dict(patch)
            if reset_opened:
                detail["opened_at_reset"] = True
            if new_desk != old_desk:
                if self._has_hard_flag_tables_locked():
                    self._conn.execute("UPDATE task_hard_flags SET desk = ? WHERE task_id = ?", (new_desk, task_id))
                if self._has_agent_exchange_tables_locked():
                    self._conn.execute(
                        "UPDATE agent_exchange_entries SET desk = ? WHERE task_id = ?", (new_desk, task_id)
                    )
                if task_ratings.conn_has_table(self._conn):
                    self._conn.execute(
                        "UPDATE task_ratings SET desk = ? WHERE task_id = ?", (new_desk, task_id)
                    )
                detail["old_desk"] = old_desk
                detail["new_desk"] = new_desk
            self._audit_locked(action, actor_handle, task_id, detail)
        out = self.get_task(task_id, can_view_reserve=True)
        out["_old_desk"] = old_desk
        return out

    def _check_task_idle_locked(self, task_id: str) -> None:
        """Never rebind a receipt or move the destination of an in-flight callback."""
        now = int(time.time())
        queued = self._conn.execute("""
            SELECT 1 FROM submissions WHERE task_id=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM jobs WHERE kind='assembly' AND state IN ('queued','running')
                AND json_extract(payload_json,'$.parent_id')=?
            UNION ALL SELECT 1 FROM goldbach_leases l JOIN tasks t ON t.desk=l.desk AND t.id=l.gap
                WHERE t.id=? AND l.submitted_at IS NOT NULL AND l.finished_at IS NULL
                    AND l.released_at IS NULL AND l.task_rev=t.task_rev
                    AND (l.received_at IS NOT NULL OR l.checking_at IS NOT NULL
                         OR l.run_id IS NOT NULL OR l.expires_at > ?)
            LIMIT 1""", (task_id, task_id, task_id, now)).fetchone()
        if queued:
            raise StoreError("task_in_flight", "finish or cancel in-flight submissions first", status=409)

    def _check_no_desk_dependents_locked(self, desk: str, task_id: str) -> None:
        for r in self._conn.execute("SELECT id, desk, depends_on_json FROM tasks WHERE id != ?", (task_id,)).fetchall():
            if task_id in json.loads(r["depends_on_json"] or "[]"):
                raise StoreError(
                    "task_has_dependents",
                    f"task {r['id']!r} in desk {r['desk']!r} depends on {task_id!r}; update its depends_on first",
                    status=409,
                )

    def move_task(
        self,
        task_id: str,
        *,
        target_desk: str | None = None,
        route_id: str | None = None,
        program: str | None = None,
        visibility: str | None = None,
        depends_on: list[str] | None = None,
        points_base: int | None = None,
        actor_handle: str = "admin",
        reason: str = "",
    ) -> dict[str, Any]:
        """Admin-only: move a task across desks, routes/programs, or between public and reserve pool."""
        patch: dict[str, Any] = {}
        if target_desk is not None and str(target_desk).strip():
            patch["desk"] = str(target_desk).strip()
        if route_id is not None:
            patch["route_id"] = str(route_id).strip() or "default"
        if program is not None:
            patch["program"] = str(program).strip()
        if visibility is not None and str(visibility).strip():
            patch["visibility"] = str(visibility).strip().lower()
        if depends_on is not None:
            patch["depends_on"] = depends_on
        if points_base is not None:
            patch["points_base"] = points_base
        if not patch:
            raise StoreError("empty_move", "move requires at least one of desk, route_id, program, visibility, depends_on, points_base")
        out = self.update_task_metadata(task_id, patch, actor_handle=actor_handle, is_admin=True)
        if reason:
            with self._tx():
                self._audit_locked("task.move.note", actor_handle, task_id, {"reason": reason})
        return out

    def set_task_visibility(
        self,
        task_ids: list[str],
        visibility: str,
        *,
        actor_handle: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Admin-only: toggle one or more tasks between public frontend and reserve pool."""
        vis = str(visibility or "").strip().lower()
        if vis not in ("public", "reserve"):
            raise StoreError("invalid_visibility", "visibility must be 'public' or 'reserve'")
        clean_ids = [str(t).strip() for t in task_ids if str(t).strip()]
        if not clean_ids or len(clean_ids) > 200:
            raise StoreError("invalid_batch", "task_ids must contain 1..200 task ids")
        now = int(time.time())
        updated: list[dict[str, str]] = []
        with self._tx():
            for tid in clean_ids:
                row = self._conn.execute(
                    "SELECT id, desk, visibility, status, updated_at, metadata_json FROM tasks WHERE id = ?", (tid,)
                ).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {tid!r} not found", status=404)
                if self.three_db_lifecycle is not None and row["visibility"] != vis:
                    self._check_task_idle_locked(tid)
                reset_opened = (
                    row["visibility"] == "reserve"
                    and vis == "public"
                    and row["status"] == "open"
                )
                if reset_opened:
                    self._conn.execute(
                        "UPDATE tasks SET visibility = ?, opened_at = ?, updated_at = ? WHERE id = ?",
                        (vis, now, now, tid),
                    )
                    self._sync_task_opening_locked(row["desk"], tid, now)
                elif row["status"] != "open" and row["updated_at"]:
                    meta_json = self._stamp_settled_meta(row["metadata_json"], row["updated_at"])
                    self._conn.execute(
                        "UPDATE tasks SET visibility = ?, metadata_json = ?, updated_at = ? WHERE id = ?",
                        (vis, meta_json, now, tid),
                    )
                else:
                    self._conn.execute(
                        "UPDATE tasks SET visibility = ?, updated_at = ? WHERE id = ?",
                        (vis, now, tid),
                    )
                audit_detail: dict[str, Any] = {
                    "old_visibility": row["visibility"],
                    "visibility": vis,
                    "desk": row["desk"],
                    "reason": reason,
                }
                if reset_opened:
                    audit_detail["opened_at_reset"] = True
                self._audit_locked(
                    "task.visibility",
                    actor_handle,
                    tid,
                    audit_detail,
                )
                updated.append({"id": tid, "desk": row["desk"], "visibility": vis})
        return {"visibility": vis, "count": len(updated), "tasks": updated}

    def set_task_closed(
        self,
        task_id: str,
        *,
        closed: bool,
        reason: str,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute(
                "SELECT status, origin, updated_at, metadata_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed" and not is_admin:
                raise StoreError("forbidden", "closing or reopening seed tasks requires admin scope", status=403)
            if row["status"] in ("proved", "refuted"):
                raise StoreError("task_resolved", f"cannot change status of resolved task ({row['status']})", status=409)
            new_status = "closed" if closed else "open"
            if self.three_db_lifecycle is not None and row["status"] != new_status:
                self._check_task_idle_locked(task_id)
            now = int(time.time())
            meta_json = self._stamp_settled_meta(
                row["metadata_json"],
                (row["updated_at"] if row["status"] == "closed" and row["updated_at"] else now) if closed else None,
                clear=not closed,
            )
            self._conn.execute(
                "UPDATE tasks SET status=?, closed_reason=?, metadata_json=?, updated_at=? WHERE id=?",
                (new_status, reason if closed else "", meta_json, now, task_id),
            )
            self._audit_locked("task.close" if closed else "task.reopen", actor_handle, task_id, {"reason": reason})
        return self.get_task(task_id, can_view_reserve=True)

    def delete_task(
        self,
        task_id: str,
        *,
        actor_handle: str,
        is_admin: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Delete an unresolved dynamic task (member or admin), archiving a full snapshot to audit_log."""
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed":
                raise StoreError(
                    "seed_cannot_delete",
                    "seed tasks belong to the static catalogue; admins may close or move them to reserve instead",
                    status=409,
                )
            if row["status"] in ("proved", "refuted"):
                raise StoreError("task_resolved", f"cannot delete resolved task ({row['status']})", status=409)
            if self.three_db_lifecycle is not None:
                self._check_task_idle_locked(task_id)
            self._check_no_desk_dependents_locked(row["desk"], task_id)
            child = self._conn.execute("SELECT id FROM tasks WHERE parent_id = ? LIMIT 1", (task_id,)).fetchone()
            if child:
                raise StoreError("task_has_children", f"task has child task {child['id']!r}", status=409)
            red = self._conn.execute("SELECT id FROM reductions WHERE parent_id = ? LIMIT 1", (task_id,)).fetchone()
            if red:
                raise StoreError("task_has_reductions", f"task has reduction {red['id']!r}", status=409)
            prem = self._conn.execute("SELECT reduction_id FROM reduction_premises WHERE child_task_id = ? LIMIT 1", (task_id,)).fetchone()
            if prem:
                raise StoreError("task_is_premise", f"task is a premise of reduction {prem['reduction_id']!r}", status=409)

            active_sub = self._conn.execute(
                "SELECT id, state FROM submissions WHERE task_id = ? AND state IN ('queued', 'running', 'accepted') LIMIT 1",
                (task_id,),
            ).fetchone()
            if active_sub:
                raise StoreError(
                    "task_has_active_submissions",
                    f"task has {active_sub['state']} submission {active_sub['id']!r}",
                    status=409,
                )

            # Remove only terminal non-accepted historical submissions so FK constraint stays clean
            old_subs = [r["id"] for r in self._conn.execute("SELECT id FROM submissions WHERE task_id = ?", (task_id,)).fetchall()]
            if old_subs:
                ph = ",".join("?" for _ in old_subs)
                self._conn.execute(f"DELETE FROM jobs WHERE target_id IN ({ph})", tuple(old_subs))
                self._conn.execute("DELETE FROM submissions WHERE task_id = ?", (task_id,))

            snapshot = {
                "desk": row["desk"],
                "route_id": row["route_id"],
                "module": row["module"],
                "statement": row["statement"],
                "author_handle": row["author_handle"],
                "visibility": row["visibility"],
                "reason": reason,
                "deleted_by_admin": is_admin,
            }
            self._audit_locked("task.delete", actor_handle, task_id, snapshot)
            self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            return {"deleted": True, "id": task_id, "desk": row["desk"]}
