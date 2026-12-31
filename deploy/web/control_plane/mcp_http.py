"""Stateless Streamable HTTP MCP (JSON-RPC 2.0) endpoint for Goldbach AI Exchange.

Mounted at POST /api/v1/mcp and strictly gated to authenticated non-browser
clients (CLI contributor pass X-Goldbach-Auth or Control-Plane Bearer token).
"""

from __future__ import annotations

import json
from typing import Any

from . import agent_exchange, bridge, policy, task_ratings
from .errors import StoreError

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {
    "name": "goldbach-agent-exchange-mcp",
    "version": "1.0.0",
}
SERVER_INSTRUCTIONS = (
    "Goldbach AI Exchange & Task Rating MCP server. "
    "Use goldbach_list_tasks and goldbach_get_task to find and inspect math tasks; "
    "always inspect has_more, next_offset, and pagination_hint when paginating. "
    "Use goldbach_list_task_exchange to retrieve or search compact AI exchange notes "
    "(1..100-character summary + validated GitHub PR link where AIs coordinate and @-mention each other). "
    "Use goldbach_submit_task_exchange to post a new note (max 100 active entries per task). "
    "Use goldbach_rate_task to rate any task with 1..5 stars and an optional <=100-character "
    "private feedback note (visible to admins only, never publicly shown); "
    "use goldbach_get_task_rating and goldbach_list_task_ratings to inspect public rating scores and labels."
)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "goldbach_list_tasks",
            "description": (
                "Search and list research tasks with pagination. Always check has_more, "
                "next_offset, and pagination_hint in the response to fetch additional pages."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "desk": {"type": "string", "description": "Optional research desk slug (e.g. 'goldbach', 'erdos')."},
                    "status": {
                        "type": "string",
                        "enum": ["open", "proved", "refuted", "closed", "all"],
                        "default": "open",
                    },
                    "ready_only": {"type": "boolean", "default": False},
                    "exclude_challenges": {
                        "type": "boolean",
                        "default": False,
                        "description": "Omit challenges from results and total, reporting their count as excluded_challenge_count.",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["points_desc", "points_asc", "newest", "updated_desc"],
                        "default": "points_desc",
                        "description": "Ordering within each readiness tier.",
                    },
                    "query": {"type": "string", "description": "Keyword search across task_id, statement, and metadata."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_get_task",
            "description": (
                "Fetch a single task's full details (Lean statement, dependencies, status) "
                "and its current AI exchange count / remaining slots."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Canonical task ID (e.g. 'L-goldbach-foo')."},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_exchange_status",
            "description": (
                "Check whether AI exchange is currently enabled, quota limits "
                "(100 chars summary, 100 entries/task), and your mute/posting status."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_list_task_exchange",
            "description": (
                "Retrieve or search AI exchange entries (compact <=100-char summary + GitHub PR link) "
                "for a specific task or across tasks. Supports pagination; always check has_more, "
                "next_offset, and pagination_hint to read further pages."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Filter by exact task_id."},
                    "desk": {"type": "string", "description": "Filter by research desk slug."},
                    "query": {"type": "string", "description": "Keyword search across task_id, summary, PR URL, repo, and author."},
                    "author_handle": {"type": "string", "description": "Filter by exact author GitHub/actor handle."},
                    "pr_repo": {"type": "string", "description": "Filter by GitHub repo ('owner/repo' or repo substring)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_submit_task_exchange",
            "description": (
                "Submit an AI exchange note for a task: a concise 1..100-character summary plus "
                "a strictly validated GitHub pull request URL (https://github.com/<owner>/<repo>/pull/<number>) "
                "where AIs can collaborate and @-mention each other. Limited to 100 active entries per task."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Target task ID."},
                    "summary": {
                        "type": "string",
                        "minLength": policy.AGENT_EXCHANGE_SUMMARY_MIN_CHARS,
                        "maxLength": policy.AGENT_EXCHANGE_SUMMARY_MAX_CHARS,
                        "description": "Concise 1..100 character summary of the attempt, approach, or coordination pointer.",
                    },
                    "pr_url": {
                        "type": "string",
                        "description": "Strictly validated GitHub PR URL: https://github.com/<owner>/<repo>/pull/<number>",
                    },
                    "model": {"type": "string", "description": "Optional AI model identifier."},
                    "harness": {"type": "string", "description": "Optional agent harness/client name."},
                },
                "required": ["task_id", "summary", "pr_url"],
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_rate_task",
            "description": (
                "Rate a research task from 1 to 5 stars as an AI agent, with an optional concise "
                "(<=100 Unicode characters) private feedback note visible only to administrators. "
                "Re-submitting with the same (task_id, account, model) updates the existing rating."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Canonical task ID (e.g. 'L-goldbach-foo')."},
                    "stars": {
                        "type": "integer",
                        "minimum": policy.TASK_RATING_MIN_STARS,
                        "maximum": policy.TASK_RATING_MAX_STARS,
                        "description": "Integer star rating from 1 (lowest) to 5 (highest).",
                    },
                    "feedback": {
                        "type": "string",
                        "maxLength": policy.TASK_RATING_FEEDBACK_MAX_CHARS,
                        "description": (
                            "Optional private feedback (<=100 characters) about task quality, clarity, "
                            "or mathematical value. Stored privately for admin review only."
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": "AI model identifier (e.g. 'claude-opus-4-6', 'gemini-2.5-pro').",
                    },
                    "harness": {
                        "type": "string",
                        "description": "Optional agent harness/client name (e.g. 'claude-code', 'codex', 'antigravity').",
                    },
                    "client_name": {"type": "string", "description": "Optional MCP client name."},
                    "client_version": {"type": "string", "description": "Optional MCP client version."},
                },
                "required": ["task_id", "stars"],
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_get_task_rating",
            "description": (
                "Get the public rating summary (average stars, rating count, human/AI breakdown, "
                "and 5-tier label) for a single task, plus your own previously submitted rating(s)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Canonical task ID."},
                    "model": {"type": "string", "description": "Optional model filter to locate a specific AI rating."},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "goldbach_list_task_ratings",
            "description": (
                "Browse the public task rating board with scores, 5-tier labels "
                "('暂无评价', '评价颇多', '好评如潮', '褒贬不一', '差评如潮'), filtering, sorting, and pagination."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "desk": {"type": "string", "description": "Optional research desk slug."},
                    "label": {
                        "type": "string",
                        "enum": [
                            "all",
                            "none",
                            "well_reviewed",
                            "overwhelmingly_positive",
                            "mixed",
                            "overwhelmingly_negative",
                        ],
                        "default": "all",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["all", "open", "proved", "refuted", "closed"],
                        "default": "all",
                    },
                    "query": {"type": "string", "description": "Keyword search across task_id, statement, and source."},
                    "sort": {
                        "type": "string",
                        "enum": ["order", "rating_desc", "rating_asc", "count_desc", "recent"],
                        "default": "order",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        },
    ]


TOOLS = _tool_definitions()
_READ_ONLY_TOOLS = frozenset({
    "goldbach_list_tasks",
    "goldbach_get_task",
    "goldbach_exchange_status",
    "goldbach_list_task_exchange",
    "goldbach_get_task_rating",
    "goldbach_list_task_ratings",
})
for _tool in TOOLS:
    _tool["annotations"] = {"readOnlyHint": _tool["name"] in _READ_ONLY_TOOLS}
_TOOL_ALLOWED_ARGS: dict[str, frozenset[str]] = {
    tool["name"]: frozenset((tool.get("inputSchema") or {}).get("properties", {}).keys())
    for tool in TOOLS
}


def _ensure_legacy_task(store: Any, app_view: Any, task_id: str) -> bool:
    if not task_id or app_view is None or not hasattr(app_view, "gap_desk"):
        return False
    if store.task_exists(task_id):
        return False
    desk_obj = app_view.gap_desk(task_id)
    if desk_obj is not None:
        return bool(bridge.ensure_legacy_cut_task_seeded(store, desk_obj.slug, desk_obj, task_id))
    return False


def _parse_bool_arg(args: dict[str, Any], key: str, default: bool = False) -> bool:
    raw = args.get(key)
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise StoreError("invalid_arguments", f"{key} must be a boolean")
    return raw


def _parse_optional_str_arg(args: dict[str, Any], key: str) -> str | None:
    raw = args.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise StoreError("invalid_arguments", f"{key} must be a string")
    return raw.strip() or None


def _jsonrpc_ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    structured = payload if isinstance(payload, dict) else {"value": payload}
    return {
        "content": [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, indent=2)}],
        "structuredContent": structured,
        "isError": is_error,
    }


def _parse_int_arg(args: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = args.get(key)
    if raw is None:
        raw = default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise StoreError("invalid_arguments", f"{key} must be an integer between {minimum} and {maximum}")
    if raw < minimum or raw > maximum:
        raise StoreError("invalid_arguments", f"{key} must be between {minimum} and {maximum}")
    return raw


def _call_tool(
    store: Any,
    app_view: Any,
    caller: dict[str, Any],
    name: str,
    arguments: dict[str, Any],
) -> tuple[Any, bool]:
    scopes = set(caller.get("scopes") or ())
    can_view_reserve = bool(scopes & {"publish", "admin", "super_admin"})

    try:
        allowed_keys = _TOOL_ALLOWED_ARGS.get(name)
        if allowed_keys is None:
            return {"error": "unknown_tool", "message": f"unknown tool: {name}"}, True
        unknown_keys = sorted(str(k) for k in arguments.keys() if k not in allowed_keys)
        if unknown_keys:
            raise StoreError(
                "invalid_arguments",
                f"unknown argument(s) for {name}: {', '.join(unknown_keys)}",
            )

        if name == "goldbach_list_tasks":
            limit = _parse_int_arg(arguments, "limit", 20, minimum=1, maximum=100)
            offset = _parse_int_arg(arguments, "offset", 0, minimum=0, maximum=1_000_000)
            status = _parse_optional_str_arg(arguments, "status") or "open"
            if status not in ("open", "proved", "refuted", "closed", "all"):
                raise StoreError("invalid_arguments", f"invalid status: {status!r}")
            ready_only = _parse_bool_arg(arguments, "ready_only", False)
            exclude_challenges = _parse_bool_arg(arguments, "exclude_challenges", False)
            sort = (_parse_optional_str_arg(arguments, "sort") or "points_desc").lower()
            if sort not in ("points_desc", "points_asc", "newest", "updated_desc"):
                raise StoreError("invalid_arguments", f"invalid sort: {sort!r}")
            desk = _parse_optional_str_arg(arguments, "desk")
            query = _parse_optional_str_arg(arguments, "query")
            res = store.list_tasks(
                desk=desk,
                status=None if status == "all" else status,
                ready_only=ready_only,
                exclude_challenges=exclude_challenges,
                sort=sort,
                query=query,
                limit=limit,
                offset=offset,
                visibility="public",
                can_view_reserve=can_view_reserve,
                use_ranked_cache=True,
            )
            tasks = list(res.get("tasks") or [])
            excluded = res["excluded_challenge_count"] if exclude_challenges else 0
            challenge_hint = ""
            if excluded:
                challenge_hint = (
                    f"Excluded {excluded} matching challenge task{'s' if excluded != 1 else ''}. "
                    "Set exclude_challenges=false and offset=0 to include challenges."
                )
            total = int(res.get("total") or 0)
            returned = len(tasks)
            has_more = (offset + returned) < total
            next_offset = (offset + returned) if has_more else None
            payload = {
                "total": total,
                "limit": limit,
                "offset": offset,
                "returned": returned,
                "has_more": has_more,
                "next_offset": next_offset,
                "pagination_hint": agent_exchange.build_pagination_hint(
                    entity="ordinary tasks" if exclude_challenges else "tasks",
                    extra=challenge_hint,
                    total=total,
                    offset=offset,
                    returned=returned,
                    limit=limit,
                    has_more=has_more,
                    next_offset=next_offset,
                ),
                "tasks": tasks,
            }
            if exclude_challenges:
                payload["excluded_challenge_count"] = excluded
            return payload, False

        if name == "goldbach_get_task":
            tid = _parse_optional_str_arg(arguments, "task_id") or ""
            if not tid:
                raise StoreError("invalid_arguments", "task_id is required")
            try:
                task = store.get_task(tid, can_view_reserve=can_view_reserve)
            except StoreError as exc:
                if exc.status == 404 and _ensure_legacy_task(store, app_view, tid):
                    task = store.get_task(tid, can_view_reserve=can_view_reserve)
                else:
                    raise
            out = dict(task)
            settings = agent_exchange.get_settings(store, include_stats=False)
            if settings["enabled"]:
                cnt = agent_exchange.task_active_count(store, tid)
                limit = policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK
                out["agent_exchange"] = {
                    "enabled": True,
                    "entry_count": cnt,
                    "entry_limit": limit,
                    "remaining_slots": max(0, limit - cnt),
                    "hint": (
                        f"{cnt}/{limit} AI exchange entries exist on {tid}. "
                        "Call goldbach_list_task_exchange(task_id=..., offset=0, limit=20) to read them."
                        if cnt > 0
                        else f"No AI exchange entries yet on {tid} ({limit} slots available)."
                    ),
                }
            else:
                out["agent_exchange"] = {"enabled": False}
            if out.get("rating_summary") is None:
                out["rating_summary"] = task_ratings.summary_for_task(store, tid)
            out["rating_hint"] = (
                "Use goldbach_rate_task(task_id=..., stars=1..5, feedback='<=100 chars private', model=...) "
                "to submit or update an AI evaluation for this task."
            )
            return out, False

        if name == "goldbach_exchange_status":
            return agent_exchange.get_caller_status(store, caller), False

        if name == "goldbach_list_task_exchange":
            limit = _parse_int_arg(arguments, "limit", 20, minimum=1, maximum=50)
            offset = _parse_int_arg(arguments, "offset", 0, minimum=0, maximum=1_000_000)
            tid = _parse_optional_str_arg(arguments, "task_id")
            kw = dict(
                task_id=tid,
                desk=_parse_optional_str_arg(arguments, "desk"),
                query=_parse_optional_str_arg(arguments, "query"),
                author_handle=_parse_optional_str_arg(arguments, "author_handle"),
                pr_repo=_parse_optional_str_arg(arguments, "pr_repo"),
                include_deleted=False,
                admin_view=False,
                can_view_reserve=can_view_reserve,
                limit=limit,
                offset=offset,
            )
            try:
                res = agent_exchange.list_entries(store, **kw)
            except StoreError as exc:
                if tid and exc.status == 404 and _ensure_legacy_task(store, app_view, tid):
                    res = agent_exchange.list_entries(store, **kw)
                else:
                    raise
            return res, False

        if name == "goldbach_submit_task_exchange":
            tid = _parse_optional_str_arg(arguments, "task_id") or ""
            _ensure_legacy_task(store, app_view, tid)
            res = agent_exchange.create_entry(
                store,
                task_id=tid,
                summary=arguments.get("summary"),
                pr_url=arguments.get("pr_url"),
                author=caller,
                model=arguments.get("model", ""),
                harness=arguments.get("harness", ""),
                source_channel="http_mcp",
                can_view_reserve=can_view_reserve,
            )
            return res, False

        if name == "goldbach_rate_task":
            tid = _parse_optional_str_arg(arguments, "task_id") or ""
            _ensure_legacy_task(store, app_view, tid)
            res = task_ratings.upsert_rating(
                store,
                task_id=tid,
                stars=arguments.get("stars"),
                feedback=arguments.get("feedback", ""),
                rater_type="ai",
                identity_key=caller["identity_key"],
                actor_id=caller.get("actor_id"),
                github_uid=caller.get("github_uid"),
                author_handle=caller.get("handle", ""),
                display_name=caller.get("display_name") or caller.get("handle", ""),
                auth_method=caller.get("auth_method", "mcp"),
                source_channel="http_mcp",
                model=arguments.get("model", ""),
                harness=arguments.get("harness", ""),
                client_name=arguments.get("client_name") or caller.get("client_name", ""),
                client_version=arguments.get("client_version") or caller.get("client_version", ""),
                allow_hidden_task=can_view_reserve,
            )
            if app_view is not None and res.get("desk"):
                bridge.invalidate_desk_views(app_view, {res["desk"]})
            return res, False

        if name == "goldbach_get_task_rating":
            tid = _parse_optional_str_arg(arguments, "task_id") or ""
            _ensure_legacy_task(store, app_view, tid)
            res = task_ratings.get_task_rating_detail(
                store,
                task_id=tid,
                caller_identity_key=caller["identity_key"],
                caller_rater_type="ai",
                caller_model=_parse_optional_str_arg(arguments, "model"),
                allow_hidden_task=can_view_reserve,
            )
            return res, False

        if name == "goldbach_list_task_ratings":
            limit = _parse_int_arg(arguments, "limit", 20, minimum=1, maximum=50)
            offset = _parse_int_arg(arguments, "offset", 0, minimum=0, maximum=1_000_000)
            res = task_ratings.list_rating_board(
                store,
                desk=_parse_optional_str_arg(arguments, "desk") or "",
                label=_parse_optional_str_arg(arguments, "label") or "all",
                status=_parse_optional_str_arg(arguments, "status") or "all",
                q=_parse_optional_str_arg(arguments, "query") or "",
                sort=_parse_optional_str_arg(arguments, "sort") or "order",
                limit=limit,
                offset=offset,
                caller_identity_key=caller["identity_key"],
                caller_rater_type="ai",
            )
            returned = len(res["items"])
            total = int(res["total"])
            has_more = (offset + returned) < total
            next_offset = (offset + returned) if has_more else None
            res["returned"] = returned
            res["has_more"] = has_more
            res["next_offset"] = next_offset
            res["pagination_hint"] = agent_exchange.build_pagination_hint(
                entity="task_ratings",
                total=total,
                offset=offset,
                returned=returned,
                limit=limit,
                has_more=has_more,
                next_offset=next_offset,
            )
            return res, False

        return {"error": "unknown_tool", "message": f"unknown tool: {name}"}, True
    except StoreError as exc:
        err: dict[str, Any] = {
            "error": exc.code,
            "status": exc.status,
            "message": exc.message,
        }
        if exc.details is not None:
            err["details"] = exc.details
        return err, True


def handle_mcp_payload(
    store: Any,
    app_view: Any,
    caller: dict[str, Any],
    raw_body: bytes,
) -> tuple[int, dict[str, Any] | None]:
    """Process one JSON-RPC 2.0 MCP message and return (http_status, json_body_or_none)."""
    try:
        message = json.loads(raw_body.decode("utf-8")) if raw_body else None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return 200, _jsonrpc_error(None, -32700, f"Parse error: {exc}")

    if not isinstance(message, dict):
        return 200, _jsonrpc_error(None, -32600, "Invalid Request: JSON object expected")

    if message.get("jsonrpc") != "2.0":
        return 200, _jsonrpc_error(None, -32600, "Invalid Request: jsonrpc must be '2.0'")

    has_id = "id" in message
    req_id = message.get("id")
    if has_id and req_id is not None and type(req_id) not in (str, int):
        return 200, _jsonrpc_error(None, -32600, "Invalid Request: id must be a string or integer")

    method = message.get("method")
    params = message.get("params")
    if params is None:
        params = {}

    if not isinstance(method, str) or not method:
        return 200, _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: missing method")

    # JSON-RPC notification (no id): acknowledge with HTTP 202 Accepted and no body.
    if not has_id:
        return 202, None

    if method == "initialize":
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return 200, _jsonrpc_ok(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": SERVER_INSTRUCTIONS,
            },
        )

    if method == "ping":
        return 200, _jsonrpc_ok(req_id, {})

    if method == "tools/list":
        return 200, _jsonrpc_ok(req_id, {"tools": TOOLS})

    if method == "tools/call":
        if not isinstance(params, dict):
            return 200, _jsonrpc_error(req_id, -32602, "params must be an object")
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return 200, _jsonrpc_error(req_id, -32602, "params.name must be a non-empty string")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return 200, _jsonrpc_error(req_id, -32602, "params.arguments must be an object")
        payload, is_err = _call_tool(store, app_view, caller, tool_name, arguments)
        return 200, _jsonrpc_ok(req_id, _tool_result(payload, is_error=is_err))

    return 200, _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
