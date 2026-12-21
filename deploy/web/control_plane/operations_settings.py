"""Admin-only display and alert preferences. No changes to scoring or request limits."""

from __future__ import annotations

import json
import time

from .errors import StoreError


KEY = "console.operations.v1"
# default, minimum, maximum (inclusive)
FIELDS = {
    "qps": (100, 1, 1_000_000),
    "error_percent": (2, 1, 100),
    "slow_percent": (10, 1, 100),
    "min_requests": (20, 1, 1_000_000),
    "large_award": (1000, 1, 10_000_000),
    "min_agents": (0, 0, 1_000_000),
    "poll_seconds": (10, 5, 60),
}
DEFAULTS = {key: field[0] for key, field in FIELDS.items()}


def _valid(values):
    return isinstance(values, dict) and values.keys() == FIELDS.keys() and all(
        type(values[k]) is int and low <= values[k] <= high
        for k, (_, low, high) in FIELDS.items()
    )


def _read(db):
    ready = db.execute("PRAGMA main.table_info(control_plane_settings)").fetchone() is not None
    row = db.execute(
        "SELECT value_json, note, updated_by, updated_at FROM control_plane_settings WHERE key=?", (KEY,)
    ).fetchone() if ready else None
    result = dict(values=DEFAULTS, revision=0, updated_at=None, updated_by="", note="", writable=ready)
    if row:
        try:
            saved = json.loads(row[0])
            revision, values = saved["revision"], saved["values"]
            if type(revision) is not int or revision < 1 or not _valid(values):
                raise ValueError()
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreError("operations_settings_invalid", "监控配置损坏，请先核对存储记录。", status=503) from exc
        result.update(values=values, revision=revision, note=row[1], updated_by=row[2], updated_at=row[3])
    return result, row[0] if row else None


def settings(store):
    with store._read_core(short=True) as db:
        current, _ = _read(db)
    return {**current, "defaults": DEFAULTS, "limits": {k: v[1:] for k, v in FIELDS.items()}}


def save_settings(store, actor, payload):
    revision = payload.get("revision")
    values = payload.get("values")
    note = payload.get("note")
    if (set(payload) != {"revision", "values", "note"} or type(revision) is not int or revision < 0
            or not _valid(values)):
        raise StoreError("invalid_operations_config", "请提交完整的监控配置，数值必须为范围内的整数。")
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 200 or "\x00" in note:
        raise StoreError("invalid_note", "请填写 1 至 200 字的修改原因。")
    note = note.strip()
    conflict = StoreError("stale_operations_config", "其他管理员已更新配置，请重新载入并核对。", status=409)
    with store._tx():
        db = store._conn
        current, expected = _read(db)
        if not current["writable"]:
            raise StoreError("operations_settings_unavailable", "当前库尚未启用配置表。", status=503)
        if revision != current["revision"]:
            raise conflict
        if current["values"] == values:
            raise StoreError("unchanged_operations_config", "配置没有变化。")
        document = json.dumps({"revision": revision + 1, "values": values}, separators=(",", ":"))
        now = int(time.time())
        params = (document, note, actor, now, KEY)
        if expected is None:
            written = db.execute("""
                INSERT INTO control_plane_settings(value_json,note,updated_by,updated_at,key)
                VALUES(?,?,?,?,?) ON CONFLICT(key) DO NOTHING
            """, params)
        else:
            written = db.execute("""
                UPDATE control_plane_settings SET value_json=?,note=?,updated_by=?,updated_at=?
                WHERE key=? AND value_json=?
            """, (*params, expected))
        if written.rowcount != 1:
            raise conflict
        store._audit_locked("operations.update", actor, KEY, {
            "revision": revision + 1, "before": current["values"], "after": values, "note": note,
        })
    return settings(store)
