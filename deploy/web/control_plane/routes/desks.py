"""Desk profiles and research routes."""

from __future__ import annotations

from .. import bridge, console
from ..errors import StoreError
from .request import Request


def list_desks(req: Request) -> None:
    viewer = req.optional_auth()
    scopes = set(viewer.get("scopes", ())) if viewer else set()
    is_admin = "admin" in scopes
    can_view_reserve = is_admin or ("publish" in scopes)
    vis = (req.param("visibility") or "").strip().lower() or None
    inc = req.param("include_hidden") in ("1", "true", "yes")
    is_public_only = False
    if is_admin:
        is_public_only = (not inc) and vis in (None, "public")
    elif can_view_reserve:
        if vis == "deleted":
            raise StoreError("forbidden", "viewing deleted desks requires admin scope", status=403)
        is_public_only = (not inc) and vis not in ("reserve", "all")
    else:
        is_public_only = True

    if (
        is_public_only
        and callable(getattr(type(req.store), "get_cached_public_desks_json", None))
        and callable(getattr(type(req.plane), "_send_conditional_raw_json", None))
    ):
        raw, etag = req.store.get_cached_public_desks_json(
            lambda: {"desks": req.store.list_desks(include_hidden=False, visibility="public")}
        )
        req.plane._send_conditional_raw_json(req.handler, raw, etag)
        return

    if is_admin:
        desks_list = req.store.list_desks(include_hidden=inc, visibility=vis)
    elif can_view_reserve:
        if vis == "reserve":
            desks_list = req.store.list_desks(include_hidden=True, visibility="reserve")
        elif inc or vis == "all":
            desks_list = [
                d for d in req.store.list_desks(include_hidden=True) if d.get("visibility") != "deleted"
            ]
        else:
            desks_list = req.store.list_desks(include_hidden=False, visibility="public")
    else:
        desks_list = req.store.list_desks(include_hidden=False, visibility="public")
    req.send_json(200, {"desks": desks_list})


def get_desk(req: Request, slug: str) -> None:
    req.send_json(200, req.store.get_desk(slug, **req.task_access()))


def list_routes(req: Request) -> None:
    for_console = req.param("view") == "console"
    access = req.task_access(for_console=for_console)
    can_see_non_approved = access["can_view_reserve"]
    req_status = (req.param("status", "approved") or "approved").strip().lower()
    if req_status != "approved" and not can_see_non_approved:
        raise StoreError(
            "forbidden", "viewing non-approved routes requires publish or admin scope", status=403
        )
    routes = req.store.list_routes(
        desk=req.param("desk") or None,
        status=req_status,
        include_all=can_see_non_approved and req_status != "approved",
    )
    res = {"routes": routes}
    if for_console:
        res = console.research_list(req.store, "routes", res, include_deleted=access["can_view_deleted"])
    req.send_json(200, res)


def save_route(req: Request) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    is_admin = "admin" in actor["scopes"]
    desk_slug = str(body.get("desk", "goldbach")).strip()
    res = req.store.upsert_route(
        desk=desk_slug,
        route_id=str(body.get("id", "")).strip(),
        title_zh=str(body.get("title_zh", "")),
        title_en=str(body.get("title_en", "")),
        description_zh=str(body.get("description_zh", "")),
        description_en=str(body.get("description_en", "")),
        feeds=body.get("feeds") or [],
        actor_handle=actor["handle"],
        is_admin=is_admin,
    )
    if req.app_view is not None:
        bridge.invalidate_desk_views(req.app_view, {desk_slug})
    req.send_json(201 if res.get("status") == "approved" else 202, res)


def review_route(req: Request, slug: str, route_id: str, decision: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.review_route(
        slug,
        route_id,
        approve=(decision == "approve"),
        actor_handle=actor["handle"],
        note=str(body.get("note", "")),
    )
    if req.app_view is not None:
        bridge.invalidate_desk_views(req.app_view, {slug})
    req.send_json(200, res)


def create_desk(req: Request) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    dry_run = bool(body.get("dry_run")) or (req.param("dry_run") in ("1", "true", "yes"))
    res = req.store.create_desk(
        body,
        actor_handle=actor["handle"],
        is_admin=("admin" in actor["scopes"]),
        dry_run=dry_run,
    )
    if not dry_run and req.app_view is not None and res.get("visibility") == "public":
        bridge.invalidate_desk_views(req.app_view, {res["slug"]})
    req.send_json(200 if dry_run else 201, res)


def change_visibility(req: Request, slug: str) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    res = req.store.set_desk_visibility(
        slug,
        str(body.get("visibility", "")).strip().lower(),
        actor_handle=actor["handle"],
        reason=str(body.get("reason", "")),
        is_admin=("admin" in actor["scopes"]),
    )
    if req.app_view is not None:
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=None)
        bridge.invalidate_desk_views(req.app_view, {slug})
    req.send_json(200, res)


def update_desk(req: Request, slug: str) -> None:
    actor = req.require_auth("publish")
    body = req.read_json()
    prev = (
        req.store.get_desk(slug, can_view_reserve=True, can_view_deleted=True)
        if req.app_view is not None
        else None
    )
    prev_vis = prev.get("visibility") if prev else None
    res = req.store.update_desk(
        slug,
        body,
        actor_handle=actor["handle"],
        is_admin=("admin" in actor["scopes"]),
    )
    if req.app_view is not None and (
        res.get("visibility") != prev_vis or ("visibility" in body and body["visibility"] is not None)
    ):
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=None)
        bridge.invalidate_desk_views(req.app_view, {slug})
    req.send_json(200, res)


def delete_route(req: Request, slug: str, route_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.delete_route(
        slug,
        route_id,
        actor_handle=actor["handle"],
        reason=req.deletion_reason(body),
    )
    if req.app_view is not None:
        task_route = getattr(req.app_view, "TASK_ROUTE", None)
        gap_desks = getattr(req.app_view, "GAP_DESKS", None) or {}
        if isinstance(task_route, dict):
            for tid, rid in list(task_route.items()):
                if rid == route_id and gap_desks.get(tid, slug) == slug:
                    task_route.pop(tid, None)
        if res.get("reassigned_tasks"):
            bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=None)
        bridge.invalidate_desk_views(req.app_view, {slug})
    req.send_json(200, res)


def delete_desk(req: Request, slug: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.delete_desk(
        slug,
        actor_handle=actor["handle"],
        reason=req.deletion_reason(body),
        hard=bool(body.get("hard")) or (req.method == "DELETE" and req.param("hard") in ("1", "true", "yes")),
    )
    if req.app_view is not None:
        bridge.sync_dynamic_tasks_to_desks(req.app_view, req.store, task_ids=None)
        bridge.invalidate_desk_views(req.app_view, {slug})
    req.send_json(200, res)
