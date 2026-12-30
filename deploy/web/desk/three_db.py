"""Three-file Desk adapter. Only the Desk's own SQL is supported.

A connection is bound to one slug for its entire lifetime. SQLite resolves
unqualified reads (including joins, windows and nested SELECTs) through TEMP
views. Writes go to the physical table, preserving native rowcount, RETURNING,
conflict handling and SAVEPOINT semantics. No global monkey patches.
"""
from contextlib import closing, contextmanager, ExitStack
from functools import lru_cache
import re
import sqlite3
import time

from .sqlite_util import db_write_lock
from .three_db_lifecycle import _paths, LifecycleError

_TABLES = frozenset("""
goldbach_leases verdicts goldbach_check_failures goldbach_task_openings
goldbach_resolution_targets workbench_sessions consumed_recover_challenges
reductions cut_tasks cut_premises assembled_proofs point_adjustments
additional_proofs reward_pools reward_shares goldbach_baseline_replays
dynamic_routes dynamic_tasks dynamic_task_audit
""".split())
_VIEWS = {'posted_reward_shares', 'public_reward_pools'}
_SEQUENCE = dict(goldbach_leases='lease_seq', reward_pools='id', point_adjustments='id',
                 additional_proofs='id', dynamic_task_audit='seq')
_INSERT = re.compile(r'INSERT\s+(OR\s+IGNORE\s+)?INTO\s+(\w+)\s*(?:\(([\w,\s]+)\))?\s*VALUES\s*\(', re.I)
_MUTATE = re.compile(r'(UPDATE|DELETE\s+FROM)\s+(\w+)\s+', re.I)
_TOKENS = re.compile(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|\w+|[()]""")
_FORBIDDEN = re.compile(r"""--|/\*|;|\b(?:main|temp)\s*\.|[\x00`\[\]]""", re.I)


def _physical(table):
    if table not in _TABLES:
        raise ValueError('Unsupported desk table')
    return 'desk_reductions' if table == 'reductions' else table


def _outer_words(sql):
    """Find clause boundaries outside strings, function calls and subqueries."""
    depth = 0
    for match in _TOKENS.finditer(sql):
        word = match[0].upper()
        if word == '(':
            depth += 1
        elif word == ')':
            depth -= 1
            if depth < 0:
                raise ValueError('Unbalanced SQL')
        elif depth == 0:
            yield word, match.start(), match.end()
    if depth:
        raise ValueError('Unbalanced SQL')


@lru_cache(maxsize=512)
def _mutation(sql, literal):
    match = _MUTATE.match(sql)
    if not match:
        raise ValueError('Unsupported desk mutation')
    verb, table = match.groups()
    table = table.lower()
    clauses = [(w, a, b) for w, a, b in _outer_words(sql) if w in ('WHERE', 'RETURNING')]
    if [w for w, _, _ in clauses] not in (['WHERE'], ['WHERE', 'RETURNING']):
        raise ValueError('Desk mutations require a single outer WHERE')
    _, a, b = clauses[0]
    end = clauses[1][1] if len(clauses) > 1 else len(sql)
    assignment = sql[match.end():a]
    if re.search(r'\b(desk|lease_seq|rowid)\b', assignment, re.I):
        raise ValueError('Cannot change desk or cursor')
    return (f'{verb} main.{_physical(table)} {assignment} WHERE desk={literal} '
            f'AND ({sql[b:end]}) {sql[end:]}')


class _Cursor:
    def __init__(self, scope):
        self._scope = scope
        self._cursor = scope._db.cursor()

    @property
    def row_factory(self):
        return self._cursor.row_factory

    @row_factory.setter
    def row_factory(self, factory):
        self._cursor.row_factory = factory

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def execute(self, sql, args=()):
        self._scope._execute(self._cursor, sql, args)
        return self

    def executemany(self, sql, rows):
        for args in rows:
            self.execute(sql, args)
        return self

    def __iter__(self):
        yield from self._cursor

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def close(self):
        self._cursor.close()


class DeskConnection:
    def __init__(self, db, desk, write):
        if db.in_transaction:
            raise ValueError('Bind desk before beginning a transaction')
        db.execute('PRAGMA foreign_keys=ON')
        if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
            raise ValueError('Cannot enable foreign keys')
        if not isinstance(desk, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', desk):
            raise ValueError('Invalid desk slug')
        row = db.execute('SELECT quote(slug) FROM main.desks WHERE slug=?', (desk,)).fetchone()
        if not row:
            raise ValueError('Unknown desk')
        self._db, self.desk_slug, self._literal, self._write = db, desk, row[0], write
        self._fields = {}
        self._versioned = False
        # Never bind a second desk or accept pre-existing shadow objects.
        if db.execute('SELECT 1 FROM sqlite_temp_schema LIMIT 1').fetchone():
            raise ValueError('Requires a fresh SQLite connection')
        for name in sorted(_TABLES | _VIEWS):
            source = name if name in _VIEWS else _physical(name)
            fields = [r[1] for r in db.execute(f'PRAGMA main.table_info({source})')]
            if not fields or fields[0] != 'desk':
                raise ValueError(f'Invalid merged table {source}')
            if name == 'goldbach_leases':
                self._versioned = 'task_rev' in fields
            self._fields[name] = [f for f in fields if f not in ('desk', 'lease_seq', 'task_rev')]
            cols = ','.join('"' + f.replace('"', '""') + '"' for f in self._fields[name])
            if name == 'goldbach_leases':
                cols += ',lease_seq AS rowid'
            db.execute(f'CREATE TEMP VIEW {name} AS SELECT {cols} FROM main.{source} WHERE desk={self._literal}')
        if not write:
            db.execute('PRAGMA query_only=ON')
        self._reading = False
        db.set_authorizer(self._authorize)

    def _authorize(self, action, table, column, database, origin):
        # Even quoted schema names and SQL inside CTEs go through SQLite's
        # resolved table names. Only allow main reads through the Desk views.
        if self._reading:
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and database != 'temp':
                if table in ('sqlite_master', 'sqlite_schema'):
                    return sqlite3.SQLITE_OK
                # COUNT(*) may supply no schema name at all. A CTE may also
                # take the name of a view. Verify source and destination.
                expected = 'desk_reductions' if origin == 'reductions' else origin
                if origin in _VIEWS and table in (origin, 'goldbach_leases', 'reward_shares', 'reward_pools'):
                    return sqlite3.SQLITE_OK
                if origin not in _TABLES or table != expected:
                    return sqlite3.SQLITE_DENY
        elif action == sqlite3.SQLITE_UPDATE and column in ('desk', 'lease_seq', 'task_rev'):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def hidden_task_ids(self):
        """Exclude explicitly hidden IDs anywhere, including old verdicts on a previous desk."""
        # idx_tasks_visibility starts with (visibility, desk). Seek to the
        # next owner of public tasks instead of joining every public task.
        # Both columns are NOT NULL. The two ranges skip the public key, and
        # the LEFT JOIN also hides tasks whose owner is missing.
        return frozenset(row[0] for row in self._db.execute("""
            WITH RECURSIVE owners(slug) AS (
                SELECT MIN(desk) FROM main.tasks WHERE visibility='public'
                UNION ALL
                SELECT (SELECT MIN(desk) FROM main.tasks WHERE visibility='public' AND desk>o.slug)
                FROM owners o WHERE o.slug IS NOT NULL
            )
            SELECT id FROM main.tasks WHERE visibility<'public' OR visibility>'public'
            UNION ALL
            SELECT id FROM main.tasks WHERE visibility='public' AND desk IN (
                SELECT o.slug FROM owners o LEFT JOIN main.desks d ON d.slug=o.slug
                WHERE o.slug IS NOT NULL AND d.visibility IS NOT 'public'
            )
        """))

    def certificate_task(self, task_id):
        return self._db.execute("""
            SELECT 1 FROM main.desks d
            LEFT JOIN main.tasks t ON t.id=?
            WHERE d.slug=? AND d.visibility='public'
              AND ((t.desk=d.slug AND t.visibility='public') OR (t.id IS NULL AND EXISTS (
                  SELECT 1 FROM main.cut_tasks c WHERE c.desk=d.slug AND c.id=?
              )))
        """, (task_id, self.desk_slug, task_id)).fetchone() is not None

    def certificate_tasks(self, task_ids):
        ids = list(dict.fromkeys(tid for tid in task_ids if isinstance(tid, str) and tid))
        if not ids:
            return set()
        marks = ",".join("?" for _ in ids)
        rows = self._db.execute(
            f"""
            SELECT 1, t.id, t.desk, t.visibility
            FROM main.desks d
            LEFT JOIN main.tasks t ON t.id IN ({marks})
            WHERE d.slug=? AND d.visibility='public'
            """,
            (*ids, self.desk_slug),
        ).fetchall()
        if not rows:
            return set()
        task_map = {row[1]: (row[2], row[3]) for row in rows if row[1] is not None}
        allowed = {
            tid for tid, (owner, vis) in task_map.items()
            if owner == self.desk_slug and vis == "public"
        }
        missing = [tid for tid in ids if tid not in task_map]
        if missing:
            cmarks = ",".join("?" for _ in missing)
            for row in self._db.execute(
                f"SELECT id FROM main.cut_tasks WHERE desk=? AND id IN ({cmarks})",
                (self.desk_slug, *missing),
            ).fetchall():
                allowed.add(row[0])
        return allowed

    def public_verdict_manifest(self, run_id, attempt):
        """Check one scoped verdict against its task's current owner, including after a move."""
        # Keep the desk-scoped verdicts view. Only the task and its owner are
        # global lookups. A retired ID has no task row and remains visible.
        return self._db.execute("""
            SELECT json_extract(CAST(v.body AS TEXT), '$.manifest')
            FROM verdicts v
            LEFT JOIN main.tasks t ON t.id=json_extract(CAST(v.body AS TEXT), '$.lemma_id')
            LEFT JOIN main.desks d ON d.slug=t.desk
            WHERE v.run_id=? AND v.attempt=?
              AND (t.id IS NULL OR (t.visibility='public' AND d.visibility='public'))
        """, (run_id, attempt)).fetchone()

    def verdict_filter(self, hidden, *, indexed=False):
        """Keep short lists inline and bound SQL size for large private catalogues."""
        if not hidden:
            return "", ()
        key = "lemma" if indexed else "json_extract(CAST(body AS TEXT), '$.lemma_id')"
        if len(hidden) <= 512:
            marks = ",".join("?" for _ in hidden)
            return f"WHERE coalesce({key} NOT IN ({marks}), 1)", tuple(hidden)
        return self._large_verdict_filter(key, hidden)

    def _large_verdict_filter(self, key, hidden):
        # SQLite desk connections live for one transaction. Reuse its immutable
        # set without a temp table, a write, or relaxing the read authorizer.
        self._db.create_function("desk_task_hidden", 1, frozenset(hidden).__contains__, deterministic=True)
        return f"WHERE NOT desk_task_hidden({key})", ()

    def ordered_cut_tasks(self):
        """Preserve the original per-desk insertion order, independent of the PK index."""
        # A historical descriptor must never re-introduce a task hidden by
        # the control plane or moved to another desk. Native cuts can lack a
        # platform row, so a missing join is not a reason to suppress them.
        return self._db.execute("""
            SELECT c.id,c.descriptor FROM main.cut_tasks c
            JOIN main.desks d ON d.slug=c.desk AND d.visibility='public'
            LEFT JOIN main.tasks t ON t.id=c.id
            WHERE c.desk=? AND (t.id IS NULL OR (t.desk=c.desk AND t.visibility='public'))
            ORDER BY c.rowid""", (self.desk_slug,))

    def open_tasks(self, gap=None):
        """Fetch the current versioned task identities inside the claim transaction."""
        if not self._versioned:
            raise ValueError('Initialize a local working copy before taking claims')
        sql = """SELECT t.id, t.statement_sha256 FROM main.lifecycle_tasks t
                 JOIN main.goldbach_task_openings o ON o.desk=t.desk AND o.gap=t.id
                 WHERE t.desk=? AND t.status='open' AND t.closing_event IS NULL"""
        if gap is not None:
            return dict(self._db.execute(sql + ' AND t.id=?', (self.desk_slug, gap)))
        return dict(self._db.execute(sql, (self.desk_slug,)))

    def current_lease(self, token_hash):
        if not self._versioned:
            return False
        return self._db.execute("""SELECT 1 FROM main.goldbach_leases l
            JOIN main.lifecycle_tasks t ON t.desk=l.desk AND t.id=l.gap AND t.task_rev=l.task_rev
            AND t.statement_sha256=l.statement_sha256
            WHERE l.desk=? AND l.token_hash=? AND t.status='open' AND t.closing_event IS NULL""",
            (self.desk_slug, token_hash)).fetchone() is not None

    def bind_cut(self, gap, statement_sha256):
        """Register a newly committed premise in the same transaction as the cut."""
        if not self._write or not self._versioned or not self._db.in_transaction:
            raise LifecycleError('New cuts require a writable, versioned desk transaction')
        inserted = self._db.execute("""
            INSERT INTO main.lifecycle_cut_tasks(desk,id,statement_sha256,status)
            SELECT c.desk,c.id,?,'open' FROM main.cut_tasks c
            JOIN main.goldbach_task_openings o ON o.desk=c.desk AND o.gap=c.id
            WHERE c.desk=? AND c.id=? AND NOT EXISTS (SELECT 1 FROM main.tasks WHERE id=c.id)
        """, (statement_sha256, self.desk_slug, gap))
        if inserted.rowcount != 1:
            raise sqlite3.IntegrityError('Cut already owned by a platform task or missing its opening')

    def rollback(self):
        self._db.rollback()

    def cursor(self):
        return _Cursor(self)

    def execute(self, sql, args=()):
        return self.cursor().execute(sql, args)

    def executemany(self, sql, rows):
        return self.cursor().executemany(sql, rows)

    def close(self):
        self._db.close()

    def _execute(self, cursor, sql, args):
        sql = sql.strip().removesuffix(';').rstrip()
        if (not sql or _FORBIDDEN.search(sql) or '"' in sql
                or re.search(r"'(?:main|temp)'\s*\.", sql, re.I)):
            raise ValueError('Unsupported SQL in desk scope')
        verb = sql.split(None, 1)[0].upper()
        if verb in ('SELECT', 'WITH'):
            if verb == 'WITH' and any(w in ('UPDATE', 'DELETE', 'INSERT', 'REPLACE') for w, _, _ in _outer_words(sql)):
                raise ValueError('Writable CTEs not supported')
            if re.search(r'\b(?:desk_reductions|desk_sequences)\b', sql, re.I):
                raise ValueError('Use scoped table names')
            self._reading = True
            try:
                return cursor.execute(sql, args)
            finally:
                self._reading = False
        if re.fullmatch(r'PRAGMA\s+(?:database_list|foreign_keys|table_info\(\w+\))', sql, re.I):
            return cursor.execute(sql, args)
        if verb in ('BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'RELEASE'):
            return cursor.execute(sql, args)
        if not self._write:
            raise ValueError('Read-only desk connection')
        if not self._db.in_transaction:
            self._db.execute('BEGIN IMMEDIATE')
        if verb in ('UPDATE', 'DELETE'):
            if re.search(r'\b(?:rowid|_rowid_|oid|task_rev|lease_seq)\b', sql, re.I):
                raise ValueError('Use a logical business key for Desk writes')
            # Only the two reviewed nested reads in verdicts.py are needed.
            # Deny arbitrary UPDATE ... FROM and unreviewed subqueries.
            canonical = ' '.join(sql.lower().split())
            nested = (
                'select run from cut_premises where child=?',
                'select 1 from goldbach_leases where pr = ? and head = ? and run_id is not null and token_hash != ?',
            )
            for subquery in nested:
                canonical = canonical.replace(subquery, '')
            if re.search(r'\b(?:select|join|from)\b', canonical.removeprefix('delete from ')):
                raise ValueError('Unsupported Desk write subquery')
            return cursor.execute(_mutation(sql, self._literal), args)
        match = _INSERT.match(sql)
        if not match:
            raise ValueError('Only single-row Desk VALUES inserts are supported')
        ignore, table, names = match.groups()
        table = table.lower()
        source = _physical(table)
        key = _SEQUENCE.get(table)
        fields = [c.strip().lower() for c in names.split(',')] if names else self._fields[table]
        if not set(fields) <= set(self._fields[table]) or key in fields or len(set(fields)) != len(fields):
            raise ValueError('Invalid Desk INSERT fields or explicit sequence')
        tail = sql[match.end():]
        # These are the only upserts used by the desk. Their targets are local.
        suffix = tail.rsplit(')', 1)[-1].strip()
        if re.search(r'\bON\s+CONFLICT\b', tail, re.I):
            values, suffix = tail.split(')', 1)
            normalized = ''.join(suffix.lower().split())
            allowed = {
                'consumed_recover_challenges': 'onconflict(challenge_hash)donothing',
                'workbench_sessions': ('onconflict(token_hash)doupdatesetinstance=excluded.instance,'
                                       'last_seen=excluded.last_seenwhereinstance=excluded.instance'),
            }
            if normalized != allowed.get(table):
                raise ValueError('Unsupported Desk conflict action')
            tail = values + ')' + suffix.replace('(', '(desk,', 1)
        elif suffix or re.search(r'\)\s*,\s*\(|\b(?:SELECT|RETURNING|CONFLICT)\b', tail, re.I):
            raise ValueError('Unsupported Desk INSERT suffix')
        if self._versioned and table == 'goldbach_leases':
            # Desk.claim and submit_direct both bind these fields. Only accept
            # positional values up to the required identifiers. The immediate
            # transaction prevents a close/reopen between binding and insert.
            values = tail.split(')', 1)[0].split(',')
            indices = [fields.index(f) for f in ('gap', 'statement_sha256')]
            if any(v.strip() != '?' for v in values[:max(indices)+1]):
                raise ValueError('Bind formal lease identity with parameters')
            task = self._db.execute(
                "SELECT task_rev FROM main.lifecycle_tasks WHERE desk=? AND id=? "
                "AND statement_sha256=? AND status='open' AND closing_event IS NULL",
                (self.desk_slug, *(args[i] for i in indices))).fetchone()
            if task is None:
                raise sqlite3.IntegrityError('stale or unbound formal lease')
            args = (task[0], *args)
            fields = ['task_rev', *fields]
            tail = '?,' + tail
        prefix = 'desk,' + (key + ',' if key else '')
        statement = (f"INSERT {ignore or ''}INTO main.{source}({prefix}{','.join(fields)}) "
                     f"VALUES(?,{'?,' if key else ''}{tail}")
        if not key:
            return cursor.execute(statement, (self.desk_slug, *args))
        db = self._db
        db.execute('SAVEPOINT desk_allocate')
        try:
            row = db.execute('UPDATE desk_sequences SET last_id=last_id+1 '
                             'WHERE desk=? AND entity=? RETURNING last_id', (self.desk_slug, table)).fetchone()
            if not row:
                raise ValueError('Missing desk sequence')
            cursor.execute(statement, (self.desk_slug, row[0], *args))
            if cursor.rowcount != 1:
                db.execute('ROLLBACK TO desk_allocate')
        except BaseException:
            db.execute('ROLLBACK TO desk_allocate')
            raise
        finally:
            db.execute('RELEASE desk_allocate')


def scoped_connection(db, desk, *, write=False):
    return DeskConnection(db, desk, write)


def catalogue_bindings(desk, openings, *, sync):
    """Keep historical timestamps and targets. Never infer ownership from the catalogue alone."""
    def read():
        with desk.transaction() as conn:
            return (
                dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings")),
                dict(conn.execute("SELECT gap, target FROM goldbach_resolution_targets")),
            )

    times, targets = read()
    if not sync:
        return times, targets
    missing = desk.gaps.keys() - times.keys()
    aliases = desk.refutation_targets.keys() - targets.keys()
    if not missing and not aliases:
        return times, targets
    now = int(time.time())
    lifecycle = desk.three_db_lifecycle
    with lifecycle._db(lifecycle.core_path, "catalogue") as db:
        db.executemany("""
            INSERT INTO goldbach_task_openings(desk,gap,opened_at)
            SELECT desk,id,coalesce(?,opened_at) FROM tasks
            WHERE desk=? AND id=? AND statement_sha256=?
            ON CONFLICT(desk,gap) DO NOTHING
        """, [(min(now, openings[gap]) if openings and gap in openings else None,
               desk.slug, gap, desk.statement_hashes[gap])
              for gap in missing])
        db.executemany("""
            INSERT INTO goldbach_resolution_targets(desk,gap,target)
            SELECT a.desk,a.id,t.id FROM tasks a JOIN tasks t ON t.desk=a.desk
            WHERE a.desk=? AND a.id=? AND a.statement_sha256=? AND t.id=? AND t.statement_sha256=?
            ON CONFLICT(desk,gap) DO NOTHING
        """, [(desk.slug, gap, desk.statement_hashes[gap], target, desk.statement_hashes[target])
              for gap, target in desk.refutation_targets.items() if gap in aliases])
    return read()


@contextmanager
def transaction(lifecycle, desk, *, write=False):
    """Queue PostgreSQL writers before checkout. Build SQLite views before locking."""
    path, _ = _paths(lifecycle.core_path.parent)
    from ..core_postgres import connect
    from .postgres_scope import PostgresDesk
    with ExitStack() as stack:
        def lock_writer():
            # Match moderation_tx's lock order without tying up a pool slot.
            stack.enter_context(db_write_lock(path))
            if _paths(lifecycle.core_path.parent)[0] != path:
                raise LifecycleError('工作副本路径已改变')

        pg = connect(path, read_only=not write, pooled=True, before_checkout=lock_writer if write else None)
        db = stack.enter_context(closing(pg or sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=10)))
        if pg is not None:
            if pg.workspace != lifecycle._workspace:
                raise LifecycleError('工作副本批次不匹配')
        elif lifecycle._identity(db) != lifecycle._workspace:
            raise LifecycleError('工作副本批次不匹配')
        db.row_factory = sqlite3.Row
        if pg is None:
            db.execute('PRAGMA synchronous=FULL')
            scope = scoped_connection(db, desk, write=write)
            if write:
                stack.enter_context(db_write_lock(path))
        else:
            scope = PostgresDesk(db, desk, write)
        with db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield scope
