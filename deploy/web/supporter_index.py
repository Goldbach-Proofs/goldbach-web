"""A disposable, per-workspace read model for the public donation directory."""

from functools import lru_cache
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from weakref import finalize


# Old writers and out-of-band imports may not update the revision.
MAX_AGE = 20


@lru_cache(maxsize=12)
def _index(path, schema, workspace, since):
    return _Supporters()


def page(db, path, aggregate, query, page_no, size, *, since=0, ranked=False):
    """The caller holds an authority-checked reader on the source database."""
    index = _index(Path(path).resolve(), getattr(db, "schema", None), getattr(db, "workspace", None), since)
    revision = db.execute("SELECT value FROM afdian_sync WHERE key='supporters_revision'").fetchone()
    version = revision[0] if revision else None
    return index.page(db, version, aggregate, query, page_no, size, since, ranked)


class _Supporters:
    def __init__(self):
        self.lock = Lock()
        self.table = None
        self.revision = None
        self.expires = 0
        self.anonymous = 0

    def _refresh(self, source, revision, aggregate, since):
        # Aggregate once in the source DB, in display order. Don't retain IDs,
        # anonymous identities, raw notes or undisclosed amounts in the index.
        named, anonymous = aggregate(source, since)
        if self.table is None:
            self.table = sqlite3.connect(":memory:", check_same_thread=False)
            finalize(self, self.table.close)
            self.table.row_factory = sqlite3.Row
            self.table.execute("""CREATE TABLE supporters (
                name TEXT, folded TEXT, cents INTEGER, payments INTEGER, last_at INTEGER, message TEXT
            )""")
        with self.table:
            self.table.execute("DELETE FROM supporters")
            self.table.executemany(
                "INSERT INTO supporters VALUES (?,?,?,?,?,?)",
                ((row["name"], (row["name"] or "").casefold(),
                  None if row["hide_amount"] else int(row["cents"]), row["payments"], row["last_at"], row["message"])
                 for row in named),
            )
        self.anonymous = len(anonymous)
        self.revision = revision
        self.expires = monotonic() + MAX_AGE

    def page(self, source, revision, aggregate, query, page_no, size, since, ranked):
        # Serialize cold refreshes and access to this one in-memory connection.
        # All queries and locales share the same table, with no per-search cache.
        with self.lock:
            if revision != self.revision or monotonic() >= self.expires:
                self._refresh(source, revision, aggregate, since)
            where = " WHERE instr(folded, ?) > 0" if query else ""
            args = (query.casefold(),) if query else ()
            count = self.table.execute("SELECT count(*) FROM supporters" + where, args).fetchone()[0]
            anonymous = 0 if query else self.anonymous
            total = count + int(bool(anonymous))
            pages = max(1, -(-total // size))
            page_no = min(page_no, pages)
            # NULL amounts come last; ties retain recency and stable donor order.
            order = "cents DESC, rowid" if ranked else "rowid"
            rows = self.table.execute(
                "SELECT name, cents, cents IS NULL AS hide_amount, payments, last_at, message FROM supporters"
                + where + f" ORDER BY {order} LIMIT ? OFFSET ?", (*args, size, (page_no - 1) * size),
            ).fetchall()
            return rows, count, anonymous, page_no, pages
