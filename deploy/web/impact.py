"""One-hop Lean import impact credits stored in the existing settings table.

Only source files received with an accepted proof are scanned. Imported modules
are never opened recursively, and no compiler or CI callback is required.
The JSON records live in ``control_plane_settings`` so PostgreSQL production
cores do not need a schema migration before using the feature.
"""

from pathlib import Path
import hashlib
import json
import sqlite3
import time

from .dep_overlay import parse_lean_imports, parse_lean_imports_file


KEY_ROOT = "impact:v1:"
SETTLEMENT_PREFIX = KEY_ROOT + "s:"
REWARD_PREFIX = KEY_ROOT + "r:"
# Keep the indexed range between the reward and settlement namespaces.
# Punctuation order differs between C and en_US.utf8, so ':' and ';'
# cannot delimit the range. Exclude unrelated keys inside it explicitly.
_REWARD_FILTER = "key >= ? AND key < ? AND substr(key, 1, ?) = ?"
_REWARD_PARAMS = (REWARD_PREFIX, SETTLEMENT_PREFIX, len(REWARD_PREFIX), REWARD_PREFIX)
_reward_presence = {}


def tables_ready(conn):
    """The shared settings table owns all impact records; no DDL is needed."""
    # Pooled PostgreSQL readers may have a desk projection as their read schema.
    return conn.execute("PRAGMA main.table_info(control_plane_settings)").fetchone() is not None


def module_from_path(path):
    p = str(path).replace("\\", "/")
    if p.startswith("lean/"):
        p = p[5:]
    return p.removesuffix(".lean").replace("/", ".")


def direct_imports(sources):
    """Return newly imported module names and their source files, without recursion."""
    own_modules = {
        module_from_path(path)
        for path in sources
        if str(path).replace("\\", "/").endswith(".lean")
    }
    found = {}
    for path, value in sources.items():
        name = str(path).replace("\\", "/")
        if not name.endswith(".lean"):
            continue
        if isinstance(value, Path):
            imported_names = parse_lean_imports_file(value)
        else:
            raw = value
            text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
            imported_names = parse_lean_imports(text)
        for imported in imported_names:
            if imported not in own_modules:
                found.setdefault(imported, []).append(module_from_path(name))
    return {name: sorted(set(parents)) for name, parents in sorted(found.items())}


def _resolve_uid(conn, handle):
    if not handle:
        return None
    try:
        row = conn.execute(
            """SELECT github_uid FROM actor_identities
               WHERE lower(handle)=lower(?) AND github_uid > 0
               ORDER BY updated_at DESC LIMIT 1""",
            (handle,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row is not None else None


def _sid(desk, task_id, statement_sha256):
    return hashlib.sha256(f"{desk}\n{task_id}\n{statement_sha256}".encode("utf-8")).hexdigest()[:32]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _put_setting(conn, key, value, now, note):
    conn.execute(
        """INSERT INTO control_plane_settings(key,value_json,note,updated_by,updated_at)
           VALUES(?,?,?,'impact_score',?)
           ON CONFLICT(key) DO UPDATE SET
             value_json=excluded.value_json, note=excluded.note,
             updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (key, _json(value), note[:240], now),
    )
    if key.startswith(REWARD_PREFIX):
        owner = getattr(conn, "_db", conn)
        cache_key = _cache_key(owner)
        if cache_key is not None:
            _reward_presence[cache_key] = (time.monotonic(), True)


def _get_setting(conn, key):
    row = conn.execute("SELECT value_json FROM control_plane_settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row is not None else None


def settle(conn, *, desk, task_id, statement_sha256, proof_submission_id,
           proof_module, proof_sha256, base_points, sources, now):
    """Idempotently settle one accepted task version inside the caller's transaction."""
    if not tables_ready(conn):
        return {"status": "unavailable"}
    sid = _sid(desk, task_id, statement_sha256)
    key = SETTLEMENT_PREFIX + sid
    old = _get_setting(conn, key)
    if old is not None and old.get("status") == "settled":
        return old
    if old is not None:
        conn.execute("DELETE FROM control_plane_settings WHERE key LIKE ?", (REWARD_PREFIX + sid + ":%",))

    direct = direct_imports(sources)
    mapped = {}
    if direct:
        marks = ",".join("?" for _ in direct)
        for row in conn.execute(
            f"""SELECT v.module, v.submission_id, s.handle
                FROM verified_proofs v LEFT JOIN submissions s ON s.id=v.submission_id
                WHERE v.module IN ({marks})""",
            tuple(direct),
        ).fetchall():
            mapped[row[0]] = (row[1], row[2])

    imports = []
    seen_uids = {}
    unresolved = []
    for module in direct:
        proof = mapped.get(module)
        if proof is None:
            continue  # Lean / Mathlib / any module outside our verified vault.
        submission_id, handle = proof
        if submission_id == proof_submission_id or module == proof_module:
            continue
        handle = handle or ""
        uid = _resolve_uid(conn, handle)
        status = "eligible" if uid else "unresolved"
        if not uid:
            unresolved.append(module)
        imports.append({"module": module, "submission_id": submission_id,
                        "github_uid": uid, "handle": handle, "status": status})
        if uid:
            seen_uids.setdefault(uid, handle)

    record = {
        "id": "impact_" + sid, "status": "pending", "reason": "",
        "desk": desk, "task_id": task_id, "statement_sha256": statement_sha256,
        "proof_submission_id": proof_submission_id, "proof_module": proof_module,
        "proof_sha256": proof_sha256, "base_points": int(base_points),
        "contributor_count": 0, "created_at": old["created_at"] if old else now,
        "settled_at": None, "imports": imports, "rewards": [],
    }
    if unresolved:
        record["status"] = "pending_author"
        record["reason"] = "未确认贡献者账号: " + ", ".join(sorted(unresolved))
        _put_setting(conn, key, record, now, f"{desk}:{task_id}")
        return record

    if not imports:
        # By far the common case. Do not add a row on every ordinary solved task;
        # with no previous code imported there is no evidence to display or pay.
        record.update(status="settled", settled_at=now)
        return record

    count = len(seen_uids)
    rewards = []
    for uid, handle in seen_uids.items():
        reward = {"github_uid": int(uid), "handle": handle, "numerator": int(base_points),
                  "denominator": count}
        rewards.append(reward)
        _put_setting(conn, REWARD_PREFIX + sid + ":" + str(uid), {**reward, "credited_at": now}, now, f"{desk}:{task_id}")
    record.update(status="settled", contributor_count=count, settled_at=now, rewards=rewards)
    _put_setting(conn, key, record, now, f"{desk}:{task_id}")
    return record


def task_impact(conn, desk, task_id, statement_sha256):
    if not tables_ready(conn):
        return None
    return _get_setting(conn, SETTLEMENT_PREFIX + _sid(desk, task_id, statement_sha256))


def _reward_records(conn, *, desk=None):
    sql = "SELECT value_json FROM main.control_plane_settings WHERE " + _REWARD_FILTER
    params = _REWARD_PARAMS
    if desk is not None:
        # All v1 rewards were written with a "<desk>:<task>" note. Match
        # the exact prefix, including the separator and any literal underscores.
        prefix = desk + ":"
        sql += " AND substr(note, 1, ?) = ?"
        params += (len(prefix), prefix)
    for row in conn.execute(sql, params):
        yield json.loads(row[0])


def site_totals(conn, now):
    """Aggregate small per-recipient records without loading settlement evidence."""
    if not _has_any_rewards(conn):
        return {}
    out = {}
    for reward in _reward_records(conn):
        if reward["credited_at"] > now:
            continue
        uid = int(reward["github_uid"])
        value = reward["numerator"] / reward["denominator"]
        item = out.setdefault(uid, {
            "handle": reward["handle"], "total": 0.0, "hour": 0.0,
            "count": 0, "hour_count": 0, "latest": reward["credited_at"],
        })
        item["total"] += value
        item["count"] += 1
        item["handle"] = reward["handle"] or item["handle"]
        item["latest"] = max(item["latest"], reward["credited_at"])
        if reward["credited_at"] >= now - 3600:
            item["hour"] += value
            item["hour_count"] += 1
    return out


def handle_totals(conn, now, *, desk=None):
    """Group credits by handle. Standalone legacy databases already hold one desk."""
    if not _has_any_rewards(conn):
        return {}
    out = {}
    for reward in _reward_records(conn, desk=desk):
        if reward["credited_at"] > now:
            continue
        key = reward["handle"].lower()
        value = reward["numerator"] / reward["denominator"]
        item = out.setdefault(key, {
            "handle": reward["handle"], "total": 0.0, "hour": 0.0,
            "count": 0, "hour_count": 0, "latest": 0, "hour_latest": 0,
        })
        item["total"] += value
        item["count"] += 1
        item["latest"] = max(item["latest"], reward["credited_at"])
        if reward["credited_at"] >= now - 3600:
            item["hour"] += value
            item["hour_count"] += 1
            item["hour_latest"] = max(item["hour_latest"], reward["credited_at"])
    return out


def _has_any_rewards(conn):
    """Short process-local negative cache; the website runs one core per process."""
    current = time.monotonic()
    owner = getattr(conn, "_db", conn)
    key = _cache_key(owner)
    cached = _reward_presence.get(key) if key is not None else None
    if cached is not None and current - cached[0] < 30:
        return cached[1]
    present = False
    if tables_ready(conn):
        present = conn.execute(
            "SELECT 1 FROM main.control_plane_settings WHERE " + _REWARD_FILTER + " LIMIT 1",
            _REWARD_PARAMS,
        ).fetchone() is not None
    if key is not None:
        _reward_presence[key] = (current, present)
    return present


def _cache_key(owner):
    if isinstance(owner, sqlite3.Connection):
        try:
            rows = owner.execute("PRAGMA database_list").fetchall()
            path = next((row[2] for row in rows if row[1] == "main"), "")
            if path:
                return ("sqlite", path)
        except sqlite3.Error:
            pass
        return None
    # A pool checkout creates a new wrapper each time. Share invalidation
    # with the writer and keep independent workspace generations separate.
    if getattr(owner, "schema", None) and getattr(owner, "workspace", None):
        return ("postgres", owner.schema, owner.workspace)
    return None
