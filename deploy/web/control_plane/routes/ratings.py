"""Task ratings and scoring tier settings."""

from __future__ import annotations

from .. import bridge, scoring_tiers, task_ratings
from ..errors import StoreError
from .request import Request


def scoring(req: Request) -> None:
    req.send_json(200, scoring_tiers.get_settings(req.store, include_admin_meta=False))


def admin_scoring(req: Request) -> None:
    req.require_auth("admin")
    req.send_json(200, scoring_tiers.get_settings(req.store, include_admin_meta=True))


def board(req: Request) -> None:
    viewer_ident, auth_state = req.plane._optional_rating_user(req.handler)
    res = task_ratings.list_rating_board(
        req.store,
        desk=req.param("desk"),
        label=req.param("label", "all"),
        status=req.param("status", "all"),
        rarity=req.param("rarity", "all"),
        q=req.param("q") or req.param("query"),
        sort=req.param("sort", "order"),
        limit=req.int_param("limit", 24),
        offset=req.int_param("offset", 0),
        caller_identity_key=viewer_ident["identity_key"] if viewer_ident else None,
        caller_rater_type=viewer_ident["default_rater_type"] if viewer_ident else "human",
    )
    res["viewer"] = (
        {
            "authenticated": True,
            "auth_state": "ready",
            "display_name": viewer_ident["display_name"],
            "author_handle": viewer_ident["handle"],
            "rater_type": viewer_ident["default_rater_type"],
            "auth_method": viewer_ident["auth_method"],
        }
        if viewer_ident
        else {
            "authenticated": False,
            "auth_state": auth_state,
        }
    )
    req.send_json(200, res)


def get_rating(req: Request, task_id: str) -> None:
    req.ensure_legacy_task(task_id)
    optional = req.param("optional") in ("1", "true", "yes")
    if optional:
        viewer_ident, auth_state = req.plane._optional_rating_user(req.handler)
    else:
        viewer_ident, auth_state = (
            req.plane._authenticate_rating_user(req.handler, require_csrf=False),
            "ready",
        )
    can_view_reserve = bool(
        viewer_ident and (set(viewer_ident.get("scopes") or ()) & {"publish", "admin", "super_admin"})
    )
    res = task_ratings.get_task_rating_detail(
        req.store,
        task_id=task_id,
        caller_identity_key=viewer_ident["identity_key"] if viewer_ident else None,
        caller_rater_type=viewer_ident["default_rater_type"] if viewer_ident else None,
        caller_model=req.param("model") or None,
        allow_hidden_task=can_view_reserve,
    )
    res["authenticated"] = viewer_ident is not None
    res["auth_state"] = auth_state
    if viewer_ident is not None:
        res["viewer"] = {
            "display_name": viewer_ident["display_name"],
            "author_handle": viewer_ident["handle"],
            "rater_type": viewer_ident["default_rater_type"],
            "auth_method": viewer_ident["auth_method"],
        }
    req.send_json(200, res)


def list_ratings(req: Request) -> None:
    req.require_auth("admin")
    inc_del = req.param("include_deleted") in ("1", "true", "yes")
    raw_stars = req.param("stars")
    stars_filter = req.int_param("stars", 0) if raw_stars != "" else None
    res = task_ratings.list_admin_ratings(
        req.store,
        desk=req.param("desk"),
        task_id=req.param("task_id"),
        rater_type=req.param("rater_type"),
        source_channel=req.param("source_channel"),
        stars=stars_filter,
        q=req.param("q") or req.param("query"),
        include_deleted=inc_del,
        limit=req.int_param("limit", 50),
        offset=req.int_param("offset", 0),
    )
    req.send_json(200, res)


def settings(req: Request) -> None:
    req.require_auth("admin")
    req.send_json(200, task_ratings.get_label_settings(req.store, include_admin_meta=True))


def rate_task(req: Request, task_id: str) -> None:
    caller = req.plane._authenticate_rating_user(req.handler, require_csrf=True)
    body = req.read_json()
    req.ensure_legacy_task(task_id)
    if caller["source_channel"] == "web":
        rater_type = "human"
        source_channel = "web"
    else:
        req_type = str(body.get("rater_type") or caller["default_rater_type"]).strip().lower()
        rater_type = req_type
        req_channel = str(body.get("source_channel") or caller["source_channel"]).strip().lower()
        source_channel = (
            req_channel if req_channel in ("cli", "mcp", "http_mcp", "api") else caller["source_channel"]
        )
    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
    res = task_ratings.upsert_rating(
        req.store,
        task_id=task_id,
        stars=body.get("stars"),
        feedback=body.get("feedback", ""),
        tags=body.get("tags"),
        rater_type=rater_type,
        identity_key=caller["identity_key"],
        actor_id=caller.get("actor_id"),
        zhihu_uid=caller.get("zhihu_uid", ""),
        github_uid=caller.get("github_uid"),
        author_handle=caller.get("handle", ""),
        display_name=caller.get("display_name") or caller.get("handle", ""),
        auth_method=caller.get("auth_method", ""),
        source_channel=source_channel,
        model=body.get("model", ""),
        harness=body.get("harness", ""),
        client_name=body.get("client_name") or caller.get("client_name", ""),
        client_version=body.get("client_version") or caller.get("client_version", ""),
        allow_hidden_task=can_view_reserve,
    )
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(201 if res["action"] == "created" else 200, res)


def save_settings(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = task_ratings.save_label_settings(
        req.store,
        payload=body,
        actor_handle=actor["handle"],
        note=body.get("note", ""),
    )
    if req.app_view is not None:
        desks_map = getattr(req.app_view, "DESKS", None) or {}
        if desks_map:
            bridge.invalidate_desk_views(req.app_view, set(desks_map.keys()))
    req.send_json(200, res)


def save_scoring(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = scoring_tiers.save_settings(
        req.store,
        payload=body,
        actor_handle=actor["handle"],
        note=body.get("note", ""),
    )
    req.send_json(200, res)


def preview_scoring(req: Request) -> None:
    req.require_auth("admin")
    body = req.read_json()
    if isinstance(body.get("config"), dict):
        try:
            cfg = scoring_tiers.validate_config(body["config"])
        except ValueError as exc:
            raise StoreError("invalid_scoring_tiers", str(exc)) from exc
    else:
        cfg = scoring_tiers.get_settings(req.store, include_admin_meta=False)
    raw_u_pts = body.get("user_points", 0)
    raw_t_pts = body.get("task_raw_points", 0)
    if (
        isinstance(raw_u_pts, bool)
        or isinstance(raw_t_pts, bool)
        or isinstance(raw_u_pts, float)
        or isinstance(raw_t_pts, float)
    ):
        raise StoreError("invalid_preview_input", "user_points and task_raw_points must be non-negative integers")
    try:
        u_pts = int(raw_u_pts)
        t_pts = int(raw_t_pts)
    except (TypeError, ValueError) as exc:
        raise StoreError("invalid_preview_input", "user_points and task_raw_points must be non-negative integers") from exc
    if u_pts < 0 or t_pts < 0:
        raise StoreError("invalid_preview_input", "user_points and task_raw_points must be non-negative integers")
    kind = str(body.get("kind", "prove") or "prove").strip().lower()
    req.send_json(
        200,
        scoring_tiers.evaluate(cfg, user_points=u_pts, task_raw_points=t_pts, kind=kind),
    )


def delete_rating(req: Request, rating_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = task_ratings.delete_admin_rating(
        req.store,
        rating_id=rating_id,
        actor_handle=actor["handle"],
        reason=body.get("reason") or req.param("reason"),
    )
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(200, res)
