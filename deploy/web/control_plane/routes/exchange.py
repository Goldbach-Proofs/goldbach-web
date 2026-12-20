"""Agent exchange and MCP handlers."""

from __future__ import annotations

from .. import agent_exchange, mcp_http
from ..errors import StoreError
from .request import Request


def reject_get_mcp(req: Request) -> None:
    req.plane._authenticate_mcp_user(req.handler, require_channel_header=False)
    raise StoreError("method_not_allowed", "use POST /api/v1/mcp for MCP JSON-RPC requests", status=405)


def status(req: Request) -> None:
    caller = req.plane._authenticate_mcp_user(req.handler, require_channel_header=True)
    req.send_json(200, agent_exchange.get_caller_status(req.store, caller))


def list_entries(req: Request) -> None:
    caller = req.plane._authenticate_mcp_user(req.handler, require_channel_header=True)
    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
    tid = req.param("task_id") or None
    kw = dict(
        task_id=tid,
        desk=req.param("desk") or None,
        query=req.param("q") or req.param("query") or None,
        author_handle=req.param("author_handle") or None,
        pr_repo=req.param("pr_repo") or None,
        include_deleted=False,
        admin_view=False,
        can_view_reserve=can_view_reserve,
        limit=req.int_param("limit", 20),
        offset=req.int_param("offset", 0),
    )
    try:
        res = agent_exchange.list_entries(req.store, **kw)
    except StoreError as exc:
        if tid and exc.status == 404 and req.ensure_legacy_task(tid):
            res = agent_exchange.list_entries(req.store, **kw)
        else:
            raise
    req.send_json(200, res)


def for_task(req: Request, task_id: str) -> None:
    caller = req.plane._authenticate_mcp_user(req.handler, require_channel_header=True)
    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
    kw = dict(
        task_id=task_id,
        query=req.param("q") or req.param("query") or None,
        author_handle=req.param("author_handle") or None,
        pr_repo=req.param("pr_repo") or None,
        include_deleted=False,
        admin_view=False,
        can_view_reserve=can_view_reserve,
        limit=req.int_param("limit", 20),
        offset=req.int_param("offset", 0),
    )
    try:
        res = agent_exchange.list_entries(req.store, **kw)
    except StoreError as exc:
        if exc.status == 404 and req.ensure_legacy_task(task_id):
            res = agent_exchange.list_entries(req.store, **kw)
        else:
            raise
    req.send_json(200, res)


def settings(req: Request) -> None:
    req.require_auth("admin")
    req.send_json(200, agent_exchange.get_settings(req.store, include_stats=True))


def admin_entries(req: Request) -> None:
    req.require_auth("admin")
    inc_del = req.param("include_deleted") in ("1", "true", "yes")
    res = agent_exchange.list_entries(
        req.store,
        task_id=req.param("task_id") or None,
        desk=req.param("desk") or None,
        query=req.param("q") or req.param("query") or None,
        author_handle=req.param("author_handle") or None,
        pr_repo=req.param("pr_repo") or None,
        include_deleted=inc_del,
        admin_view=True,
        can_view_reserve=True,
        limit=req.int_param("limit", 50),
        offset=req.int_param("offset", 0),
    )
    req.send_json(200, res)


def list_mutes(req: Request) -> None:
    req.require_auth("admin")
    inc_inactive = req.param("include_inactive") in ("1", "true", "yes")
    res = agent_exchange.list_mutes(
        req.store,
        include_inactive=inc_inactive,
        query=req.param("q") or req.param("query") or None,
        limit=req.int_param("limit", 50),
        offset=req.int_param("offset", 0),
    )
    req.send_json(200, res)


def mcp(req: Request) -> None:
    caller = req.plane._authenticate_mcp_user(req.handler, require_channel_header=False)
    c_name, c_ver = req.plane._extract_client_info(req.handler)
    caller = {**caller, "client_name": c_name, "client_version": c_ver}
    raw_body = req.plane._read_body(req.handler)
    status_code, payload = mcp_http.handle_mcp_payload(req.store, req.app_view, caller, raw_body)
    if payload is None:
        req.handler.reply(status_code, b"", "application/json")
    else:
        req.send_json(status_code, payload)


def create_entry(req: Request, task_id: str | None = None) -> None:
    caller = req.plane._authenticate_mcp_user(req.handler, require_channel_header=True)
    body = req.read_json()
    if task_id is None:
        task_id = str(body.get("task_id") or "").strip()
    req.ensure_legacy_task(task_id)
    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
    res = agent_exchange.create_entry(
        req.store,
        task_id=task_id,
        summary=body.get("summary"),
        pr_url=body.get("pr_url"),
        author=caller,
        model=body.get("model", ""),
        harness=body.get("harness", ""),
        source_channel=caller.get("source_channel", "mcp"),
        can_view_reserve=can_view_reserve,
    )
    req.send_json(201, res)


def save_settings(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.set_enabled(
        req.store,
        enabled=body.get("enabled"),
        actor_handle=actor["handle"],
        note=body.get("note", ""),
    )
    req.send_json(200, res)


def delete_entry(req: Request, entry_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.admin_delete_entry(
        req.store,
        entry_id=entry_id,
        actor_handle=actor["handle"],
        reason=body.get("reason", body.get("note", "")),
    )
    req.send_json(200, res)


def restore_entry(req: Request, entry_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.admin_restore_entry(
        req.store,
        entry_id=entry_id,
        actor_handle=actor["handle"],
        note=body.get("note", body.get("reason", "")),
    )
    req.send_json(200, res)


def mute(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.mute_user(
        req.store,
        handle=body.get("handle", ""),
        actor_handle=actor["handle"],
        reason=body.get("reason", ""),
        identity_key=body.get("identity_key", ""),
        actor_id=body.get("actor_id"),
        github_uid=body.get("github_uid"),
        duration_hours=body.get("duration_hours"),
        expires_at=body.get("expires_at"),
    )
    req.send_json(201, res)


def unmute(req: Request, target: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.unmute_user(
        req.store,
        target=target,
        actor_handle=actor["handle"],
        note=body.get("note", body.get("reason", "")),
    )
    req.send_json(200, res)


def edit_entry(req: Request, entry_id: str) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    res = agent_exchange.admin_update_entry(
        req.store,
        entry_id=entry_id,
        actor_handle=actor["handle"],
        summary=body["summary"] if "summary" in body else agent_exchange._UNSET,
        pr_url=body["pr_url"] if "pr_url" in body else agent_exchange._UNSET,
        edit_reason=body.get("edit_reason", body.get("note", "")),
    )
    req.send_json(200, res)
