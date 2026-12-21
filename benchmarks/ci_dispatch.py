"""Time CI archive creation and web upload parsing without contacting CI.

Run this same script on two trees, e.g. --root ../old-tree and --root .
Elapsed times exclude input generation, disk, traces and network transfers.
Memory is peak traced Python allocations for one operation, excluding inputs.
"""

import argparse
import gzip
import hashlib
import json
from math import ceil
from pathlib import Path
import platform
import random
from statistics import median
import struct
import sys
from time import perf_counter_ns
import tracemalloc


def generated_files(count, lines):
    rng = random.Random(7)
    files = {}
    for n in range(count):
        text = ["import Mathlib\n"]
        for i in range(lines):
            a, b = rng.randrange(1000), rng.randrange(1000)
            text.append(f"theorem synthetic_{n}_{i} : {a} + {b} = {a + b} := by norm_num\n")
        files[f"Proof/Example{n}.lean"] = "".join(text).encode()
    return files


def upload(files):
    parts = [b"GBDL\x02", struct.pack("<I", len(files))]
    for name, body in files.items():
        path = name.encode()
        parts.extend([struct.pack("<I", len(path)), path, hashlib.sha256(body).digest(),
                      struct.pack("<I", len(body)), body])
    return gzip.compress(b"".join(parts), compresslevel=4, mtime=0)


def measure(fn, iterations):
    fn()
    timings = []
    for _ in range(iterations):
        start = perf_counter_ns()
        fn()
        timings.append((perf_counter_ns() - start) / 1e6)
    tracemalloc.start()
    try:
        fn()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"median_ms": round(median(timings), 3),
            "p95_ms": round(sorted(timings)[ceil(len(timings) * .95) - 1], 3),
            "python_peak_bytes": peak}


def benchmark(ci, router, count, lines, iterations):
    files = generated_files(count, lines)
    body = upload(files)
    archive, digest = ci.build_tar_gz(files)
    assert hashlib.sha256(archive).hexdigest() == digest
    assert len(gzip.decompress(archive)) == ci.submission_tar_size(files)
    for zipped in (body, archive):
        assert router._parse_submission_payload("application/gzip", zipped, {})[1] == files
    return {
        "files": count, "source_bytes": sum(map(len, files.values())),
        "tar_gz_bytes": len(archive),
        "tar_gz_sha256": digest,
        "pack": measure(lambda: ci.build_tar_gz(files), iterations),
        "gunzip": measure(lambda: router._bounded_gzip_decompress(body), iterations),
        "parse_gbdl": measure(lambda: router._parse_submission_payload("application/gzip", body, {}), iterations),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--iterations", type=int, default=11)
    opts = parser.parse_args()
    if opts.iterations < 1:
        parser.error("iterations must be positive")
    sys.path.insert(0, str(opts.root.resolve() / "deploy"))
    from web.control_plane import ci_v4, router

    sizes = [(1, 30), (32, 780), (110, 1720)]
    print(json.dumps({"python": platform.python_version(), "iterations": opts.iterations,
                      "results": [benchmark(ci_v4, router, count, lines, opts.iterations)
                                  for count, lines in sizes]}, indent=2))


if __name__ == "__main__":
    main()
