"""Catalogue reads, task publishing and visibility."""

from __future__ import annotations

import time

from .. import _task_reads, bridge, console, scoring_tiers
from ..errors import StoreError
from .request import Request

MAX_FULL_TASK_LIST_LIMIT = 50


def list_tasks(req: Request) -> None:
    for_console = req.param("view") == "console"
    viewer = req.require_auth("publish") if for_console else req.plane._authenticate_task_reader(req.handler)
    scopes = set(viewer.get("scopes", ()))
    access = {
        "can_view_reserve": bool(scopes & {"admin", "publish"}),
        "can_view_deleted": "admin" in scopes,
    }
    can_view_reserve = access["can_view_reserve"]
    req_vis = (req.param("visibility", "public") or "public").strip().lower()
    if req_vis != "public" and not can_view_reserve:
        raise StoreError(
            "forbidden", "viewing reserve-pool tasks requires publish or admin scope", status=403
        )
    summary = req.param("summary") in ("1", "true", "yes")
    try:
        limit = int(req.param("limit", "50"))
        offset = int(req.param("offset", "0"))
    except ValueError:
        raise StoreError("invalid_query", "limit and offset must be integers", status=400)
    if not for_console and not summary and limit > MAX_FULL_TASK_LIST_LIMIT:
        req.send_json(
            426,
            {
                "error": "summary_required_for_large_page",
                "reason": "limit_gt_50_requires_summary",
                "max_full_limit": MAX_FULL_TASK_LIST_LIMIT,
                "hint": (
                    "Full-payload listing on GET /api/v1/tasks is capped at limit<=50. "
                    "Pass summary=1 for large listings (limit up to 200, ~9x smaller) "
                    "and fetch individual details via GET /api/v1/tasks/{task_id}."
                ),
            },
        )
        return
    desk = req.param("desk") or None
    status = req.param("status", "open")
    ready_only = req.param("ready_only") in ("1", "true", "yes")
    exclude_challenges = req.param("exclude_challenges") in ("1", "true", "yes")
    sort = (req.param("sort", "points_desc") or "points_desc").strip().lower()
    query = req.param("q") or req.param("query") or None
    eff_vis = req_vis if can_view_reserve else "public"
    if (
        not for_console
        and eff_vis == "public"
        and callable(getattr(type(req.store), "get_cached_public_task_list_json", None))
        and callable(getattr(type(req.plane), "_send_conditional_raw_json", None))
    ):
        point_bucket = int(time.time()) // _task_reads.POINT_STEP_SECONDS
        cache_key = (
            desk, status, ready_only, exclude_challenges, sort, summary, query,
            max(1, min(200, limit)), max(0, offset), point_bucket,
        )
        raw, etag = req.store.get_cached_public_task_list_json(
            cache_key,
            lambda: req.store.list_tasks(
                desk=desk,
                status=status,
                ready_only=ready_only,
                exclude_challenges=exclude_challenges,
                sort=sort,
                summary=summary,
                query=query,
                visibility="public",
                can_view_reserve=False,
                can_view_deleted=False,
                limit=limit,
                offset=offset,
                use_ranked_cache=True,
            ),
        )
        req.plane._send_conditional_raw_json(req.handler, raw, etag)
        return
    res = req.store.list_tasks(
        desk=desk,
        status=status,
        ready_only=ready_only,
        exclude_challenges=exclude_challenges,
        sort=sort,
        summary=summary,
        query=query,
        visibility=eff_vis,
        **access,
        limit=limit,
        offset=offset,
    )
    if for_console:
        res = console.research_list(req.store, "tasks", res, include_deleted=access["can_view_deleted"])
        req.send_json(200, res)
    else:
        req.plane._send_conditional_json(req.handler, res)


def get_task(req: Request, task_id: str) -> None:
    access = req.task_access()
    raw_bytes: bytes | None = None
    if (
        not access["can_view_reserve"]
        and not access["can_view_deleted"]
        and callable(getattr(type(req.store), "get_cached_public_task_detail", None))
    ):
        point_bucket = int(time.time()) // _task_reads.POINT_STEP_SECONDS

        def _load_public_task():
            try:
                return req.store.get_task(task_id, **access)
            except StoreError as exc:
                if exc.status == 404 and req.ensure_legacy_task(task_id):
                    return req.store.get_task(task_id, **access)
                if exc.status == 404:
                    return None
                raise

        cached_task, raw_bytes = req.store.get_cached_public_task_detail(
            task_id, point_bucket, _load_public_task
        )
        if cached_task is None:
            raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
        task_res = cached_task
    else:
        try:
            task_res = req.store.get_task(task_id, **access)
        except StoreError as exc:
            if exc.status == 404 and req.ensure_legacy_task(task_id):
                task_res = req.store.get_task(task_id, **access)
            else:
                raise
    auth_handle, auth_uid = req.optional_contributor_identity()
    preview_handle = auth_handle or req.param("handle")
    preview_uid = auth_uid if auth_handle else None
    if preview_handle and isinstance(task_res.get("points"), int):
        sp = scoring_tiers.evaluate_for_store(
            req.store,
            handle=preview_handle,
            github_uid=preview_uid,
            task_raw_points=task_res["points"],
            kind=req.param("kind", "prove") or "prove",
        )
        task_res["scoring_preview"] = sp
        if sp.get("reduced") and sp.get("warning"):
            task_res["scoring_warning"] = sp["warning"]
        req.send_json(200, task_res)
        return
    if raw_bytes is not None:
        req.handler.reply(200, raw_bytes, "application/json")
        return
    req.send_json(200, task_res)


def prepare(req: Request) -> None:
    body = req.read_json()
    task_id = str(body.get("task_id", "")).strip()
    kind = str(body.get("kind", "prove")).strip().lower()
    if not task_id:
        raise StoreError("missing_task_id", "task_id is required")
    access = req.task_access()
    try:
        prep = req.store.prepare_task_target(
            task_id,
            kind=kind,
            **access,
        )
    except StoreError as exc:
        if exc.status == 404 and req.ensure_legacy_task(task_id):
            prep = req.store.prepare_task_target(
                task_id,
                kind=kind,
                **access,
            )
        else:
            raise
    auth_handle, auth_uid = req.optional_contributor_identity()
    preview_handle = auth_handle or str(body.get("handle") or "").strip()
    preview_uid = auth_uid if auth_handle else None
    raw_pts = (prep.get("task") or {}).get("points")
    if preview_handle and isinstance(raw_pts, int):
        sp = scoring_tiers.evaluate_for_store(
            req.store,
            handle=preview_handle,
            github_uid=preview_uid,
            task_raw_points=raw_pts,
            kind=kind,
        )
        prep["scoring_preview"] = sp
        if sp.get("reduced") and sp.get("warning"):
            prep["scoring_warning"] = sp["warning"]
    req.send_json(200, prep)


def create_tasks(req: Request) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    desk = str(body.get("desk") or body.get("problem") or "goldbach").strip()
    items = body.get("tasks") if isinstance(body.get("tasks"), list) else [body]
    skip = bool(body.get("skip_lean_check")) or (req.param("skip_lean_check") in ("1", "true", "yes"))
    if skip and "admin" not in actor["scopes"]:
        raise StoreError("forbidden", "skip_lean_check requires admin scope", status=403)
    dry_run = bool(body.get("dry_run")) or (req.param("dry_run") in ("1", "true", "yes"))
    res = req.store.create_tasks(
        desk=desk,
        items=items,
        actor=actor,
        skip_lean_check=skip,
        dry_run=dry_run,
    )
    if res.get("status") == "published" and req.app_view is not None:
        pub_ids = [t["id"] for t in (res.get("tasks") or []) if isinstance(t, dict) and "id" in t]
        bridge.sync_dynamic_tasks_to_desks(
            req.app_view,
            req.store,
            task_ids=pub_ids,
            newly_created=True,
        )
    elif res.get("ci_backend") == "v4":
        req.plane.ci_v4_dispatcher.wake()
    req.send_json(201 if res.get("status") == "published" else 202, res)


def batch_visibility(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    task_ids = body.get("task_ids") if isinstance(body.get("task_ids"), list) else []
    res = req.store.set_task_visibility(
        task_ids,
        str(body.get("visibility", "")),
        actor_handle=actor["handle"],
        reason=str(body.get("reason", "")),
    )
    if req.app_view is not None and task_ids:
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=[str(t) for t in task_ids])
    req.send_json(200, res)


def move_task(req: Request, task_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.move_task(
        task_id,
        target_desk=body.get("desk") or body.get("target_desk"),
        route_id=body.get("route_id"),
        program=body.get("program"),
        visibility=body.get("visibility"),
        depends_on=body.get("depends_on"),
        points_base=body.get("points_base"),
        actor_handle=actor["handle"],
        reason=str(body.get("reason", "")),
    )
    old_desk = res.pop("_old_desk", None)
    if req.app_view is not None:
        if old_desk and old_desk != res.get("desk"):
            bridge.migrate_task_records_between_desks(req.app_view, old_desk, res["desk"], task_id)
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=[task_id])
        if old_desk and old_desk != res.get("desk"):
            bridge.remove_task_from_desk(req.app_view, old_desk, task_id, reason="moved")
    req.send_json(200, res)


def change_visibility(req: Request, task_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.set_task_visibility(
        [task_id],
        str(body.get("visibility", "")),
        actor_handle=actor["handle"],
        reason=str(body.get("reason", "")),
    )
    if req.app_view is not None:
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=[task_id])
    req.send_json(200, res)


def change_status(req: Request, task_id: str, action: str) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    res = req.store.set_task_closed(
        task_id,
        closed=(action == "close"),
        reason=str(body.get("reason", "")),
        actor_handle=actor["handle"],
        is_admin=("admin" in actor["scopes"]),
    )
    if req.app_view is not None:
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=[task_id])
    req.send_json(200, res)


def update_task(req: Request, task_id: str) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    is_admin = "admin" in actor["scopes"]
    res = req.store.update_task_metadata(task_id, body, actor_handle=actor["handle"], is_admin=is_admin)
    old_desk = res.pop("_old_desk", None)
    if req.app_view is not None:
        if old_desk and old_desk != res.get("desk"):
            bridge.migrate_task_records_between_desks(req.app_view, old_desk, res["desk"], task_id)
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=[task_id])
        if old_desk and old_desk != res.get("desk"):
            bridge.remove_task_from_desk(req.app_view, old_desk, task_id, reason="moved")
    req.send_json(200, res)


def delete_task(req: Request, task_id: str) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    res = req.store.delete_task(
        task_id,
        actor_handle=actor["handle"],
        is_admin=("admin" in actor["scopes"]),
        reason=req.deletion_reason(body),
    )
    if req.app_view is not None:
        bridge.remove_task_from_desk(req.app_view, res["desk"], task_id, reason="deleted")
    req.send_json(200, res)
