"""Desk profiles, visibility and task opening times."""
from __future__ import annotations

from contextlib import contextmanager
import graphlib
import json
import sqlite3
import time
from typing import Any

from .. import policy, verification
from ..errors import StoreError
from .schema import _conn_has_desk_profiles


class DeskMixin:
    @staticmethod
    def _hydrate_desk_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        raw_mats = d.pop("materials_json", None)
        if raw_mats is not None:
            try:
                d["materials"] = json.loads(raw_mats or "[]")
            except (TypeError, ValueError):
                d["materials"] = []
        else:
            d.setdefault("materials", [])
        if not d.get("origin"):
            d["origin"] = "seed"
        for field in (
            "question_zh",
            "question_en",
            "formula",
            "summary_zh",
            "summary_en",
            "background_zh",
            "background_en",
            "created_by",
        ):
            if d.get(field) is None:
                d[field] = ""
        if not d["summary_zh"] and d.get("description_zh"):
            d["summary_zh"] = d["description_zh"]
        if not d["summary_en"] and d.get("description_en"):
            d["summary_en"] = d["description_en"]
        return d

    @staticmethod
    def _clean_desk_text(value: Any, field: str, *, required: bool, max_len: int) -> str:
        text = str(value if value is not None else "").strip()
        if required and not text:
            raise StoreError("invalid_desk", f"{field} is required")
        if len(text) > max_len:
            raise StoreError("invalid_desk", f"{field} exceeds {max_len} characters")
        if policy.INVISIBLE_CHAR_RE.search(text):
            raise StoreError("invalid_desk", f"{field} contains forbidden control or invisible characters")
        return text

    def _select_desk_with_profile_on(self, db: Any, slug: str) -> dict[str, Any] | None:
        if _conn_has_desk_profiles(db):
            row = db.execute(
                """
                SELECT d.*,
                       p.question_zh, p.question_en, p.formula,
                       p.summary_zh, p.summary_en, p.background_zh, p.background_en,
                       p.materials_json, p.origin, p.created_by
                FROM desks d
                LEFT JOIN desk_profiles p ON p.slug = d.slug
                WHERE d.slug = ?
                """,
                (slug,),
            ).fetchone()
        else:
            row = db.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
        return self._hydrate_desk_row(row) if row is not None else None

    def _select_desk_with_profile_locked(self, slug: str) -> dict[str, Any] | None:
        return self._select_desk_with_profile_on(self._conn, slug)

    def list_dynamic_desk_profiles(self, *, visibility: str | None = "public") -> list[dict[str, Any]]:
        clauses = ["p.origin = 'dynamic'"]
        params: list[Any] = []
        if visibility and visibility != "all":
            clauses.append("d.visibility = ?")
            params.append(visibility)
        where = "WHERE " + " AND ".join(clauses)
        with self._read_core(short=True) as db:
            if not _conn_has_desk_profiles(db):
                return []
            rows = db.execute(
                f"""
                SELECT d.*,
                       p.question_zh, p.question_en, p.formula,
                       p.summary_zh, p.summary_en, p.background_zh, p.background_en,
                       p.materials_json, p.origin, p.created_by
                FROM desks d
                JOIN desk_profiles p ON p.slug = d.slug
                {where}
                ORDER BY d.created_at ASC, d.slug ASC
                """,
                params,
            ).fetchall()
        return [self._hydrate_desk_row(r) for r in rows]

    def list_desks(self, *, include_hidden: bool = False, visibility: str | None = None) -> list[dict[str, Any]]:
        where, params = "", ()
        if visibility and visibility != "all":
            where, params = "WHERE d.visibility = ?", (visibility,)
        elif not include_hidden:
            where = "WHERE d.visibility = 'public'"

        full = include_hidden or (visibility and visibility != "public")
        task_filter = "" if full else "WHERE visibility = 'public'"
        reserve = "SUM(CASE WHEN t.visibility='reserve' THEN t.n ELSE 0 END) AS reserve_tasks," if full else ""
        with self._read_core() as db:
            has_profiles = _conn_has_desk_profiles(db)
            profile_cols = (
                ", p.question_zh, p.question_en, p.formula, p.summary_zh, p.summary_en,"
                " p.background_zh, p.background_en, p.materials_json, p.origin, p.created_by"
                if has_profiles else ""
            )
            profile_join = "LEFT JOIN desk_profiles p ON p.slug = d.slug" if has_profiles else ""
            group_keys = "d.slug, p.slug" if has_profiles else "d.slug"
            # The visibility index covers this narrow grouping. Join a handful of
            # counts to each profile instead of grouping thousands of wide rows.
            rows = db.execute(f"""
                WITH counts AS (
                    SELECT visibility, desk, status, COUNT(*) AS n
                    FROM tasks {task_filter} GROUP BY visibility, desk, status
                )
                SELECT d.*{profile_cols},
                       SUM(CASE WHEN t.status='open' AND t.visibility='public' THEN t.n ELSE 0 END) AS open_tasks,
                       SUM(CASE WHEN t.status='proved' AND t.visibility='public' THEN t.n ELSE 0 END) AS proved_tasks,
                       {reserve} COALESCE(SUM(t.n), 0) AS total_tasks
                FROM desks d {profile_join}
                LEFT JOIN counts t ON t.desk = d.slug
                {where}
                GROUP BY {group_keys}
                ORDER BY d.slug
            """, params).fetchall()
        return [self._hydrate_desk_row(row) for row in rows]

    def get_desk(
        self,
        slug: str,
        *,
        can_view_reserve: bool = False,
        can_view_deleted: bool = False,
    ) -> dict[str, Any]:
        with self._read_core(short=True) as db:
            desk = self._select_desk_with_profile_on(db, slug)
            if not desk:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            vis = str(desk.get("visibility") or "public")
            if (vis == "reserve" and not can_view_reserve) or (vis == "deleted" and not can_view_deleted):
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            counts = db.execute(
                """
                SELECT SUM(CASE WHEN status = 'open' AND visibility = 'public' THEN 1 ELSE 0 END) AS open_tasks,
                       SUM(CASE WHEN status = 'proved' AND visibility = 'public' THEN 1 ELSE 0 END) AS proved_tasks,
                       SUM(CASE WHEN visibility = 'reserve' THEN 1 ELSE 0 END) AS reserve_tasks,
                       SUM(CASE WHEN visibility = 'public' THEN 1 ELSE 0 END) AS public_tasks,
                       COUNT(id) AS total_tasks
                FROM tasks WHERE desk = ?
                """,
                (slug,),
            ).fetchone()
            route_rows = db.execute(
                "SELECT * FROM routes WHERE desk = ? ORDER BY created_at ASC, id ASC",
                (slug,),
            ).fetchall()
        desk["open_tasks"] = int(counts["open_tasks"] or 0)
        desk["proved_tasks"] = int(counts["proved_tasks"] or 0)
        desk["total_tasks"] = int(counts["total_tasks"] or 0) if can_view_reserve else int(counts["public_tasks"] or 0)
        if can_view_reserve:
            desk["reserve_tasks"] = int(counts["reserve_tasks"] or 0)
        routes = []
        for r in route_rows:
            rd = dict(r)
            if not can_view_reserve and rd.get("status", "approved") != "approved":
                continue
            rd["feeds"] = json.loads(rd.pop("feeds_json", "[]") or "[]")
            routes.append(rd)
        desk["routes"] = routes
        verification_settings = verification.desk_settings(self.state_dir, slug)
        if verification_settings:
            desk["verification"] = verification_settings
        desk["public_url"] = f"/problems/{slug}/" if slug != "goldbach" else "/"
        return desk

    def create_desk(
        self,
        payload: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise StoreError("invalid_desk", "desk payload must be an object")
        try:
            slug = policy.validate_desk_slug(payload.get("slug"))
        except ValueError as exc:
            raise StoreError("invalid_desk", str(exc)) from exc

        title_zh = self._clean_desk_text(payload.get("title_zh"), "title_zh", required=True, max_len=160)
        title_en = self._clean_desk_text(payload.get("title_en"), "title_en", required=True, max_len=160)
        summary_zh_raw = payload.get("summary_zh") if payload.get("summary_zh") is not None else payload.get("description_zh")
        summary_en_raw = payload.get("summary_en") if payload.get("summary_en") is not None else payload.get("description_en")
        summary_zh = self._clean_desk_text(summary_zh_raw, "summary_zh", required=True, max_len=4000)
        summary_en = self._clean_desk_text(summary_en_raw, "summary_en", required=True, max_len=4000)
        question_zh = self._clean_desk_text(payload.get("question_zh"), "question_zh", required=True, max_len=500)
        question_en = self._clean_desk_text(payload.get("question_en"), "question_en", required=True, max_len=500)
        formula = self._clean_desk_text(payload.get("formula"), "formula", required=True, max_len=200)
        background_zh = self._clean_desk_text(payload.get("background_zh", ""), "background_zh", required=False, max_len=4000)
        background_en = self._clean_desk_text(payload.get("background_en", ""), "background_en", required=False, max_len=4000)
        try:
            materials = policy.validate_desk_materials(payload.get("materials"))
        except ValueError as exc:
            raise StoreError("invalid_materials", str(exc)) from exc
        if materials:
            background_zh = background_zh or summary_zh
            background_en = background_en or summary_en

        visibility = str(payload.get("visibility") or "public").strip().lower()
        if visibility not in ("public", "reserve"):
            raise StoreError("invalid_visibility", "new desk visibility must be 'public' or 'reserve'")

        raw_routes = payload.get("routes")
        validated_routes: list[dict[str, Any]] = []
        if raw_routes is not None:
            if not isinstance(raw_routes, list):
                raise StoreError("invalid_route", "routes must be a list")
            if len(raw_routes) > 32:
                raise StoreError("invalid_route", "initial routes cannot exceed 32 entries")
            seen_rids: set[str] = set()
            for idx, ritem in enumerate(raw_routes):
                if not isinstance(ritem, dict):
                    raise StoreError("invalid_route", f"routes[{idx}] must be an object")
                rid = str(ritem.get("id") or "").strip()
                if not policy.ROUTE_ID_RE.fullmatch(rid):
                    raise StoreError("invalid_route", f"routes[{idx}]: invalid route id {rid!r}")
                if rid in seen_rids:
                    raise StoreError("duplicate_route", f"duplicate route id {rid!r}")
                seen_rids.add(rid)
                r_title_zh = self._clean_desk_text(ritem.get("title_zh"), f"routes[{idx}].title_zh", required=True, max_len=160)
                r_title_en = self._clean_desk_text(ritem.get("title_en"), f"routes[{idx}].title_en", required=True, max_len=160)
                r_desc_zh = self._clean_desk_text(ritem.get("description_zh", ""), f"routes[{idx}].description_zh", required=False, max_len=2000)
                r_desc_en = self._clean_desk_text(ritem.get("description_en", ""), f"routes[{idx}].description_en", required=False, max_len=2000)
                feeds_raw = ritem.get("feeds") or []
                if not isinstance(feeds_raw, list) or not all(isinstance(f, str) for f in feeds_raw):
                    raise StoreError("invalid_route", f"routes[{idx}].feeds must be a list of route IDs")
                feeds = list(dict.fromkeys(f.strip() for f in feeds_raw if f.strip()))
                validated_routes.append({
                    "id": rid,
                    "title_zh": r_title_zh,
                    "title_en": r_title_en,
                    "description_zh": r_desc_zh,
                    "description_en": r_desc_en,
                    "feeds": feeds,
                })
            route_sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
            for rt in validated_routes:
                for target_id in rt["feeds"]:
                    if target_id == rt["id"] or target_id not in seen_rids:
                        raise StoreError("invalid_route", f"route {rt['id']!r} has invalid feed target {target_id!r}")
                route_sorter.add(rt["id"], *rt["feeds"])
            try:
                route_sorter.prepare()
            except graphlib.CycleError as exc:
                raise StoreError("invalid_route", "initial routes contain a dependency cycle") from exc

        now = int(time.time())
        desk_preview = {
            "slug": slug,
            "title_zh": title_zh,
            "title_en": title_en,
            "description_zh": summary_zh,
            "description_en": summary_en,
            "summary_zh": summary_zh,
            "summary_en": summary_en,
            "question_zh": question_zh,
            "question_en": question_en,
            "formula": formula,
            "background_zh": background_zh,
            "background_en": background_en,
            "materials": materials,
            "visibility": visibility,
            "origin": "dynamic",
            "created_by": actor_handle,
            "created_at": now,
            "updated_at": now,
        }
        problem_doc = policy.build_problem_doc_from_desk(desk_preview)

        with self._lock:
            existing = self._conn.execute("SELECT slug, visibility FROM desks WHERE slug = ?", (slug,)).fetchone()
            if existing:
                raise StoreError("duplicate_desk", f"desk {slug!r} already exists", status=409)
            if self._has_desk_profiles_locked():
                dyn_count = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM desks d
                    JOIN desk_profiles p ON p.slug = d.slug
                    WHERE p.origin = 'dynamic' AND d.visibility != 'deleted'
                    """
                ).fetchone()[0]
                if dyn_count >= policy.MAX_DYNAMIC_DESKS:
                    raise StoreError(
                        "desk_limit_exceeded",
                        f"active dynamic desks reached limit {policy.MAX_DYNAMIC_DESKS}",
                        status=409,
                    )
            if dry_run:
                return {
                    "dry_run": True,
                    "ok": True,
                    "desk": {**desk_preview, "routes": validated_routes, "public_url": f"/problems/{slug}/"},
                    "routes_count": len(validated_routes),
                }

            publish = None
            if visibility == "public" and self.stage_desk_upsert is not None:
                publish = self.stage_desk_upsert(slug, problem_doc)

            with self._tx(after_commit=publish):
                self._ensure_desk_profiles_locked()
                self._conn.execute(
                    """
                    INSERT INTO desks(slug, title_zh, title_en, description_zh, description_en, visibility, created_at, updated_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (slug, title_zh, title_en, summary_zh, summary_en, visibility, now, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO desk_profiles(
                        slug, question_zh, question_en, formula, summary_zh, summary_en,
                        background_zh, background_en, materials_json, origin, created_by, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        slug,
                        question_zh,
                        question_en,
                        formula,
                        summary_zh,
                        summary_en,
                        background_zh,
                        background_en,
                        json.dumps(materials, ensure_ascii=False),
                        "dynamic",
                        actor_handle,
                        now,
                    ),
                )
                if self.three_db_lifecycle is not None:
                    from ..three_db import DESK_SEQUENCE_ENTITIES
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES(?, ?, 0)",
                        [(slug, entity) for entity in DESK_SEQUENCE_ENTITIES],
                    )
                for rt in validated_routes:
                    self._conn.execute(
                        """
                        INSERT INTO routes(
                            desk, id, title_zh, title_en, description_zh, description_en,
                            feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            slug,
                            rt["id"],
                            rt["title_zh"],
                            rt["title_en"],
                            rt["description_zh"],
                            rt["description_en"],
                            json.dumps(rt["feeds"]),
                            "approved",
                            actor_handle,
                            actor_handle,
                            now,
                            "",
                            now,
                        ),
                    )
                self._audit_locked(
                    "desk.create",
                    actor_handle,
                    slug,
                    {
                        "visibility": visibility,
                        "title_en": title_en,
                        "formula": formula,
                        "routes": [rt["id"] for rt in validated_routes],
                        "is_admin": is_admin,
                    },
                )
            return self.get_desk(slug, can_view_reserve=True, can_view_deleted=True)

    def update_desk(
        self,
        slug: str,
        patch: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise StoreError("invalid_desk", "desk patch must be an object")
        if (
            "visibility" in patch
            and patch["visibility"] is not None
            and set(patch.keys()).issubset({"visibility", "reason"})
        ):
            return self.set_desk_visibility(
                slug,
                str(patch["visibility"]).strip().lower(),
                actor_handle=actor_handle,
                reason=str(patch.get("reason", "")),
                is_admin=is_admin,
            )
        with self._lock:
            cur = self._select_desk_with_profile_locked(slug)
            if not cur:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            is_dynamic = cur.get("origin") == "dynamic"
            if not is_admin and not is_dynamic:
                raise StoreError("forbidden", "editing seed desks requires admin scope", status=403)
            if cur.get("visibility") == "deleted" and not is_admin:
                raise StoreError("desk_deleted", f"desk {slug!r} has been removed", status=409)

            old_vis = str(cur.get("visibility") or "public")
            new_vis = old_vis
            if "visibility" in patch and patch["visibility"] is not None:
                new_vis = str(patch["visibility"]).strip().lower()
                if new_vis not in ("public", "reserve", "deleted"):
                    raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
                if not is_admin and new_vis == "deleted":
                    raise StoreError("forbidden", "deleting a desk requires admin scope", status=403)
                if slug == "goldbach" and new_vis != "public":
                    raise StoreError("protected_desk", "flagship desk 'goldbach' must remain public", status=409)

            seed_profile_keys = {
                "question_zh",
                "question_en",
                "formula",
                "summary_zh",
                "summary_en",
                "background_zh",
                "background_en",
                "materials",
            }
            if not is_dynamic and (seed_profile_keys & set(patch.keys())):
                raise StoreError(
                    "immutable_seed_profile",
                    "seed desk problem profile is managed by the static catalogue",
                    status=409,
                )

            title_zh = self._clean_desk_text(
                patch.get("title_zh", cur["title_zh"]),
                "title_zh",
                required=is_dynamic or ("title_zh" in patch),
                max_len=160,
            )
            title_en = self._clean_desk_text(
                patch.get("title_en", cur["title_en"]),
                "title_en",
                required=is_dynamic or ("title_en" in patch),
                max_len=160,
            )
            summary_zh_in = (
                patch["summary_zh"]
                if "summary_zh" in patch
                else (patch["description_zh"] if "description_zh" in patch else (cur.get("summary_zh") or cur.get("description_zh", "")))
            )
            summary_en_in = (
                patch["summary_en"]
                if "summary_en" in patch
                else (patch["description_en"] if "description_en" in patch else (cur.get("summary_en") or cur.get("description_en", "")))
            )
            summary_zh = self._clean_desk_text(summary_zh_in, "summary_zh", required=is_dynamic, max_len=4000)
            summary_en = self._clean_desk_text(summary_en_in, "summary_en", required=is_dynamic, max_len=4000)
            question_zh = self._clean_desk_text(
                patch.get("question_zh", cur.get("question_zh", "")), "question_zh", required=is_dynamic, max_len=500
            )
            question_en = self._clean_desk_text(
                patch.get("question_en", cur.get("question_en", "")), "question_en", required=is_dynamic, max_len=500
            )
            formula = self._clean_desk_text(
                patch.get("formula", cur.get("formula", "")), "formula", required=is_dynamic, max_len=200
            )
            background_zh = self._clean_desk_text(
                patch.get("background_zh", cur.get("background_zh", "")), "background_zh", required=False, max_len=4000
            )
            background_en = self._clean_desk_text(
                patch.get("background_en", cur.get("background_en", "")), "background_en", required=False, max_len=4000
            )
            if "materials" in patch:
                try:
                    materials = policy.validate_desk_materials(patch.get("materials"))
                except ValueError as exc:
                    raise StoreError("invalid_materials", str(exc)) from exc
            else:
                materials = list(cur.get("materials") or [])
            if materials:
                background_zh = background_zh or summary_zh
                background_en = background_en or summary_en

            profile_touched = is_dynamic
            now = int(time.time())
            updated_preview = {
                **cur,
                "title_zh": title_zh,
                "title_en": title_en,
                "description_zh": summary_zh,
                "description_en": summary_en,
                "summary_zh": summary_zh,
                "summary_en": summary_en,
                "question_zh": question_zh,
                "question_en": question_en,
                "formula": formula,
                "background_zh": background_zh,
                "background_en": background_en,
                "materials": materials,
                "visibility": new_vis,
                "updated_at": now,
            }
            publish = None
            if new_vis != old_vis:
                if self.stage_desk_visibility is not None:
                    override_doc = (
                        policy.build_problem_doc_from_desk(updated_preview)
                        if new_vis == "public" and is_dynamic
                        else None
                    )
                    if override_doc is not None:
                        try:
                            publish = self.stage_desk_visibility(slug, new_vis, profile_override=override_doc)
                        except TypeError:
                            publish = self.stage_desk_visibility(slug, new_vis)
                    else:
                        publish = self.stage_desk_visibility(slug, new_vis)
            elif new_vis == "public" and is_dynamic and self.stage_desk_upsert is not None:
                publish = self.stage_desk_upsert(slug, policy.build_problem_doc_from_desk(updated_preview))

            with self._tx(after_commit=publish):
                self._check_desk_visibility_locked(slug, new_vis)
                self._conn.execute(
                    """
                    UPDATE desks
                    SET title_zh = ?, title_en = ?, description_zh = ?, description_en = ?,
                        visibility = ?, updated_at = ?
                    WHERE slug = ?
                    """,
                    (title_zh, title_en, summary_zh, summary_en, new_vis, now, slug),
                )
                reset_opened_count = (
                    self._reset_desk_open_tasks_opened_at_locked(slug, now)
                    if old_vis == "reserve" and new_vis == "public"
                    else 0
                )
                if profile_touched:
                    self._ensure_desk_profiles_locked()
                    self._conn.execute(
                        """
                        INSERT INTO desk_profiles(
                            slug, question_zh, question_en, formula, summary_zh, summary_en,
                            background_zh, background_en, materials_json, origin, created_by, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(slug) DO UPDATE SET
                            question_zh=excluded.question_zh,
                            question_en=excluded.question_en,
                            formula=excluded.formula,
                            summary_zh=excluded.summary_zh,
                            summary_en=excluded.summary_en,
                            background_zh=excluded.background_zh,
                            background_en=excluded.background_en,
                            materials_json=excluded.materials_json,
                            updated_at=excluded.updated_at
                        """,
                        (
                            slug,
                            question_zh,
                            question_en,
                            formula,
                            summary_zh,
                            summary_en,
                            background_zh,
                            background_en,
                            json.dumps(materials, ensure_ascii=False),
                            "dynamic" if is_dynamic else "seed",
                            cur.get("created_by") or actor_handle,
                            now,
                        ),
                    )
                audit_detail: dict[str, Any] = {
                    "old_visibility": old_vis,
                    "visibility": new_vis,
                    "fields": sorted(patch.keys()),
                    "reason": str(patch.get("reason", "")),
                }
                if reset_opened_count:
                    audit_detail["reset_opened_at_count"] = reset_opened_count
                self._audit_locked(
                    "desk.update",
                    actor_handle,
                    slug,
                    audit_detail,
                )
            return self.get_desk(slug, can_view_reserve=True, can_view_deleted=True)

    @contextmanager
    def _desk_tx(self, slug, visibility):
        # Prepare the public view before writing. Publish only after COMMIT, even
        # when delivering the activity fences subsequently needs outbox recovery.
        if slug == "goldbach" and visibility != "public":
            raise StoreError("protected_desk", "flagship desk 'goldbach' must remain public", status=409)
        with self._lock:
            publish = None
            if self.stage_desk_visibility is not None:
                current = self._conn.execute("SELECT visibility FROM desks WHERE slug=?", (slug,)).fetchone()
                if not current:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                if current[0] != visibility:
                    publish = self.stage_desk_visibility(slug, visibility)
            with self._tx(after_commit=publish):
                self._check_desk_visibility_locked(slug, visibility)
                yield

    def _check_desk_visibility_locked(self, slug, visibility):
        if self.three_db_lifecycle is None:
            return
        if not self._conn.execute("SELECT 1 FROM desks WHERE slug=? AND visibility!=?",
                                  (slug, visibility)).fetchone():
            return
        now = int(time.time())
        pending = self._conn.execute("""
            SELECT 1 FROM submissions WHERE desk=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM jobs WHERE desk=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM goldbach_leases l JOIN lifecycle_tasks t
                ON t.desk=l.desk AND t.id=l.gap AND t.task_rev=l.task_rev
                WHERE t.desk=? AND l.submitted_at IS NOT NULL AND l.finished_at IS NULL AND l.released_at IS NULL
                    AND (l.received_at IS NOT NULL OR l.checking_at IS NOT NULL
                         OR l.run_id IS NOT NULL OR l.expires_at > ?)
            LIMIT 1""", (slug, slug, slug, now)).fetchone()
        if pending:
            raise StoreError("task_in_flight", "finish or cancel in-flight submissions first", status=409)

    def upsert_desk(
        self,
        slug: str,
        title_zh: str,
        title_en: str,
        desc_zh: str = "",
        desc_en: str = "",
        *,
        visibility: str = "public",
        actor_handle: str = "system",
    ) -> dict[str, Any]:
        if not policy.DESK_SLUG_RE.fullmatch(slug):
            raise StoreError("invalid_desk", f"invalid desk slug: {slug!r}")
        if visibility not in ("public", "reserve", "deleted"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
        now = int(time.time())
        with self._desk_tx(slug, visibility):
            self._conn.execute(
                """
                INSERT INTO desks(slug, title_zh, title_en, description_zh, description_en, visibility, created_at, updated_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET title_zh=excluded.title_zh, title_en=excluded.title_en,
                    description_zh=excluded.description_zh, description_en=excluded.description_en,
                    visibility=excluded.visibility, updated_at=excluded.updated_at
                """,
                (slug, title_zh, title_en, desc_zh, desc_en, visibility, now, now),
            )
            if actor_handle != "system":
                self._audit_locked("desk.upsert", actor_handle, slug, {"visibility": visibility, "title_en": title_en})
            return dict(self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone())

    def _reset_desk_open_tasks_opened_at_locked(self, slug: str, now: int) -> int:
        """Reset opened_at on open public tasks when a reserved desk goes public."""
        cur = self._conn.execute(
            """
            UPDATE tasks
            SET opened_at = ?, updated_at = ?
            WHERE desk = ? AND visibility = 'public' AND status = 'open'
            """,
            (now, now, slug),
        )
        if self.three_db_lifecycle is not None and cur.rowcount > 0:
            # Explicit upsert keeps already-migrated PostgreSQL core schemas in sync without a DDL migration.
            self._conn.execute(
                """
                INSERT INTO goldbach_task_openings(desk, gap, opened_at)
                SELECT desk, id, opened_at FROM tasks
                WHERE desk = ? AND visibility = 'public' AND status = 'open'
                ON CONFLICT(desk, gap) DO UPDATE SET opened_at = excluded.opened_at
                """,
                (slug,),
            )
        return cur.rowcount

    def _sync_task_opening_locked(self, desk: str, task_id: str, opened_at: int) -> None:
        if self.three_db_lifecycle is not None:
            self._conn.execute(
                """
                INSERT INTO goldbach_task_openings(desk, gap, opened_at)
                VALUES(?, ?, ?)
                ON CONFLICT(desk, gap) DO UPDATE SET opened_at = excluded.opened_at
                """,
                (desk, task_id, opened_at),
            )

    def set_desk_visibility(
        self,
        slug: str,
        visibility: str,
        *,
        actor_handle: str,
        reason: str = "",
        is_admin: bool = True,
    ) -> dict[str, Any]:
        if visibility not in ("public", "reserve", "deleted"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
        if slug == "goldbach" and visibility == "deleted":
            raise StoreError("protected_desk", "flagship desk 'goldbach' cannot be deleted", status=409)
        if not is_admin and visibility == "deleted":
            raise StoreError("forbidden", "deleting a desk requires admin scope", status=403)
        with self._lock:
            if not is_admin:
                cur = self._select_desk_with_profile_locked(slug)
                if not cur:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                if cur.get("origin") != "dynamic":
                    raise StoreError("forbidden", "changing visibility of seed desks requires admin scope", status=403)
                if cur.get("visibility") == "deleted":
                    raise StoreError("desk_deleted", f"desk {slug!r} has been removed", status=409)
            with self._desk_tx(slug, visibility):
                row = self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
                if not row:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                old_vis = row["visibility"]
                now = int(time.time())
                self._conn.execute(
                    "UPDATE desks SET visibility = ?, updated_at = ? WHERE slug = ?",
                    (visibility, now, slug),
                )
                reset_opened_count = (
                    self._reset_desk_open_tasks_opened_at_locked(slug, now)
                    if old_vis == "reserve" and visibility == "public"
                    else 0
                )
                audit_detail: dict[str, Any] = {
                    "old_visibility": old_vis,
                    "visibility": visibility,
                    "reason": reason,
                }
                if reset_opened_count:
                    audit_detail["reset_opened_at_count"] = reset_opened_count
                self._audit_locked(
                    "desk.visibility",
                    actor_handle,
                    slug,
                    audit_detail,
                )
                return self._select_desk_with_profile_locked(slug) or dict(
                    self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
                )

    def delete_desk(
        self,
        slug: str,
        *,
        actor_handle: str,
        reason: str = "",
        hard: bool = False,
    ) -> dict[str, Any]:
        if slug == "goldbach":
            raise StoreError("protected_desk", "flagship desk 'goldbach' cannot be deleted", status=409)
        with self._desk_tx(slug, "deleted"):
            row = self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
            if not row:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            task_cnt = self._conn.execute("SELECT COUNT(*) FROM tasks WHERE desk = ?", (slug,)).fetchone()[0]
            route_cnt = self._conn.execute("SELECT COUNT(*) FROM routes WHERE desk = ?", (slug,)).fetchone()[0]
            # A migrated desk can have legacy cut tasks, leases or points even
            # with zero platform tasks. Its identity must survive restoration.
            if hard and self.three_db_lifecycle is None and task_cnt == 0 and route_cnt == 0:
                self._conn.execute("DELETE FROM desks WHERE slug = ?", (slug,))
                self._audit_locked("desk.delete", actor_handle, slug, {"hard": True, "reason": reason})
                return {"deleted": True, "hard": True, "slug": slug, "visibility": "deleted"}
            now = int(time.time())
            self._conn.execute("UPDATE desks SET visibility = 'deleted', updated_at = ? WHERE slug = ?", (now, slug))
            self._audit_locked(
                "desk.delete",
                actor_handle,
                slug,
                {"hard": False, "task_count": task_cnt, "route_count": route_cnt, "reason": reason},
            )
            return {
                "deleted": True,
                "hard": False,
                "slug": slug,
                "visibility": "deleted",
                "task_count": task_cnt,
            }
