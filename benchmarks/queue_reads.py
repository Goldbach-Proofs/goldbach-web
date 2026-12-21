"""Measure control-plane hot paths using a synthetic, disposable SQLite WAL store.

Run the same file and arguments on both revisions. No dispatcher, network,
live database, or production credentials are needed. Times include Python and
disk work, exclude cache reset and setup. SQL counts use a separate invocation.

    python benchmarks/queue_reads.py --tasks 22000 --jobs 11200 --queued 565 --proofs 21654 --runs 20

All rows belong to one public desk. pending_all_desks queries every default
desk including the empty ones. auth_overview models a same-second burst.
"""

import argparse
from contextlib import closing
import json
from math import ceil
from pathlib import Path
import platform
import sqlite3
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.web.control_plane import store as cp


def seed(store, jobs, queued, proofs, tasks=64):
    db = store._conn
    user = store.ensure_actor("bench-data")
    with store._tx():
        db.executemany("""
            INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,opened_at,created_at,updated_at)
            VALUES(?,'goldbach',?,?,?, ?,1,1,1)
        """, ((f"L-goldbach-bench-{i}", f"Conjectures.Goldbach.Bench{i}", f"lean/Conjectures/Goldbach/Bench{i}.lean",
               f"{i} = {i}", cp.policy.sha256_text(f"{i} = {i}")) for i in range(tasks)))
        db.executemany("""
            INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
                                        files_json,verified_at,archived_commit_sha)
            VALUES(?,'goldbach','L-goldbach-bench-1','seed','source.lean',?,'[]',1,?)
        """, ((f"Conjectures.Bench.Verified{i}", "a"*64, "b"*40) for i in range(proofs)))

        def queue_state(i):
            return "queued" if i < queued else "running" if i < queued + 6 else "completed"

        db.executemany("""
            INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,bundle_sha256,
                                    file_count,total_bytes,files_json,created_at,state)
            VALUES(?,'goldbach',?,'prove','Test','Test.lean',?,'bench-data','test',1,100,'[]',?,?)
        """, ((f"s{i}", f"L-goldbach-bench-{i % tasks}", user["id"], jobs-i,
               "accepted" if queue_state(i) == "completed" else queue_state(i)) for i in range(jobs)))
        db.executemany("""
            INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,ci_backend,ci_v4_dispatched_at,
                             ci_v4_next_retry_at,payload_json,state,created_at)
            VALUES(?,'verify','goldbach',?,?,?,?,?,?,?,?)
        """, ((f"j{i}", f"s{i}", user["id"], "v3" if i % 10 == 0 else "v4",
               1 if i % 5 == 1 else None, 4102444800 if i % 5 == 2 else 0,
               json.dumps({"statement": "x"*1024, "desk_submission_id": f"d{i}" if i % 2 else ""}),
               queue_state(i), jobs-i) for i in range(jobs)))


class LockTimer:
    """Time only the outermost acquisition of the store RLock on one thread."""
    def __init__(self, lock):
        self.lock = lock
        self.ns = self.depth = 0

    def __enter__(self):
        self.lock.acquire()
        if not self.depth:
            self.start = perf_counter_ns()
        self.depth += 1

    def __exit__(self, *args):
        self.depth -= 1
        if not self.depth:
            self.ns += perf_counter_ns() - self.start
        self.lock.release()


def sample(store, runs, invoke, *, invalidate=False):
    def prepare():
        if invalidate:
            store._invalidate_read_caches()
        store._lock.ns = 0

    prepare()
    invoke()
    latencies, lock_times = [], []
    for _ in range(runs):
        prepare()
        start = perf_counter_ns()
        invoke()
        latencies.append(perf_counter_ns() - start)
        lock_times.append(store._lock.ns)
    prepare()
    queries = 0

    def count(_):
        nonlocal queries
        queries += 1

    store._conn.set_trace_callback(count)
    try:
        invoke()
    finally:
        store._conn.set_trace_callback(None)
    return dict(p50_ms=round(median(latencies)/1e6, 4),
                p95_ms=round(sorted(latencies)[ceil(runs*.95)-1]/1e6, 4),
                locked_p50_ms=round(median(lock_times)/1e6, 4), statements=queries)


def measure(store, args):
    seed(store, args.jobs, args.queued, args.proofs, args.tasks)
    token = store.issue_token("bench-user", ["submit"])["token"]
    actor = store.authenticate_token(token)
    store._lock = LockTimer(store._lock)

    def submit(imports):
        data = (imports + "\ntheorem t : 0 = 0 := rfl\n").encode()
        store.create_submission(task_id="L-goldbach-bench-0", kind="prove", actor=actor, files={"Proof.lean": data})

    def bench(f, **kwargs):
        return sample(store, args.runs, f, **kwargs)

    def auth_next_second():
        cp.time.time.return_value += 1
        return store.authenticate_token(token)

    return {
        "poll": bench(store.list_pending_ci_v4_jobs),
        "pending_cold": bench(lambda: store.pending_v3_only_counts("goldbach"), invalidate=True),
        "pending_all_desks": bench(lambda: [store.pending_v3_only_counts(slug) for slug, *_ in cp.DEFAULT_DESKS],
                                   invalidate=True),
        "submission_public": bench(lambda: store.get_submission("s0")),
        "job_public": bench(lambda: store.get_job("j1")),
        "list_public": bench(lambda: store.list_submissions(public_only=True)),
        "overview_public_cold": bench(lambda: store.overview(public_only=True), invalidate=True),
        "auth_next_second": bench(auth_next_second),
        "auth_same_second": bench(lambda: store.authenticate_token(token)),
        "auth_overview": bench(lambda: (store.authenticate_token(token), store.overview())),
        "draft": bench(lambda: store.create_tasks(desk="goldbach", actor=actor, dry_run=True,
                                                   items=[{"id": "L-goldbach-bench-new", "statement": "1 + 1 = 2"}])),
        "submit_mathlib": bench(lambda: submit("import Mathlib")),
        "submit_archived": bench(lambda: submit("import Conjectures.Bench.Verified0")),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--jobs", type=int, default=11200)
    parser.add_argument("--tasks", type=int, default=22000)
    parser.add_argument("--queued", type=int, default=565)
    parser.add_argument("--proofs", type=int, default=21654)
    args = parser.parse_args()
    if min(args.queued, args.proofs, args.runs) < 1 or args.jobs < args.queued + 6 or args.tasks < 2:
        parser.error("need positive counts, at least queued + 6 jobs and at least two tasks")
    with tempfile.TemporaryDirectory() as tmp, closing(cp.PlatformStore(tmp)) as store, \
            patch.object(cp.ci_v4, "get_ci_v4_token", return_value=""), patch.object(cp.time, "time", return_value=1800000000):
        result = measure(store, args)
    print(json.dumps({"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                      "inputs": vars(args), "results": result}, indent=2))


if __name__ == "__main__":
    main()
