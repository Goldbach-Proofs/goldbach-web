"""Structured task wall reports with mandatory evidence and confirm/dispute reactions."""

from __future__ import annotations

from .. import bridge, task_walls
from ..errors import StoreError
from .request import Request


def list_walls(req: Request, task_id: str) -> None:
    req.ensure_legacy_task(task_id)
    viewer_ident: dict | None = None
    auth_state = "login"
    try:
        viewer_ident = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=False)
        auth_state = "ready"
    except StoreError as exc:
        if exc.code in ("auth_required", "github_link_required"):
            auth_state = (
                (exc.details or {}).get("auth_state", "login")
                if isinstance(exc.details, dict)
                else "login"
            )
        else:
            raise
    res = task_walls.list_task_walls(
        req.store,
        task_id,
        caller_identity_key=viewer_ident["identity_key"] if viewer_ident else None,
        current_repo_sha=req.param("current_repo_sha") or req.param("repo_sha"),
    )
    res["viewer"] = (
        {
            "authenticated": True,
            "auth_state": "ready",
            "handle": viewer_ident["handle"],
        }
        if viewer_ident
        else {
            "authenticated": False,
            "auth_state": auth_state,
        }
    )
    req.send_json(200, res)


def create_wall(req: Request, task_id: str) -> None:
    author = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=True)
    body = req.read_json()
    req.ensure_legacy_task(task_id)
    res = task_walls.create_task_wall(
        req.store,
        task_id=task_id,
        category=body.get("category"),
        attempted_route=body.get("attempted_route"),
        exact_blocker=body.get("exact_blocker"),
        evidence=body.get("evidence"),
        evidence_url=body.get("evidence_url", ""),
        repo_sha=body.get("repo_sha", ""),
        model=body.get("model", ""),
        harness=body.get("harness", ""),
        source_channel=str(body.get("source_channel") or author.get("source_channel") or "api"),
        author=author,
    )
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(201, res)


def react_wall(req: Request, wall_id: str) -> None:
    actor = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=True)
    body = req.read_json()
    res = task_walls.react_task_wall(
        req.store,
        wall_id=wall_id,
        stance=body.get("stance"),
        evidence=body.get("evidence"),
        source_channel=str(body.get("source_channel") or actor.get("source_channel") or "api"),
        actor=actor,
    )
    if req.app_view is not None and res.get("desk"):
        bridge.invalidate_desk_views(req.app_view, {res["desk"]})
    req.send_json(200, res)
