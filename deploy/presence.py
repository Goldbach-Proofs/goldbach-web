"""Short-lived, site-wide counts for the public presence widget (live display heartbeats, with legacy leases separated)."""

from contextlib import closing
import sqlite3
if __package__:
    from .web.three_db_guard import connect_service
else:
    from web.three_db_guard import connect_service
import time
from collections import OrderedDict
from threading import Lock


_LIVE = """submitted_at IS NULL AND released_at IS NULL
           AND finished_at IS NULL AND expires_at > ?"""
_DISPLAY = "SELECT COUNT(*) FROM task_display_leases WHERE expires_at > ?"


def _seat_counts(desks, now):
    core = getattr(desks[0], "three_db_lifecycle", None) if desks else None
    if core is not None and all(
        getattr(d, "three_db_lifecycle", None) is core and d.display_db == core.activity_path for d in desks
    ):
        slugs = tuple(d.slug for d in desks)
        if len(set(slugs)) == len(slugs):
            # Count only mounted desks, checking that none disappeared. The
            # shared display store has always been counted once site-wide.
            marks = ",".join("?" for _ in slugs)
            with core._db(core.core_path) as db:
                leases, mounted = db.execute(f"""
                    WITH mounted AS (SELECT slug FROM desks WHERE slug IN ({marks}))
                    SELECT COUNT(*), (SELECT COUNT(*) FROM mounted)
                    FROM goldbach_leases WHERE desk IN (SELECT slug FROM mounted) AND {_LIVE}
                """, (*slugs, now)).fetchone()
            if mounted != len(slugs):
                raise ValueError("Unknown desk")
            with core.activity_reader() as db:
                return leases, db.execute(_DISPLAY, (now,)).fetchone()[0]

    leases = reported = 0
    seen = set()
    for desk in desks:
        with desk.transaction() as conn:
            leases += conn.execute(f"SELECT COUNT(*) FROM goldbach_leases WHERE {_LIVE}", (now,)).fetchone()[0]
        path = getattr(desk, "display_db", None)
        if path is not None and str(path) not in seen:
            seen.add(str(path))
            with closing(connect_service(path, timeout=5)) as db:
                reported += db.execute(_DISPLAY, (now,)).fetchone()[0]
    return leases, reported


class SitePresence:
    window = 90
    capacity = 32768

    def __init__(self, desks):
        self.desks = tuple(desks)
        self.visitors = OrderedDict()
        self.lock = Lock()
        self.agent_lock = Lock()
        self.agent_count = None
        self.reported_count = None
        self.legacy_count = None
        self.refresh_at = 0

    def knows_visitor(self, visitor):
        """Return whether `visitor` is already active in the current window without mutating state."""
        if visitor is None:
            return False
        with self.lock:
            now = time.monotonic()
            while self.visitors and next(iter(self.visitors.values())) <= now - self.window:
                self.visitors.popitem(last=False)
            return visitor in self.visitors

    def visitor_count(self, visitor=None):
        with self.lock:
            now = time.monotonic()
            while self.visitors and next(iter(self.visitors.values())) <= now - self.window:
                self.visitors.popitem(last=False)
            if visitor is not None:
                self.visitors[visitor] = now
                self.visitors.move_to_end(visitor)
                if len(self.visitors) > self.capacity:
                    self.visitors.popitem(last=False)
            return len(self.visitors)

    def snapshot(self, visitor=None):
        visitors = self.visitor_count(visitor)

        # One refresh per ten seconds, shared by all visitors.
        with self.agent_lock:
            if time.monotonic() >= self.refresh_at:
                try:
                    legacy_count, reported_count = _seat_counts(self.desks, int(time.time()))
                    self.reported_count = reported_count
                    self.legacy_count = legacy_count
                    self.agent_count = reported_count
                except sqlite3.Error:
                    self.agent_count = None
                    self.reported_count = None
                    self.legacy_count = None
                self.refresh_at = time.monotonic() + 10
            return {
                "visitors": visitors,
                "agents": self.agent_count,
                "reported_agents": self.reported_count,
                "legacy_agents": self.legacy_count,
                "window_seconds": self.window,
            }
