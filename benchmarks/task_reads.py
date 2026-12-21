"""Synthetic catalogue benchmark for SQLite (no live server or credentials).

Run on both revisions with the same arguments. Use --distribution scattered
--deps 16 to exercise many distinct dependency lists on open tasks. The
default shared workload repeats a much smaller set of lists.
Time and SQL counts come from
separate invocations. Peak Python allocation excludes seeding and includes the
returned page, but excludes native database buffers and PostgreSQL work memory.
"""

import argparse
from contextlib import closing
import gc
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import tracemalloc
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.web.control_plane import store as cp
from deploy.web.control_plane.three_db import HARD_FLAGS_DDL
from benchmarks.queue_reads import LockTimer, sample


NOW = 1800000000


def desk(i):
    return "goldbach" if i % 5 else "erdos"


def tid(i):
    return f"L-{desk(i)}-task-{i:06}"


def seed(db, tasks, flags, cuts, deps, distribution="shared"):
    db.executescript(HARD_FLAGS_DDL)

    def task(i):
        status = "open" if i % 4 == 0 else "refuted" if i % 40 == 1 else "proved"
        required = []
        if distribution == "shared" and i % 16 and deps:
            start = (i % 400 // 4) * 4
            required = [tid((start + 4 * k + 2) % tasks) for k in range(deps)]
        elif distribution != "shared" and status == "open":
            # Vary the spread independently from the size of the catalogue.
            index = i // 4
            count = deps
            if distribution == "sparse":
                count = min(1, deps) if index % 10 == 1 else 0
            elif distribution == "mixed":
                bucket = index % 100
                count = min(deps, 0 if bucket < 75 else 1 if bucket < 90 else 3 if bucket < 98 else 16)
            required = [tid(2 + 4 * ((index * 193 + 43 * k) % (tasks // 4))) for k in range(count)]
        if required and (distribution == "shared" or len(required) >= 3):
            if i % 16 == 8:
                required[-1] = tid(0)
            elif i % 16 == 12:
                required[-1] = tid(1)
        module = f"Conjectures.Bench.T{i}"
        return (tid(i), desk(i), module, f"lean/{module}.lean", f"{i} = {i}", cp.policy.sha256_text(str(i)),
                status, i % 91, NOW - 1000 - i * 19, json.dumps(required),
                json.dumps({"brief": {"en": "sample " + str(i) + " " + "x" * 180}}),
                NOW - i * 11, module if i == 6 else None)

    db.executemany("""
        INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,status,points_base,opened_at,
                          depends_on_json,metadata_json,created_at,updated_at,resolved_module)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?)
    """, (task(i) for i in range(tasks)))
    db.executemany("""
        INSERT INTO task_hard_flags(id,task_id,desk,status,reason_short,evidence,flagger_identity,
                                    flagger_handle,model,created_at)
        VALUES(?,?,?,?,'hard','private evidence','id','author','model',?)
    """, ((i + 1, tid(i), desk(i), "approved" if i % 2 else "pending_review", i) for i in range(flags)))
    db.executemany("""
        INSERT INTO reductions(id,desk,parent_id,submission_id,module,file,created_at)
        VALUES(?,'goldbach',?,'seed',?,?,?)
    """, ((f"r{i}", tid(4), f"Cut{i}", f"Cut{i}.lean", i) for i in range(cuts)))
    db.executemany("""
        INSERT INTO reduction_premises(reduction_id,position,child_task_id) VALUES(?,?,?)
    """, ((f"r{i}", j, tid((i + j) % tasks)) for i in range(cuts) for j in range(4)))
    db.execute("""
        INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,files_json,verified_at)
        VALUES('Conjectures.Bench.T6','goldbach',?,'seed','Proof.lean','a','[]',1)
    """, (tid(6),))


def allocation(invoke):
    gc.collect()
    tracemalloc.start()
    try:
        invoke()
        current, peak = tracemalloc.get_traced_memory()
        return dict(peak_kib=round(peak / 1024, 1), retained_kib=round(current / 1024, 1))
    finally:
        tracemalloc.stop()


def measure(store, runs, memory=True):
    store._lock = LockTimer(store._lock)

    def bench(f, cold=False):
        result = sample(store, runs, f, invalidate=cold)
        if memory:
            if cold:
                store._invalidate_read_caches()
            result.update(allocation(f))
        return result

    with patch.object(cp.time, "time", return_value=NOW):
        return {
            "summary": bench(lambda: store.list_tasks(summary=True)),
            "list": bench(store.list_tasks),
            "list_cold": bench(store.list_tasks, cold=True),
            "list_ready": bench(lambda: store.list_tasks(ready_only=True, desk="goldbach")),
            "list_all": bench(lambda: store.list_tasks(status="all", limit=200, offset=1000)),
            "search": bench(lambda: store.list_tasks(query="sample 10", limit=10)),
            "empty_offset": bench(lambda: store.list_tasks(offset=1000000)),
            "detail": bench(lambda: store.get_task(tid(8))),
            "detail_cold": bench(lambda: store.get_task(tid(8)), cold=True),
            "detail_proof": bench(lambda: store.get_task(tid(6))),
            "detail_cuts": bench(lambda: store.get_task(tid(4))),
            "flags_desk": bench(lambda: store.active_hard_flags_for_desk("goldbach")),
            "flag_task": bench(lambda: store.active_hard_flag_for_task(tid(8))),
        }


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=int, default=22000)
    parser.add_argument("--flags", type=int, default=1100)
    parser.add_argument("--cuts", type=int, default=24)
    parser.add_argument("--deps", type=int, default=4)
    parser.add_argument("--distribution", choices=("shared", "sparse", "scattered", "mixed"), default="shared")
    parser.add_argument("--runs", type=int, default=12)
    parser.add_argument("--no-memory", action="store_true")
    args = parser.parse_args()
    if args.runs <= 0 or args.tasks < 9 or not 0 <= args.flags <= args.tasks or min(args.deps, args.cuts) < 0:
        parser.error("need >=9 tasks, 0..tasks flags, positive runs and nonnegative cuts and deps")
    return args


def main():
    args = arguments()
    with tempfile.TemporaryDirectory() as tmp, closing(cp.PlatformStore(tmp)) as store:
        with closing(sqlite3.connect(store.db_path)) as db, db:
            seed(db, args.tasks, args.flags, args.cuts, args.deps, args.distribution)
        result = measure(store, args.runs, memory=not args.no_memory)
    print(json.dumps(dict(sqlite=sqlite3.sqlite_version, inputs=vars(args), results=result), indent=2))


if __name__ == "__main__":
    main()
