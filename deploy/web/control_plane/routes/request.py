"""Per-request query, identity and JSON helpers for control-plane routes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import bridge
from ..errors import StoreError

if TYPE_CHECKING:
    from ..router import ControlPlane
    from ..store import PlatformStore


@dataclass(slots=True)
class Request:
    plane: ControlPlane
    handler: Any
    method: str
    path: str
    query: dict[str, list[str]]
    _optional_auth_loaded: bool = field(default=False, init=False, repr=False)
    _optional_auth_value: dict[str, Any] | None = field(default=None, init=False, repr=False)

    @property
    def store(self) -> PlatformStore:
        return self.plane.store

    @property
    def app_view(self) -> Any:
        return self.plane.app_view

    def param(self, key: str, default: str = "") -> str:
        return (self.query.get(key) or [default])[0]

    def int_param(self, field: str, default: int) -> int:
        raw = self.param(field)
        if raw == "":
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise StoreError("invalid_query", f"{field} must be an integer") from exc

    def ensure_legacy_task(self, task_id: str) -> bool:
        if not task_id or self.app_view is None or not hasattr(self.app_view, "gap_desk"):
            return False
        desk = self.app_view.gap_desk(task_id)
        if desk is None:
            return False
        if self.store.task_exists(task_id):
            return False
        return bool(bridge.ensure_legacy_cut_task_seeded(self.store, desk.slug, desk, task_id))

    def deletion_reason(self, body: dict[str, Any]) -> str:
        # Only DELETE accepts a query fallback. Older POST aliases use JSON alone.
        reason = body.get("reason", "")
        if self.method == "DELETE" and not reason:
            reason = self.param("reason")
        return str(reason)

    def read_json(self) -> dict[str, Any]:
        return self.plane._read_json(self.handler)

    def send_json(self, status: int, payload: Any) -> None:
        self.plane._send_json(self.handler, status, payload)

    def require_auth(self, scope: str | None = None) -> dict[str, Any]:
        token = self.plane._bearer_token(self.handler)
        if self.method in ("GET", "HEAD") and hasattr(self.store, "authenticate_token_read_only"):
            return self.store.authenticate_token_read_only(token, required_scope=scope)
        return self.store.authenticate_token(token, required_scope=scope)

    def require_token_manager(self) -> dict[str, Any]:
        scope = "super_admin" if self.store.has_active_super_admin() else "admin"
        return self.require_auth(scope)

    def optional_auth(self) -> dict[str, Any] | None:
        if not self._optional_auth_loaded:
            self._optional_auth_value = self.store.try_authenticate_token(self.plane._bearer_token(self.handler))
            self._optional_auth_loaded = True
        return self._optional_auth_value

    def optional_contributor_identity(self) -> tuple[str, int | None]:
        viewer = self.optional_auth()
        if viewer and viewer.get("handle"):
            return str(viewer["handle"]), None
        if not (self.handler.headers.get("X-Goldbach-Auth") or "").strip():
            return "", None
        try:
            reader = self.plane._authenticate_task_reader(self.handler)
        except StoreError:
            return "", None
        uid = reader.get("github_uid")
        return str(reader.get("handle") or ""), (int(uid) if uid is not None else None)

    def optional_contributor_handle(self) -> str:
        return self.optional_contributor_identity()[0]

    def task_access(self, *, for_console: bool = False) -> dict[str, bool]:
        viewer = self.require_auth("publish") if for_console else self.optional_auth()
        scopes = set((viewer or {}).get("scopes", ()))
        return {
            "can_view_reserve": bool(scopes & {"admin", "publish"}),
            "can_view_deleted": "admin" in scopes,
        }
