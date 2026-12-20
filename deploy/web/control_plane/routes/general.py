"""CLI download, overview, policy, session and console reads."""

from __future__ import annotations

from .. import operations_settings, policy
from ..errors import StoreError
from .request import Request


def _parse_int_param(raw: str, *, default: int, name: str) -> int:
    text = str(raw or "").strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError as exc:
        raise StoreError("invalid_parameter", f"{name} must be an integer") from exc


def download_cli(req: Request) -> None:
    req.handler.reply(200, req.plane.render_cli_bytes(), "text/plain", cache="public, max-age=60")


def get_policy(req: Request) -> None:
    actor = req.optional_auth() or {}
    limits = policy.bundle_limits_for_scopes(actor.get("scopes"))
    req.send_json(
        200,
        policy.export_policy_document(req.store.verified_imports_sha256(), limits=limits),
    )


def overview(req: Request) -> None:
    req.send_json(200, req.store.overview(public_only=True))


def whoami(req: Request) -> None:
    req.send_json(200, req.require_auth())


def console_view(req: Request) -> None:
    req.send_json(200, req.plane._console_view(req.path, req.require_auth, req.param))


def save_operations_settings(req: Request) -> None:
    actor = req.require_auth("admin")
    req.send_json(200, operations_settings.save_settings(req.store, actor["handle"], req.read_json()))


def rankings(req: Request) -> None:
    req.send_json(200, {"rankings": req.store.rankings(limit=int(req.param("limit", "50")))})


def workers(req: Request) -> None:
    req.send_json(200, {"workers": req.store.list_workers()})


def admin_impact_settlements(req: Request) -> None:
    req.require_auth("admin")
    items = req.store.list_impact_settlements(
        status=req.param("status", "pending_author"),
        desk=req.param("desk", ""),
        task_id=req.param("task_id", ""),
        limit=_parse_int_param(req.param("limit", "200"), default=200, name="limit"),
    )
    req.send_json(200, {"settlements": items, "count": len(items)})


def admin_impact_resettle(req: Request) -> None:
    actor = req.require_auth("admin")
    body = req.read_json()
    raw_status = body["status"] if "status" in body else "pending_author"
    raw_limit = body.get("limit", 500)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        raise StoreError("invalid_parameter", "limit must be an integer")
    res = req.store.resettle_impact(
        actor_handle=actor["handle"],
        status=raw_status,
        desk=body.get("desk"),
        task_id=body.get("task_id"),
        force=body.get("force", False),
        dry_run=body.get("dry_run", False),
        limit=raw_limit,
    )
    if not res.get("dry_run") and res.get("changed", 0) > 0:
        app_view = getattr(req.plane, "app_view", None)
        board_cache = getattr(app_view, "BOARD_CACHE", None) if app_view is not None else None
        invalidate = getattr(board_cache, "invalidate", None) if board_cache is not None else None
        if invalidate is not None:
            desks = getattr(app_view, "DESKS", None) or {}
            targets = [desks.get(slug) for slug in res.get("affected_desks") or ()]
            targets.append(getattr(board_cache, "site_rankings", None))
            for target in targets:
                if target is None:
                    continue
                try:
                    invalidate(target, verdicts=False)
                except Exception:
                    pass
    req.send_json(200, res)
