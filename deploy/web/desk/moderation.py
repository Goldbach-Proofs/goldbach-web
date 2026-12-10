"""跨研究台身份归因与极简管理员黑名单（ModerationMixin · 方案 A）。

【设计意图】
新版「开放做题 + 1 小时宽限期共享积分 + 心跳报备」已从机制上化解抢坑作弊，原有 5 级自动封号与自动降速容易误伤挑战大证明的正常研究者。
因此本模块精简为：仅保留 GitHub UID 身份映射与管理员手动黑名单兜底；上游 CI 的 `/api/desk/moderation-event` 改为纯审计记诊断并返回 200，不再自动封禁或限流。

【核心实现】
- GitHub 用户名 ↔ UID 稳定映射：`record_identity()`、`lookup_uid()`。
- 管理员手动黑名单与跨台退租：`ban_status()`、`ban_actor()`、`_revoke_open_leases_across_desks()`（配合 `deploy/ban_actor.py` 应急使用）。
- CI 兼容审计入口：`strike_info()` 恒返回无惩罚状态；`record_moderation_event()` 仅落盘 `private_diagnostic` 与审计日志，不触发自动封禁。
"""

from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
from threading import Lock
import time

from ..logging_util import emit_event
from .protocol import (
    HEAD,
    canonical_handle,
    error,
    positive_id,
)


_BAN_CACHE_LOCK = Lock()
_BAN_CACHE = {}
_BAN_CACHE_TTL = 5.0


def _moderation_file_sig(db_path):
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    wal = Path(f"{db_path}-wal")
    try:
        wst = os.stat(wal)
        wal_sig = (wst.st_ino, wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, wal_sig)


def _invalidate_ban_cache(db_path):
    key = str(Path(db_path).resolve())
    with _BAN_CACHE_LOCK:
        _BAN_CACHE.pop(key, None)


class ModerationMixin:
    def record_identity(self, github_uid, handle, now):
        if not positive_id(github_uid) or not handle:
            return
        with self.moderation_tx(write=True) as mconn:
            mconn.execute(
                "INSERT OR REPLACE INTO actor_identities (github_uid, handle, updated_at) VALUES (?, ?, ?)",
                (github_uid, handle, now),
            )

    def lookup_uid(self, handle):
        if not handle:
            return None
        with self.moderation_tx() as mconn:
            row = mconn.execute(
                "SELECT github_uid FROM actor_identities WHERE handle = ? ORDER BY updated_at DESC LIMIT 1",
                (handle,),
            ).fetchone()
            return int(row["github_uid"]) if row else None

    def _cached_ban_rows(self):
        key = str(Path(self.moderation_db).resolve())
        sig = _moderation_file_sig(self.moderation_db)
        now_m = time.monotonic()
        if sig is not None:
            with _BAN_CACHE_LOCK:
                cached = _BAN_CACHE.get(key)
                if cached is not None and cached[0] == sig and cached[1] > now_m:
                    return cached[2]
        with self.moderation_tx() as mconn:
            rows = tuple(
                (
                    row["actor_key"],
                    row["github_uid"],
                    row["handle"],
                    row["reason"],
                    row["created_at"],
                    row["expires_at"],
                )
                for row in mconn.execute(
                    "SELECT actor_key, github_uid, handle, reason, created_at, expires_at FROM actor_bans"
                ).fetchall()
            )
        sig_after = _moderation_file_sig(self.moderation_db)
        if sig_after is not None:
            with _BAN_CACHE_LOCK:
                _BAN_CACHE[key] = (sig_after, time.monotonic() + _BAN_CACHE_TTL, rows)
        return rows

    def ban_status(self, github_uid, handle, now):
        rows = self._cached_ban_rows()
        if not rows:
            return None
        uid = github_uid if positive_id(github_uid) else self.lookup_uid(handle)
        if uid is None and not handle:
            return None
        uid_key = f"uid:{uid}" if uid is not None else None
        handle_key = f"handle:{handle}" if handle else None
        matched = []
        for actor_key, row_uid, row_handle, reason, created_at, expires_at in rows:
            if expires_at is not None and expires_at <= now:
                continue
            hit = (uid is not None and (actor_key == uid_key or row_uid == uid)) or (
                handle and (actor_key == handle_key or row_handle == handle)
            )
            if hit:
                matched.append((expires_at is not None, -(expires_at or 0), -created_at, reason, created_at, expires_at))
        if not matched:
            return None
        matched.sort()
        _, _, _, reason, created_at, expires_at = matched[0]
        return {
            "reason": reason,
            "created_at": created_at,
            "expires_at": expires_at,
            "permanent": expires_at is None,
        }

    def strike_info(self, github_uid, handle, now):
        """Automatic strike escalation is disabled; keep a zero-strike stub for API/CI compatibility."""
        return {"strikes": 0, "throttled": False, "anchor": now}

    def _revoke_open_leases_across_desks(self, github_uid, handle, now):
        state_dir = Path(self.db_path).parent
        for db_file in sorted(state_dir.glob("*.sqlite3")):
            if db_file.name in {
                "actor-moderation.sqlite3",
                "contributor-links.sqlite3",
                "page-views.sqlite3",
                "task-display.sqlite3",
            }:
                continue
            with closing(sqlite3.connect(db_file, timeout=15)) as conn, conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(goldbach_leases)")}
                if not cols:
                    continue
                unsubmitted_clause = "AND run_id IS NULL AND submitted_at IS NULL AND released_at IS NULL AND finished_at IS NULL"
                if "received_at" in cols:
                    unsubmitted_clause += " AND received_at IS NULL"
                if positive_id(github_uid) and "github_uid" in cols:
                    conn.execute(f"""
                        UPDATE goldbach_leases SET released_at = ?, release_reason = 'abandoned'
                        WHERE (github_uid = ? OR (? IS NOT NULL AND handle = ?))
                          {unsubmitted_clause}
                    """, (now, github_uid, handle, handle))
                elif handle:
                    conn.execute(f"""
                        UPDATE goldbach_leases SET released_at = ?, release_reason = 'abandoned'
                        WHERE handle = ? {unsubmitted_clause}
                    """, (now, handle))

    def ban_actor(self, *, github_uid=None, handle=None, reason, now, duration_seconds=None):
        """Manual admin blacklist entry (used via deploy/ban_actor.py for emergency abuse response)."""
        uid = github_uid if positive_id(github_uid) else self.lookup_uid(handle)
        expires = None if duration_seconds is None else int(now + duration_seconds)
        keys = []
        if uid is not None:
            keys.append(f"uid:{uid}")
        if handle:
            keys.append(f"handle:{handle}")
        with self.moderation_tx(write=True) as mconn:
            for key in keys:
                existing = mconn.execute(
                    "SELECT expires_at FROM actor_bans WHERE actor_key = ?", (key,)
                ).fetchone()
                if existing is not None and existing["expires_at"] is None and expires is not None:
                    continue
                mconn.execute(
                    "INSERT OR REPLACE INTO actor_bans VALUES (?, ?, ?, ?, ?, ?)",
                    (key, uid, handle, reason, now, expires),
                )
        _invalidate_ban_cache(self.moderation_db)
        self._revoke_open_leases_across_desks(uid, handle, now)
        emit_event(
            "actor_banned",
            desk=self.slug,
            github_uid=uid,
            handle=handle,
            reason=reason,
            permanent=expires is None,
            expires_at=expires,
        )
        return expires

    def record_moderation_event(self, body, supplied, raw_body, now):
        """CI-compatible audit endpoint: persist event and private_diagnostic without automatic bans or strikes."""
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        event_kind = body.get("kind")
        handle = canonical_handle(body.get("handle"))
        raw_uid = body.get("github_uid")
        run_id = body.get("run_id")
        gap = body.get("gap")
        head = body.get("head")
        detail = body.get("detail", "")
        if (
            event_kind not in {"tamper", "stage2_resource_limit"}
            or not handle
            or (raw_uid is not None and not positive_id(raw_uid))
            or (run_id is not None and not positive_id(run_id))
            or (gap is not None and not isinstance(gap, str))
            or (head is not None and (not isinstance(head, str) or not HEAD.fullmatch(head)))
            or not isinstance(detail, str)
        ):
            return error(400, "invalid_moderation_event")
        detail_short = detail[:1000]
        github_uid = raw_uid
        if github_uid is None and run_id is not None:
            with self.transaction() as conn:
                row = conn.execute("SELECT github_uid FROM goldbach_leases WHERE run_id = ?", (run_id,)).fetchone()
                if row and row["github_uid"]:
                    github_uid = int(row["github_uid"])
        if github_uid is None:
            github_uid = self.lookup_uid(handle)

        with self.moderation_tx(write=True) as mconn:
            if github_uid is not None:
                mconn.execute(
                    "INSERT OR REPLACE INTO actor_identities VALUES (?, ?, ?)",
                    (github_uid, handle, now),
                )
            mconn.execute(
                """INSERT INTO moderation_events
                   (created_at, desk, kind, github_uid, handle, run_id, gap, head, detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now, self.slug, event_kind, github_uid, handle, run_id, gap, head, detail_short),
            )

        if detail_short and (run_id is not None or (gap and head)):
            with self.transaction(write=True) as conn:
                if run_id is not None:
                    conn.execute(
                        "UPDATE goldbach_leases SET private_diagnostic = ? WHERE run_id = ?",
                        (detail_short, run_id),
                    )
                else:
                    conn.execute(
                        "UPDATE goldbach_leases SET private_diagnostic = ? WHERE gap = ? AND head = ?",
                        (detail_short, gap, head),
                    )

        logging.info(
            "Audit-only moderation event desk=%s kind=%s handle=%s uid=%s run_id=%s gap=%s",
            self.slug, event_kind, handle, github_uid, run_id, gap,
        )
        emit_event(
            "moderation_logged",
            desk=self.slug,
            kind=event_kind,
            handle=handle,
            github_uid=github_uid,
            run_id=run_id,
            gap=gap,
        )
        return 200, {
            "action": "logged",
            "strikes": 0,
            "throttled": False,
            "expires_at": None,
        }
