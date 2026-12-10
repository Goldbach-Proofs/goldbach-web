#!/usr/bin/env python3
"""Offline, fail-closed conversion. See docs/sqlite-3db.md before use."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

if __package__:
    from .sqlite_3db import audit, convert, files
else:
    from sqlite_3db import audit, convert, files


def migrate(state, platform, graph, output, backup_root=None):
    started = time.monotonic()
    protected = [state, platform.parent, graph.parent]
    if backup_root is not None:
        protected.append(backup_root)
    else:
        resolved = state.resolve(strict=True)
        if resolved.name == "state" and graph.resolve().is_relative_to(resolved.parent):
            protected.append(resolved.parent)
    output = files.safe_output(output, protected)
    paths, before = files.inputs(state, platform, graph)
    records = audit.inspect_sources(paths)
    with files.batch(output) as staging:
        convert.build(paths, staging, records)
        results = audit.verify(paths, staging, records)
        _, after = files.inputs(state, platform, graph)
        convert.require(before == after, "输入文件或旁文件已变化，取消整个批次")
        unexpected = {p.name for p in staging.iterdir()} ^ set(results)
        convert.require(not unexpected, f"临时目录文件异常 {sorted(unexpected)}")
        summary = {
            "source_databases": len(records),
            "desks": sorted(r["desk"] for r in records.values() if r["desk"]),
            "uninitialized_verdicts_desks": sorted(
                r["desk"] for r in records.values() if r["desk"] and "verdicts" not in r["tables"]),
            "source_tables": sum(len(r["tables"]) for r in records.values()),
            "verified_empty_desk_tables": sum(len(r["verified_empty_desk_tables"]) for r in records.values()),
            "verified_empty_files": sorted(key for key in before if key.startswith("state/")),
            "source_views_checked": sum(len(r["checks"]) - len(r["tables"]) for r in records.values()),
            "static_splits_checked": sum("split" in r for r in records.values()),
            "missing_recovery_desks": [r["desk"] for r in records.values() if r.get("missing_recovery")],
            "business_rows": sum(r["business_rows"] for r in results.values()),
        }
        here = Path(__file__).resolve()
        code = [here, *sorted(here.with_name("sqlite_3db").glob("*.py")),
                *sorted(here.with_name("sqlite_3db").glob("*.sql"))]
        report = dict(format_version=1, summary=summary,
                      converter_sha256={str(p.relative_to(here.parent)): files.digest(p) for p in code},
                      checked_at=datetime.now(timezone.utc).isoformat(),
                      sqlite=sqlite3.sqlite_version, python=sys.version.split()[0],
                      elapsed_seconds=round(time.monotonic() - started, 3),
                      inputs={key: str(value) for key, value in paths.items()},
                      source_sha256_before=before, source_sha256_after=after,
                      sources=records, outputs=results,
                      ip_count_key_present=(state / "ip-count.key").is_file())
        (staging / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="将停写后的一致性快照离线转换到全新三库目录")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--backup-root", type=Path, help="包含 state/ 和 content/current/ 的备份根目录")
    source.add_argument("--state-dir", type=Path, help="单独指定 state 目录，须同时提供 --fact-graph")
    parser.add_argument("--platform", type=Path, help="默认使用 state 下的 control-plane/platform.sqlite3")
    parser.add_argument("--fact-graph", type=Path, help="图谱快照路径")
    parser.add_argument("--output", type=Path, required=True, help="全新批次目录，父目录须已存在")
    args = parser.parse_args(argv)
    if args.backup_root and (args.platform or args.fact_graph):
        parser.error("单独指定文件时请使用 --state-dir")
    if args.state_dir and not args.fact_graph:
        parser.error("--state-dir 需要 --fact-graph")
    root = args.backup_root.absolute() if args.backup_root else None
    state = root / "state" if root else args.state_dir.absolute()
    platform = args.platform.absolute() if args.platform else state / "control-plane/platform.sqlite3"
    graph = root / "content/current/fact-graph.sqlite" if root else args.fact_graph.absolute()
    try:
        report = migrate(state, platform, graph, args.output.absolute(), root)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"迁移中止，未发布批次。{exc}", file=sys.stderr)
        return 1
    for name, stats in report["outputs"].items():
        print(f"{name}  {stats['business_tables']} 张业务表  {stats['business_rows']} 行")
    print(f"已核对 {len(report['sources'])} 个源库。报告见 {args.output.resolve() / 'report.json'}")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
