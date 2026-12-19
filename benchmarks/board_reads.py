#!/usr/bin/env python3
"""Time public board reads on disposable SQLite desks. No service or network required.

Run python -B benchmarks/board_reads.py --rounds 21 with the same interpreter
on both revisions. Times exclude data setup, HTTP and response serialization.
"""
import argparse
from contextlib import closing, contextmanager
from inspect import signature
import json
from math import ceil
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns, time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from desk import Desk
from web import board


class MeasuredDesk(Desk):
    reads = 0

    @contextmanager
    def transaction(self, write=False):
        if not write:
            self.reads += 1
        with super().transaction(write=write) as conn:
            yield conn


def seed(root, slug, tasks, verdicts):
    gaps = []
    for n in range(tasks):
        key = f"L-{slug}-{n}"
        gaps.append({
            "id": key, "role": "target" if n % 23 == 0 else "lemma",
            "dynamic": n % 5 != 0,
            "track": "algebra", "route_id": "algebra",
            "statement": f"∀ n : ℕ, n + {n} = {n} + n" + " ∧ True" * 48,
            "plain_statement": {"en": key, "zh": key},
            "depends_on": [f"L-{slug}-{n - 1}"] if n else [],
        })
    desk = MeasuredDesk(root / (slug + ".sqlite3"), gaps, b"test-only", slug=slug)
    with desk.transaction(write=True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB,"
                   " PRIMARY KEY(run_id,attempt))")
        db.executemany("INSERT INTO verdicts VALUES (?,1,?)", (
            (i, json.dumps({"lemma_id": gaps[i % tasks]["id"], "kind": "prove",
                            "verdict": "ACCEPTED" if i % 11 == 1 else "REJECTED",
                            "manifest": {"padding": "x" * 300}}).encode())
            for i in range(verdicts)
        ))
    return desk


def benchmark(root, tasks, verdicts, desks, rounds):
    desk = seed(root, "goldbach", tasks, verdicts)
    others = [seed(root, f"other-{n}", max(1, tasks // 20), verdicts // 20) for n in range(desks - 1)]
    app = SimpleNamespace(
        DESK=desk, DESKS={d.slug: d for d in [desk, *others]}, RELEASE_SHA="a" * 40,
        TASK_ROUTE=dict.fromkeys(desk.gaps, "algebra"), GOLDBACH_CATALOGUE={},
        ZHIHU=SimpleNamespace(public_profiles=lambda _: {}),
    )
    app.research_status = lambda d, **kw: board.research_status(app, d, **kw)

    def cold():
        cache = app.BOARD_CACHE = board.BoardCache()
        board.bind_dependencies(cache, app.DESKS, desk)
        return board.board_snapshot(app, desk)

    def measure(fn, prepare=None):
        elapsed = []
        for _ in range(rounds):
            if prepare:
                prepare()
            start = perf_counter_ns()
            fn()
            elapsed.append((perf_counter_ns() - start) / 1e6)
        elapsed.sort()
        return {key: round(elapsed[ceil(q * rounds) - 1], 3) for key, q in (("p50", .5), ("p95", .95))}

    cold()
    reads = sum(d.reads for d in others)
    result = {"primary_tasks": tasks, "primary_verdicts": verdicts, "desks": desks, "rounds": rounds,
              "other_desk_transactions_per_cold_build": reads, "milliseconds": {}}
    ms = result["milliseconds"]
    ms["build_cold"] = measure(cold)
    ms["rebuild"] = measure(lambda: board.rebuild_snapshot(app, desk))
    data = board.board_snapshot(app, desk)
    result["counts"] = data["counts"]

    def new_snapshot_meta():
        # Simulate the first list read following a rebuild, with the claim cache warm.
        app.BOARD_CACHE.snapshots[desk] = (monotonic() + board.SNAPSHOT_TTL, data, board.snapshot_meta(data))

    # Run the same driver against revisions predating the snapshot-cache argument.
    opts = {"cache": app.BOARD_CACHE} if "cache" in signature(board.board_overview).parameters else {}
    result["available"] = board.available_tasks_cached(app, desk, 20)["available"]
    ms["tasks_first_list"] = measure(lambda: board.available_tasks_cached(app, desk, 20), new_snapshot_meta)
    ms["tasks"] = measure(lambda: board.available_tasks_cached(app, desk, 20))
    board.board_overview(desk, desk, data, "zh", **opts)
    ms["overview"] = measure(lambda: board.board_overview(desk, desk, data, "zh", **opts))
    token = board.catalogue_status(desk, data, {"view": "compact"}, **opts)["manifest_sha256"]
    result["manifest_sha256"] = token
    ms["known_manifest"] = measure(lambda: board.catalogue_status(
        desk, data, {"view": "compact", "known_manifest": token}, **opts))
    ms["chain"] = measure(lambda: board.task_page(
        desk, desk, data, {"route": "algebra", "state": "chain", "focus": f"L-goldbach-{tasks // 2}"}))
    fanout = [{"id": str(i), "resolved": False, "depends_on": ["base"]} for i in range(tasks)]
    ms["shared_dependency"] = measure(lambda: board.snapshot_meta({"gaps": fanout, "counts": data["counts"]}))
    # Cap the synthetic chain so testing revisions that repeatedly scan the
    # entire graph remains practical. Include the cost of preparing the index.
    length = result["static_lemmas"] = min(tasks, 480)
    chain = {i: {"role": "lemma", "depends_on": [i-1] if i else []} for i in range(length)}
    chain[length] = {"role": "target", "depends_on": [length-1]}
    retire = lambda: board.reductions.superseded_static_tasks(chain, {length})
    assert retire() == set(range(length))
    ms["settled_chain"] = measure(retire)
    now = int(time())
    with closing(sqlite3.connect(desk.display_db)) as db, db:
        db.executemany("""INSERT INTO task_display_leases(
            github_uid,desk,gap,statement_sha256,created_at,renewed_at,expires_at
        ) VALUES (?,?,?,?,?,?,?)""", (
            (i + 1, desk.slug, gap["id"], board.reductions.digest(gap["statement"]), now, now, now + 3600)
            for i, gap in enumerate(data["gaps"][::25])
        ))
    result["heartbeats"] = len(desk.display_counts(now))
    ms["tasks_with_heartbeats"] = measure(lambda: board.available_tasks_cached(app, desk, 20))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=int, default=1500)
    parser.add_argument("--desks", type=int, default=15)
    parser.add_argument("--verdicts", type=int, default=3000)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    if min(args.tasks, args.desks, args.rounds) < 1 or args.verdicts < 0:
        parser.error("expected positive sizes and nonnegative verdicts")
    with TemporaryDirectory() as folder:
        print(json.dumps(benchmark(Path(folder), **vars(args)), indent=2))


if __name__ == "__main__":
    main()
