"""One-hop Lean import impact credits stored in the existing settings table.

Only source files received with an accepted proof are scanned. Imported modules
are never opened recursively, and no compiler or CI callback is required.
The JSON records live in ``control_plane_settings`` so PostgreSQL production
cores do not need a schema migration before using the feature.
"""

from fractions import Fraction
from pathlib import Path
import hashlib
import json
import sqlite3
import time

from .dep_overlay import parse_lean_imports, parse_lean_imports_file


KEY_ROOT = "impact:v1:"
SETTLEMENT_PREFIX = KEY_ROOT + "s:"
SETTLEMENT_UPPER = KEY_ROOT + "t:"
REWARD_PREFIX = KEY_ROOT + "r:"
# Keep the indexed range between the reward and settlement namespaces.
# Punctuation order differs between C and en_US.utf8, so ':' and ';'
# cannot delimit the range. Exclude unrelated keys inside it explicitly.
_REWARD_FILTER = "key >= ? AND key < ? AND substr(key, 1, ?) = ?"
_REWARD_PARAMS = (REWARD_PREFIX, SETTLEMENT_PREFIX, len(REWARD_PREFIX), REWARD_PREFIX)
_SETTLEMENT_FILTER = "key >= ? AND key < ? AND substr(key, 1, ?) = ?"
_SETTLEMENT_PARAMS = (SETTLEMENT_PREFIX, SETTLEMENT_UPPER, len(SETTLEMENT_PREFIX), SETTLEMENT_PREFIX)
_reward_presence = {}
_tables_ready_cache = {}

# Built-in system/automation accounts and non-contributor submission prefixes
# (library imports, automatic assemblies, historical seeds) never receive
# personal impact rewards and must not block co-imported human authors.
SYSTEM_HANDLES = frozenset({
    "catalogue-admin",
    "owner-admin",
    "staging-admin",
    "task-publisher",
    "system",
})
SYSTEM_SUBMISSION_IDS = frozenset({"seed"})
SYSTEM_SUBMISSION_PREFIXES = ("lib:", "asm:", "legacy_asm:")


def tables_ready(conn):
    """The shared settings table owns all impact records; no DDL is needed."""
    owner = getattr(conn, "_db", conn)
    is_pg = getattr(owner, "pg", None) is not None
    key = _cache_key(owner) if is_pg else None
    if key is not None and _tables_ready_cache.get(key):
        return True
    # Pooled PostgreSQL readers may have a desk projection as their read schema.
    ready = conn.execute("PRAGMA main.table_info(control_plane_settings)").fetchone() is not None
    if ready and key is not None:
        _tables_ready_cache[key] = True
    return ready


def _table_columns(conn, table):
    """Inspect a main-schema table without raising errors inside PostgreSQL transactions."""
    return {row[1] for row in conn.execute(f"PRAGMA main.table_info({table})").fetchall()}


def _is_system_source(submission_id, handle):
    sub = str(submission_id or "").strip()
    norm_handle = str(handle or "").strip().lower()
    return (
        sub in SYSTEM_SUBMISSION_IDS
        or sub.startswith(SYSTEM_SUBMISSION_PREFIXES)
        or norm_handle in SYSTEM_HANDLES
    )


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


def _resolve_handle_by_uid(conn, uid, *, actor_cols=None):
    if not uid or int(uid) <= 0:
        return ""
    cols = _table_columns(conn, "actor_identities") if actor_cols is None else actor_cols
    if "github_uid" not in cols or "handle" not in cols:
        return ""
    order_sql = " ORDER BY updated_at DESC" if "updated_at" in cols else ""
    row = conn.execute(
        f"SELECT handle FROM main.actor_identities WHERE github_uid=?{order_sql} LIMIT 1",
        (int(uid),),
    ).fetchone()
    return str(row[0]).strip() if row is not None and row[0] else ""


def _resolve_uid(conn, handle, *, desk=None, task_id=None, actor_cols=None, lease_cols=None):
    norm_handle = str(handle or "").strip()
    if not norm_handle:
        return None
    a_cols = _table_columns(conn, "actor_identities") if actor_cols is None else actor_cols
    if "github_uid" in a_cols and "handle" in a_cols:
        order_sql = " ORDER BY updated_at DESC" if "updated_at" in a_cols else ""
        row = conn.execute(
            f"""SELECT github_uid FROM main.actor_identities
                WHERE lower(handle)=lower(?) AND github_uid > 0{order_sql} LIMIT 1""",
            (norm_handle,),
        ).fetchone()
        if row is not None:
            return int(row[0])

    # Fallback to historical Desk leases so contributors who submitted before
    # actor_identities existed—or who later renamed their GitHub handle—still resolve.
    l_cols = _table_columns(conn, "goldbach_leases") if lease_cols is None else lease_cols
    if "github_uid" in l_cols and "handle" in l_cols:
        order_parts = [f"{col} DESC" for col in ("finished_at", "claimed_at") if col in l_cols]
        order_sql = (" ORDER BY " + ", ".join(order_parts)) if order_parts else ""
        if "desk" in l_cols and "gap" in l_cols and desk and task_id:
            row = conn.execute(
                f"""SELECT github_uid FROM main.goldbach_leases
                    WHERE desk=? AND gap=? AND lower(handle)=lower(?) AND github_uid > 0{order_sql} LIMIT 1""",
                (desk, task_id, norm_handle),
            ).fetchone()
            if row is not None:
                return int(row[0])
        elif "gap" in l_cols and task_id:
            row = conn.execute(
                f"""SELECT github_uid FROM main.goldbach_leases
                    WHERE gap=? AND lower(handle)=lower(?) AND github_uid > 0{order_sql} LIMIT 1""",
                (task_id, norm_handle),
            ).fetchone()
            if row is not None:
                return int(row[0])
        row = conn.execute(
            f"""SELECT github_uid FROM main.goldbach_leases
                WHERE lower(handle)=lower(?) AND github_uid > 0{order_sql} LIMIT 1""",
            (norm_handle,),
        ).fetchone()
        if row is not None:
            return int(row[0])
    return None


def _resolve_solver_identity(conn, proof_submission_id, proof_handle, proof_github_uid, *,
                             desk=None, task_id=None, actor_cols=None, lease_cols=None, sub_cols=None):
    handle = str(proof_handle or "").strip()
    if not handle and proof_submission_id:
        s_cols = _table_columns(conn, "submissions") if sub_cols is None else sub_cols
        if "id" in s_cols and "handle" in s_cols:
            row = conn.execute(
                "SELECT handle FROM main.submissions WHERE id=?",
                (proof_submission_id,),
            ).fetchone()
            if row is not None and row[0]:
                handle = str(row[0]).strip()
    uid = int(proof_github_uid) if proof_github_uid and int(proof_github_uid) > 0 else None
    if uid is None and handle and handle.lower() not in SYSTEM_HANDLES:
        uid = _resolve_uid(
            conn, handle, desk=desk, task_id=task_id,
            actor_cols=actor_cols, lease_cols=lease_cols,
        )
    return uid, handle


def _is_self_author(uid, handle, solver_uid, solver_handle):
    if solver_uid and uid and int(uid) == int(solver_uid):
        return True
    if solver_handle and handle and str(handle).strip().lower() == str(solver_handle).strip().lower():
        return True
    return False


def _sid(desk, task_id, statement_sha256):
    return hashlib.sha256(f"{desk}\n{task_id}\n{statement_sha256}".encode("utf-8")).hexdigest()[:32]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _invalidate_reward_cache(conn, present=None):
    owner = getattr(conn, "_db", conn)
    cache_key = _cache_key(owner)
    if cache_key is not None:
        if present is None:
            _reward_presence.pop(cache_key, None)
        else:
            _reward_presence[cache_key] = (time.monotonic(), bool(present))


def _put_setting(conn, key, value, now, note):
    conn.execute(
        """INSERT INTO main.control_plane_settings(key,value_json,note,updated_by,updated_at)
           VALUES(?,?,?,'impact_score',?)
           ON CONFLICT(key) DO UPDATE SET
             value_json=excluded.value_json, note=excluded.note,
             updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
        (key, _json(value), note[:240], now),
    )
    if key.startswith(REWARD_PREFIX):
        _invalidate_reward_cache(conn, present=True)


def _delete_rewards(conn, sid):
    prefix = REWARD_PREFIX + sid + ":"
    cur = conn.execute(
        "DELETE FROM main.control_plane_settings WHERE " + _REWARD_FILTER + " AND substr(key, 1, ?) = ?",
        (*_REWARD_PARAMS, len(prefix), prefix),
    )
    if cur.rowcount:
        _invalidate_reward_cache(conn, present=None)


def _get_setting(conn, key):
    row = conn.execute("SELECT value_json FROM main.control_plane_settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row is not None else None


def _settlement_signature(record):
    if record is None:
        return None
    return (
        record.get("status"),
        record.get("reason"),
        record.get("contributor_count"),
        record.get("rewards"),
        record.get("imports"),
    )


def _settle_modules(conn, *, desk, task_id, statement_sha256, proof_submission_id,
                    proof_module, proof_sha256, base_points, direct_modules, now,
                    proof_handle=None, proof_github_uid=None,
                    force=False, dry_run=False, preserve_settled_at=False):
    if not tables_ready(conn):
        return {"status": "unavailable"}
    sid = _sid(desk, task_id, statement_sha256)
    key = SETTLEMENT_PREFIX + sid
    old = _get_setting(conn, key)
    if old is not None and old.get("status") == "settled" and not force:
        return old

    direct = sorted({str(mod).strip() for mod in direct_modules if str(mod).strip()})
    actor_cols = _table_columns(conn, "actor_identities")
    lease_cols = _table_columns(conn, "goldbach_leases")
    sub_cols = _table_columns(conn, "submissions")
    vp_cols = _table_columns(conn, "verified_proofs")

    mapped = {}
    if direct and "module" in vp_cols and "submission_id" in vp_cols:
        marks = ",".join("?" for _ in direct)
        desk_expr = "v.desk" if "desk" in vp_cols else "NULL"
        task_expr = "v.task_id" if "task_id" in vp_cols else "NULL"
        join_sql = (
            "LEFT JOIN main.submissions s ON s.id=v.submission_id"
            if ("id" in sub_cols and "handle" in sub_cols) else ""
        )
        handle_expr = "s.handle" if join_sql else "NULL"
        for row in conn.execute(
            f"""SELECT v.module, v.submission_id, {handle_expr}, {desk_expr}, {task_expr}
                FROM main.verified_proofs v {join_sql}
                WHERE v.module IN ({marks})""",
            tuple(direct),
        ).fetchall():
            mapped[row[0]] = (row[1], row[2], row[3], row[4])

    solver_uid, solver_handle = _resolve_solver_identity(
        conn, proof_submission_id, proof_handle, proof_github_uid,
        desk=desk, task_id=task_id, actor_cols=actor_cols, lease_cols=lease_cols, sub_cols=sub_cols,
    )

    imports = []
    seen_uids = {}
    unresolved = []
    for module in direct:
        proof = mapped.get(module)
        if proof is None:
            continue  # Lean / Mathlib / any module outside our verified vault.
        submission_id, raw_handle, src_desk, src_task_id = proof
        if submission_id == proof_submission_id or module == proof_module:
            continue
        handle = str(raw_handle or "").strip()
        if _is_system_source(submission_id, handle):
            imports.append({
                "module": module, "submission_id": submission_id,
                "github_uid": None, "handle": handle, "status": "system",
            })
            continue
        uid = _resolve_uid(
            conn, handle, desk=src_desk, task_id=src_task_id,
            actor_cols=actor_cols, lease_cols=lease_cols,
        )
        canonical_handle = _resolve_handle_by_uid(conn, uid, actor_cols=actor_cols) if uid else ""
        display_handle = canonical_handle or handle
        if _is_self_author(uid, handle, solver_uid, solver_handle) or _is_self_author(
            uid, display_handle, solver_uid, solver_handle
        ):
            imports.append({
                "module": module, "submission_id": submission_id,
                "github_uid": uid, "handle": display_handle, "status": "self",
            })
            continue
        if not uid:
            unresolved.append(module)
            imports.append({
                "module": module, "submission_id": submission_id,
                "github_uid": None, "handle": handle, "status": "unresolved",
            })
            continue
        imports.append({
            "module": module, "submission_id": submission_id,
            "github_uid": uid, "handle": display_handle, "status": "eligible",
        })
        seen_uids.setdefault(uid, display_handle)

    pts = max(0, int(base_points))
    effective_at = (
        int(old["settled_at"])
        if (preserve_settled_at and old is not None and old.get("settled_at") is not None)
        else now
    )
    record = {
        "id": "impact_" + sid, "status": "pending", "reason": "",
        "desk": desk, "task_id": task_id, "statement_sha256": statement_sha256,
        "proof_submission_id": proof_submission_id, "proof_module": proof_module,
        "proof_sha256": proof_sha256, "base_points": pts,
        "contributor_count": 0,
        "created_at": old["created_at"] if (old is not None and old.get("created_at") is not None) else now,
        "settled_at": None, "imports": imports, "rewards": [],
    }
    if solver_handle:
        record["proof_handle"] = solver_handle

    if unresolved:
        record["status"] = "pending_author"
        record["reason"] = "未确认贡献者账号: " + ", ".join(sorted(unresolved))
        if not dry_run and _settlement_signature(old) != _settlement_signature(record):
            if old is not None:
                _delete_rewards(conn, sid)
            _put_setting(conn, key, record, now, f"{desk}:{task_id}")
        return record

    if not seen_uids or pts <= 0:
        record.update(status="settled", contributor_count=0, reason="", settled_at=effective_at, rewards=[])
        # Common case on fresh proofs with no payable external imports: avoid bloating settings.
        # When re-settling an existing record (e.g., pending_author or self-citation cleanup),
        # persist the cleared settled record and delete any stale reward rows.
        if not dry_run and old is not None and _settlement_signature(old) != _settlement_signature(record):
            _delete_rewards(conn, sid)
            _put_setting(conn, key, record, now, f"{desk}:{task_id}")
        return record

    count = len(seen_uids)
    rewards = [
        {"github_uid": int(uid), "handle": handle, "numerator": pts, "denominator": count}
        for uid, handle in seen_uids.items()
    ]
    record.update(status="settled", contributor_count=count, reason="", settled_at=effective_at, rewards=rewards)
    if not dry_run and _settlement_signature(old) != _settlement_signature(record):
        if old is not None:
            _delete_rewards(conn, sid)
        for reward in rewards:
            _put_setting(
                conn,
                REWARD_PREFIX + sid + ":" + str(reward["github_uid"]),
                {**reward, "desk": desk, "task_id": task_id, "credited_at": effective_at},
                now,
                f"{desk}:{task_id}",
            )
        _put_setting(conn, key, record, now, f"{desk}:{task_id}")
    return record


def record_settlement_error(conn, *, desk, task_id, statement_sha256, proof_submission_id,
                            proof_module, proof_sha256, base_points, reason, now,
                            proof_handle=None, entry_file="", lean_files=None):
    """Persist a recoverable settlement_error marker when post-commit settlement fails."""
    if not tables_ready(conn):
        return None
    sid = _sid(desk, task_id, statement_sha256)
    key = SETTLEMENT_PREFIX + sid
    old = _get_setting(conn, key)
    if old is not None and old.get("status") == "settled":
        return old
    files = [str(f).strip() for f in (lean_files or ()) if str(f).strip()]
    if entry_file and entry_file not in files:
        files.insert(0, str(entry_file))
    record = {
        "id": "impact_" + sid, "status": "settlement_error",
        "reason": str(reason or "settlement_failed")[:500],
        "desk": desk, "task_id": task_id, "statement_sha256": statement_sha256,
        "proof_submission_id": proof_submission_id, "proof_module": proof_module,
        "proof_sha256": proof_sha256, "base_points": max(0, int(base_points)),
        "contributor_count": 0,
        "created_at": old["created_at"] if (old is not None and old.get("created_at") is not None) else now,
        "settled_at": None, "imports": [], "rewards": [],
        "entry_file": str(entry_file or ""), "lean_files": files,
    }
    if proof_handle:
        record["proof_handle"] = str(proof_handle).strip()
    _put_setting(conn, key, record, now, f"{desk}:{task_id}")
    return record


def settle(conn, *, desk, task_id, statement_sha256, proof_submission_id,
           proof_module, proof_sha256, base_points, sources, now,
           proof_handle=None, proof_github_uid=None, force=False):
    """Idempotently settle one accepted task version inside the caller's transaction."""
    if not tables_ready(conn):
        return {"status": "unavailable"}
    sid = _sid(desk, task_id, statement_sha256)
    if not force:
        old = _get_setting(conn, SETTLEMENT_PREFIX + sid)
        if old is not None and old.get("status") == "settled":
            return old
    direct = direct_imports(sources)
    return _settle_modules(
        conn, desk=desk, task_id=task_id, statement_sha256=statement_sha256,
        proof_submission_id=proof_submission_id, proof_module=proof_module,
        proof_sha256=proof_sha256, base_points=base_points,
        direct_modules=direct.keys(), now=now,
        proof_handle=proof_handle, proof_github_uid=proof_github_uid,
        force=force,
    )


def list_settlements(conn, *, status=None, desk=None, task_id=None, limit=200):
    """List stored impact settlement records from control_plane_settings."""
    if not tables_ready(conn):
        return []
    sql = "SELECT value_json FROM main.control_plane_settings WHERE " + _SETTLEMENT_FILTER
    params = _SETTLEMENT_PARAMS
    if desk:
        prefix = str(desk) + ":"
        sql += " AND substr(note, 1, ?) = ?"
        params += (len(prefix), prefix)
    out = []
    for row in conn.execute(sql, params).fetchall():
        rec = json.loads(row[0])
        if status and rec.get("status") != status:
            continue
        if desk and rec.get("desk") != desk:
            continue
        if task_id and rec.get("task_id") != task_id:
            continue
        out.append(rec)
    out.sort(key=lambda r: (int(r.get("created_at") or 0), str(r.get("id") or "")), reverse=True)
    if limit is not None and limit > 0:
        out = out[: int(limit)]
    return out


def resettle(conn, *, now, desk=None, task_id=None, status="pending_author",
             force=False, dry_run=False, limit=500, source_loader=None):
    """Re-evaluate stored impact settlements using their recorded direct imports.

    By default only ``pending_author`` settlements are re-evaluated. Pass
    ``status="settlement_error"`` (or ``status=None``) with a ``source_loader``
    callback to recover failed settlements from stored submission files, or
    pass ``force=True`` to also re-evaluate already-settled records while
    preserving their original ``settled_at`` timestamp.
    """
    if not tables_ready(conn):
        return {"status": "unavailable", "examined": 0, "changed": 0, "items": []}
    records = list_settlements(conn, status=status, desk=desk, task_id=task_id, limit=limit)
    examined = 0
    changed = 0
    newly_settled = 0
    still_pending = 0
    still_errored = 0
    cleared = 0
    affected_desks = set()
    items = []
    for old in records:
        if old.get("status") == "settled" and not force:
            continue
        examined += 1
        if old.get("status") == "settlement_error":
            sources = source_loader(old) if source_loader is not None else None
            if not sources:
                still_errored += 1
                items.append({
                    "id": old.get("id"),
                    "desk": old.get("desk"),
                    "task_id": old.get("task_id"),
                    "changed": False,
                    "before_status": old.get("status"),
                    "after_status": old.get("status"),
                    "before_rewards": old.get("rewards") or [],
                    "after_rewards": old.get("rewards") or [],
                    "reason": "missing submission source files for settlement_error recovery",
                })
                continue
            modules = list(direct_imports(sources).keys())
        else:
            modules = [
                item["module"]
                for item in (old.get("imports") or [])
                if isinstance(item, dict) and item.get("module")
            ]
        updated = _settle_modules(
            conn,
            desk=old["desk"],
            task_id=old["task_id"],
            statement_sha256=old["statement_sha256"],
            proof_submission_id=old.get("proof_submission_id") or "",
            proof_module=old.get("proof_module") or "",
            proof_sha256=old.get("proof_sha256") or "",
            base_points=int(old.get("base_points") or 0),
            direct_modules=modules,
            now=now,
            proof_handle=old.get("proof_handle"),
            force=force,
            dry_run=dry_run,
            preserve_settled_at=(old.get("status") == "settled"),
        )
        was_changed = _settlement_signature(old) != _settlement_signature(updated)
        if was_changed:
            changed += 1
            affected_desks.add(old["desk"])
        if updated.get("status") == "pending_author":
            still_pending += 1
        elif updated.get("status") == "settled":
            if old.get("status") != "settled" and updated.get("rewards"):
                newly_settled += 1
            elif not updated.get("rewards") and (old.get("rewards") or old.get("status") != "settled"):
                cleared += 1
        items.append({
            "id": old.get("id"),
            "desk": old.get("desk"),
            "task_id": old.get("task_id"),
            "changed": was_changed,
            "before_status": old.get("status"),
            "after_status": updated.get("status"),
            "before_rewards": old.get("rewards") or [],
            "after_rewards": updated.get("rewards") or [],
            "reason": updated.get("reason") or "",
        })
    return {
        "status": "ok",
        "dry_run": bool(dry_run),
        "force": bool(force),
        "examined": examined,
        "changed": changed,
        "newly_settled": newly_settled,
        "cleared": cleared,
        "still_pending": still_pending,
        "still_errored": still_errored,
        "affected_desks": sorted(affected_desks),
        "items": items,
    }


def task_impact(conn, desk, task_id, statement_sha256):
    if not tables_ready(conn):
        return None
    return _get_setting(conn, SETTLEMENT_PREFIX + _sid(desk, task_id, statement_sha256))


def _desk_where_clause(desk):
    if desk is None:
        return "", ()
    # All v1 rewards were written with a "<desk>:<task>" note. Match
    # the exact prefix, including the separator and any literal underscores.
    prefix = str(desk) + ":"
    return " AND substr(note, 1, ?) = ?", (len(prefix), prefix)


def user_total(conn, github_uid, now, *, desk=None):
    """Return exact Fraction impact earnings for one GitHub UID up to ``now``."""
    if not github_uid or int(github_uid) <= 0 or not _has_any_rewards(conn):
        return Fraction(0)
    desk_sql, desk_params = _desk_where_clause(desk)
    rows = conn.execute(
        f"""SELECT CAST(json_extract(value_json, '$.denominator') AS BIGINT) AS den,
                   SUM(CAST(json_extract(value_json, '$.numerator') AS BIGINT)) AS num
            FROM main.control_plane_settings
            WHERE {_REWARD_FILTER}{desk_sql}
              AND CAST(json_extract(value_json, '$.github_uid') AS BIGINT) = ?
              AND CAST(json_extract(value_json, '$.credited_at') AS BIGINT) <= ?
            GROUP BY 1""",
        (*_REWARD_PARAMS, *desk_params, int(github_uid), int(now)),
    ).fetchall()
    total = Fraction(0)
    for den, num in rows:
        if den and int(den) > 0 and num:
            total += Fraction(int(num), int(den))
    return total


def site_totals(conn, now):
    """Aggregate exact Fraction per-UID impact credits in SQL."""
    if not _has_any_rewards(conn):
        return {}
    hour_cutoff = int(now) - 3600
    rows = conn.execute(
        f"""SELECT CAST(json_extract(value_json, '$.github_uid') AS BIGINT) AS uid,
                   COALESCE(json_extract(value_json, '$.handle'), '') AS handle,
                   CAST(json_extract(value_json, '$.denominator') AS BIGINT) AS den,
                   SUM(CAST(json_extract(value_json, '$.numerator') AS BIGINT)) AS num,
                   SUM(CASE WHEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) >= ?
                            THEN CAST(json_extract(value_json, '$.numerator') AS BIGINT) ELSE 0 END) AS hour_num,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) >= ?
                            THEN 1 ELSE 0 END) AS hour_cnt,
                   MAX(CAST(json_extract(value_json, '$.credited_at') AS BIGINT)) AS latest
            FROM main.control_plane_settings
            WHERE {_REWARD_FILTER}
              AND CAST(json_extract(value_json, '$.credited_at') AS BIGINT) <= ?
            GROUP BY 1, 2, 3""",
        (hour_cutoff, hour_cutoff, *_REWARD_PARAMS, int(now)),
    ).fetchall()
    out = {}
    handle_marks = {}
    for uid, handle, den, num, hour_num, cnt, hour_cnt, latest in rows:
        if uid is None or not den or int(den) <= 0:
            continue
        uid = int(uid)
        den = int(den)
        latest = int(latest or 0)
        handle = str(handle or "")
        item = out.setdefault(uid, {
            "handle": handle, "total": Fraction(0), "hour": Fraction(0),
            "count": 0, "hour_count": 0, "latest": latest,
        })
        item["total"] += Fraction(int(num or 0), den)
        item["hour"] += Fraction(int(hour_num or 0), den)
        item["count"] += int(cnt or 0)
        item["hour_count"] += int(hour_cnt or 0)
        item["latest"] = max(item["latest"], latest)
        if handle:
            prev = handle_marks.get(uid)
            mark = (latest, handle)
            if prev is None or mark > prev:
                handle_marks[uid] = mark
                item["handle"] = handle
    return out


def handle_totals(conn, now, *, desk=None):
    """Group exact Fraction credits by handle in SQL."""
    if not _has_any_rewards(conn):
        return {}
    hour_cutoff = int(now) - 3600
    desk_sql, desk_params = _desk_where_clause(desk)
    rows = conn.execute(
        f"""SELECT lower(COALESCE(json_extract(value_json, '$.handle'), '')) AS handle_key,
                   COALESCE(json_extract(value_json, '$.handle'), '') AS handle,
                   CAST(json_extract(value_json, '$.denominator') AS BIGINT) AS den,
                   SUM(CAST(json_extract(value_json, '$.numerator') AS BIGINT)) AS num,
                   SUM(CASE WHEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) >= ?
                            THEN CAST(json_extract(value_json, '$.numerator') AS BIGINT) ELSE 0 END) AS hour_num,
                   COUNT(*) AS cnt,
                   SUM(CASE WHEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) >= ?
                            THEN 1 ELSE 0 END) AS hour_cnt,
                   MAX(CAST(json_extract(value_json, '$.credited_at') AS BIGINT)) AS latest,
                   COALESCE(MAX(CASE WHEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) >= ?
                                     THEN CAST(json_extract(value_json, '$.credited_at') AS BIGINT) END), 0) AS hour_latest
            FROM main.control_plane_settings
            WHERE {_REWARD_FILTER}{desk_sql}
              AND CAST(json_extract(value_json, '$.credited_at') AS BIGINT) <= ?
            GROUP BY 1, 2, 3""",
        (hour_cutoff, hour_cutoff, hour_cutoff, *_REWARD_PARAMS, *desk_params, int(now)),
    ).fetchall()
    out = {}
    handle_marks = {}
    for key, handle, den, num, hour_num, cnt, hour_cnt, latest, hour_latest in rows:
        if not den or int(den) <= 0:
            continue
        key = str(key or "")
        handle = str(handle or "")
        den = int(den)
        latest = int(latest or 0)
        hour_latest = int(hour_latest or 0)
        item = out.setdefault(key, {
            "handle": handle, "total": Fraction(0), "hour": Fraction(0),
            "count": 0, "hour_count": 0, "latest": 0, "hour_latest": 0,
        })
        item["total"] += Fraction(int(num or 0), den)
        item["hour"] += Fraction(int(hour_num or 0), den)
        item["count"] += int(cnt or 0)
        item["hour_count"] += int(hour_cnt or 0)
        item["latest"] = max(item["latest"], latest)
        item["hour_latest"] = max(item["hour_latest"], hour_latest)
        if handle:
            prev = handle_marks.get(key)
            mark = (latest, handle)
            if prev is None or mark > prev:
                handle_marks[key] = mark
                item["handle"] = handle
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
