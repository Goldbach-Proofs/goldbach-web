"""PostgreSQL connections for a business core named in the signed workspace receipt."""
from decimal import Decimal
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3


def binding(path):
    path = Path(path)
    if path.name != "goldbach.sqlite3":
        return None
    receipt = path.parent / "workspace.json"
    if not receipt.exists():
        return None
    doc = json.loads(receipt.read_bytes())
    schema = doc.get("postgres_schema")
    if schema is None:
        return None
    if not isinstance(schema, str) or not re.fullmatch(r"core_[0-9a-f]{32}", schema):
        raise ValueError("Invalid core PostgreSQL binding")
    return schema, doc["workspace_id"]


class Record(tuple):
    def __new__(cls, values, names):
        row = super().__new__(cls, values)
        row.names = names
        return row

    def keys(self):
        return self.names

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self.names.index(key)
        return super().__getitem__(key)


def records(cursor):
    names = tuple(c.name for c in cursor.description) if cursor.description else ()

    def make_row(values):
        return Record(tuple((int(v) if v == v.to_integral_value() else float(v))
                            if isinstance(v, Decimal) else v for v in values), names)
    return make_row


def raw_connection(path, target, *, read_only=False, platform=False, timeout=10):
    import psycopg
    schema, workspace = target
    if json.loads((Path(path).parent / "workspace.json").read_bytes()).get("postgres_preview"):
        read_only = True
    dsn = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "core-postgres").read_text().strip()
    pg = psycopg.connect(dsn, autocommit=True, connect_timeout=timeout, prepare_threshold=None,
                         options=f"-c search_path={schema},pg_catalog -c synchronous_commit=on "
                                 f"-c lock_timeout={int(timeout * 1000)} -c TimeZone=UTC "
                                 f"-c default_transaction_read_only={'on' if read_only else 'off'}")
    from psycopg.types.json import set_json_loads
    set_json_loads(lambda data: bytes(data).decode("utf-8"), pg)
    try:
        row = pg.execute("SELECT current_schema(), workspace_id FROM lifecycle_workspace WHERE protocol=%s",
                         ("desk.lifecycle.v1",)).fetchone()
        if row != (schema, workspace):
            raise ValueError("Core database and workspace receipt disagree")
        if not read_only and not pg.execute("SELECT writable FROM core_authority WHERE singleton").fetchone()[0]:
            raise ValueError("PostgreSQL core writer has been retired")
        if platform:
            pg.execute("SET goldbach.platform_writer = 'on'")
        return pg
    except BaseException:
        pg.close()
        raise


def connect(path, *, read_only=False, implicit=False, platform=False, timeout=10):
    target = binding(path)
    if target is None:
        return None
    pg = raw_connection(path, target, read_only=read_only, platform=platform, timeout=timeout)
    return Connection(pg, path, target, implicit)


_ORDER_TOKENS = re.compile(r"""'(?:[^']|'')*'|"(?:""|[^"])*"|\border\s+by\b|[\w]+|[^\s]""", re.I)


def ordered_nulls(statement):
    """SQLite places NULL below values. Preserve that ordering for lists and windows on PG."""
    if "order" not in statement.lower():
        return statement
    levels = {}
    inserts = []
    depth = 0
    for token in _ORDER_TOKENS.finditer(statement):
        word = token[0].upper()
        if depth in levels and word in {",",")","ROWS","RANGE","GROUPS","LIMIT","OFFSET","UNION",
                                        "INTERSECT","EXCEPT","FETCH","FOR",";"}:
            last = levels.pop(depth)
            if last[0].upper() not in {"FIRST","LAST"}:
                inserts.append((last.end()," NULLS LAST" if last[0].upper()=="DESC" else " NULLS FIRST"))
            if word == ",":
                levels[depth] = token
        if word == ")":
            depth -= 1
        if depth in levels and word != ",":
            levels[depth] = token
        if word.startswith("ORDER") and word.split() == ["ORDER","BY"]:
            levels[depth] = token
        if word == "(":
            depth += 1
    if 0 in levels:
        last = levels[0]
        if last[0].upper() not in {"FIRST","LAST"}:
            inserts.append((last.end()," NULLS LAST" if last[0].upper()=="DESC" else " NULLS FIRST"))
    for index, suffix in reversed(inserts):
        statement = statement[:index] + suffix + statement[index:]
    return statement


@lru_cache(maxsize=2048)
def translate(sql, schema):
    # All inputs are application-owned statements. User-supplied values stay bound.
    sql = sql.strip().removesuffix(";").replace("main.", schema + ".")
    sql = re.sub(r'\bsqlite_(?:master|schema)\b', "core_catalog", sql, flags=re.I)
    sql = re.sub(r"CAST\(([\w.]*body) AS TEXT\)", r"convert_from(\1,'UTF8')", sql, flags=re.I)
    # The scoped verdict index materializes the decoded document before field extraction.
    sql = sql.replace("json(convert_from(body,'UTF8'))", "convert_from(body,'UTF8')::jsonb")
    sql = re.sub(r"CAST\((json_set\(.*?\)) AS BLOB\)", r"convert_to(\1,'UTF8')", sql, flags=re.I | re.S)
    sql = re.sub(r"\bjson_object\(", "json_build_object(", sql, flags=re.I)
    sql = re.sub(r"json_extract\((convert_from\([\w.]+,'UTF8'\)),\s*'\$\.check_id'\)",
                 r"(\1::jsonb->'check_id')",sql,flags=re.I)
    sql = re.sub(r"\bjson_extract\(\s*convert_from\(([\w.]*body),'UTF8'\)\s*,",
                 r"core_json_bytea(\1,", sql, flags=re.I)
    sql = sql.replace("coalesce(json_type(convert_from(v.body,'UTF8'), '$.manifest') != 'null', 0)",
                      "coalesce(json_type(convert_from(v.body,'UTF8'), '$.manifest') != 'null', false)")
    sql = re.sub(r"\?(?=\s+IS\s+(?:NOT\s+)?NULL\b)", "?::text", sql, flags=re.I)
    sql = sql.replace("lower(hex(randomblob(16)))", "replace(gen_random_uuid()::text,'-','')")
    sql = re.sub(r"\binstr\(", "strpos(", sql, flags=re.I)
    sql = re.sub(r"\bLIKE\b", "ILIKE", sql, flags=re.I)
    sql = re.sub(r"\bIS\s+(NOT\s+)?(?=\?|'|[a-z]+\.)",
                 lambda m: "IS DISTINCT FROM " if m[1] else "IS NOT DISTINCT FROM ", sql, flags=re.I)
    sql = re.sub(r"(\w+)\s*=\s*\?\s+COLLATE NOCASE",
                 r'lower(\1 COLLATE "C")=lower(?::text COLLATE "C")', sql, flags=re.I)
    sql = re.sub(r"\b(MAX|MIN)\(\s*(?=(?:\d+|\w+|\?)\s*,)", lambda m:
                 "greatest(" if m[1].upper()=="MAX" else "least(", sql, flags=re.I)
    sql = re.sub(r"\bMAX\((\w+\s+IS\s+NOT\s+NULL|verdict = 'ACCEPTED' AND kind = 'prove')\)",
                 r"bool_or(\1)", sql, flags=re.I)
    sql = re.sub(r"(json_type\([^)]*(?:\)[^)]*)?\)\s*!=\s*'null'),\s*0\)",r"\1, false)",sql)
    sql = re.sub(r"(NOT IN \([?,\s]+\)),\s*1\)",r"\1, true)",sql,flags=re.I)
    if re.match(r"INSERT\s+OR\s+IGNORE\b", sql, re.I):
        sql = re.sub(r"^INSERT\s+OR\s+IGNORE\b","INSERT",sql,flags=re.I) + " ON CONFLICT DO NOTHING"
    replace = re.match(r"INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*(?:\(([^)]+)\))?",sql,re.I)
    if replace:
        table = replace[1]
        defaults = {"actor_bans":"actor_key,github_uid,handle,reason,created_at,expires_at",
                    "actor_identities":"github_uid,handle,updated_at"}
        cols = [s.strip() for s in (replace[2] or defaults[table]).split(",")]
        if table not in {"actor_bans","actor_identities","verified_proofs"}:
            raise ValueError("Unsupported conflict target")
        assigns = [f"{c}=excluded.{c}" for c in cols[1:]]
        if table == "verified_proofs":
            assigns.extend(f"{c}=DEFAULT" for c in ("archived_at","archived_pr_url","archived_commit_sha") if c not in cols)
        sql = re.sub(r"^INSERT\s+OR\s+REPLACE\b","INSERT",sql,flags=re.I)
        sql += f" ON CONFLICT ({cols[0]}) DO UPDATE SET " + ",".join(assigns)
    sql = re.sub(r"(WHERE\s+)instance=excluded\.instance",r"\1workbench_sessions.instance=excluded.instance",sql,flags=re.I)
    sql = re.sub(r"INSERT INTO device_starts\s+VALUES","INSERT INTO device_starts(network,started) VALUES",sql,flags=re.I)
    sql = ordered_nulls(sql).replace("%","%%")
    return re.sub(r"'(?:[^']|'')*'|\?",lambda m: "%s" if m[0]=="?" else m[0], sql)


class Cursor:
    def __init__(self, db):
        self.db = db
        self.cur = db.pg.cursor(row_factory=records)
        self.lastrowid = None
        self.row_factory = db.row_factory

    @property
    def description(self):
        return self.cur.description

    @property
    def rowcount(self):
        return self.cur.rowcount

    def execute(self, sql, args=()):
        import psycopg
        sql = sql.strip().rstrip(";")
        cmd = " ".join(sql.upper().split())
        try:
            if cmd.startswith("PRAGMA "):
                return self.pragma(cmd[7:])
            if cmd == "BEGIN IMMEDIATE":
                self.db.begin_write()
                return self
            if self.db.implicit and not self.db.in_transaction and cmd.split()[0] in ("INSERT","UPDATE","DELETE"):
                self.db.begin_write()
            statement = translate(sql,self.db.schema)
            insert = re.match(r"INSERT\s+INTO\s+(actors|community_works|task_hard_flags|device_starts)\b",
                              statement,re.I)
            returning = bool(insert and " RETURNING " not in statement.upper())
            if returning:
                statement += " RETURNING " + ("rowid" if insert[1]=="device_starts" else "id")
            self.cur.execute(statement,tuple(args))
            if returning:
                row = self.cur.fetchone()
                self.lastrowid = row[0] if row else None
            return self
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError(exc.diag.message_primary) from None
        except psycopg.Error as exc:
            # Diagnostics can contain signed payloads or tokens. Log the SQLSTATE and type only.
            raise sqlite3.OperationalError(f"PostgreSQL {type(exc).__name__} ({exc.sqlstate})") from None

    def pragma(self, cmd):
        if cmd in ("FOREIGN_KEYS","FOREIGN_KEYS=ON"):
            self.cur.execute("SELECT (current_setting('session_replication_role')='origin')::int")
        elif cmd == "QUERY_ONLY":
            self.cur.execute("SELECT (current_setting('transaction_read_only')='on')::int")
        elif cmd == "QUERY_ONLY=ON":
            self.cur.execute("SET default_transaction_read_only=on")
        elif cmd in ("SYNCHRONOUS=FULL","SYNCHRONOUS=NORMAL"):
            self.cur.execute("SET synchronous_commit=on")
        elif re.fullmatch(r"BUSY_TIMEOUT\s*=\s*[0-9]+",cmd):
            self.cur.execute("SELECT set_config('lock_timeout',%s,false)", (cmd.split("=")[1].strip()+"ms",))
        elif m := re.fullmatch(r"(?:MAIN\.)?TABLE_INFO\((\w+)\)", cmd):
            self.cur.execute("""SELECT ordinal_position-1 AS cid,column_name AS name,data_type AS type,
                (is_nullable='NO')::int AS notnull,column_default AS dflt_value
                FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position""",
                (self.db.schema if cmd.startswith("MAIN.") else self.db.read_schema,m[1].lower()))
        else:
            raise ValueError("Unsupported core PRAGMA " + cmd)
        return self

    def executemany(self, sql, rows):
        for row in rows:
            self.execute(sql,row)
        return self

    def __iter__(self):
        return iter(self.cur)

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()

    def close(self):
        self.cur.close()


class Connection:
    def __init__(self, pg, path, target, implicit):
        self.pg, self.path, self.implicit = pg, Path(path).resolve(), implicit
        self.schema, self.workspace = target
        self.read_schema = self.schema
        self.row_factory = sqlite3.Row

    @property
    def in_transaction(self):
        from psycopg.pq import TransactionStatus
        return self.pg.info.transaction_status != TransactionStatus.IDLE

    def begin_write(self):
        self.pg.execute("BEGIN")
        self.pg.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema,))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.in_transaction:
            self.rollback() if exc_type else self.commit()

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.pg.execute("COMMIT")

    def rollback(self):
        self.pg.execute("ROLLBACK")

    def close(self):
        self.pg.close()

    def execute(self, sql, args=()):
        return self.cursor().execute(sql,args)

    def executemany(self, sql, rows):
        return self.cursor().executemany(sql,rows)
