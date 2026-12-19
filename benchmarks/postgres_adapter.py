"""Measure row conversion offline with synthetic PostgreSQL result metadata.

Run python -B benchmarks/postgres_adapter.py --runs 20 on both revisions.
Times include the row factory and Python projections. Database work, network
latency and input creation are excluded. Memory uses a separate tracing pass.
"""

import argparse
from decimal import Decimal
import gc
import json
from math import ceil
from pathlib import Path
import platform
from statistics import median
import sys
from time import perf_counter_ns
import tracemalloc
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.web.core_postgres import records


def projection(columns, values, *, as_dict=False):
    # Expose the same ordered fields through both psycopg metadata APIs so
    # this benchmark also runs on revisions using cursor.description.
    names = tuple(name.encode() for name, _ in columns)
    types = tuple(oid for _, oid in columns)
    cursor = SimpleNamespace(
        description=[SimpleNamespace(name=name, type_code=oid) for name, oid in columns],
        pgresult=SimpleNamespace(nfields=len(names), fname=names.__getitem__, ftype=types.__getitem__),
        connection=SimpleNamespace(info=SimpleNamespace(encoding="utf-8")),
        adapters=SimpleNamespace(types=SimpleNamespace(get_oid={"numeric": 1700}.__getitem__)),
    )

    def read():
        make = records(cursor)
        rows = [make(row) for row in values]
        return [dict(row) for row in rows] if as_dict else rows

    return read


def measure(read, runs):
    count = len(read())
    times = []
    for _ in range(runs):
        start = perf_counter_ns()
        read()
        times.append((perf_counter_ns() - start) / 1e6)
    gc.collect()
    tracemalloc.start()
    try:
        read()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {
        "rows": count, "p50_ms": round(median(times), 4),
        "p95_ms": round(sorted(times)[ceil(0.95 * runs) - 1], 4), "peak_bytes": peak,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=12572, help="size of the task status scan")
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()
    if min(args.rows, args.runs) < 1:
        parser.error("rows and runs must be positive")
    cases = {
        "task_status": projection(
            [("id", 25), ("status", 25)], [(f"task-{i}", "proved") for i in range(args.rows)],
        ),
        "submission_page": projection(
            [(f"field_{i}", 25) for i in range(20)],
            [tuple(f"value-{i}-{j}" for j in range(20)) for i in range(100)], as_dict=True,
        ),
        "group_totals": projection(
            [("desk", 25), ("status", 25), ("ready", 1700), ("total", 1700)],
            [(f"desk-{i}", "open", Decimal(i), Decimal(i * 2)) for i in range(16)],
        ),
    }
    print(json.dumps({
        "python": platform.python_version(), "runs": args.runs,
        "cases": {name: measure(read, args.runs) for name, read in cases.items()},
    }, indent=2))


if __name__ == "__main__":
    main()
