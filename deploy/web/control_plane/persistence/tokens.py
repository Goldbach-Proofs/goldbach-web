"""Actor, token and scope operations."""
from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from typing import Any

from .. import policy
from ..errors import StoreError


VALID_TOKEN_SCOPES = frozenset({"submit", "publish", "priority_queue", "worker", "admin", "super_admin"})
DEFAULT_PRIORITY_QUEUE_LEVEL = 10
MAX_SUBMISSION_PRIORITY = 10


def has_admin_scope(scopes: Any) -> bool:
    return bool(set(scopes or ()) & {"admin", "super_admin"})


def has_super_admin_scope(scopes: Any) -> bool:
    return "super_admin" in set(scopes or ())


def has_active_super_admin_token(db, now: int, *, exclude_ids: set[str] | None = None) -> bool:
    # Filter candidates in SQL, then check exact scope names including legacy whitespace.
    rows = db.execute("""
        SELECT id, scopes FROM api_tokens
        WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at >= ?)
          AND instr(scopes, 'super_admin') > 0
    """, (now,))
    for row in rows:
        if exclude_ids and row["id"] in exclude_ids:
            continue
        if any(scope.strip() == "super_admin" for scope in str(row["scopes"]).split(",")):
            return True
    return False


def has_priority_queue_scope(scopes: Any) -> bool:
    return bool(set(scopes or ()) & {"priority_queue", "super_admin"})


class TokenMixin:
    def _migrate_token_scopes_locked(self) -> None:
        """One-shot atomic migration: grant `priority_queue` (+ `submit`) to existing active
        publish/admin tokens and `super_admin` to designated root governance tokens without
        rotating secrets. Guarded by a durable `token.auto_migrate.v1` audit sentinel so
        subsequent admin `set-scopes` changes are never overwritten on restart."""
        already = self._conn.execute(
            "SELECT 1 FROM audit_log WHERE action = 'token.auto_migrate.v1' LIMIT 1"
        ).fetchone()
        if already:
            return
        super_handles = {"catalogue-admin", "owner-admin", "staging-admin"}
        super_label_markers = ("super-admin", "prod-owner", "bootstrap-admin")
        with self._tx():
            if self._conn.execute(
                "SELECT 1 FROM audit_log WHERE action = 'token.auto_migrate.v1' LIMIT 1"
            ).fetchone():
                return
            rows = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.label, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.revoked_at IS NULL
                """
            ).fetchall()
            migrated = 0
            for r in rows:
                cur = {s.strip().lower() for s in str(r["scopes"] or "").split(",") if s.strip()}
                nxt = set(cur)
                if cur & {"publish", "admin", "super_admin"}:
                    nxt.add("priority_queue")
                    nxt.add("submit")
                handle_l = str(r["handle"] or "").strip().lower()
                label_l = str(r["label"] or "").strip().lower()
                if "admin" in cur and (
                    handle_l in super_handles or any(mk in label_l for mk in super_label_markers)
                ):
                    nxt.add("super_admin")
                if nxt != cur:
                    norm = sorted(nxt)
                    self._conn.execute(
                        "UPDATE api_tokens SET scopes = ? WHERE id = ?",
                        (",".join(norm), r["id"]),
                    )
                    self._audit_locked(
                        "token.auto_migrate",
                        "system",
                        r["id"],
                        {"handle": r["handle"], "old_scopes": sorted(cur), "new_scopes": norm},
                    )
                    migrated += 1
            self._audit_locked(
                "token.auto_migrate.v1",
                "system",
                "api_tokens",
                {"checked": len(rows), "migrated": migrated},
            )

    def ensure_actor(self, handle: str, display_name: str = "") -> dict[str, Any]:
        clean = handle.strip()
        if not clean or len(clean) > 64:
            raise StoreError("invalid_handle", "handle must be 1..64 characters")
        with self._read_core(short=True) as db:
            row = db.execute("SELECT * FROM actors WHERE lower(handle) = lower(?)", (clean,)).fetchone()
            if row:
                return dict(row)
        with self._tx(catalogue=False):
            row = self._conn.execute("SELECT * FROM actors WHERE lower(handle) = lower(?)", (clean,)).fetchone()
            if row:
                return dict(row)
            now = int(time.time())
            cur = self._conn.execute(
                "INSERT INTO actors(handle, display_name, created_at) VALUES(?,?,?)",
                (clean, display_name or clean, now),
            )
            return dict(self._conn.execute("SELECT * FROM actors WHERE id = ?", (cur.lastrowid,)).fetchone())

    def issue_token(
        self,
        handle: str,
        scopes: list[str] | tuple[str, ...],
        *,
        label: str = "",
        ttl_seconds: int | None = None,
        issued_by: str = "admin",
        auto_grant_priority: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(scopes, (list, tuple)) or not all(isinstance(s, str) for s in scopes):
            raise StoreError("invalid_scopes", "scopes must be a non-empty list of strings")
        scope_set = {s.strip().lower() for s in scopes if s.strip()}
        if not scope_set or not scope_set <= VALID_TOKEN_SCOPES:
            raise StoreError("invalid_scopes", f"scopes must be subset of {sorted(VALID_TOKEN_SCOPES)}")
        if ttl_seconds is not None and (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int)):
            raise StoreError("invalid_ttl", "ttl_seconds must be an integer or null")
        if "super_admin" in scope_set:
            scope_set.update({"admin", "publish", "submit", "priority_queue"})
        elif auto_grant_priority and (scope_set & {"publish", "admin"}):
            scope_set.update({"priority_queue", "submit"})
        norm_scopes = sorted(scope_set)
        actor = self.ensure_actor(handle)
        raw_token = "gb_" + secrets.token_urlsafe(32)
        token_hash = policy.sha256_text(raw_token)
        token_id = "tok_" + secrets.token_hex(8)
        now = int(time.time())
        expires_at = (now + ttl_seconds) if ttl_seconds else None
        with self._tx(catalogue=False):
            self._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at, expires_at) VALUES(?,?,?,?,?,?,?)",
                (token_id, actor["id"], token_hash, ",".join(norm_scopes), label, now, expires_at),
            )
            self._audit_locked("token.issue", issued_by, token_id, {"handle": actor["handle"], "scopes": norm_scopes})
        return {
            "token_id": token_id,
            "token": raw_token,
            "handle": actor["handle"],
            "actor_id": actor["id"],
            "scopes": norm_scopes,
            "label": label,
            "expires_at": expires_at,
        }

    def update_token_scopes(
        self,
        token_id: str,
        scopes: list[str] | tuple[str, ...],
        *,
        updated_by: str = "admin",
    ) -> dict[str, Any]:
        if not isinstance(scopes, (list, tuple)) or not all(isinstance(s, str) for s in scopes):
            raise StoreError("invalid_scopes", "scopes must be a non-empty list of strings")
        scope_set = {s.strip().lower() for s in scopes if s.strip()}
        if not scope_set or not scope_set <= VALID_TOKEN_SCOPES:
            raise StoreError("invalid_scopes", f"scopes must be subset of {sorted(VALID_TOKEN_SCOPES)}")
        if "super_admin" in scope_set:
            scope_set.add("admin")
        norm_scopes = sorted(scope_set)
        now = int(time.time())
        with self._tx(catalogue=False):
            row = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.revoked_at, t.expires_at, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.id = ?
                """,
                (token_id,),
            ).fetchone()
            if not row:
                raise StoreError("token_not_found", f"token {token_id!r} not found", status=404)
            if row["revoked_at"] is not None:
                raise StoreError("token_revoked", f"token {token_id!r} is revoked", status=409)
            old_scopes = [s for s in str(row["scopes"] or "").split(",") if s]
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                is_active
                and "super_admin" in old_scopes
                and "super_admin" not in norm_scopes
                and not has_active_super_admin_token(self._conn, now, exclude_ids={token_id})
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot remove super_admin from the last active super_admin token",
                    status=409,
                )
            self._conn.execute("UPDATE api_tokens SET scopes = ? WHERE id = ?", (",".join(norm_scopes), token_id))
            self._audit_locked(
                "token.update_scopes",
                updated_by,
                token_id,
                {"handle": row["handle"], "old_scopes": old_scopes, "new_scopes": norm_scopes},
            )
        return {"token_id": token_id, "handle": row["handle"], "scopes": norm_scopes}

    def has_active_super_admin(self) -> bool:
        now = int(time.time())
        with self._read_core(short=True) as db:
            return has_active_super_admin_token(db, now)

    def revoke_token(self, token_id: str, *, revoked_by: str = "admin") -> bool:
        now = int(time.time())
        with self._tx(catalogue=False):
            row = self._conn.execute(
                "SELECT scopes, revoked_at, expires_at FROM api_tokens WHERE id = ?",
                (token_id,),
            ).fetchone()
            if not row or row["revoked_at"] is not None:
                return False
            cur_scopes = {s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()}
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                is_active
                and "super_admin" in cur_scopes
                and not has_active_super_admin_token(self._conn, now, exclude_ids={token_id})
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot revoke the last active super_admin token",
                    status=409,
                )
            cur = self._conn.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, token_id),
            )
            if cur.rowcount:
                self._audit_locked("token.revoke", revoked_by, token_id, {})
            return cur.rowcount > 0

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._read_core(short=True) as db:
            rows = db.execute(
                """
                SELECT t.id, a.handle, t.scopes, t.label, t.created_at, t.expires_at, t.revoked_at, t.last_used_at
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                ORDER BY t.created_at DESC
                """
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["scopes"] = [s for s in d["scopes"].split(",") if s]
            out.append(d)
        return out

    TOKEN_READ_TOUCH_INTERVAL_S = 300

    @staticmethod
    def _validate_token_row(row: Any, *, now: int, required_scope: str | None = None) -> dict[str, Any]:
        if not row:
            raise StoreError("invalid_token", "invalid bearer token", status=401)
        if row["revoked_at"] is not None:
            raise StoreError("token_revoked", "token has been revoked", status=401)
        if row["expires_at"] is not None and row["expires_at"] < now:
            raise StoreError("token_expired", "token has expired", status=401)
        if row["banned"]:
            raise StoreError("actor_banned", row["ban_reason"] or "account banned", status=403)
        scopes = {s for s in row["scopes"].split(",") if s}
        if required_scope:
            if required_scope == "super_admin":
                allowed = "super_admin" in scopes
            else:
                allowed = required_scope in scopes or bool(scopes & {"admin", "super_admin"})
            if not allowed:
                raise StoreError("forbidden", f"token lacks required scope {required_scope!r}", status=403)
        return {
            "token_id": row["token_id"],
            "actor_id": row["actor_id"],
            "handle": row["handle"],
            "display_name": row["display_name"],
            "scopes": sorted(scopes),
        }

    def _touch_token_last_used_best_effort(self, token_id: str, now: int) -> None:
        cutoff = now - self.TOKEN_READ_TOUCH_INTERVAL_S
        if (
            getattr(self._conn, "pg", None) is not None
            and getattr(self, "three_db_lifecycle", None) is not None
            and getattr(self, "_tx_thread", None) != threading.get_ident()
        ):
            try:
                with self._pg_pooled_write_conn() as db:
                    with db:
                        db.execute("BEGIN")
                        db.execute("SET LOCAL lock_timeout = '50ms'")
                        db.execute(
                            "UPDATE api_tokens SET last_used_at = ? WHERE id = ? "
                            "AND (last_used_at IS NULL OR last_used_at <= ?)",
                            (now, token_id, cutoff),
                        )
            except (sqlite3.Error, ValueError, RuntimeError):
                pass
            return
        if self._lock.acquire(blocking=False):
            try:
                if getattr(self._conn, "in_transaction", False):
                    return
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.execute(
                        "UPDATE api_tokens SET last_used_at = ? WHERE id = ? "
                        "AND (last_used_at IS NULL OR last_used_at <= ?)",
                        (now, token_id, cutoff),
                    )
                    if self._conn.in_transaction:
                        self._conn.execute("COMMIT")
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error:
                pass
            finally:
                self._lock.release()

    def authenticate_token_read_only(self, raw_token: str, required_scope: str | None = None) -> dict[str, Any]:
        """Authenticate a bearer token on the lock-free read path without acquiring the global write lock.

        Always reads fresh committed revocation, ban, expiry, and scope state from the DB.
        Throttles `last_used_at` updates to at most once per TOKEN_READ_TOUCH_INTERVAL_S
        via a best-effort non-blocking update so high-QPS GET endpoints never serialize on
        PlatformStore._lock or the schema-wide PostgreSQL advisory write lock.
        """
        if not raw_token:
            raise StoreError("auth_required", "missing bearer token", status=401)
        token_hash = policy.sha256_text(raw_token.strip())
        now = int(time.time())
        with self._read_core(short=True) as db:
            row = db.execute(
                """
                SELECT t.id AS token_id, t.actor_id, t.scopes, t.expires_at, t.revoked_at,
                       t.last_used_at, a.handle, a.display_name, a.banned, a.ban_reason
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        actor = self._validate_token_row(row, now=now, required_scope=required_scope)
        last_used = row["last_used_at"]
        if last_used is None or now - int(last_used) >= self.TOKEN_READ_TOUCH_INTERVAL_S:
            self._touch_token_last_used_best_effort(row["token_id"], now)
        return actor

    def authenticate_token(self, raw_token: str, required_scope: str | None = None) -> dict[str, Any]:
        if not raw_token:
            raise StoreError("auth_required", "missing bearer token", status=401)
        token_hash = policy.sha256_text(raw_token.strip())
        now = int(time.time())
        # Always recheck scopes, expiry, revocation and bans under the writer
        # transaction. A second use in the same second need not rewrite the
        # same timestamp or evict read caches. Keep the PostgreSQL authority
        # trigger on the write path if this session has been retired.
        postgres = hasattr(self._conn, "pg")
        authority = "(SELECT writable FROM core_authority WHERE singleton)" if postgres else "1"
        touched = False
        # A timestamp-only write cannot change the overview or pending jobs.
        # Keep SQLite's total_changes invalidation for direct connection writes.
        with self._tx(changed=lambda: touched and not postgres, catalogue=False):
            row = self._conn.execute(
                f"""
                SELECT t.id AS token_id, t.actor_id, t.scopes, t.expires_at, t.revoked_at,
                       t.last_used_at, {authority} AS writer_active,
                       a.handle, a.display_name, a.banned, a.ban_reason
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            actor = self._validate_token_row(row, now=now, required_scope=required_scope)
            touched = row["last_used_at"] != now or not row["writer_active"]
            if touched:
                self._conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["token_id"]))
            return actor

    def try_authenticate_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token:
            return None
        try:
            return self.authenticate_token_read_only(raw_token)
        except StoreError:
            return None
