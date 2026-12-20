"""CLI download, overview, policy, session and console reads."""

from __future__ import annotations

from .. import operations_settings, policy
from .request import Request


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
