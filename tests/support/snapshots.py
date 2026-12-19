"""Pristine source databases and optional staging inventory for migration tests."""
from contextlib import closing
from functools import cache
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Lock
import unittest

from ops import migrate_sqlite_3db as cli
from ops.sqlite_3db import convert, files, schema

_source_init = Lock()


@cache
def _source_images():
    """Keep only the bytes of the closed, pristine source databases."""
    images = []
    with tempfile.TemporaryDirectory() as folder:
        for name in schema.SOURCES:
            path = Path(folder) / (name + ".sqlite3")
            with closing(sqlite3.connect(path)) as db, db:
                if name == "platform":  # WAL header, but no unmerged frames after close.
                    db.execute("PRAGMA journal_mode=WAL")
                schema.create_empty(db, name, include_recovery=name == "erdos")
                if name == "platform":
                    db.executemany("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES(?,'','',0)",
                                   [(convert.slug(s),) for s in schema.DESKS])
                elif name == "fact-graph":
                    db.executemany("INSERT INTO meta VALUES(?,?)", [
                        ("built_at", "2026-12-07T12:00:00Z"), ("node_count", "0"), ("edge_count", "0")])
            images.append((name, path.read_bytes()))
    return tuple(images)


class SnapshotFixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.parent = Path(folder.name).resolve()
        self.root = self.parent / ("备份 #1%" if os.name == "nt" else "备份 #1?")
        self.state = self.root / "state"
        self.platform = self.state / "control-plane/platform.sqlite3"
        self.graph = self.root / "content/current/fact-graph.sqlite"
        self.out = self.parent / "new"
        self.paths = {s: self.state / (s + ".sqlite3") for s in schema.SOURCES}
        self.paths.update({"platform": self.platform, "fact-graph": self.graph})
        with _source_init:
            images = _source_images()
        for name, image in images:
            path = self.paths[name]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(image)
        self.archive = self.state / "archive/old.sqlite3"
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"never touch")

    def edit(self, name, sql):
        with closing(sqlite3.connect(self.paths[name])) as db:
            db.executescript(sql)

    def migrate(self):
        return cli.migrate(self.state, self.platform, self.graph, self.out, self.root)

    def snapshot(self):
        return {p: files.digest(p) for p in self.root.rglob("*") if p.is_file()}

    def assert_clean(self):
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.parent.glob(".3db-*")))


def add_staging_desks(case):
    """Mirror the 15 desk inventories, including four opening-only databases."""
    case.edit("platform", """
        INSERT INTO desks(slug,title_zh,title_en,created_at)
        VALUES('planar-jacobian','','',1),('tfc','','',2);
    """)
    for name in ("planar-jacobian", "tfc"):
        case.paths[name] = case.state / (name + ".sqlite3")
        with closing(sqlite3.connect(case.paths[name])) as db:
            schema.create_empty(db, name, include_recovery=True)
    for name in schema.DESKS:
        case.edit(name, schema._sections()["open-gap"] +
                  ("" if name == "erdos" else schema._sections()["recovery"]))
    for i, name in enumerate(("legendre", "sieve-parity", "planar-jacobian", "tfc"), 1):
        case.edit(name, f"""
            DROP TABLE verdicts;
            INSERT INTO goldbach_task_openings(gap,opened_at) VALUES('shared',{i});
        """)
    case.edit("contributor-links", """
        CREATE TABLE mirrored_cdn_logos (logo_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
        INSERT INTO mirrored_cdn_logos VALUES(7,13),(11,42);
    """)
