"""Point spending shares the authoritative transaction of the redeemed effect."""

from fractions import Fraction
import sqlite3

from .protocol import error, positive_id, verify_contributor_pass

CLAIM_PRIORITY_COST = 30
VERIFICATION_EXTENSION_COST = 50
VERIFICATION_PRIORITY_COST = 30
VERIFICATION_EXTENSION_SECONDS = 1800

POINTS_DDL = (
    """CREATE TABLE IF NOT EXISTS point_redemptions (
        desk TEXT NOT NULL,
        github_uid BIGINT NOT NULL CHECK (github_uid > 0),
        kind TEXT NOT NULL,
        target TEXT NOT NULL,
        cost BIGINT NOT NULL CHECK (cost > 0),
        created_at BIGINT NOT NULL,
        PRIMARY KEY (desk, kind, target)
    )""",
    "CREATE INDEX IF NOT EXISTS point_redemptions_uid ON point_redemptions (github_uid)",
    """CREATE TABLE IF NOT EXISTS point_claim_priority (
        desk TEXT NOT NULL,
        gap TEXT NOT NULL,
        statement_sha256 TEXT NOT NULL,
        github_uid BIGINT NOT NULL CHECK (github_uid > 0),
        queued_at BIGINT NOT NULL,
        PRIMARY KEY (desk, gap, statement_sha256, github_uid)
    )""",
)


def raw_core(conn):
    return conn._db if getattr(conn, "desk_slug", None) else conn


def points_ready(conn):
    core = raw_core(conn)
    tables = ("point_claim_priority", "point_redemptions")
    if isinstance(core, sqlite3.Connection):
        rows = core.execute("""
            SELECT name FROM main.sqlite_master WHERE type='table' AND name IN (?, ?)
        """, tables).fetchall()
    else:
        rows = core.execute("""
            SELECT table_name FROM information_schema.tables WHERE table_schema=?
              AND table_type='BASE TABLE' AND table_name IN (?, ?)
        """, (core.schema, *tables)).fetchall()
    return len(rows) == len(tables)


def points_wallet(conn, desk, github_uid, now):
    core = raw_core(conn)
    if desk.three_db_lifecycle is not None:
        earned = desk.site_wallet_earnings(core, github_uid, now)
    else:
        earned = desk.wallet_earnings(conn, github_uid, now)
    spent, = core.execute("SELECT COALESCE(SUM(cost), 0) FROM main.point_redemptions WHERE github_uid = ?",
                          (github_uid,)).fetchone()
    earned = Fraction(earned)
    balance = earned - spent
    return {
        "historical_points": {"numerator": earned.numerator, "denominator": earned.denominator},
        "spent_points": int(spent),
        "available_points": max(0, balance.numerator // balance.denominator),
    }


def record_redemption(conn, desk, github_uid, kind, target, cost, now):
    raw_core(conn).execute("""
        INSERT INTO main.point_redemptions (desk, github_uid, kind, target, cost, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (desk.slug, github_uid, kind, target, cost, now))


class WalletMixin:
    def points_wallet(self, conn, github_uid, now):
        return points_wallet(conn, self, github_uid, now)

    def record_redemption(self, conn, github_uid, kind, target, cost, now):
        return record_redemption(conn, self, github_uid, kind, target, cost, now)

    def wallet_status(self, auth, now):
        owner = verify_contributor_pass(self.secret, auth, now)
        if not owner or not positive_id(owner[0]):
            return error(401, "invalid_contributor_pass")
        with self.transaction() as conn:
            if not points_ready(conn):
                return error(503, "points_wallet_not_ready")
            return 200, self.points_wallet(conn, owner[0], now)
