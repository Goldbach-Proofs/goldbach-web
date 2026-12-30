"""Method and path dispatch for the v1 API and CLI downloads.

Static paths are looked up first. Patterns match the entire decoded path and
pass each captured segment as a positional argument to the named handler.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from ..errors import StoreError
from . import desks, exchange, general, hard_flags, projects, ratings, submissions, tasks, tokens
from .request import Request

_EXACT: dict[str, dict[str, Callable[[Request], None]]] = {
    "GET": {
        "/downloads/gb.py": general.download_cli,
        "/downloads/goldbach-cli/gb.py": general.download_cli,
        "/api/v1/policy": general.get_policy,
        "/api/v1/overview": general.overview,
        "/api/v1/whoami": general.whoami,
        "/api/v1/desks": desks.list_desks,
        "/api/v1/routes": desks.list_routes,
        "/api/v1/tasks": tasks.list_tasks,
        "/api/v1/scoring-tiers": ratings.scoring,
        "/api/v1/submissions": submissions.list_submissions,
        "/api/v1/rankings": general.rankings,
        "/api/v1/workers": general.workers,
        "/api/v1/hard-flags/my-permission": hard_flags.my_permission,
        "/api/v1/hard-flags": hard_flags.list_flags,
        "/api/v1/admin/hard-flag-permissions": hard_flags.list_permissions,
        "/api/v1/mcp": exchange.reject_get_mcp,
        "/api/v1/agent-exchange/status": exchange.status,
        "/api/v1/agent-exchange/entries": exchange.list_entries,
        "/api/v1/admin/agent-exchange/settings": exchange.settings,
        "/api/v1/admin/scoring-tiers": ratings.admin_scoring,
        "/api/v1/admin/agent-exchange/entries": exchange.admin_entries,
        "/api/v1/admin/agent-exchange/mutes": exchange.list_mutes,
        "/api/v1/task-ratings/board": ratings.board,
        "/api/v1/admin/task-ratings": ratings.list_ratings,
        "/api/v1/admin/task-ratings/settings": ratings.settings,
        "/api/v1/admin/tokens": tokens.list_tokens,
        "/api/v1/admin/impact/settlements": general.admin_impact_settlements,
    },
    "POST": {
        "/api/v1/admin/bootstrap": tokens.bootstrap,
        "/api/v1/admin/operations/settings": general.save_operations_settings,
        "/api/v1/prepare": tasks.prepare,
        "/api/v1/tasks": tasks.create_tasks,
        "/api/v1/tasks/batch-visibility": tasks.batch_visibility,
        "/api/v1/mcp": exchange.mcp,
        "/api/v1/admin/task-ratings/settings": ratings.save_settings,
        "/api/v1/agent-exchange/entries": exchange.create_entry,
        "/api/v1/admin/agent-exchange/settings": exchange.save_settings,
        "/api/v1/admin/scoring-tiers": ratings.save_scoring,
        "/api/v1/admin/scoring-tiers/preview": ratings.preview_scoring,
        "/api/v1/admin/agent-exchange/mutes": exchange.mute,
        "/api/v1/routes": desks.save_route,
        "/api/v1/desks": desks.create_desk,
        "/api/v1/submissions": submissions.submit,
        "/api/v1/ci-v4/batch": submissions.ci_batch,
        "/api/v1/ci-v4/events": submissions.ci_event,
        "/api/v1/ci-v4/archived": submissions.ci_archived,
        "/api/v1/admin/tokens": tokens.issue_token,
        "/api/v1/admin/impact/resettle": general.admin_impact_resettle,
    },
    "PUT": {
        "/api/v1/desk-upload": submissions.desk_upload,
    },
}

_PATTERNS: dict[str, tuple[tuple[re.Pattern[str], Callable[..., None]], ...]] = {
    "GET": (
        (re.compile(r"/api/v1/projects/([a-z0-9-]+)"), projects.overview),
        (re.compile(r"(?s:/api/v1/console/.*)"), general.console_view),
        (re.compile(r"/api/v1/desks/([^/]+)"), desks.get_desk),
        (re.compile(r"/api/v1/tasks/([^/]+)"), tasks.get_task),
        (re.compile(r"/api/v1/submissions/([^/]+)"), submissions.get_submission),
        (re.compile(r"/api/v1/jobs/([^/]+)"), submissions.get_job),
        (re.compile(r"/api/v1/hard-flags/([1-9][0-9]*)"), hard_flags.get_flag),
        (re.compile(r"/api/v1/tasks/([^/]+)/exchange"), exchange.for_task),
        (re.compile(r"/api/v1/tasks/([^/]+)/rating"), ratings.get_rating),
    ),
    "POST": (
        (re.compile(r"/api/v1/projects/([a-z0-9-]+)/(join|work|heartbeat|claim|submit)"), projects.participant),
        (re.compile(r"/api/v1/tasks/([^/]+)/move"), tasks.move_task),
        (re.compile(r"/api/v1/tasks/([^/]+)/visibility"), tasks.change_visibility),
        (re.compile(r"/api/v1/tasks/([^/]+)/delete"), tasks.delete_task),
        (re.compile(r"/api/v1/tasks/([^/]+)/rating"), ratings.rate_task),
        (re.compile(r"/api/v1/tasks/([^/]+)/exchange"), exchange.create_entry),
        (re.compile(r"/api/v1/admin/agent-exchange/entries/([^/]+)/delete"), exchange.delete_entry),
        (re.compile(r"/api/v1/admin/agent-exchange/entries/([^/]+)/restore"), exchange.restore_entry),
        (re.compile(r"/api/v1/admin/agent-exchange/mutes/([^/]+)/unmute"), exchange.unmute),
        (re.compile(r"/api/v1/tasks/([^/]+)/hard-flag"), hard_flags.create_flag),
        (re.compile(r"/api/v1/hard-flags/([1-9][0-9]*)/review"), hard_flags.review_flag),
        (re.compile(r"/api/v1/admin/hard-flag-permissions/([^/]+)/restore"), hard_flags.restore_permission),
        (re.compile(r"/api/v1/tasks/([^/]+)/(close|reopen)"), tasks.change_status),
        (re.compile(r"/api/v1/routes/([^/]+)/([^/]+)/(approve|reject)"), desks.review_route),
        (re.compile(r"/api/v1/routes/([^/]+)/([^/]+)/delete"), desks.delete_route),
        (re.compile(r"/api/v1/desks/([^/]+)/visibility"), desks.change_visibility),
        (re.compile(r"/api/v1/desks/([^/]+)/delete"), desks.delete_desk),
        (re.compile(r"/api/v1/submissions/([^/]+)/cancel"), submissions.cancel),
        (re.compile(r"/api/v1/admin/tokens/([^/]+)/revoke"), tokens.revoke_token),
        (re.compile(r"/api/v1/admin/tokens/([^/]+)/scopes"), tokens.update_scopes),
    ),
    "PATCH": (
        (re.compile(r"/api/v1/tasks/([^/]+)"), tasks.update_task),
        (re.compile(r"/api/v1/desks/([^/]+)"), desks.update_desk),
        (re.compile(r"/api/v1/admin/agent-exchange/entries/([^/]+)"), exchange.edit_entry),
    ),
    "DELETE": (
        (re.compile(r"/api/v1/tasks/([^/]+)"), tasks.delete_task),
        (re.compile(r"/api/v1/routes/([^/]+)/([^/]+)"), desks.delete_route),
        (re.compile(r"/api/v1/desks/([^/]+)"), desks.delete_desk),
        (re.compile(r"/api/v1/admin/task-ratings/([^/]+)"), ratings.delete_rating),
    ),
}


def dispatch(req: Request) -> None:
    method = "GET" if req.method == "HEAD" else req.method
    handler = _EXACT.get(method, {}).get(req.path)
    if handler is not None:
        return handler(req)
    for pattern, handle in _PATTERNS.get(method, ()):
        match = pattern.fullmatch(req.path)
        if match:
            return handle(req, *match.groups())
    if method not in _EXACT and method not in _PATTERNS:
        raise StoreError("method_not_allowed", f"method {method} not allowed", status=405)
    raise StoreError("not_found", f"unknown {method} {req.path}", status=404)
