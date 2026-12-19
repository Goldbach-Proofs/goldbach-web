#!/usr/bin/env python3
"""Benchmark console read models against an isolated synthetic three-DB core.

Run from the repository with python -B ops/bench_console_reads.py --runs 10.
Excludes HTTP, authentication, donation sync and browser rendering. Concurrent
reads include a SELECT 1 under the writer lock to measure reader interference.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.desk import Desk, WORKBENCH_WINDOW
from deploy.web.control_plane import console
from deploy.web.control_plane.store import PlatformStore
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy

DESKS = ["goldbach", "erdos"] + [f"desk{i}" for i in range(14)]


def seed(work, rows, tasks):
    """Populate the disposable test fixture before workspace initialization."""
    now = int(time.time())
    with closing(sqlite3.connect(work / "goldbach.sqlite3")) as db, db:
        db.executemany("INSERT INTO desks(slug,title_zh,title_en,created_at,visibility) VALUES(?,?,'',0,?)", [
            (k, k, "deleted" if k == DESKS[-1] else "reserve" if k == DESKS[-2] else "public")
            for k in DESKS[2:]
        ])
        db.execute("INSERT INTO actors(id,handle,created_at) VALUES(1,'alice',0)")
        states = ("open", "open", "proved", "proved", "refuted", "proved", "closed")
        db.executemany("""
            INSERT INTO tasks(id,desk,status,depends_on_json,visibility,module,file,statement,statement_sha256,
                              opened_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'digest',0,0,0)
        """, ((f"t{i}", DESKS[i % len(DESKS)], states[i % len(states)],
               json.dumps([f"t{i-4}"]) if i % 3 == 0 and i > 4 else "[]",
               "reserve" if i % 43 == 0 else "public", f"M{i}", f"file-{i}.lean", "s" * 180)
              for i in range(tasks)))

        def activity():
            for i in range(rows):
                state = {98: "queued", 99: "running"}.get(i % 200)
                yield i, DESKS[i % len(DESKS)], state, now - ((rows - 1 - i) // 2) * 720

        db.executemany("""
            INSERT INTO submissions(id,desk,task_id,state,created_at,kind,module,entry_file,actor_id,handle,
                                    bundle_sha256,file_count,total_bytes,files_json,diagnostic)
            VALUES(?,?,?,?,?,'prove',?,'entry',1,?,'sha',1,1,'[]',?)
        """, ((f"s{i}", desk, f"t{i % tasks}", state or ("accepted" if i % 3 == 2 else "rejected"),
               created, f"M{i}", f"user-{i % 157}", "d" * 650) for i, desk, state, created in activity()))
        db.executemany("""
            INSERT INTO jobs(id,target_id,desk,created_at,kind,payload_json,ci_backend,state)
            VALUES(?,?,?,?,?,'{}','v4',?)
        """, ((f"j{i}", f"s{i}", desk, created, "verify" if i % 8 else "assembly", state or "completed")
              for i, desk, state, created in activity()))
        detail = json.dumps({"note": "z" * 380})
        db.executemany("""
            INSERT INTO audit_log(action,actor_handle,target,detail_json,created_at) VALUES(?,?,?,?,?)
        """, ((f"action-{i % 20}", f"user-{i % 157}", f"task-{i}", detail, now - i) for i in range(2 * rows)))


def summary(times):
    times = sorted(times)
    return {"p50_ms": round(median(times), 3), "p95_ms": round(times[math.ceil(0.95 * len(times)) - 1], 3)}


def measure(store, work, runs, workers, views=console):
    app = SimpleNamespace(
        DESKS={k: Desk.from_three_db(work, [], b"test", slug=k) for k in DESKS},
        WORKBENCH_WINDOW=WORKBENCH_WINDOW, ZHIHU=SimpleNamespace(db=None),
        donations=SimpleNamespace(sync_state=lambda _, *, pooled: dict(orders=0, sponsors=0, pending=0, last_sync_at=0)),
    )
    admin, member = {"scopes": ["admin"]}, {"scopes": ["publish"]}

    def probe():
        with store._lock:
            store._conn.execute("SELECT 1").fetchone()

    cases = {
        "overview_admin": lambda: views.overview(store, admin, "24h"),
        "overview_publish": lambda: views.overview(store, member, "24h"),
        "overview_publish_30d": lambda: views.overview(store, member, "30d"),
        "submissions": lambda: views.submissions(store, member, {}.get),
        "jobs": lambda: views.jobs(store, member, {}.get),
        "active": lambda: views.jobs(store, member, {"state": "active"}.get),
        "job": lambda: views.jobs(store, member, {"id": "j48"}.get),
        "audit": lambda: views.audit(store, {}.get),
        "audit_search": lambda: views.audit(store, {"q": "user-103"}.get),
        "services": lambda: views.services(app),
        "writer_probe": probe,
    }

    def sample(name):
        start = time.perf_counter_ns()
        cases[name]()
        return (time.perf_counter_ns() - start) / 1e6

    serial = {}
    for key in cases:
        sample(key)
        times = []
        for _ in range(runs):
            store._invalidate_read_caches()
            times.append(sample(key))
        serial[key] = summary(times)
    result = {"serial": serial}
    if workers:
        mix = ["submissions", "jobs", "active", "writer_probe", "audit", "job"]
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(sample, mix))
            start = time.perf_counter()
            times = list(pool.map(sample, mix * runs))
            elapsed = time.perf_counter() - start
        result["concurrent"] = {
            "workers": workers, "reads_per_second": round(len(times) / elapsed, 2),
            "by_read": {k: summary(times[i::len(mix)]) for i, k in enumerate(mix)},
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=11200, help="submissions and jobs per table")
    parser.add_argument("--tasks", type=int, default=22000, help="additional tasks")
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--workers", type=int, default=4, help="set 0 to skip concurrent reads")
    args = parser.parse_args()
    if min(args.rows, args.tasks, args.runs) < 1 or args.workers < 0:
        parser.error("rows, tasks and runs must be positive, workers must be nonnegative")
    with TemporaryDirectory() as folder, patch.dict(os.environ, CREDENTIALS_DIRECTORY=folder, GOLDBACH_CI_V4_TOKEN=""):
        work = Path(folder) / "work"
        work.mkdir()
        raw_copy(work)
        seed(work, args.rows, args.tasks)
        bootstrap(work)
        with closing(PlatformStore(Path(folder) / "vault", three_db_dir=work)) as store:
            store._conn.execute("ANALYZE")
            report = measure(store, work, args.runs, args.workers)
    print(json.dumps({"sqlite": sqlite3.sqlite_version, **vars(args), **report}, indent=2))


if __name__ == "__main__":
    main()
