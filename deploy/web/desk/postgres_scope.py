"""Desk-scoped PostgreSQL projections. Validate application SELECTs against their public columns."""
from functools import lru_cache
import re
import sqlite3
from threading import Lock

from .three_db import DeskConnection, _TABLES, _VIEWS, _physical


@lru_cache(maxsize=8)
def model(schema, fields):
    # Prepare SQL only. This schema contains neither user data nor cross-desk tables.
    db = sqlite3.connect(":memory:", check_same_thread=False)
    for table, columns in fields:
        db.execute(f'CREATE TABLE "{table}" (' + ",".join(f'"{c}"' for c in columns) + ")")
    db.execute("PRAGMA query_only=ON")
    return db, Lock()


@lru_cache(maxsize=1024)
def validate_select(schema, fields, sql, nparams):
    db, lock = model(schema, fields)
    with lock:
        db.execute("EXPLAIN " + sql, [None] * nparams).close()


class PostgresDesk(DeskConnection):
    def __init__(self, db, desk, write):
        if not isinstance(desk, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*",desk):
            raise ValueError("Invalid desk slug")
        if not db.execute("SELECT 1 FROM main.desks WHERE slug=?", (desk,)).fetchone():
            raise ValueError("Unknown desk")
        self._db, self.desk_slug, self._literal, self._write = db, desk, "'" + desk + "'", write
        self._versioned = True
        scope = "scope_" + db.schema.removeprefix("core_")
        db.read_schema = scope
        with db.pg.cursor() as cursor:
            cursor.execute("SELECT set_config('goldbach.desk',%s,false)", (desk,))
            cursor.execute(f"SET search_path TO {scope}, {db.schema}, pg_catalog")
            cursor.execute("""SELECT table_name,column_name FROM information_schema.columns
                              WHERE table_schema=%s ORDER BY table_name,ordinal_position""", (scope,))
            fields = {}
            for table, column in cursor:
                fields.setdefault(table, []).append(column)
        if set(fields) not in (_TABLES | _VIEWS, (_TABLES | _VIEWS) - {"proofmesh_distributions"}):
            raise ValueError("Incomplete PostgreSQL desk projections")
        self.model_fields = tuple((k,tuple(v)) for k,v in fields.items())
        self._fields = {k:[c for c in v if c != "rowid"] for k,v in fields.items()}

    def _execute(self, cursor, sql, args):
        if sql.lstrip().split(None,1)[0].upper() in ("SELECT","WITH"):
            validate_select(self._db.schema,self.model_fields,sql,len(args))
        return super()._execute(cursor,sql,args)
