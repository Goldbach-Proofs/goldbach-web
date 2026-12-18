"""Materialize a portable held core or promote it to a new PostgreSQL namespace."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import sqlite3
import uuid

if __package__.startswith("ops."):
    from deploy.web import core_postgres
else:
    from web import core_postgres
from .schema import ident, read_schema, sqlite_schema
from .transfer import export_sqlite, import_sqlite, sqlite_source


OWNER_FILE = Path("/run/secrets/goldbach-core-owner")
TARGET_FILE = Path("/run/secrets/goldbach-core-target")


@contextmanager
def operator_connections(env):
    """Check the actual app/owner connections before using elevated privileges."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    app_dsn = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "core-postgres").read_text().strip()
    owner_dsn = OWNER_FILE.read_text().strip()
    if os.environ.get("WEB_ENV", env) != env:
        raise ValueError("Workspace environment differs from WEB_ENV")
    target = None
    if env == "production" or TARGET_FILE.exists():
        target = json.loads(TARGET_FILE.read_bytes())
        if target["environment"] != env:
            raise ValueError("Unexpected PostgreSQL target environment")

    if env == "production":
        required_sslmode = target.get("sslmode", "verify-full")
        if required_sslmode not in ("verify-full", "verify-ca", "require", "prefer", "disable"):
            raise ValueError("Unsupported PostgreSQL target sslmode")
        for dsn in (app_dsn, owner_dsn):
            params = conninfo_to_dict(dsn)
            if (params.get("host") != target["host"] or params.get("dbname") != target["dbname"]
                    or params.get("port", "5432") != str(target["port"])
                    or not target["host"] or target["host"].startswith(("/", "@")) or "," in target["host"]
                    or params.get("sslmode") != required_sslmode):
                raise ValueError(
                    f"Production DSNs must pin the approved TCP endpoint and use sslmode={required_sslmode}"
                )

    with closing(psycopg.connect(app_dsn, autocommit=True)) as web, closing(
        psycopg.connect(owner_dsn, autocommit=True)
    ) as pg:
        for conn in (web, pg):
            info = conn.info
            if target is not None and (info.host, info.port, info.dbname) != (
                target["host"], target["port"], target["dbname"]
            ):
                raise ValueError("PostgreSQL connection differs from the approved host, port or database")
            if env == "production":
                require_tls = required_sslmode in ("verify-full", "verify-ca", "require")
                if (not info.host or info.host.startswith(("/", "@"))
                        or info.get_parameters().get("sslmode") != required_sslmode
                        or (require_tls and not conn.execute("SELECT ssl FROM pg_catalog.pg_stat_ssl "
                                                             "WHERE pid=pg_backend_pid()").fetchone()[0])):
                    raise ValueError(f"Production core requires TCP with sslmode={required_sslmode}")
        if env == "production" and web.info.user == pg.info.user:
            raise ValueError("Production app and migration roles must differ")
        if pg.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
            raise ValueError("The core migration target must be a primary")

        # Advisory locks are visible only on the same primary, in the same database.
        key = secrets.randbits(63)
        with web.transaction():
            lock_sql = "SELECT pg_catalog.pg_try_advisory_xact_lock(%s)"
            if not web.execute(lock_sql, (key,)).fetchone()[0]:
                raise ValueError("Could not reserve the database identity check")
            if pg.execute(lock_sql, (key,)).fetchone()[0]:
                raise ValueError("Application and migration databases differ")
        yield web, pg


def change_receipt(core, schema):
    receipt = core.parent / "workspace.json"
    doc = json.loads(receipt.read_bytes())
    if schema:
        doc["postgres_schema"] = schema
    else:
        del doc["postgres_schema"]
    receipt.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True) + "\n")


def materialize(work):
    core = work / "goldbach.sqlite3"
    target = core_postgres.binding(core)
    if not target:
        return
    candidate = work / ".exported.sqlite3"
    with closing(core_postgres.raw_connection(core,target,read_only=True)) as pg:
        counts = export_sqlite(core,candidate,pg,target[0])
    os.replace(candidate,core)
    change_receipt(core,None)
    return counts


def promote(work, env):
    core = work / "goldbach.sqlite3"
    if core_postgres.binding(core):
        raise ValueError("Already bound to PostgreSQL")
    schema = "core_" + uuid.uuid4().hex
    with operator_connections(env) as (web, pg):
        role = web.info.user
        counts = import_sqlite(core,pg,schema,role)
        # An older SQLite-only release must fail its workspace check before starting any writer.
        # Keep only the verified DDL for portable exports. No stale business rows can be served.
        template = work / ".core-template.sqlite3"
        with closing(sqlite_source(core)) as sl, closing(sqlite3.connect(template)) as empty:
            objects,tables = read_schema(sl)
            for t in tables:
                empty.execute(t.ddl)
            for kind in ("index","view","trigger"):
                for ddl in objects[kind].values():
                    empty.execute(ddl)
            sqlite_schema.create_points(empty)
            empty.execute("PRAGMA journal_mode=WAL")
        os.replace(template,core)
        change_receipt(core,schema)
        with closing(core_postgres.raw_connection(core,core_postgres.binding(core),read_only=True)):
            pass
    return counts


def generation(core):
    target = core_postgres.binding(core)
    if target:
        with closing(core_postgres.raw_connection(core,target,read_only=True)) as pg:
            value = pg.execute("SELECT generation FROM core_authority WHERE singleton").fetchone()
            if not value:
                raise ValueError("Retired core writer")
            return f"{target[0]}:{value[0]}"


def set_writable(schema, generation, writable, env):
    with operator_connections(env) as (_, pg):
        updated = pg.execute(f"UPDATE {ident(schema)}.core_authority SET writable=%s WHERE singleton AND generation=%s",
                             (writable, generation))
        if updated.rowcount != 1:
            raise ValueError("PostgreSQL core changed after the maintenance seal")


def swap_writable(env, *, disable=None, enable=None):
    """Atomically retire one PostgreSQL core schema and/or re-enable another at pinned generations."""
    if not disable and not enable:
        return
    if disable and enable and disable[0] == enable[0]:
        raise ValueError("Cannot disable and enable the same PostgreSQL core schema")
    with operator_connections(env) as (_, pg):
        with pg.transaction():
            if disable is not None:
                cur_schema, cur_gen = disable
                updated = pg.execute(
                    f"UPDATE {ident(cur_schema)}.core_authority "
                    "SET writable=false WHERE singleton AND writable AND generation=%s",
                    (int(cur_gen),),
                )
                if updated.rowcount != 1:
                    raise ValueError("Current PostgreSQL core changed after the maintenance seal")
            if enable is not None:
                prev_schema, prev_gen = enable
                updated = pg.execute(
                    f"UPDATE {ident(prev_schema)}.core_authority "
                    "SET writable=true WHERE singleton AND NOT writable AND generation=%s",
                    (int(prev_gen),),
                )
                if updated.rowcount != 1:
                    raise ValueError("Previous PostgreSQL core changed or is not retired at pinned generation")
