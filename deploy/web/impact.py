"""One-hop Lean import impact credits.

Only the source files received with an accepted proof are scanned. Imported
modules are never opened recursively, and no compiler or CI callback is
required for this calculation.
"""

from pathlib import Path
import hashlib
import sqlite3

from .dep_overlay import parse_lean_imports


DDL = (
    """CREATE TABLE IF NOT EXISTS impact_settlements (
        id TEXT PRIMARY KEY,
        desk TEXT NOT NULL,
        task_id TEXT NOT NULL,
        statement_sha256 TEXT NOT NULL,
        proof_submission_id TEXT NOT NULL,
        proof_module TEXT NOT NULL,
        proof_sha256 TEXT NOT NULL,
        base_points INTEGER NOT NULL CHECK (base_points >= 0),
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        contributor_count INTEGER NOT NULL DEFAULT 0,
        created_at BIGINT NOT NULL,
        settled_at BIGINT,
        UNIQUE (desk, task_id, statement_sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS impact_imports (
        settlement_id TEXT NOT NULL REFERENCES impact_settlements(id) ON DELETE CASCADE,
        module TEXT NOT NULL,
        submission_id TEXT,
        github_uid BIGINT,
        handle TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        PRIMARY KEY (settlement_id, module)
    )""",
    """CREATE TABLE IF NOT EXISTS impact_rewards (
        settlement_id TEXT NOT NULL REFERENCES impact_settlements(id) ON DELETE CASCADE,
        github_uid BIGINT NOT NULL CHECK (github_uid > 0),
        handle TEXT NOT NULL DEFAULT '',
        numerator INTEGER NOT NULL CHECK (numerator >= 0),
        denominator INTEGER NOT NULL CHECK (denominator > 0),
        credited_at BIGINT NOT NULL,
        PRIMARY KEY (settlement_id, github_uid)
    )""",
    "CREATE INDEX IF NOT EXISTS impact_rewards_uid_time ON impact_rewards (github_uid, credited_at)",
    "CREATE INDEX IF NOT EXISTS impact_rewards_time ON impact_rewards (credited_at)",
    "CREATE INDEX IF NOT EXISTS impact_settlements_task ON impact_settlements (task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS impact_settlements_desk_task ON impact_settlements (desk, task_id, created_at)",
)


def ensure_schema(conn):
    for statement in DDL:
        conn.execute(statement)


def tables_ready(conn):
    """Read-only table check; never run DDL on a scoped PostgreSQL connection."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='impact_rewards'"
    ).fetchone() is not None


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
        raw = Path(value).read_bytes() if isinstance(value, Path) else value
        if isinstance(raw, str):
            text = raw
        else:
            text = bytes(raw).decode("utf-8", errors="replace")
        for imported in parse_lean_imports(text):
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


def _summary(row, imports=(), rewards=()):
    return {
        "id": row["id"],
        "status": row["status"],
        "reason": row["reason"],
        "task_id": row["task_id"],
        "statement_sha256": row["statement_sha256"],
        "base_points": int(row["base_points"]),
        "contributor_count": int(row["contributor_count"]),
        "created_at": row["created_at"],
        "settled_at": row["settled_at"],
        "imports": list(imports),
        "rewards": [
            {
                "github_uid": int(r["github_uid"]),
                "handle": r["handle"],
                "numerator": int(r["numerator"]),
                "denominator": int(r["denominator"]),
            }
            for r in rewards
        ],
    }


def _load(conn, settlement_id):
    row = conn.execute("SELECT * FROM impact_settlements WHERE id=?", (settlement_id,)).fetchone()
    imports = conn.execute(
        """SELECT module, submission_id, github_uid, handle, status
           FROM impact_imports WHERE settlement_id=? ORDER BY module""",
        (settlement_id,),
    ).fetchall()
    rewards = conn.execute(
        """SELECT github_uid, handle, numerator, denominator, credited_at
           FROM impact_rewards WHERE settlement_id=? ORDER BY handle, github_uid""",
        (settlement_id,),
    ).fetchall()
    return _summary(row, imports, rewards)


def settle(conn, *, desk, task_id, statement_sha256, proof_submission_id,
           proof_module, proof_sha256, base_points, sources, now):
    """Idempotently settle one accepted task version inside the caller's transaction."""
    sid = "impact_" + hashlib.sha256(
        f"{desk}\n{task_id}\n{statement_sha256}".encode("utf-8")
    ).hexdigest()[:32]
    old = conn.execute("SELECT * FROM impact_settlements WHERE id=?", (sid,)).fetchone()
    if old is not None and old["status"] == "settled":
        return _load(conn, sid)
    if old is not None:
        conn.execute("DELETE FROM impact_rewards WHERE settlement_id=?", (sid,))
        conn.execute("DELETE FROM impact_imports WHERE settlement_id=?", (sid,))
    else:
        conn.execute(
            """INSERT INTO impact_settlements
               (id, desk, task_id, statement_sha256, proof_submission_id, proof_module,
                proof_sha256, base_points, status, reason, contributor_count, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', 0, ?)""",
            (sid, desk, task_id, statement_sha256, proof_submission_id, proof_module,
             proof_sha256, int(base_points), now),
        )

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
            mapped[row["module"]] = row

    seen_uids = {}
    unresolved = []
    for module in direct:
        proof = mapped.get(module)
        if proof is None:
            continue  # Lean / Mathlib / any module outside our verified vault.
        submission_id = proof["submission_id"]
        if submission_id == proof_submission_id or module == proof_module:
            continue
        handle = proof["handle"] or ""
        uid = _resolve_uid(conn, handle)
        status = "eligible" if uid else "unresolved"
        if not uid:
            unresolved.append(module)
        conn.execute(
            """INSERT INTO impact_imports
               (settlement_id, module, submission_id, github_uid, handle, status)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (settlement_id, module) DO UPDATE SET
                 submission_id=excluded.submission_id, github_uid=excluded.github_uid,
                 handle=excluded.handle, status=excluded.status""",
            (sid, module, submission_id, uid, handle, status),
        )
        if uid:
            seen_uids.setdefault(uid, handle)

    if unresolved:
        conn.execute(
            """UPDATE impact_settlements
               SET status='pending_author', reason=?, contributor_count=0, settled_at=NULL
               WHERE id=?""",
            ("未确认贡献者账号: " + ", ".join(sorted(unresolved)), sid),
        )
        return _load(conn, sid)

    count = len(seen_uids)
    for uid, handle in seen_uids.items():
        conn.execute(
            """INSERT INTO impact_rewards
               (settlement_id, github_uid, handle, numerator, denominator, credited_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sid, uid, handle, int(base_points), count, now),
        )
    conn.execute(
        """UPDATE impact_settlements
           SET status='settled', reason='', contributor_count=?, settled_at=?
           WHERE id=?""",
        (count, now, sid),
    )
    return _load(conn, sid)


def task_impact(conn, task_id, desk=None):
    if not tables_ready(conn):
        return None
    sql = "SELECT * FROM impact_settlements WHERE task_id=?"
    args = [task_id]
    if desk is not None:
        sql += " AND desk=?"
        args.append(desk)
    row = conn.execute(sql + " ORDER BY created_at DESC, id LIMIT 1", tuple(args)).fetchone()
    return _load(conn, row["id"]) if row is not None else None


def site_totals(conn, now):
    """Aggregate in SQL: leaderboard refreshes must not materialize every reward row."""
    if not tables_ready(conn):
        return {}
    rows = conn.execute(
        """SELECT github_uid, MAX(handle) AS handle,
                  SUM(numerator * 1.0 / denominator) AS total,
                  SUM(CASE WHEN credited_at >= ? THEN numerator * 1.0 / denominator ELSE 0 END) AS hour,
                  COUNT(*) AS count,
                  SUM(CASE WHEN credited_at >= ? THEN 1 ELSE 0 END) AS hour_count,
                  MAX(credited_at) AS latest
           FROM impact_rewards WHERE credited_at <= ? GROUP BY github_uid""",
        (now - 3600, now - 3600, now),
    ).fetchall()
    return {
        int(row["github_uid"]): {
            "handle": row["handle"], "total": float(row["total"] or 0),
            "hour": float(row["hour"] or 0), "count": int(row["count"] or 0),
            "hour_count": int(row["hour_count"] or 0), "latest": row["latest"],
        }
        for row in rows
    }


def handle_totals(conn, now):
    """Totals by legacy desk handle, for the per-desk public_status view."""
    if not tables_ready(conn):
        return {}
    rows = conn.execute(
        """SELECT lower(handle) AS key, MAX(handle) AS handle,
                  SUM(numerator * 1.0 / denominator) AS total,
                  SUM(CASE WHEN credited_at >= ? THEN numerator * 1.0 / denominator ELSE 0 END) AS hour,
                  COUNT(*) AS count,
                  SUM(CASE WHEN credited_at >= ? THEN 1 ELSE 0 END) AS hour_count,
                  MAX(credited_at) AS latest,
                  COALESCE(MAX(CASE WHEN credited_at >= ? THEN credited_at END), 0) AS hour_latest
           FROM impact_rewards WHERE credited_at <= ? GROUP BY lower(handle)""",
        (now - 3600, now - 3600, now - 3600, now),
    ).fetchall()
    return {
        row["key"]: {
            "handle": row["handle"], "total": float(row["total"] or 0),
            "hour": float(row["hour"] or 0), "count": int(row["count"] or 0),
            "hour_count": int(row["hour_count"] or 0), "latest": row["latest"],
            "hour_latest": row["hour_latest"],
        }
        for row in rows
    }
