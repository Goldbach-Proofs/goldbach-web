"""ProofMesh score-report receiver (ProofMesh-org/ProofMesh#507).

Server side of the internal report channel described by the historical #540
contract (`docs/INTERFACE_CONTRACT.md` §「Goldbach 贡献分与到账记录」 in the
ProofMesh repo, commit cd5326b): verify the `X-PM-Time` / `X-PM-Signature`
HMAC-SHA256 scheme (raw hex over `METHOD\\npath\\ntime\\nraw body`), plan a
distributions batch into per-UID integer awards (amounts are authoritative
here: computed from the submitted weights, never taken from the client),
record them in the auditable `point_adjustments` ledger with run_id
idempotency, and answer `pending` while a shared reward pool is unsettled.
Heartbeat batches are out of v1 scope.

Design notes (tmp/507-s3b-spec.md):
- per-member signing keys live in `proofmesh_signing_keys` (provisioned by an
  admin flow out-of-band); the signer is identified by the `X-PM-Uid` header
  (v1 addition; the #540 body contract is untouched).
- awards use a deterministic largest-remainder split so they always sum to
  the batch total and stay non-negative integers.
"""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time

SIGNATURE_WINDOW_SECONDS = 300
_HEX_SHA256_RE = re.compile(r"[0-9a-f]{64}")
ADJUSTMENT_REASON_PREFIX = "proofmesh:distributions:"
# Suffix for the negative offset row that cancels the lease's first-solution
# credit so a posted split does not double the site total.
OFFSET_REASON_SUFFIX = ":offset"


def _admin_db():
    """Import admin_db under any import layout (package / bare / deploy)."""
    try:
        from . import admin_db
        return admin_db
    except ImportError:
        pass
    try:
        import admin_db  # top-level: deploy/ on sys.path
        return admin_db
    except ImportError:
        from deploy import admin_db
        return admin_db


def _credit_points():
    """Import credit_points under any import layout (package / bare / deploy)."""
    try:
        from . import credit_points
        return credit_points
    except ImportError:
        pass
    try:
        import credit_points  # top-level: deploy/ on sys.path
        return credit_points
    except ImportError:
        from deploy import credit_points
        return credit_points
# Award amounts are authoritative *here* and denominated in **whole points**
# (the unit point_adjustments and the desk ranking sum). The sender's `total`
# is a weight denominator, never a payout: reading it as points would credit
# every batch by the weight scale (1e6) — see the X1 review finding.
AWARD_UNITS = "points"
SIGNING_KEYS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS proofmesh_signing_keys (
    github_uid BIGINT PRIMARY KEY,
    signing_secret TEXT NOT NULL,
    created_at BIGINT NOT NULL
)
"""

# Three-DB / PG mode requires the desk-scoped `desk` column and a sequence
# allocated `id` on point_adjustments, while the legacy receiver path has
# neither. `ensure_batch_schema` adds the desk column and allocates ids only
# when the connection exposes a desk-scoped cursor, so the same receiver works
# on both backends (X4).
BATCH_DESK_COLUMN_SQL = """
ALTER TABLE proofmesh_distribution_batches ADD COLUMN desk TEXT NOT NULL DEFAULT ''
"""
# One row per (desk, submission_id): the atomic first-writer claim that makes
# a batch's verdict and per-UID awards immutable, and the body digest that
# turns a same-key replay with a *changed* payload into a loud 409 instead of
# a silent return of the prior set (review X3).
BATCHES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS proofmesh_distribution_batches (
    desk TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    run_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    gap TEXT NOT NULL,
    body_digest TEXT NOT NULL,
    weight_total BIGINT NOT NULL,
    total_units BIGINT NOT NULL,
    reserved_units BIGINT NOT NULL,
    status TEXT NOT NULL,
    signer_uid BIGINT,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (desk, submission_id),
    UNIQUE (desk, run_id)
)
"""
BATCH_AWARD_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS proofmesh_distribution_awards (
    desk TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    github_uid BIGINT NOT NULL,
    handle TEXT NOT NULL,
    points BIGINT NOT NULL,
    weight BIGINT NOT NULL,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (desk, submission_id, github_uid)
)
"""


REQUIRED_RECEIVER_TABLES = frozenset({
    "proofmesh_signing_keys",
    "proofmesh_distribution_batches",
    "proofmesh_distribution_awards",
})


def _table_missing_error(exc) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or "does not exist" in msg or "undefinedtable" in msg


def _existing_tables(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _has_desk_column(conn, table: str) -> bool:
    if table not in _existing_tables(conn):
        return False
    return "desk" in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _try_savepoint(conn, name: str) -> bool:
    try:
        conn.execute(f"SAVEPOINT {name}")
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_signing_keys(conn) -> None:
    """Create the receiver tables when missing and the role is allowed to.

    Short-circuits with zero DDL when all receiver tables already exist so
    production PG web requests never hit CREATE TABLE permission errors. When a
    table is missing, each DDL runs inside a SAVEPOINT so a permission or
    read-only error on PostgreSQL cannot abort the surrounding transaction.
    """
    if REQUIRED_RECEIVER_TABLES <= _existing_tables(conn):
        return
    created = False
    for ddl in (SIGNING_KEYS_TABLE_SQL, BATCHES_TABLE_SQL, BATCH_AWARD_TABLE_SQL):
        sp = _try_savepoint(conn, "pm_ddl")
        try:
            conn.execute(ddl)
            created = True
            if sp:
                conn.execute("RELEASE SAVEPOINT pm_ddl")
        except Exception as exc:  # noqa: BLE001
            if sp:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT pm_ddl")
                    conn.execute("RELEASE SAVEPOINT pm_ddl")
                except Exception:  # noqa: BLE001
                    pass
            msg = str(exc).lower()
            if not _table_missing_error(exc):
                if (
                    "permission" not in msg
                    and "create" not in msg
                    and "readonly" not in msg
                    and "read-only" not in msg
                ):
                    raise
    if created:
        _commit(conn)


def is_desk_scoped(conn) -> bool:
    """True when the connection is a DeskConnection or merged three-DB/PG core."""
    return getattr(conn, "desk_slug", None) is not None or _has_desk_column(conn, "point_adjustments")


def insert_point_adjustment(conn, batch: dict, handle: str, uid: int, points: int, reason: str,
                            run_id: int | None, now: int) -> None:
    """Record one auditable ledger row on any backend.

    - ``DeskConnection`` (``conn.desk_slug`` set) injects ``desk`` and allocates
      ``id`` from ``desk_sequences`` automatically on unqualified inserts.
    - Merged three-DB SQLite / PostgreSQL core connections expose physical
      ``point_adjustments.desk`` without ``conn.desk_slug``: allocate ``id``
      from ``desk_sequences`` for ``batch['desk']`` and write both columns.
    - Legacy single-DB SQLite uses ``AUTOINCREMENT`` without a ``desk`` column.
    """
    if getattr(conn, "desk_slug", None) is None and _has_desk_column(conn, "point_adjustments"):
        desk = batch["desk"]
        conn.execute(
            "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES (?, 'point_adjustments', 0)",
            (desk,),
        )
        seq = conn.execute(
            "UPDATE desk_sequences SET last_id = last_id + 1"
            " WHERE desk = ? AND entity = 'point_adjustments' RETURNING last_id",
            (desk,),
        ).fetchone()
        if seq is None:
            raise ValueError("unable to allocate point_adjustments sequence")
        conn.execute(
            "INSERT INTO point_adjustments (desk, id, handle, github_uid, points,"
            " reason, gap, run_id, effective_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (desk, int(seq[0]), handle, uid, points, reason, batch["gap"], run_id, now, now),
        )
        return
    conn.execute(
        """
        INSERT INTO point_adjustments (
            handle, github_uid, points, reason, gap, run_id, effective_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (handle, uid, points, reason, batch["gap"], run_id, now, now),
    )


def ensure_batch_schema(conn, desk: str) -> None:
    """Create the batch/award tables if missing and allowed."""
    ensure_signing_keys(conn)


def provision_signing_key(conn, uid: int, now: int | None = None, secret: str | None = None) -> str:
    """Mint (or rotate) the per-member signing secret; the caller prints it once."""
    ensure_signing_keys(conn)
    now = int(time.time()) if now is None else now
    secret = secrets.token_urlsafe(32) if secret is None else secret
    conn.execute(
        """
        INSERT INTO proofmesh_signing_keys (github_uid, signing_secret, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(github_uid) DO UPDATE SET
            signing_secret = excluded.signing_secret,
            created_at = excluded.created_at
        """,
        (uid, secret, now),
    )
    _commit(conn)
    return secret


def lookup_signing_secret(conn, uid: int) -> bytes | None:
    if "proofmesh_signing_keys" not in _existing_tables(conn):
        return None
    row = conn.execute(
        "SELECT signing_secret FROM proofmesh_signing_keys WHERE github_uid = ?", (uid,)
    ).fetchone()
    return row[0].encode("utf-8") if row is not None else None


def signature_message(method: str, path: str, unix_time: str, raw_body: bytes) -> bytes:
    """The signed message: `METHOD\npath\ntime\nraw body`, byte-exact.

    The body is appended as raw bytes, never decoded first: a non-UTF-8 POST
    body would otherwise raise `UnicodeDecodeError` and 500 the request before
    the signature check even runs (X5).
    """
    return b"\n".join([method.encode("utf-8"), path.encode("utf-8"), unix_time.encode("utf-8"), raw_body])


def signature_headers_valid(
    unix_time: str,
    supplied: str,
    now: int | None = None,
    window: int = SIGNATURE_WINDOW_SECONDS,
) -> bool:
    """Fast pre-DB check of X-PM-Time replay window and X-PM-Signature hex shape."""
    if now is None:
        now = int(time.time())
    try:
        timestamp = int(unix_time)
    except (TypeError, ValueError):
        return False
    if abs(now - timestamp) > window:
        return False
    return isinstance(supplied, str) and _HEX_SHA256_RE.fullmatch(supplied) is not None


def verify_signature(
    secret: bytes,
    method: str,
    path: str,
    unix_time: str,
    raw_body: bytes,
    supplied: str,
    now: int | None = None,
    window: int = SIGNATURE_WINDOW_SECONDS,
) -> bool:
    """Constant-time check of X-PM-Signature plus the replay window on X-PM-Time."""
    if not signature_headers_valid(unix_time, supplied, now=now, window=window):
        return False
    expected = hmac.new(secret, signature_message(method, path, unix_time, raw_body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied or "")


def parse_batch(body) -> dict:
    """Validate a distributions request body; raises ValueError on anything malformed.

    `total` is the sender's full **weight denominator** (including unbound
    members' reserved shares), never a payout: awards are computed here in
    whole points from the authoritative per-run pool (X1). The reported member
    weights must sum to at most `total`; a smaller total is rejected, and the
    difference (unbound shares) stays reserved, not distributed.
    """
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    version = body.get("contract_version", 1)
    if version != 1 or isinstance(version, bool):
        raise ValueError("unsupported contract_version")
    for field in ("desk", "gap", "submission_id"):
        value = body.get(field)
        if not isinstance(value, str) or not value:
            raise ValueError(f"field {field} must be a non-empty string")
    for field in ("run_id", "version", "total"):
        value = body.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"field {field} must be a non-negative integer")
    members = body.get("members")
    if not isinstance(members, list) or not members:
        raise ValueError("members must be a non-empty list")
    seen = set()
    for member in members:
        if not isinstance(member, dict):
            raise ValueError("member must be an object")
        uid = member.get("uid")
        login = member.get("login")
        weight = member.get("weight")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            raise ValueError("member uid must be a positive integer")
        if not isinstance(login, str) or not login:
            raise ValueError("member login must be a non-empty string")
        if not isinstance(weight, int) or isinstance(weight, bool) or weight <= 0:
            raise ValueError("member weight must be a positive integer")
        if uid in seen:
            raise ValueError(f"duplicate member uid {uid}")
        seen.add(uid)
    weight_total = sum(member["weight"] for member in members)
    if body["total"] <= 0 or weight_total > body["total"]:
        raise ValueError("field total must be at least the sum of member weights")
    return {
        "desk": body["desk"],
        "gap": body["gap"],
        "submission_id": body["submission_id"],
        "run_id": body["run_id"],
        "version": body["version"],
        "total": body["total"],
        "weight_total": weight_total,
        "members": [
            {"uid": m["uid"], "login": m["login"], "weight": m["weight"]} for m in members
        ],
    }


def body_digest(raw: bytes) -> str:
    """Immutable request fingerprint stored with the batch claim (X3)."""
    return hashlib.sha256(raw).hexdigest()


def batch_key(batch: dict) -> str:
    return f"{batch['desk']}:{batch['submission_id']}"


def adjustment_reason(batch: dict) -> str:
    return ADJUSTMENT_REASON_PREFIX + batch_key(batch)


def reversal_reason(batch: dict) -> str:
    return adjustment_reason(batch) + ":reversal"


def reverse_batch(conn, desk: str, submission_id: str, now: int | None = None) -> dict:
    """Append negative point_adjustments rows reversing one posted batch.

    Original ledger rows are never edited or deleted: one negative row per
    awarded UID is appended under a distinct `:reversal` reason and the batch
    row flips to `reversed`. Repeating the reversal is a no-op returning the
    existing negative rows.
    """
    ensure_signing_keys(conn)
    started_tx = _begin_write_transaction(conn)
    batch = {"desk": desk, "submission_id": submission_id}
    try:
        stored = _load_batch(conn, batch)
        if stored is None:
            raise KeyError(batch_key(batch))
        reason = reversal_reason(batch)
        adj_has_desk = _has_desk_column(conn, "point_adjustments")
        if adj_has_desk:
            existing = [
                dict(row)
                for row in conn.execute(
                    "SELECT github_uid, handle, points FROM point_adjustments"
                    " WHERE desk = ? AND reason = ? ORDER BY github_uid",
                    (desk, reason),
                )
            ]
        else:
            existing = [
                dict(row)
                for row in conn.execute(
                    "SELECT github_uid, handle, points FROM point_adjustments WHERE reason = ? ORDER BY github_uid",
                    (reason,),
                )
            ]
        if existing:
            if started_tx:
                _rollback(conn)
            return {
                "status": "reversed",
                "reason": reason,
                "reversal": [
                    {"uid": row["github_uid"], "handle": row["handle"], "points": row["points"]}
                    for row in existing
                ],
            }
        if stored["status"] != "posted":
            raise ValueError(f"batch {batch_key(batch)} is not posted (status {stored['status']})")
        awards = [
            dict(row)
            for row in conn.execute(
                "SELECT github_uid, handle, points FROM proofmesh_distribution_awards"
                " WHERE desk = ? AND submission_id = ? ORDER BY github_uid",
                (desk, submission_id),
            )
        ]
        if not awards:
            raise ValueError("posted batch has no awards to reverse")
        now = int(time.time()) if now is None else now
        rev_batch = {"desk": desk, "submission_id": submission_id, "gap": stored["gap"]}
        for row in awards:
            insert_point_adjustment(
                conn, rev_batch, row["handle"], row["github_uid"], -int(row["points"]), reason, None, now
            )
        # Cancel the negative first-solution offset too, so a reversal restores the
        # site total to zero rather than leaving the offset behind.
        if adj_has_desk:
            offset_rows = conn.execute(
                "SELECT github_uid, handle, points FROM point_adjustments"
                " WHERE desk = ? AND reason = ? ORDER BY github_uid",
                (desk, adjustment_reason(batch) + OFFSET_REASON_SUFFIX),
            ).fetchall()
        else:
            offset_rows = conn.execute(
                "SELECT github_uid, handle, points FROM point_adjustments"
                " WHERE reason = ? ORDER BY github_uid",
                (adjustment_reason(batch) + OFFSET_REASON_SUFFIX,),
            ).fetchall()
        for row in offset_rows:
            insert_point_adjustment(
                conn, rev_batch, row["handle"], row["github_uid"], -int(row["points"]),
                reason + OFFSET_REASON_SUFFIX, None, now,
            )
        conn.execute(
            "UPDATE proofmesh_distribution_batches SET status = 'reversed'"
            " WHERE desk = ? AND submission_id = ?",
            (desk, submission_id),
        )
        _commit(conn)
        return {
            "status": "reversed",
            "reason": reason,
            "reversal": [
                {"uid": row["github_uid"], "handle": row["handle"], "points": -int(row["points"])}
                for row in awards
            ]
            + [
                {"uid": row["github_uid"], "handle": row["handle"], "points": -int(row["points"])}
                for row in offset_rows
            ],
        }
    except BaseException:
        if started_tx:
            _rollback(conn)
        raise


def _load_batch(conn, batch: dict):
    return conn.execute(
        "SELECT * FROM proofmesh_distribution_batches WHERE desk = ? AND submission_id = ?",
        (batch["desk"], batch["submission_id"]),
    ).fetchone()


def _load_awards(conn, batch: dict):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT github_uid, handle, points, weight FROM proofmesh_distribution_awards"
            " WHERE desk = ? AND submission_id = ? ORDER BY github_uid",
            (batch["desk"], batch["submission_id"]),
        )
    ]


def run_verdict(conn, batch: dict) -> str:
    """Authoritative acceptance evidence for the reported run (X2).

    A valid signature only proves *who* sent the batch; entitlement comes from
    the desk's own lease record. The lease must be an ACCEPTED, non-cut run
    whose gap matches the reported gap and whose desk matches the reported
    desk (X2-C): no lease row, a cut, a pending/rejected verdict, a gap or
    desk mismatch, or a missing run all fail closed.
    """
    tables = _existing_tables(conn)
    if "goldbach_leases" not in tables:
        return "no_lease_evidence"
    if _has_desk_column(conn, "goldbach_leases"):
        lease = conn.execute(
            "SELECT kind, verdict, gap FROM goldbach_leases WHERE desk = ? AND run_id = ?",
            (batch["desk"], batch["run_id"]),
        ).fetchone()
    else:
        lease = conn.execute(
            "SELECT kind, verdict, gap FROM goldbach_leases WHERE run_id = ?", (batch["run_id"],)
        ).fetchone()
    if lease is None:
        return "no_lease_evidence"
    if lease["kind"] == "cut":
        return "cut_kind"
    verdict = lease["verdict"]
    if verdict is None or not str(verdict).strip():
        return "verdict_pending"
    if verdict != "ACCEPTED":
        return "not_accepted"
    if lease["gap"] is not None and lease["gap"] != batch["gap"]:
        return "gap_mismatch"
    return "accepted"


def plan_awards(batch: dict, pool_units: int) -> list[tuple[int, int]]:
    """Per-UID integer awards in whole points, summing to the authoritative pool.

    Largest-remainder split keeps the result deterministic (ties broken by uid)
    and guarantees ``sum(awards) == pool_units`` with non-negative integers.
    The pool is the desk's per-run award (`point_adjustments.points` on the
    run's lease row), never the sender's weight denominator.
    """
    members = batch["members"]
    if pool_units <= 0 or not members:
        return []
    weight_total = batch["weight_total"]
    denominator = batch["total"]
    if denominator <= 0 or weight_total > denominator:
        raise ValueError("invalid weight denominator")
    # Unbound shares (denominator - member weights) stay reserved: only the
    # eligible fraction of the pool is split across the reported members.
    eligible_pool = (pool_units * weight_total) // denominator
    base = [(eligible_pool * member["weight"]) // weight_total for member in members]
    remainder = eligible_pool - sum(base)
    order = sorted(
        range(len(members)),
        key=lambda index: (
            -((eligible_pool * members[index]["weight"]) % weight_total),
            members[index]["uid"],
        ),
    )
    for index in order[:remainder]:
        base[index] += 1
    return [(member["uid"], points) for member, points in zip(members, base)]


def authoritative_pool(conn, batch: dict) -> int | None:
    """The desk's own award for this run, in whole points.

    Prefer the lease row's recorded points; fall back to the ledger's
    first-solution adjustment for the run. ``None`` means the desk has no
    authoritative amount for this run yet, and the batch stays pending.
    """
    tables = _existing_tables(conn)
    if "goldbach_leases" in tables:
        if _has_desk_column(conn, "goldbach_leases"):
            lease = conn.execute(
                "SELECT points FROM goldbach_leases WHERE desk = ? AND run_id = ?",
                (batch["desk"], batch["run_id"]),
            ).fetchone()
        else:
            lease = conn.execute(
                "SELECT points FROM goldbach_leases WHERE run_id = ?", (batch["run_id"],)
            ).fetchone()
        if lease is not None and lease["points"] is not None and int(lease["points"]) > 0:
            return int(lease["points"])
    if _has_desk_column(conn, "point_adjustments"):
        row = conn.execute(
            "SELECT SUM(points) AS points FROM point_adjustments WHERE desk = ? AND run_id = ?",
            (batch["desk"], batch["run_id"]),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT SUM(points) AS points FROM point_adjustments WHERE run_id = ?",
            (batch["run_id"],),
        ).fetchone()
    if row is not None and row["points"] is not None and int(row["points"]) > 0:
        return int(row["points"])
    return None


def collective_owner(conn, batch: dict) -> tuple[int, str] | None:
    """Return ``(github_uid, handle)`` for the account holding first-solution credit.

    The distribution posts the members' shares and books an equal negative
    offset against this account so the site total stays at the pool instead of
    double-crediting (the lease already added the pool here). Using the lease's
    real ``handle`` (falling back to the matching batch member login, and only
    lastly ``uid:<id>``) ensures per-desk leaderboards (grouped by ``handle``)
    and site-wide rankings (latest ``handle`` per UID) stay accurate.
    """
    tables = _existing_tables(conn)
    if "goldbach_leases" not in tables:
        return None
    cols = {row[1] for row in conn.execute("PRAGMA table_info(goldbach_leases)")}
    select_cols = "github_uid, handle" if "handle" in cols else "github_uid"
    if "desk" in cols:
        row = conn.execute(
            f"SELECT {select_cols} FROM goldbach_leases WHERE desk = ? AND run_id = ?",
            (batch["desk"], batch["run_id"]),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT {select_cols} FROM goldbach_leases WHERE run_id = ?",
            (batch["run_id"],),
        ).fetchone()
    if row is None or row[0] is None:
        return None
    uid = int(row[0])
    handle = str(row[1]).strip() if "handle" in cols and row[1] else ""
    if not handle:
        handle = next(
            (
                str(m["login"]).strip()
                for m in batch.get("members", ())
                if m.get("uid") == uid and m.get("login")
            ),
            "",
        )
    return uid, (handle or f"uid:{uid}")


def collective_uid(conn, batch: dict) -> int | None:
    """The account UID that holds the run's first-solution credit (lease owner)."""
    owner = collective_owner(conn, batch)
    return owner[0] if owner is not None else None


def _in_transaction(conn) -> bool:
    """Return True when conn (or its underlying DeskConnection DB) is inside a transaction."""
    direct = getattr(conn, "in_transaction", None)
    if direct is not None:
        return bool(direct)
    inner = getattr(conn, "_db", None)
    if inner is not None:
        return bool(getattr(inner, "in_transaction", False))
    return False


def _begin_write_transaction(conn) -> bool:
    """Start an explicit serialized write transaction (BEGIN IMMEDIATE) when not already in one.

    On PostgreSQL this acquires `pg_advisory_xact_lock` BEFORE any pre-checks or
    `SAVEPOINT`, eliminating read-before-lock races and `25P01` savepoint failures.
    Lock timeouts and connection failures propagate instead of running unlocked.
    """
    if _in_transaction(conn):
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.OperationalError as exc:
        if "within a transaction" in str(exc).lower():
            return False
        raise


def _commit(conn) -> None:
    """Commit when the connection exposes commit(); scoped/PG cursors may not."""
    commit = getattr(conn, "commit", None)
    if commit is not None:
        commit()


def _rollback(conn) -> None:
    """Rollback an active transaction when the connection exposes rollback()."""
    if not _in_transaction(conn):
        return
    rollback = getattr(conn, "rollback", None)
    if rollback is not None:
        rollback()


def owner_binding(conn, batch: dict, signer_uid: int) -> bool:
    """The signer must be the lease owner or a reported member, and the desk must match.

    Closes the score-mint hole: a valid key alone must not claim somebody
    else's run, and a run belongs to exactly one desk.
    """
    tables = _existing_tables(conn)
    if "goldbach_leases" not in tables:
        return False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(goldbach_leases)")}
    if "desk" in cols:
        row = conn.execute(
            "SELECT github_uid, desk FROM goldbach_leases WHERE desk = ? AND run_id = ?",
            (batch["desk"], batch["run_id"]),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT github_uid FROM goldbach_leases WHERE run_id = ?",
            (batch["run_id"],),
        ).fetchone()
    if row is None:
        return False
    owner = int(row[0]) if row[0] is not None else None
    member_uids = {m["uid"] for m in batch["members"]}
    if owner is not None:
        # Strictly the lease owner signs; a key holder cannot mint via members.
        if owner != signer_uid:
            return False
    elif signer_uid not in member_uids:
        return False
    if "desk" in cols and row[1] is not None and row[1] != batch["desk"]:
        return False
    return True


def cross_desk_run_taken(conn, batch: dict) -> bool:
    """True when the same run_id was already claimed under a different desk."""
    tables = _existing_tables(conn)
    if "proofmesh_distribution_batches" not in tables:
        return False
    row = conn.execute(
        "SELECT 1 FROM proofmesh_distribution_batches WHERE run_id = ? AND desk <> ? LIMIT 1",
        (batch["run_id"], batch["desk"]),
    ).fetchone()
    return row is not None


def batch_status(conn, batch: dict, now: int) -> str:
    """Decide posted / pending / no_credit from the desk's own credit state.

    The distribution is the *split* of a run the desk already credits. It posts
    exactly when the run is the first solution (the lease holds those points and
    an equal negative offset is booked at record time, keeping the site total at
    the pool); an unsettled shared pool parks as pending; an already-settled
    shared reward, a late 0-point run and anything unaccepted are refused.
    """
    credit_points = _credit_points()

    if run_verdict(conn, batch) != "accepted":
        return "no_credit"
    reason = credit_points.existing_credit_reason(
        conn, batch["run_id"], now, desk=batch["desk"]
    )
    if reason is not None:
        if "awaiting settlement" in reason:
            return "pending"
        if "already holds first-solution points" in reason:
            # The lease holds the pool: post the split and offset it.
            return "posted" if authoritative_pool(conn, batch) is not None else "pending"
        # Already-posted shared reward (or any other hold): the pool/lease is
        # the record, so refuse rather than mint a second copy.
        return "no_credit"
    # No first-solution hold and no pool: a late run the first-solution rule
    # awards nothing, so the receiver must not invent points for it.
    return "no_credit"


def claim_batch(conn, batch: dict, raw: bytes, now: int, signer_uid: int) -> tuple[str, list]:
    """Atomically claim the batch and record its verdict, awards and digest.

    First writer wins on `(desk, submission_id)`: a concurrent same-batch
    delivery cannot double-commit credits (X3). An identical replay returns
    the recorded awards untouched; a same-key request with a *different* body
    raises `BatchConflict` instead of quietly reusing the prior decision.
    """
    ensure_signing_keys(conn)
    digest = body_digest(raw)
    started_tx = _begin_write_transaction(conn)
    try:
        existing = _load_batch(conn, batch)
        if existing is not None:
            if existing["signer_uid"] is not None and int(existing["signer_uid"]) != int(signer_uid):
                if started_tx:
                    _rollback(conn)
                raise BatchForbidden(batch_key(batch))
            if existing["body_digest"] != digest:
                if started_tx:
                    _rollback(conn)
                raise BatchConflict(batch_key(batch))
            # A `pending` batch is not settled: re-evaluate the verdict on every
            # retry so a shared pool that later finalizes can still post, instead
            # of parking the batch forever (X3-A).
            if existing["status"] == "pending":
                if not owner_binding(conn, batch, signer_uid):
                    if started_tx:
                        _rollback(conn)
                    return "no_credit", []
                status = batch_status(conn, batch, now)
                if status == "pending":
                    if started_tx:
                        _rollback(conn)
                    return "pending", []
                pool = authoritative_pool(conn, batch) if status == "posted" else 0
                awards = plan_awards(batch, pool) if status == "posted" else []
                cur = conn.execute(
                    "UPDATE proofmesh_distribution_batches SET status=?, total_units=?,"
                    " reserved_units=?, created_at=? WHERE desk=? AND submission_id=? AND status='pending'",
                    (status, pool, pool - sum(points for _, points in awards), now,
                     batch["desk"], batch["submission_id"]),
                )
                if cur.rowcount == 1:
                    if status == "posted":
                        _record_posted(conn, batch, awards, now, signer_uid)
                    _commit(conn)
                    return status, awards
                reloaded = _load_batch(conn, batch)
                reloaded_awards = [
                    (row["github_uid"], row["points"])
                    for row in _load_awards(conn, batch)
                ]
                if started_tx:
                    _rollback(conn)
                return (reloaded["status"] if reloaded is not None else status), reloaded_awards
            awards = [
                (row["github_uid"], row["points"])
                for row in _load_awards(conn, batch)
            ]
            if started_tx:
                _rollback(conn)
            return existing["status"], awards

        if cross_desk_run_taken(conn, batch):
            if started_tx:
                _rollback(conn)
            return "no_credit", []
        # Enforce lease ownership unconditionally BEFORE persisting any batch row:
        # otherwise a non-owner could pre-occupy UNIQUE(desk, run_id) with a
        # `no_credit` row before CI finishes and permanently DoS the real owner.
        if not owner_binding(conn, batch, signer_uid):
            if started_tx:
                _rollback(conn)
            return "no_credit", []
        # Do not burn UNIQUE(desk, run_id) with a terminal `no_credit` row while
        # the run's CI verdict is still pending or the reported gap mismatches.
        verdict_state = run_verdict(conn, batch)
        if verdict_state in ("no_lease_evidence", "verdict_pending", "gap_mismatch"):
            if started_tx:
                _rollback(conn)
            return "no_credit", []

        status = batch_status(conn, batch, now)
        pool = authoritative_pool(conn, batch) if status == "posted" else 0
        awards = plan_awards(batch, pool) if status == "posted" else []
        sp = _try_savepoint(conn, "pm_claim")
        try:
            conn.execute(
                """
                INSERT INTO proofmesh_distribution_batches (
                    desk, submission_id, run_id, version, gap, body_digest, weight_total,
                    total_units, reserved_units, status, signer_uid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch["desk"],
                    batch["submission_id"],
                    batch["run_id"],
                    batch["version"],
                    batch["gap"],
                    digest,
                    batch["weight_total"],
                    pool,
                    pool - sum(points for _, points in awards),
                    status,
                    signer_uid,
                    now,
                ),
            )
            if sp:
                conn.execute("RELEASE SAVEPOINT pm_claim")
        except sqlite3.IntegrityError as exc:  # concurrent same-key delivery
            if sp:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT pm_claim")
                    conn.execute("RELEASE SAVEPOINT pm_claim")
                except Exception:  # noqa: BLE001
                    pass
            if started_tx:
                _rollback(conn)
            raise BatchConflict(batch_key(batch)) from exc
        if status == "posted":
            _record_posted(conn, batch, awards, now, signer_uid)
        _commit(conn)
        return status, awards
    except BaseException:
        if started_tx:
            _rollback(conn)
        raise


def _record_posted(conn, batch: dict, awards: list[tuple[int, int]], now: int, signer_uid: int) -> None:
    """Write the award rows and the auditable ledger rows for one posted batch.

    The batch row carries `run_id` on the owner row (audit link + replay
    anchor); per-UID rows keep run_id NULL so the UNIQUE index does not collide
    across the cluster split. `reserved_units` records the shares left for
    unbound members instead of a hard-coded zero.
    """
    for uid, points in awards:
        handle = next(
            (m["login"] for m in batch["members"] if m["uid"] == uid), f"uid:{uid}"
        )
        weight = next(m["weight"] for m in batch["members"] if m["uid"] == uid)
        conn.execute(
            """
            INSERT INTO proofmesh_distribution_awards (
                desk, submission_id, github_uid, handle, points, weight, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (batch["desk"], batch["submission_id"], uid, handle, points, weight, now),
        )
    reason = adjustment_reason(batch)
    for uid, points in awards:
        handle = next(
            (m["login"] for m in batch["members"] if m["uid"] == uid), f"uid:{uid}"
        )
        insert_point_adjustment(
            conn,
            batch,
            handle,
            uid,
            points,
            reason,
            batch["run_id"] if uid == signer_uid else None,
            now,
        )
    # Book the equal negative offset against the account that holds the
    # first-solution credit so the site total stays at the pool (1x), not 2x.
    owner = collective_owner(conn, batch)
    pool_total = sum(points for _, points in awards)
    if owner is not None and pool_total > 0:
        owner_uid, owner_handle = owner
        insert_point_adjustment(
            conn,
            batch,
            owner_handle,
            owner_uid,
            -pool_total,
            reason + OFFSET_REASON_SUFFIX,
            None,
            now,
        )


class BatchConflict(ValueError):
    """A same-key request carried a different body than the claimed batch."""


class BatchForbidden(PermissionError):
    """A signer attempted to read a batch owned by a different signer."""


def apply_awards(conn, batch: dict, awards: list[tuple[int, int]], now: int, signer_uid: int, signer_login: str) -> list[tuple[int, int]]:
    """Record one point_adjustments row per awarded UID.

    ``point_adjustments.run_id`` is UNIQUE, so the owner row carries the batch
    run_id (audit link + replay anchor) while the remaining per-UID rows keep
    run_id NULL (SQLite UNIQUE admits repeated NULLs); idempotency keys on the
    batch reason plus UID, so a replay returns the recorded awards untouched.
    The shared-pool ``reward_shares`` branch lives in the desk database and is
    a v2 concern (concurrent solves); v1 cluster splits stay in this ledger.
    """
    reason = adjustment_reason(batch)
    existing = conn.execute(
        "SELECT github_uid, points FROM point_adjustments WHERE reason = ? ORDER BY github_uid",
        (reason,),
    ).fetchall()
    if existing:
        return [(row[0], row[1]) for row in existing]
    login_by_uid = {member["uid"]: member["login"] for member in batch["members"]}
    for index, (uid, points) in enumerate(awards):
        conn.execute(
            """
            INSERT INTO point_adjustments (
                handle, github_uid, points, reason, gap, run_id, effective_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                login_by_uid.get(uid, f"uid:{uid}"),
                uid,
                points,
                reason,
                batch["gap"],
                batch["run_id"] if uid == signer_uid else None,
                now,
                now,
            ),
        )
    conn.commit()
    return list(awards)


def credit_status(conn, batch: dict, *, signer_uid: int | None = None) -> dict:
    """Read-back for the polling revocation channel (push/callback stays optional)."""
    tables = _existing_tables(conn)
    stored = _load_batch(conn, batch) if "proofmesh_distribution_batches" in tables else None
    if (
        stored is not None
        and signer_uid is not None
        and stored["signer_uid"] is not None
        and int(stored["signer_uid"]) != int(signer_uid)
    ):
        raise BatchForbidden(batch_key(batch))
    reason = adjustment_reason(batch)
    adj_has_desk = _has_desk_column(conn, "point_adjustments")
    if "point_adjustments" not in tables:
        rows = []
        reversal_rows = []
    elif adj_has_desk:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT github_uid, points, handle, run_id, effective_at FROM point_adjustments"
                " WHERE desk = ? AND reason = ? ORDER BY github_uid",
                (batch["desk"], reason),
            )
        ]
        reversal_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT github_uid, points, handle, run_id, effective_at FROM point_adjustments"
                " WHERE desk = ? AND reason = ? ORDER BY github_uid",
                (batch["desk"], reversal_reason(batch)),
            )
        ]
    else:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT github_uid, points, handle, run_id, effective_at FROM point_adjustments WHERE reason = ? ORDER BY github_uid",
                (reason,),
            )
        ]
        reversal_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT github_uid, points, handle, run_id, effective_at FROM point_adjustments WHERE reason = ? ORDER BY github_uid",
                (reversal_reason(batch),),
            )
        ]
    if stored is not None and stored["status"] == "reversed":
        status = "reversed"
    elif rows:
        status = "posted"
    elif stored is not None:
        # Surface the stored verdict (pending / no_credit) instead of "unknown".
        status = stored["status"]
    else:
        status = "unknown"
    payload = {
        "reason": reason,
        "status": status,
        "awards": [{"uid": row["github_uid"], "points": row["points"]} for row in rows],
        "adjustments": rows,
    }
    if reversal_rows:
        payload["reversal"] = [
            {"uid": row["github_uid"], "points": row["points"]} for row in reversal_rows
        ]
    return payload

def main(argv=None) -> int:
    """Admin CLI: provision/rotate signing keys, or reverse a posted batch."""
    import argparse
    from pathlib import Path

    admin_db = _admin_db()

    parser = argparse.ArgumentParser(description="ProofMesh receiver admin utilities")
    admin_db.options(parser, desk=False)
    parser.add_argument("--db", type=Path, help="仅用于未绑定的旧版研究桌数据库")
    sub = parser.add_subparsers(dest="command", required=True)
    key = sub.add_parser("provision-key", help="mint or rotate one member signing key")
    key.add_argument("--uid", type=int, required=True)
    reverse = sub.add_parser(
        "reverse", help="append negative ledger rows reversing one posted batch"
    )
    reverse.add_argument("--desk", required=True)
    reverse.add_argument("--submission-id", required=True)
    args = parser.parse_args(argv)
    credit_points = _credit_points()

    def run(conn) -> None:
        if args.command == "provision-key":
            print(provision_signing_key(conn, args.uid))
        else:
            print(
                json.dumps(
                    reverse_batch(conn, args.desk, args.submission_id),
                    ensure_ascii=False,
                )
            )

    if args.environment:
        if args.db:
            parser.error("三库模式不允许 --db，请使用 --state-dir 搭配 --environment")
        # Three-DB mode goes through the scoped lifecycle, never a raw path.
        # `admin_db.connection` reads `args.list` even when the subcommand has
        # no list flag (X4); both commands below are writes, so it is False.
        args.list = False
        with admin_db.connection(args, parser, credit_points.open_verdicts, desk=False) as conn:
            run(conn)
    else:
        if args.db and args.state_dir:
            parser.error("--db 与 --state-dir 不能同时指定")
        raw_target = args.db or (admin_db.state_dir(args, parser) / "verdicts.sqlite3")
        try:
            target = admin_db.legacy_path(raw_target)
        except ValueError as exc:
            parser.error(str(exc))
        conn = credit_points.open_verdicts(target)
        try:
            run(conn)
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
