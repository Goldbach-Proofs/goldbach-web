"""Hard flag submissions, review and permissions."""

from __future__ import annotations

from .. import bridge, policy
from ..errors import StoreError
from .request import Request


def my_permission(req: Request) -> None:
    optional_mode = req.param("optional") in ("1", "true", "yes")
    try:
        ident = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=False)
    except StoreError as exc:
        if optional_mode and exc.code in ("auth_required", "github_link_required"):
            auth_state = (
                (exc.details or {}).get("auth_state", "login") if isinstance(exc.details, dict) else "login"
            )
            req.send_json(
                200,
                {
                    "authenticated": False,
                    "can_flag": False,
                    "auth_state": auth_state,
                    "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
                },
            )
            return
        raise
    req.send_json(200, req.store.get_hard_flag_permission(ident))


def list_flags(req: Request) -> None:
    viewer = req.optional_auth()
    scopes = set(viewer.get("scopes", ())) if viewer else set()
    can_review = bool(scopes & {"publish", "admin"})
    default_status = "pending_review" if can_review else "active"
    res = req.store.list_hard_flags(
        status=req.param("status", default_status),
        desk=req.param("desk") or None,
        task_id=req.param("task_id") or None,
        flagger_handle=req.param("flagger_handle") or None,
        limit=int(req.param("limit", "50")),
        offset=int(req.param("offset", "0")),
        include_review_details=can_review,
    )
    req.send_json(200, res)


def get_flag(req: Request, flag_id: str) -> None:
    req.require_auth("publish")
    req.send_json(200, req.store.get_hard_flag(int(flag_id)))


def list_permissions(req: Request) -> None:
    req.require_auth("admin")
    inc = req.param("include_restored") in ("1", "true", "yes")
    perms = req.store.list_hard_flag_permissions(
        include_restored=inc,
        limit=int(req.param("limit", "100")),
    )
    req.send_json(200, {"permissions": perms})


def create_flag(req: Request, task_id: str) -> None:
    flagger = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=True)
    body = req.read_json()
    req.ensure_legacy_task(task_id)
    res = req.store.create_hard_flag(
        task_id=task_id,
        reason_short=body.get("reason_short", body.get("reason")),
        model=body.get("model"),
        evidence=body.get("evidence", ""),
        harness=str(body.get("harness") or ""),
        source_channel=str(body.get("source_channel") or flagger.get("source_channel") or "api"),
        flagger=flagger,
    )
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(201, res)


def review_flag(req: Request, flag_id: str) -> None:
    reviewer = req.require_auth("publish")
    body = req.read_json()
    res = req.store.review_hard_flag(
        int(flag_id),
        decision=str(body.get("decision") or ""),
        review_note=body.get("review_note", body.get("note", "")),
        reviewer=reviewer,
    )
    credit_legacy = bool(res.pop("_credit_legacy_desk", False))
    adj = res.pop("_point_adjustment", None)
    if credit_legacy and adj is not None and req.app_view is not None:
        adj["flag_id"] = int(flag_id)
        adj_id = bridge.sync_hard_flag_points_to_desk(req.app_view, req.store, adj)
        if adj_id is not None and isinstance(res.get("flag"), dict):
            res["flag"]["point_adjustment_id"] = adj_id
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(200, res)


def restore_permission(req: Request, target: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = req.store.restore_hard_flag_permission(
        target,
        note=str(body.get("note") or body.get("reason") or ""),
        admin_handle=actor["handle"],
    )
    req.send_json(200, res)
