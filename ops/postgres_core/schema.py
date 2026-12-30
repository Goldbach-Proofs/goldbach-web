"""Build the reviewed PostgreSQL layout from the sealed SQLite catalogue."""
from dataclasses import dataclass
import hashlib
import re
import sqlite3
from contextlib import closing

if __package__.startswith('ops.'):
    from ..sqlite_3db import schema as sqlite_schema
else:
    from sqlite_3db import schema as sqlite_schema


SCHEMA_SIGNATURES = {
    "05839139e06de58716828834d216f311a4c6197289e47a0230a2ef8f1e2e0761",  # Staging before submission priority.
    "9c7ec74f2ada0f894c512bf8cfa3e9a70853b1156126abe88bec67b059306167",  # Staging SQLite ALTER TABLE.
    "93d922a6f43db39793f6c35efed6b4253492b49d71521abf8e67256e38933b65",  # Staging current CREATE TABLE.
    "809e8c6da583ea3e825e79a171ad528e17ed7492dd48c5e777931b80df13dab8",  # Production before submission priority (no mirrored_cdn_logos).
    "fe65a009f9d344b7df1c99618f0538ee7c136e02afe3e0ab51f7ad1c6f2d9480",  # Production SQLite ALTER TABLE (no mirrored_cdn_logos).
    "abe9ddab7ead259b5af56463995e00af3f6ce108b0da962853e15c6c444975b4",  # Production current CREATE TABLE (no mirrored_cdn_logos).
}
ROWID_TABLES = {"device_starts", "cut_tasks", "tasks", "pending_task_drafts"}
TELEMETRY_TABLES = ("submissions", "goldbach_leases")
TELEMETRY_COLUMNS = (("reasoning_effort", "TEXT"), ("token_usage", "BIGINT"), ("task_time_ms", "BIGINT"))
_TELEMETRY_SUFFIX = "".join(f", {column} {kind}" for column, kind in TELEMETRY_COLUMNS)
_PRIORITY_SUFFIX = ", priority INTEGER NOT NULL DEFAULT 0"
_LEASE_KEYS = ", PRIMARY KEY (desk, token_hash), UNIQUE (desk, lease_seq), UNIQUE (desk, run_id) )"


def preceding_schema_ddl(table, ddl):
    if table == 'sponsor_logos':
        return re.sub(r', ' + re.escape(sqlite_schema.ACCESS_COLUMN) + r'\)$', ')', ddl)
    if table == "submissions":
        endings = (
            (_TELEMETRY_SUFFIX + ")", ")"),
            (_TELEMETRY_SUFFIX + _PRIORITY_SUFFIX + ")", _PRIORITY_SUFFIX + ")"),
        )
    elif table == "goldbach_leases":
        endings = (
            (_TELEMETRY_SUFFIX + _LEASE_KEYS, _LEASE_KEYS),
            (_TELEMETRY_SUFFIX + ", task_rev INTEGER CHECK(task_rev>=1)" + _LEASE_KEYS,
             ", task_rev INTEGER CHECK(task_rev>=1)" + _LEASE_KEYS),
        )
    else:
        return ddl
    for suffix, original in endings:
        if ddl.endswith(suffix):
            return ddl[:-len(suffix)] + original
    return ddl


def schema_signature(schema, *, preceding=False):
    statements = []
    for kind, objects in schema.items():
        for name, ddl in objects.items():
            statement = " ".join(ddl.rstrip(";").split())
            if preceding and kind == "table":
                statement = preceding_schema_ddl(name, statement)
            statements.append(statement)
    return hashlib.sha256("\n".join(sorted(statements)).encode()).hexdigest()


def ident(name):
    return '"' + name.replace('"', '""') + '"'


@dataclass
class Table:
    name: str
    ddl: str
    columns: list
    identity: str | None
    autoincrement: bool

    def fields(self):
        names = list(self.columns)
        if self.name in ROWID_TABLES:
            names.append("rowid")
        return ",".join(map(ident, names))


def points_layout():
    with closing(sqlite3.connect(':memory:')) as db:
        sqlite_schema.create_points(db)
        objects = {'index': {name: ddl for name, ddl in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")}}
        tables = [Table(name, ddl, [r[1] for r in db.execute(f'PRAGMA table_info({ident(name)})')], None, False)
                  for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return objects, tables


def agent_exchange_layout():
    with closing(sqlite3.connect(':memory:')) as db:
        sqlite_schema.create_agent_exchange(db)
        objects = {'index': {name: ddl for name, ddl in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")}}
        tables = [Table(name, ddl, [r[1] for r in db.execute(f'PRAGMA table_info({ident(name)})')], None, False)
                  for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return objects, tables


def task_ratings_layout():
    with closing(sqlite3.connect(':memory:')) as db:
        sqlite_schema.create_task_ratings(db)
        objects = {'index': {name: ddl for name, ddl in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")}}
        tables = [Table(name, ddl, [r[1] for r in db.execute(f'PRAGMA table_info({ident(name)})')], None, False)
                  for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return objects, tables


def participants_layout():
    return _extension_layout(sqlite_schema.create_participants)


def papers_layout():
    return _extension_layout(sqlite_schema.create_papers)


def _extension_layout(create):
    with closing(sqlite3.connect(':memory:')) as db:
        create(db)
        objects = {'index': {name: ddl for name, ddl in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")}}
        tables = [Table(name, ddl, [r[1] for r in db.execute(f'PRAGMA table_info({ident(name)})')], None, False)
                  for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return objects, tables


def leck_observation_layout():
    return _extension_layout(sqlite_schema.create_leck_observation)


def submissions_active_index_ddl():
    return sqlite_schema._sections()["submissions-active-state"].strip().rstrip(";")


def batch4_perf_index_ddls():
    return {
        "idx_submissions_accepted_lower_handle": (
            "CREATE INDEX IF NOT EXISTS idx_submissions_accepted_lower_handle "
            "ON submissions(lower(handle)) WHERE state = 'accepted'"
        ),
        "idx_submissions_created_id": (
            "CREATE INDEX IF NOT EXISTS idx_submissions_created_id "
            "ON submissions(created_at DESC, id DESC)"
        ),
        "idx_task_hard_flags_approved_lower_flagger": (
            "CREATE INDEX IF NOT EXISTS idx_task_hard_flags_approved_lower_flagger "
            "ON task_hard_flags(lower(flagger_handle)) WHERE status = 'approved' AND points_awarded > 0"
        ),
        "goldbach_leases_direct_uid_time": (
            "CREATE INDEX IF NOT EXISTS goldbach_leases_direct_uid_time "
            "ON goldbach_leases(desk, github_uid, claimed_at DESC) WHERE direct_submission = 1"
        ),
    }


def proofmesh_layout():
    with closing(sqlite3.connect(':memory:')) as db:
        sqlite_schema.create_proofmesh(db)
        objects = {'index': {name: ddl for name, ddl in db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")}}
        tables = [Table(name, ddl, [r[1] for r in db.execute(f'PRAGMA table_info({ident(name)})')], None, False)
                  for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name")]
    return objects, tables


def read_schema(db):
    from collections import defaultdict
    schema = defaultdict(dict)
    for kind, name, ddl in db.execute(
        "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
    ):
        schema[kind][name] = ddl
    signature = schema_signature(schema)
    optional_objects = (
        sqlite_schema.POINT_OBJECTS
        | sqlite_schema.AGENT_EXCHANGE_OBJECTS
        | sqlite_schema.TASK_RATING_OBJECTS
        | sqlite_schema.PAPER_OBJECTS
        | sqlite_schema.PARTICIPANT_OBJECTS
        | sqlite_schema.PROOFMESH_OBJECTS
        | sqlite_schema.LECK_OBSERVATION_OBJECTS
        | sqlite_schema.SUBMISSIONS_ACTIVE_INDEX_OBJECTS
        | sqlite_schema.BATCH4_PERF_INDEX_OBJECTS
    )
    historical = {kind: {name: ddl for name, ddl in objects.items()
                         if (kind, name) not in optional_objects}
                  for kind, objects in schema.items()}
    try:
        sqlite_schema.validate_points(db)
        sqlite_schema.validate_agent_exchange(db)
        sqlite_schema.validate_task_ratings(db)
        sqlite_schema.validate_papers(db)
        sqlite_schema.validate_participants(db)
        sqlite_schema.validate_proofmesh(db)
        sqlite_schema.validate_leck_observation(db)
        sqlite_schema.validate_submissions_active_index(db)
        sqlite_schema.validate_batch4_perf_indexes(db)
    except ValueError as exc:
        raise ValueError(f"Unsupported Goldbach schema {signature}") from exc
    if (schema_signature(historical) not in SCHEMA_SIGNATURES
            and schema_signature(historical, preceding=True) not in SCHEMA_SIGNATURES):
        raise ValueError(f"Unsupported Goldbach schema {signature}")
    parents = {t: {r[2] for r in db.execute(f'PRAGMA foreign_key_list({ident(t)})') if r[2] != t}
               for t in schema["table"]}
    tables = []
    while parents:
        ready = sorted(t for t, refs in parents.items() if not refs.intersection(parents))
        if not ready:
            raise ValueError("Unexpected cycle in core foreign keys")
        for t in ready:
            ddl = schema["table"][t]
            cols = db.execute(f'PRAGMA table_info({ident(t)})').fetchall()
            keys = [r for r in cols if r[5]]
            identity = keys[0][1] if len(keys) == 1 and keys[0][2].upper() == "INTEGER" else None
            tables.append(Table(t, ddl, [r[1] for r in cols], "rowid" if t in ROWID_TABLES else identity,
                                "AUTOINCREMENT" in ddl.upper()))
            del parents[t]
    return schema, tables


def table_ddl(table):
    s = table.ddl
    s = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY(?:\s+AUTOINCREMENT)?",
               "bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", s, flags=re.I)
    s = s.replace("typeof(last_id) = 'integer'", "true").replace("typeof(lease_seq) = 'integer'", "true")
    s = re.sub(r"\bINTEGER\b", "bigint", s, flags=re.I)
    s = re.sub(r"\bBLOB\b", "bytea", s, flags=re.I)
    s = s.replace("json_valid(payload_json)", "payload_json IS JSON").replace(" COLLATE NOCASE", "")
    s = s.replace("DEFAULT CURRENT_TIMESTAMP", "DEFAULT to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')")
    if table.name in ROWID_TABLES:
        s = s[:s.rindex(")")] + ", rowid bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL)"
    return s


def index_ddl(ddl):
    ddl = ddl.replace("handle COLLATE NOCASE", 'lower(handle COLLATE "C")')
    return re.sub(r"CAST\(body AS TEXT\)", "convert_from(body,'UTF8')", ddl, flags=re.I).replace(
        "json_extract(convert_from(body,'UTF8'),", "core_json_bytea(body,")
