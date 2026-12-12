"""Lightweight online token & overview operations for both PostgreSQL and SQLite cores.

Unlike PlatformStore, this module never rewrites filesystem sidecars (such as
verified-imports.json) or runs schema migrations, making it safe for concurrent
short-lived CLI invocations alongside the live web server.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

from . import policy
from .store import StoreError, VALID_TOKEN_SCOPES

ENVIRONMENTS = ("production", "staging", "local")


def resolve_workspace_work_dir(
    state_dir: Path | str,
    environment: str | None = None,
) -> tuple[Path, str, dict[str, Any]] | None:
    """Resolve the active three-DB ``work/`` directory from ``phase1-<env>-writer.json``."""
    state = Path(state_dir).resolve()
    candidates: list[tuple[str, Path]] = []
    envs = (environment,) if environment else ENVIRONMENTS
    for env in envs:
        path = state / f"phase1-{env}-writer.json"
        if path.is_file():
            candidates.append((env, path))
    if not candidates:
        return None
    if len(candidates) > 1:
        names = ", ".join(env for env, _ in candidates)
        raise ValueError(f"状态目录存在多个环境绑定 ({names})，请显式指定 --env")
    env, binding_path = candidates[0]
    doc = json.loads(binding_path.read_bytes())
    owner = doc.get("owner")
    batch = doc.get("batch")
    if not isinstance(owner, str) or not isinstance(batch, str):
        raise ValueError(f"无效的绑定文件: {binding_path}")
    work = state / f"phase1-{env}-{owner}" / batch / "work"
    if not (work / "goldbach.sqlite3").is_file() or not (work / "workspace.json").is_file():
        raise ValueError(f"三库工作目录不完整: {work}")
    return work, env, doc


def open_core_db(
    work_dir: Path | str,
    *,
    read_only: bool = True,
    platform: bool = False,
    timeout: int = 15,
) -> tuple[Any, str, tuple[str, str] | None]:
    """Open the active core database (PostgreSQL if bound, otherwise SQLite)."""
    work = Path(work_dir).resolve()
    core_path = work / "goldbach.sqlite3"
    if not core_path.is_file():
        raise FileNotFoundError(f"缺少核心库文件: {core_path}")
    from .. import core_postgres

    binding = core_postgres.binding(core_path)
    if binding is not None:
        pg = core_postgres.connect(
            core_path,
            read_only=read_only,
            platform=platform and not read_only,
            timeout=timeout,
            pooled=False,
        )
        return pg, "postgresql", binding

    mode = "ro" if read_only else "rw"
    db = sqlite3.connect(
        core_path.as_uri() + f"?mode={mode}",
        uri=True,
        timeout=timeout,
        isolation_level=None,
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    if read_only:
        db.execute("PRAGMA query_only=ON")
    else:
        db.execute("PRAGMA synchronous=FULL")
    return db, "sqlite", None


def _parse_scopes(raw: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw)
    scope_set = {s.strip().lower() for s in items if s and s.strip()}
    if not scope_set or not scope_set <= VALID_TOKEN_SCOPES:
        raise StoreError("invalid_scopes", f"scopes must be subset of {sorted(VALID_TOKEN_SCOPES)}")
    return sorted(scope_set)


class TokenOps:
    """Direct, side-effect-free token and overview operations over core DB."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._conn.commit()
        except BaseException:
            if getattr(self._conn, "in_transaction", False):
                self._conn.rollback()
            raise

    def _audit_locked(self, action: str, actor_handle: str, target: str, detail: Any = None) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(action, actor_handle, target, detail_json, created_at) VALUES(?,?,?,?,?)",
            (action, actor_handle, target, json.dumps(detail or {}, ensure_ascii=False), int(time.time())),
        )

    def _ensure_actor_locked(self, handle: str, display_name: str = "") -> dict[str, Any]:
        clean = handle.strip()
        if not clean or len(clean) > 64:
            raise StoreError("invalid_handle", "handle must be 1..64 characters")
        row = self._conn.execute("SELECT * FROM actors WHERE lower(handle) = lower(?)", (clean,)).fetchone()
        if row is not None:
            return dict(row)
        now = int(time.time())
        cur = self._conn.execute(
            "INSERT INTO actors(handle, display_name, created_at) VALUES(?,?,?)",
            (clean, display_name or clean, now),
        )
        created = self._conn.execute("SELECT * FROM actors WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(created)

    def _count_other_active_super_admins_locked(self, exclude_ids: set[str], now: int) -> int:
        rows = self._conn.execute(
            "SELECT id, scopes FROM api_tokens WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at >= ?)",
            (now,),
        ).fetchall()
        count = 0
        for r in rows:
            if r["id"] in exclude_ids:
                continue
            scopes = {s.strip() for s in str(r["scopes"] or "").split(",") if s.strip()}
            if "super_admin" in scopes:
                count += 1
        return count

    def issue_token(
        self,
        handle: str,
        scopes: str | list[str] | tuple[str, ...],
        *,
        label: str = "",
        ttl_seconds: int | None = None,
        issued_by: str = "local-cli",
        auto_grant_priority: bool = True,
    ) -> dict[str, Any]:
        scope_set = set(_parse_scopes(scopes))
        if "super_admin" in scope_set:
            scope_set.update({"admin", "publish", "submit", "priority_queue"})
        elif auto_grant_priority and (scope_set & {"publish", "admin"}):
            scope_set.update({"priority_queue", "submit"})
        norm_scopes = sorted(scope_set)
        raw_token = "gb_" + secrets.token_urlsafe(32)
        token_hash = policy.sha256_text(raw_token)
        token_id = "tok_" + secrets.token_hex(8)
        now = int(time.time())
        expires_at = (now + int(ttl_seconds)) if ttl_seconds and ttl_seconds > 0 else None
        with self._tx():
            actor = self._ensure_actor_locked(handle)
            self._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at, expires_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (token_id, actor["id"], token_hash, ",".join(norm_scopes), label, now, expires_at),
            )
            self._audit_locked(
                "token.issue",
                issued_by,
                token_id,
                {"handle": actor["handle"], "scopes": norm_scopes, "label": label, "expires_at": expires_at},
            )
        return {
            "token_id": token_id,
            "token": raw_token,
            "handle": actor["handle"],
            "actor_id": actor["id"],
            "scopes": norm_scopes,
            "label": label,
            "created_at": now,
            "expires_at": expires_at,
        }

    def list_tokens(
        self,
        *,
        handle: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        clauses: list[str] = []
        params: list[Any] = []
        if handle:
            clauses.append("lower(a.handle) = lower(?)")
            params.append(handle.strip())
        if active_only:
            clauses.append("t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at >= ?)")
            params.append(now)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT t.id, a.handle, t.scopes, t.label, t.created_at, t.expires_at, t.revoked_at, t.last_used_at
            FROM api_tokens t JOIN actors a ON a.id = t.actor_id
            {where}
            ORDER BY t.created_at DESC
            """,
            tuple(params),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["scopes"] = [s.strip() for s in str(d["scopes"] or "").split(",") if s.strip()]
            d["active"] = d["revoked_at"] is None and (d["expires_at"] is None or int(d["expires_at"]) >= now)
            out.append(d)
        return out

    def revoke_token(
        self,
        token_id: str,
        *,
        revoked_by: str = "local-cli",
        force: bool = False,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._tx():
            row = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.revoked_at, t.expires_at, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.id = ?
                """,
                (token_id,),
            ).fetchone()
            if row is None:
                return {"revoked": False, "token_id": token_id, "reason": "not_found"}
            if row["revoked_at"] is not None:
                return {"revoked": False, "token_id": token_id, "handle": row["handle"], "reason": "already_revoked"}
            cur_scopes = {s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()}
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                not force
                and is_active
                and "super_admin" in cur_scopes
                and self._count_other_active_super_admins_locked({token_id}, now) == 0
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot revoke the last active super_admin token (pass --force to override)",
                    status=409,
                )
            cur = self._conn.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, token_id),
            )
            if cur.rowcount:
                self._audit_locked("token.revoke", revoked_by, token_id, {"handle": row["handle"], "force": force})
            return {"revoked": bool(cur.rowcount), "token_id": token_id, "handle": row["handle"]}

    def revoke_handle(
        self,
        handle: str,
        *,
        revoked_by: str = "local-cli",
        force: bool = False,
    ) -> dict[str, Any]:
        clean = handle.strip()
        now = int(time.time())
        with self._tx():
            rows = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.expires_at, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE lower(a.handle) = lower(?) AND t.revoked_at IS NULL
                """,
                (clean,),
            ).fetchall()
            if not rows:
                return {"handle": clean, "revoked_count": 0, "token_ids": []}
            target_ids = {r["id"] for r in rows}
            removes_active_super = any(
                (r["expires_at"] is None or int(r["expires_at"]) >= now)
                and "super_admin" in {s.strip() for s in str(r["scopes"] or "").split(",") if s.strip()}
                for r in rows
            )
            if not force and removes_active_super and self._count_other_active_super_admins_locked(target_ids, now) == 0:
                raise StoreError(
                    "last_super_admin",
                    "cannot revoke all tokens for the last active super_admin (pass --force to override)",
                    status=409,
                )
            revoked_ids: list[str] = []
            canonical = rows[0]["handle"]
            for r in rows:
                cur = self._conn.execute(
                    "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                    (now, r["id"]),
                )
                if cur.rowcount:
                    revoked_ids.append(r["id"])
                    self._audit_locked(
                        "token.revoke",
                        revoked_by,
                        r["id"],
                        {"handle": canonical, "bulk_handle": True, "force": force},
                    )
            return {"handle": canonical, "revoked_count": len(revoked_ids), "token_ids": revoked_ids}

    def update_token_scopes(
        self,
        token_id: str,
        scopes: str | list[str] | tuple[str, ...],
        *,
        updated_by: str = "local-cli",
        force: bool = False,
    ) -> dict[str, Any]:
        scope_set = set(_parse_scopes(scopes))
        if "super_admin" in scope_set:
            scope_set.add("admin")
        norm_scopes = sorted(scope_set)
        now = int(time.time())
        with self._tx():
            row = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.revoked_at, t.expires_at, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.id = ?
                """,
                (token_id,),
            ).fetchone()
            if row is None:
                raise StoreError("token_not_found", f"token {token_id!r} not found", status=404)
            if row["revoked_at"] is not None:
                raise StoreError("token_revoked", f"token {token_id!r} is revoked", status=409)
            old_scopes = [s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()]
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                not force
                and is_active
                and "super_admin" in old_scopes
                and "super_admin" not in norm_scopes
                and self._count_other_active_super_admins_locked({token_id}, now) == 0
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot remove super_admin from the last active super_admin token (pass --force to override)",
                    status=409,
                )
            self._conn.execute("UPDATE api_tokens SET scopes = ? WHERE id = ?", (",".join(norm_scopes), token_id))
            self._audit_locked(
                "token.update_scopes",
                updated_by,
                token_id,
                {"handle": row["handle"], "old_scopes": old_scopes, "new_scopes": norm_scopes, "force": force},
            )
        return {"token_id": token_id, "handle": row["handle"], "old_scopes": old_scopes, "scopes": norm_scopes}

    def overview(self) -> dict[str, Any]:
        now = int(time.time())
        tasks = {
            r["status"]: int(r["cnt"])
            for r in self._conn.execute("SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status").fetchall()
        }
        submissions = {
            r["state"]: int(r["cnt"])
            for r in self._conn.execute("SELECT state, COUNT(*) AS cnt FROM submissions GROUP BY state").fetchall()
        }
        jobs = {
            r["state"]: int(r["cnt"])
            for r in self._conn.execute("SELECT state, COUNT(*) AS cnt FROM jobs GROUP BY state").fetchall()
        }
        actors = int(self._conn.execute("SELECT COUNT(*) FROM actors").fetchone()[0])
        tokens_total = int(self._conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0])
        tokens_active = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at >= ?)",
                (now,),
            ).fetchone()[0]
        )
        desks = int(self._conn.execute("SELECT COUNT(*) FROM desks").fetchone()[0])
        verified = int(self._conn.execute("SELECT COUNT(*) FROM verified_proofs").fetchone()[0])
        return {
            "actors": actors,
            "tokens": {"active": tokens_active, "total": tokens_total},
            "desks": desks,
            "tasks": tasks,
            "submissions": submissions,
            "jobs": jobs,
            "verified_proofs": verified,
        }
