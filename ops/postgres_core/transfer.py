"""Transactional offline copy. Callers own the writer lock and publish the resulting binding."""
from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from .schema import (
    TELEMETRY_COLUMNS,
    TELEMETRY_TABLES,
    agent_exchange_layout,
    ident,
    index_ddl,
    leck_observation_layout,
    points_layout,
    papers_layout,
    participants_layout,
    proofmesh_layout,
    read_schema,
    sqlite_schema,
    batch4_perf_index_ddls,
    submissions_active_index_ddl,
    table_ddl,
    task_ratings_layout,
)

SQL = Path(__file__).resolve().parent


def select_schema(pg, schema):
    if not re.fullmatch(r"core_[a-f0-9]{32}", schema):
        raise ValueError("Invalid core schema")
    pg.execute(f'SET LOCAL search_path TO {ident(schema)}, pg_catalog, pg_temp')


def sqlite_source(path):
    return sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)


def row_hash(row):
    def scalar(value):
        if isinstance(value, bytes):
            return {"bytes": value.hex()}
        if isinstance(value, Decimal):
            return float(value)
        return value
    payload = json.dumps([scalar(v) for v in row], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).digest()


def verify_rows(sl, pg, tables):
    counts = {}
    for table in tables:
        query = f"SELECT {table.fields()} FROM {ident(table.name)}"
        expected = sorted(map(row_hash, sl.execute(query)))
        with pg.cursor(name="verify_core") as cursor:
            cursor.execute(query)
            actual = sorted(map(row_hash, cursor))
        if actual != expected:
            raise ValueError(f"Content mismatch in {table.name}")
        counts[table.name] = len(actual)
    return counts


def check_source(sl):
    if sl.execute("PRAGMA quick_check").fetchall() != [("ok",)] or sl.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Source core database failed integrity check")


def pg_columns(pg, schema, table):
    return [row[0] for row in pg.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s "
        "ORDER BY ordinal_position", (schema, table))]


def add_telemetry_columns(pg, schema):
    additions = ", ".join(f"ADD COLUMN IF NOT EXISTS {ident(column)} {kind}" for column, kind in TELEMETRY_COLUMNS)
    for table in TELEMETRY_TABLES:
        pg.execute(f"ALTER TABLE {ident(schema)}.{ident(table)} {additions}")


def migrate_submission_telemetry(pg, schema):
    """Extend an existing core and its lease projection as their owner, preserving grants."""
    with pg.transaction():
        select_schema(pg, schema)
        add_telemetry_columns(pg, schema)
        scope = "scope_" + schema.removeprefix("core_")
        fields = pg_columns(pg, scope, "goldbach_leases")
        if "rowid" not in fields:
            raise ValueError("Missing scoped lease projection")
        missing = [column for column, _ in TELEMETRY_COLUMNS if column not in fields]
        if missing:
            cols = ["lease_seq AS rowid" if c == "rowid" else ident(c) for c in fields + missing]
            pg.execute(f"CREATE OR REPLACE VIEW {ident(scope)}.goldbach_leases AS "
                       f"SELECT {','.join(cols)} FROM {ident(schema)}.goldbach_leases "
                       "WHERE desk=current_setting('goldbach.desk')")


def pg_has_points(pg, schema, tables):
    present = []
    for table in tables:
        relation = pg.execute(
            'SELECT relkind FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid '
            'WHERE n.nspname=%s AND relname=%s', (schema, table.name)).fetchone()
        if relation is None:
            continue
        if relation != ('r',) or pg_columns(pg, schema, table.name) != table.columns:
            raise ValueError(f'Unreviewed PostgreSQL points table {schema}.{table.name}')
        present.append(table.name)
    if present and len(present) != len(tables):
        raise ValueError('Incomplete PostgreSQL points tables')
    return bool(present)


def add_points_tables(pg, schema):
    objects, tables = points_layout()
    if not pg_has_points(pg, schema, tables):
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables


def fence_table(pg, table):
    pg.execute(f'CREATE OR REPLACE TRIGGER core_writer_guard BEFORE INSERT OR UPDATE OR DELETE ON {ident(table)} '
               'FOR EACH STATEMENT EXECUTE FUNCTION core_writer_fence()')


def migrate_points(pg, schema, web_role, *, generation):
    """Install the points tables as core owner without changing the writer generation."""
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', web_role):
        raise ValueError('Invalid application role')
    with pg.transaction():
        select_schema(pg, schema)
        if not pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                          (schema,)).fetchone() == (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('Points migration requires the core schema owner')
        for table in add_points_tables(pg, schema):
            fence_table(pg, table.name)
            pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')


def pg_has_agent_exchange(pg, schema, tables):
    present = []
    for table in tables:
        relation = pg.execute(
            'SELECT relkind FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid '
            'WHERE n.nspname=%s AND relname=%s', (schema, table.name)).fetchone()
        if relation is None:
            continue
        if relation != ('r',) or pg_columns(pg, schema, table.name) != table.columns:
            raise ValueError(f'Unreviewed PostgreSQL agent exchange table {schema}.{table.name}')
        present.append(table.name)
    if present and len(present) != len(tables):
        raise ValueError('Incomplete PostgreSQL agent exchange tables')
    return bool(present)


def add_agent_exchange_tables(pg, schema):
    objects, tables = agent_exchange_layout()
    if not pg_has_agent_exchange(pg, schema, tables):
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables


def migrate_agent_exchange(pg, schema, web_role, *, generation):
    """Install the AI exchange tables as core owner without changing the writer generation."""
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', web_role):
        raise ValueError('Invalid application role')
    with pg.transaction():
        select_schema(pg, schema)
        if not pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                          (schema,)).fetchone() == (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('Agent exchange migration requires the core schema owner')
        for table in add_agent_exchange_tables(pg, schema):
            fence_table(pg, table.name)
            pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')


def pg_has_task_ratings(pg, schema, tables):
    present = []
    for table in tables:
        relation = pg.execute(
            'SELECT relkind FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid '
            'WHERE n.nspname=%s AND relname=%s', (schema, table.name)).fetchone()
        if relation is None:
            continue
        fields = pg_columns(pg, schema, table.name)
        if relation != ('r',) or fields not in (table.columns, [*table.columns, 'tags_json']):
            raise ValueError(f'Unreviewed PostgreSQL task ratings table {schema}.{table.name}')
        present.append(table.name)
    if present and len(present) != len(tables):
        raise ValueError('Incomplete PostgreSQL task ratings tables')
    return bool(present)


def add_task_ratings_tables(pg, schema):
    objects, tables = task_ratings_layout()
    if not pg_has_task_ratings(pg, schema, tables):
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables


def add_leck_observation_table(pg, schema):
    objects, tables = leck_observation_layout()
    if not _has_extension(pg, schema, tables, 'Leck observation'):
        pg.execute(table_ddl(tables[0]))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables[0]


def pg_has_submissions_active_index(pg, schema):
    return pg.execute(
        "SELECT 1 FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid "
        "WHERE n.nspname=%s AND relname='idx_submissions_active_state' AND relkind='i'",
        (schema,),
    ).fetchone() is not None


def add_submissions_active_index(pg, schema):
    if not pg_has_submissions_active_index(pg, schema):
        pg.execute(index_ddl(submissions_active_index_ddl()))


def pg_present_batch4_perf_indexes(pg, schema):
    names = sorted(batch4_perf_index_ddls().keys())
    rows = pg.execute(
        "SELECT relname FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid "
        "WHERE n.nspname=%s AND relname = ANY(%s) AND relkind='i'",
        (schema, names),
    ).fetchall()
    return {row[0] for row in rows}


def _pg_has_table(pg, schema, table_name):
    return pg.execute(
        "SELECT 1 FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid "
        "WHERE n.nspname=%s AND relname=%s AND relkind='r'",
        (schema, table_name),
    ).fetchone() is not None


def add_batch4_perf_indexes(pg, schema):
    present = pg_present_batch4_perf_indexes(pg, schema)
    for name, ddl in batch4_perf_index_ddls().items():
        if name in present:
            continue
        if name == "idx_task_hard_flags_approved_lower_flagger" and not _pg_has_table(pg, schema, "task_hard_flags"):
            continue
        pg.execute(index_ddl(ddl))


def migrate_batch4_perf_indexes(pg, schema, *, concurrently=True):
    """Idempotently install Batch 4 hot-query indexes on an existing PostgreSQL core schema."""
    select_schema(pg, schema)
    present = pg_present_batch4_perf_indexes(pg, schema)
    created = []
    for name, ddl in batch4_perf_index_ddls().items():
        if name in present:
            continue
        if name == "idx_task_hard_flags_approved_lower_flagger" and not _pg_has_table(pg, schema, "task_hard_flags"):
            continue
        stmt = index_ddl(ddl)
        if concurrently:
            stmt = stmt.replace("CREATE INDEX IF NOT EXISTS ", "CREATE INDEX CONCURRENTLY IF NOT EXISTS ", 1)
        pg.execute(stmt)
        created.append(name)
    return created


def migrate_leck_observation(pg, schema, web_role, *, generation):
    with pg.transaction():
        select_schema(pg, schema)
        if pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                      (schema,)).fetchone() != (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('Leck observation migration requires the core schema owner')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')
        table = add_leck_observation_table(pg, schema)
        fence_table(pg, table.name)
        pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')


def migrate_task_ratings(pg, schema, web_role, *, generation):
    """Install the task ratings table as core owner without changing the writer generation."""
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', web_role):
        raise ValueError('Invalid application role')
    with pg.transaction():
        select_schema(pg, schema)
        if not pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                          (schema,)).fetchone() == (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('Task ratings migration requires the core schema owner')
        for table in add_task_ratings_tables(pg, schema):
            fence_table(pg, table.name)
            pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')


def pg_has_proofmesh(pg, schema, tables):
    present = []
    for table in tables:
        relation = pg.execute(
            'SELECT relkind FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid '
            'WHERE n.nspname=%s AND relname=%s', (schema, table.name)).fetchone()
        if relation is None:
            continue
        if relation != ('r',) or pg_columns(pg, schema, table.name) != table.columns:
            raise ValueError(f'Unreviewed PostgreSQL proofmesh table {schema}.{table.name}')
        present.append(table.name)
    if present and len(present) != len(tables):
        raise ValueError('Incomplete PostgreSQL proofmesh tables')
    return bool(present)


def add_proofmesh_tables(pg, schema):
    objects, tables = proofmesh_layout()
    if not pg_has_proofmesh(pg, schema, tables):
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables


def migrate_proofmesh(pg, schema, web_role, *, generation):
    """Install the ProofMesh receiver tables as core owner without changing the writer generation."""
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', web_role):
        raise ValueError('Invalid application role')
    with pg.transaction():
        select_schema(pg, schema)
        if not pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                          (schema,)).fetchone() == (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('ProofMesh migration requires the core schema owner')
        for table in add_proofmesh_tables(pg, schema):
            fence_table(pg, table.name)
            pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')


def pg_has_papers(pg, schema, tables):
    return _has_extension(pg, schema, tables, 'papers')


def _has_extension(pg, schema, tables, label):
    present = []
    for table in tables:
        relation = pg.execute(
            'SELECT relkind FROM pg_class JOIN pg_namespace n ON relnamespace=n.oid '
            'WHERE n.nspname=%s AND relname=%s', (schema, table.name)).fetchone()
        if relation is None:
            continue
        if relation != ('r',) or pg_columns(pg, schema, table.name) != table.columns:
            raise ValueError(f'Unreviewed PostgreSQL {label} table {schema}.{table.name}')
        present.append(table.name)
    if present and len(present) != len(tables):
        raise ValueError(f'Incomplete PostgreSQL {label} tables')
    return bool(present)


def pg_has_participants(pg, schema, tables):
    present = _has_extension(pg, schema, tables, 'participant')
    access = pg.execute("""SELECT data_type,is_nullable,column_default FROM information_schema.columns
                           WHERE table_schema=%s AND table_name='sponsor_logos' AND column_name='access_type'""",
                        (schema,)).fetchone()
    if access is not None and (not present or access != ('text', 'NO', "'subscription'::text")):
        raise ValueError('Invalid PostgreSQL participant access column')
    return present, access is not None


def add_participant_tables(pg, schema):
    objects, tables = participants_layout()
    present, access = pg_has_participants(pg, schema, tables)
    if not present:
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    if not access:
        # Match sponsors.install_access exactly. The column is the one-time migration marker.
        pg.execute('ALTER TABLE sponsor_logos ADD COLUMN ' + sqlite_schema.ACCESS_COLUMN)
        pg.execute("""UPDATE sponsor_logos SET access_type=CASE kind WHEN 'participant' THEN 'legacy' ELSE 'internal' END
                      WHERE state='approved' AND participant_duplicate=0""")
        pg.execute("UPDATE sponsor_logos SET state='archived' WHERE state='pending'")
    return tables


def add_papers_tables(pg, schema):
    objects, tables = papers_layout()
    if not pg_has_papers(pg, schema, tables):
        for table in tables:
            pg.execute(table_ddl(table))
        for ddl in objects['index'].values():
            pg.execute(index_ddl(ddl))
    return tables


def migrate_papers(pg, schema, web_role, *, generation):
    """Install the paper library tables as core owner without changing the writer generation."""
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', web_role):
        raise ValueError('Invalid application role')
    with pg.transaction():
        select_schema(pg, schema)
        if not pg.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                          (schema,)).fetchone() == (True,):
            from psycopg.errors import InsufficientPrivilege
            raise InsufficientPrivilege('Paper library migration requires the core schema owner')
        for table in add_papers_tables(pg, schema):
            fence_table(pg, table.name)
            pg.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(web_role)}')
        if pg.execute('SELECT generation FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (generation,):
            raise ValueError('PostgreSQL core changed after the maintenance seal')


def create_desk_views(pg, schema, role):
    if __package__.startswith("ops."):
        from deploy.web.desk.three_db import _TABLES, _VIEWS, _physical
    else:
        from web.desk.three_db import _TABLES, _VIEWS, _physical

    scope = "scope_" + schema.removeprefix("core_")
    pg.execute(f"CREATE SCHEMA {ident(scope)}")
    pg.execute(f"GRANT USAGE ON SCHEMA {ident(scope)} TO {ident(role)}")
    for name in sorted(_TABLES | _VIEWS):
        table = name if name in _VIEWS else _physical(name)
        fields = pg_columns(pg, schema, table)
        if not fields or fields[0] != "desk":
            raise ValueError("Invalid merged table " + table)
        cols = [ident(c) for c in fields if c not in ("desk","task_rev","lease_seq")]
        if name == "goldbach_leases":
            cols.append("lease_seq AS rowid")
        # Do not set security_barrier=true: web_role already has direct CRUD on core_* tables,
        # and security_barrier blocks pushing non-LEAKPROOF core_json_bytea() and join quals
        # into partial expression indexes (e.g. verdicts.accepted_proved_lemma).
        pg.execute(f"CREATE VIEW {ident(scope)}.{ident(name)} AS "
                   f"SELECT {','.join(cols)} FROM {ident(schema)}.{ident(table)} "
                   "WHERE desk=current_setting('goldbach.desk')")
    pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {ident(scope)} TO {ident(role)}")


def import_sqlite(source, pg, schema, web_role):
    """The target namespace must be fresh. Includes index creation and full field verification."""
    if not re.fullmatch(r"[a-z][a-z_0-9]{0,62}", web_role):
        raise ValueError("Invalid application role")
    with closing(sqlite_source(source)) as sl, pg.transaction():
        sl.execute("BEGIN")
        check_source(sl)
        objects, tables = read_schema(sl)
        select_schema(pg, schema)
        pg.execute(f"CREATE SCHEMA {ident(schema)}")
        pg.execute((SQL / "functions.sql").read_text())
        saved = dict(sl.execute("SELECT name,seq FROM sqlite_sequence"))
        for t in tables:
            pg.execute(table_ddl(t))
            if t.name == "submissions" and "priority" not in t.columns:
                pg.execute("ALTER TABLE submissions ADD COLUMN priority bigint NOT NULL DEFAULT 0")
            with pg.cursor().copy(f"COPY {ident(t.name)} ({t.fields()}) FROM STDIN") as cp:
                for row in sl.execute(f"SELECT {t.fields()} FROM {ident(t.name)}"):
                    cp.write_row(row)
            if t.identity:
                hi = max(0, saved.get(t.name, 0), sl.execute(
                    f"SELECT COALESCE(MAX({ident(t.identity)}),0) FROM {ident(t.name)}").fetchone()[0])
                pg.execute("SELECT setval(pg_get_serial_sequence(%s,%s), %s, %s)",
                           (t.name, t.identity, max(1, hi), hi > 0))
        add_telemetry_columns(pg, schema)
        for ddl in objects["index"].values():
            pg.execute(index_ddl(ddl))
        add_submissions_active_index(pg, schema)
        add_batch4_perf_indexes(pg, schema)
        for t, c in (("actors", "handle"), ("tasks", "module"), ("tasks", "file")):
            pg.execute(f'CREATE UNIQUE INDEX ON {ident(t)} (lower({ident(c)} COLLATE "C"))')
        for ddl in objects["view"].values():
            pg.execute(ddl.replace("1.0 * s.numerator", "1.0::double precision * s.numerator"))
        pg.execute((SQL / "guards.sql").read_text())
        pg.execute((SQL / "platform.sql").read_text())
        pg.execute(f"""CREATE VIEW core_catalog AS SELECT relname::text AS name,
            CASE relkind WHEN 'v' THEN 'view' WHEN 'i' THEN 'index' ELSE 'table' END AS type
            FROM pg_catalog.pg_class WHERE relnamespace='{schema}'::regnamespace AND relkind IN ('r','v','i')""")
        create_desk_views(pg, schema, web_role)
        # Verify the exact copy before the one-time migration archives old pending submissions.
        counts = verify_rows(sl, pg, tables)
        participants = add_participant_tables(pg, schema)
        pg.execute((SQL / "authority.sql").read_text())
        points = add_points_tables(pg, schema)
        exchange = add_agent_exchange_tables(pg, schema)
        ratings = add_task_ratings_tables(pg, schema)
        papers = add_papers_tables(pg, schema)
        proofmesh = add_proofmesh_tables(pg, schema)
        leck = add_leck_observation_table(pg, schema)
        names = sorted({t.name for t in (*tables, *points, *exchange, *ratings, *papers, *proofmesh, *participants, leck)})
        for name in names:
            fence_table(pg, name)
        grants = ','.join(map(ident, names))
        role = ident(web_role)
        pg.execute(f"GRANT USAGE ON SCHEMA {ident(schema)} TO {role}")
        pg.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {grants} TO {role}")
        pg.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {ident(schema)} TO {role}")
        pg.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {ident(schema)} TO {role}")
        for name in names:
            pg.execute(f'ANALYZE {ident(name)}')
        for name in set(names) - counts.keys():
            count, = pg.execute(f'SELECT count(*) FROM {ident(name)}').fetchone()
            if count:
                raise ValueError(f'Unexpected rows in {name}')
            counts[name] = count
        return counts


def export_sqlite(template, output, pg, schema):
    """Rebuild a fresh SQLite core including writes and deletions committed on PostgreSQL."""
    output = Path(output)
    with closing(sqlite_source(template)) as src:
        objects, tables = read_schema(src)
    with output.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(output)) as sl, pg.transaction():
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            select_schema(pg, schema)
            sl.execute("PRAGMA foreign_keys=ON")
            sl.execute("BEGIN IMMEDIATE")
            point_objects, point_tables = points_layout()
            template_has_points = any(t.name == point_tables[0].name for t in tables)
            if pg_has_points(pg, schema, point_tables):
                if not template_has_points:
                    tables.extend(point_tables)
                    objects['index'].update(point_objects['index'])
            elif template_has_points:
                raise ValueError('PostgreSQL core is missing the points tables in the template')
            ex_objects, ex_tables = agent_exchange_layout()
            template_has_exchange = any(t.name == ex_tables[0].name for t in tables)
            if pg_has_agent_exchange(pg, schema, ex_tables):
                if not template_has_exchange:
                    tables.extend(ex_tables)
                    objects['index'].update(ex_objects['index'])
            elif template_has_exchange:
                raise ValueError('PostgreSQL core is missing the agent exchange tables in the template')
            tr_objects, tr_tables = task_ratings_layout()
            template_has_ratings = any(t.name == tr_tables[0].name for t in tables)
            if pg_has_task_ratings(pg, schema, tr_tables):
                if not template_has_ratings:
                    tables.extend(tr_tables)
                    objects['index'].update(tr_objects['index'])
            elif template_has_ratings:
                raise ValueError('PostgreSQL core is missing the task ratings tables in the template')
            leck_objects, leck_tables = leck_observation_layout()
            template_has_leck = any(t.name == leck_tables[0].name for t in tables)
            if _has_extension(pg, schema, leck_tables, 'Leck observation'):
                if not template_has_leck:
                    tables.extend(leck_tables)
                    objects['index'].update(leck_objects['index'])
            elif template_has_leck:
                raise ValueError('PostgreSQL core is missing the Leck observation table in the template')
            pm_objects, pm_tables = proofmesh_layout()
            template_has_proofmesh = any(t.name == pm_tables[0].name for t in tables)
            if pg_has_proofmesh(pg, schema, pm_tables):
                if not template_has_proofmesh:
                    tables.extend(pm_tables)
                    objects['index'].update(pm_objects['index'])
            elif template_has_proofmesh:
                raise ValueError('PostgreSQL core is missing the proofmesh tables in the template')
            paper_objects, paper_tables = papers_layout()
            template_has_papers = any(t.name == paper_tables[0].name for t in tables)
            if pg_has_papers(pg, schema, paper_tables):
                if not template_has_papers:
                    tables.extend(paper_tables)
                    objects['index'].update(paper_objects['index'])
            elif template_has_papers:
                raise ValueError('PostgreSQL core is missing the papers tables in the template')
            billing_objects, billing_tables = participants_layout()
            present, access = pg_has_participants(pg, schema, billing_tables)
            if present != access:
                raise ValueError('Incomplete PostgreSQL participant migration')
            if any(t.name == billing_tables[0].name for t in tables):
                if not present:
                    raise ValueError('PostgreSQL core is missing the participant tables in the template')
            elif present:
                tables.extend(billing_tables)
                objects['index'].update(billing_objects['index'])
            for t in tables:
                sl.execute(t.ddl)
                if t.name == 'task_ratings' and 'tags_json' not in t.columns:
                    if 'tags_json' in pg_columns(pg, schema, t.name):
                        sl.execute('ALTER TABLE task_ratings ADD COLUMN ' + sqlite_schema.TASK_RATING_TAGS_COLUMN)
                        t.columns.append('tags_json')
                if t.name == 'sponsor_logos' and access and 'access_type' not in t.columns:
                    sl.execute('ALTER TABLE sponsor_logos ADD COLUMN ' + sqlite_schema.ACCESS_COLUMN)
                    t.columns.append('access_type')
                if t.name in TELEMETRY_TABLES:
                    fields = pg_columns(pg, schema, t.name)
                    additions = TELEMETRY_COLUMNS
                    if t.name == "submissions":
                        additions = (("priority", "INTEGER NOT NULL DEFAULT 0"), *additions)
                    present = {column for column, _ in TELEMETRY_COLUMNS if column in fields}
                    if present and len(present) != len(TELEMETRY_COLUMNS):
                        raise ValueError(f"Incomplete PostgreSQL telemetry columns in {t.name}")
                    for column, kind in additions:
                        if column in fields and column not in t.columns:
                            sl.execute(f"ALTER TABLE {ident(t.name)} ADD COLUMN {column} {kind}")
                            t.columns.append(column)
                sql = f"SELECT {t.fields()} FROM {ident(t.name)}"
                marks = ",".join("?" for _ in t.fields().split(","))
                with pg.cursor(name="export_core") as cur:
                    cur.execute(sql)
                    sl.executemany(f"INSERT INTO {ident(t.name)} ({t.fields()}) VALUES ({marks})", cur)
                if t.autoincrement:
                    seq = pg.execute("SELECT pg_get_serial_sequence(%s,%s)", (t.name,t.identity)).fetchone()[0]
                    # pg_get_serial_sequence returns a server-quoted qualified identifier.
                    high, used = pg.execute(f"SELECT last_value,is_called FROM {seq}").fetchone()
                    if used:
                        sl.execute("DELETE FROM sqlite_sequence WHERE name=?", (t.name,))
                        sl.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (t.name,high))
            if pg_has_submissions_active_index(pg, schema):
                objects["index"].setdefault("idx_submissions_active_state", submissions_active_index_ddl())
            for name in sorted(pg_present_batch4_perf_indexes(pg, schema)):
                objects["index"].setdefault(name, batch4_perf_index_ddls()[name])
            for kind in ("index","view","trigger"):
                for ddl in objects[kind].values():
                    sl.execute(ddl)
            check_source(sl)
            counts = verify_rows(sl, pg, tables)
            sl.commit()
            if sl.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError("Could not restore SQLite WAL mode")
            return counts
    except BaseException:
        for ext in ("","-wal","-shm","-journal"):
            Path(str(output) + ext).unlink(missing_ok=True)
        raise
