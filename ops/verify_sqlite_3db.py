#!/usr/bin/env python3
"""独立核对冻结的 21 或 23 个来源库与三库。只读输入，不调用迁移器，不读取其报告。

逐表构造原始字段值的多重集，按列名取数。只记录计数、序列和文件摘要，
不把业务值写进报告。内存需求与最大的单张来源表（或单桌分区）成正比。
"""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile

if __package__:
    from .sqlite_3db import schema
    from .sqlite_3db.files import empty_placeholders, require_no_sidecars
else:
    from sqlite_3db import schema
    from sqlite_3db.files import empty_placeholders, require_no_sidecars


CORE, ACTIVITY, GRAPH = "goldbach.sqlite3", "activity.sqlite3", "fact-graph.sqlite"
DESKS = """goldbach erdos hash-collision-lab joshi-abc legendre log-rank neg-moments
           no-three-in-line odd-perfect quadratic-primes sieve-parity square-packing twin-primes""".split()
EXTRA_DESKS = ("planar-jacobian", "tfc")
DESK_TABLES = set("""additional_proofs assembled_proofs cut_premises cut_tasks goldbach_check_failures
    goldbach_leases goldbach_resolution_targets goldbach_task_openings point_adjustments reductions
    reward_pools reward_shares verdicts workbench_sessions""".split())
DYNAMIC = {"dynamic_routes", "dynamic_tasks", "dynamic_task_audit"}
REPLAYS = {"goldbach_baseline_replays"}
RECOVERY = {"consumed_recover_challenges"}
CLICK_TARGETS = {"link_click_targets", "link_click_targets_daily"}
VIEWS = {"public_reward_pools", "posted_reward_shares"}
# Inventory defined independently of the converter and of either database's contents.
GLOBAL = {
    "platform": (CORE, """actors api_tokens audit_log ci_v4_events desks jobs pending_task_drafts
        reduction_premises reductions routes submissions tasks verified_proofs workers"""),
    "contributor-links": (CORE, """afdian_orders afdian_sponsors afdian_sync community_work_audit
        community_works links logo_publication_imports logo_publications sessions site_admins sponsor_logos"""),
    "github-device": (CORE, "device_requests device_starts"),
    "actor-moderation": (CORE, "actor_bans actor_identities actor_strikes moderation_events"),
    "page-views": (ACTIVITY, "page_views page_views_daily visitor_ips visitor_ips_daily"),
    "link-clicks": (ACTIVITY, "link_clicks link_clicks_daily"),
    "task-display": (ACTIVITY, "task_display_leases display_heartbeat_credits"),
    "fact-graph": (GRAPH, "nodes edges meta"),
}
AUX = {CORE: {"desk_sequences", "core_outbox"}, ACTIVITY: {"op_receipts", "activity_outbox"}, GRAPH: set()}
DESK_IDS = dict(goldbach_leases="rowid", point_adjustments="id", additional_proofs="id",
                dynamic_task_audit="seq", reward_pools="id")
GLOBAL_IDS = dict(actors="id", audit_log="seq", moderation_events="id",
                  task_display_leases="lease_id", display_heartbeat_credits="id")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def files(root, merged):
    state = root / "state"
    paths = {}
    for name, (target, _) in GLOBAL.items():
        if name == "fact-graph":
            path = root / "content" / "current" / GRAPH
        elif name == "platform":
            path = state / "control-plane" / "platform.sqlite3"
        else:
            path = state / (name + ".sqlite3")
        paths[name] = (path, target, None)
    additional = [d for d in EXTRA_DESKS if any(
        os.path.lexists(state / (d + ".sqlite3" + suffix)) for suffix in ("", "-wal", "-shm", "-journal"))]
    require(not additional or len(additional) == len(EXTRA_DESKS), "扩展来源桌不完整")
    for desk in [*DESKS, *additional]:
        stem = "verdicts" if desk == "goldbach" else desk
        paths[stem] = (state / (stem + ".sqlite3"), CORE, desk)
    inputs = {name: entry[0] for name, entry in paths.items()}
    inputs.update({name: merged / name for name in AUX})
    return paths, inputs


def snapshot(inputs):
    inputs = {**inputs, **empty_placeholders(inputs["verdicts"].parent, inputs["platform"])}
    seen = set()
    paths = {}
    for label, path in inputs.items():
        require(path.is_file() and not path.is_symlink(), f"{label} 文件缺失或是链接")
        stat = path.stat()
        identity = stat.st_dev, stat.st_ino
        require(identity not in seen, "输入存在重复文件")
        seen.add(identity)
        paths[label] = path
        for suffix in ("-wal", "-journal", "-shm"):
            side = path.with_name(path.name + suffix)
            require(not side.is_symlink(), f"{label} 存在旁文件链接")
            if side.exists():
                require(side.is_file() and (suffix == "-shm" or not side.stat().st_size),
                        f"{label} 存在未合并日志，请提供一致性快照")
                paths[label + suffix] = side
    for directory in {path.parent for path in inputs.values()}:
        for path in directory.iterdir():
            if path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                require(path in inputs.values(), "输入目录发现额外数据库")
    hashes = {}
    for label, path in paths.items():
        h = hashlib.sha256()
        with path.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        hashes[label] = h.hexdigest()
    return hashes


def readonly(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    return closing(db)


def objects(db, kind):
    return {name for name, in db.execute(
        "SELECT name FROM sqlite_schema WHERE type=? AND name NOT GLOB 'sqlite_*'", (kind,)
    )}


def inventory(db, name, report):
    valid = db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    violations = sum(1 for _ in db.execute("PRAGMA foreign_key_check"))
    report["integrity"][name] = {"integrity_check": "ok" if valid else "failed",
                                 "foreign_key_violations": violations}
    require(valid and not violations, f"{name} 完整性或外键异常")
    require(not objects(db, "trigger"), f"{name} 存在未登记触发器")
    return objects(db, "table"), objects(db, "view")


def desk_inventory(desk, found):
    history = set()
    if desk not in ("neg-moments", "sieve-parity", *EXTRA_DESKS):
        history |= DYNAMIC
        if desk not in ("erdos", "legendre", "odd-perfect"):
            history |= REPLAYS
    expected = DESK_TABLES | history
    if "verdicts" not in found:
        # validate() separately checks that all non-opening tables and sequences are empty.
        if desk not in ("legendre", "sieve-parity", *EXTRA_DESKS) or not RECOVERY <= found:
            return False
        found = found | {"verdicts"}
    return found in (expected, expected | RECOVERY, DESK_TABLES | RECOVERY)


def q(name):
    return '"' + name.replace('"', '""') + '"'


def columns(db, table):
    return [row[1] for row in db.execute(f"PRAGMA table_xinfo({q(table)})")]


def exact_row(row):
    # sqlite3 returns distinct Python types for NULL, TEXT, BLOB and INTEGER.
    # Float and integer compare equal in Python, so tag REAL and retain its exact bits.
    return tuple(("REAL", struct.pack("!d", v)) if type(v) is float else v for v in row)


def compare(source, merged, table, dest, desk):
    names = columns(source, table)
    before = [f"s.{q(c)}" for c in names]
    after = [q(c) for c in names]
    expected = set(names)
    source_from = f"{q(table)} AS s"
    if table == "goldbach_leases":
        before.append("s.rowid")
        after.append("lease_seq")
        expected.add("lease_seq")
    elif table == "posted_reward_shares":
        # The old view exposes the receipt but not the cursor. Obtain it from
        # the original lease without filtering any view rows out of the check.
        source_from += " LEFT JOIN goldbach_leases l ON l.receipt_id=s.receipt_id"
        before.append("l.rowid")
        after.append("lease_seq")
        expected.add("lease_seq")
    elif table == "device_starts":
        before.append("s.rowid")
        after.append("rowid")
    if desk:
        expected.add("desk")
    actual = set(columns(merged, dest))
    added = actual - expected
    if table in {"submissions", "goldbach_leases", "posted_reward_shares"} and added == schema.TELEMETRY_COLUMNS:
        before.extend("NULL" for _ in added)
        after.extend(q(c) for c in sorted(added))
        expected.update(added)
    require(actual == expected, f"{dest} 字段不一致")
    rows = Counter()
    old_count = new_count = extra = 0
    for row in source.execute(f"SELECT {','.join(before)} FROM {source_from}"):
        rows[exact_row(row)] += 1
        old_count += 1
    require(old_count == source.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0],
            f"{table} 原始投影行数不符")
    condition = " WHERE desk COLLATE BINARY=?" if desk else ""
    for row in merged.execute(f"SELECT {','.join(after)} FROM {q(dest)}{condition}", (desk,) if desk else ()):
        key = exact_row(row)
        if rows[key]:
            rows[key] -= 1
            if not rows[key]:
                del rows[key]
        else:
            extra += 1
        new_count += 1
    return dict(source_rows=old_count, target_rows=new_count, fields_per_row=len(before),
                missing=sum(rows.values()), extra=extra)


def sequence_map(db):
    result = {}
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        for table, seq in db.execute("SELECT name,seq FROM sqlite_sequence"):
            require(table not in result and type(seq) is int and seq >= 0, "自增序列重复或类型异常")
            result[table] = seq
    return result


def sequences(source, merged, tables, desk):
    old = sequence_map(source)
    keys = DESK_IDS if desk else {k: v for k, v in GLOBAL_IDS.items() if k in tables}
    allowed = tables.intersection(keys) - {"goldbach_leases", "reward_pools"}
    require(old.keys() <= allowed, "未知原始序列")
    if desk:
        actual = dict(merged.execute("SELECT entity,last_id FROM desk_sequences WHERE desk=?", (desk,)))
        require(actual.keys() == keys.keys(), "桌序列实体不完整")
    else:
        actual = sequence_map(merged)
    checks = {}
    for table, field in keys.items():
        high = historic = 0
        if table in tables:
            high = source.execute(f"SELECT coalesce(max({q(field)}),0) FROM {q(table)}").fetchone()[0]
        if table == "task_display_leases":
            historic = source.execute("SELECT coalesce(max(lease_id),0) FROM display_heartbeat_credits").fetchone()[0]
        require(type(high) is int and type(historic) is int, "序列引用类型异常")
        expected = max(old.get(table, 0), high, historic)
        checks[table] = dict(previous=old.get(table), maximum=high, history_maximum=historic,
                             expected=expected, actual=actual.get(table),
                             ok=type(actual.get(table)) is int and actual[table] == expected)
    return checks


def history(db):
    return db.execute("""
        SELECT count(*), coalesce(sum(c.points),0), count(*)-count(l.lease_id)
        FROM display_heartbeat_credits c LEFT JOIN task_display_leases l USING(lease_id)
    """).fetchone()


def verify(root, merged, report):
    sources, inputs = files(root, merged)
    desks = {desk for _, _, desk in sources.values() if desk}
    before = snapshot(inputs)
    report["sha256_before"] = before
    expected = {name: set() for name in AUX}
    global_tables = {name: set(names.split()) for name, (_, names) in GLOBAL.items()}
    with readonly(inputs["page-views"]) as views:
        for table in ("account_views_daily", "client_views_daily"):
            if table in objects(views, "table"):
                global_tables["page-views"].add(table)
    with readonly(inputs["link-clicks"]) as clicks:
        if objects(clicks, "table") & CLICK_TARGETS:
            global_tables["link-clicks"].update(CLICK_TARGETS)
    with readonly(inputs["contributor-links"]) as links:
        if "mirrored_cdn_logos" in objects(links, "table"):
            global_tables["contributor-links"].add("mirrored_cdn_logos")
    with readonly(inputs["platform"]) as plat:
        plat_tables = objects(plat, "table")
        if "desk_profiles" in plat_tables:
            global_tables["platform"].add("desk_profiles")
        if schema.has_hard_flags(plat_tables):
            global_tables["platform"].update(schema.HARD_FLAG_TABLES)
        if schema.has_agent_exchange(plat_tables):
            global_tables["platform"].update(schema.AGENT_EXCHANGE_TABLES)
        if schema.has_task_ratings(plat_tables):
            global_tables["platform"].update(schema.TASK_RATING_TABLES)
    for name, (target, _) in GLOBAL.items():
        expected[target].update(global_tables[name])
    expected[CORE] |= (DESK_TABLES - {"reductions"}) | {"desk_reductions"} | DYNAMIC | REPLAYS | RECOVERY
    totals = {name: Counter() for name in AUX}
    missing = extra = fields = view_fields = view_rows = view_checks = table_checks = 0
    with ExitStack() as stack:
        dbs = {name: stack.enter_context(readonly(inputs[name])) for name in AUX}
        for name, db in dbs.items():
            tables, views = inventory(db, name, report)
            if name == CORE and schema.validate_points(db):
                expected[CORE].update(schema.POINT_TABLES)
            if name == CORE and schema.validate_agent_exchange(db):
                expected[CORE].update(schema.AGENT_EXCHANGE_TABLES)
            if name == CORE and schema.validate_task_ratings(db):
                expected[CORE].update(schema.TASK_RATING_TABLES)
            if name == CORE and schema.validate_papers(db):
                expected[CORE].update(schema.PAPER_TABLES)
            if name == CORE and schema.validate_participants(db):
                expected[CORE].update(schema.PARTICIPANT_TABLES)
            if name == CORE and schema.validate_proofmesh(db):
                expected[CORE].update(schema.PROOFMESH_TABLES)
            if name == CORE and schema.validate_leck_observation(db):
                expected[CORE].add('leck_observation_events')
            require(tables == expected[name] | AUX[name], f"{name} 业务表或辅助表清单不符")
            require(views == (VIEWS if name == CORE else set()), f"{name} 视图清单不符")
            require(sequence_map(db).keys() == (GLOBAL_IDS.keys() & tables), f"{name} 全局序列清单异常")
            aux_counts = {t: db.execute(f"SELECT count(*) FROM {q(t)}").fetchone()[0] for t in AUX[name]}
            require(all(n == (len(desks) * len(DESK_IDS) if t == "desk_sequences" else 0)
                        for t, n in aux_counts.items()),
                    f"{name} 辅助表记录数不符")
            report["targets"][name] = dict(auxiliary=aux_counts, business_tables=len(expected[name]))
        require({s for s, in dbs[CORE].execute("SELECT slug FROM desks")} == desks, "平台桌号不符")
        for name, (path, target, desk) in sources.items():
            db = dbs[target]
            with readonly(path) as source:
                tables, views = inventory(source, name, report)
                incidental = []
                if desk:
                    if "verdicts" not in tables or tables & schema.POINT_TABLES:
                        schema.validate(source, name)
                    if schema.has_points(tables):
                        require(schema.POINT_TABLES <= expected[CORE], "目标库缺少积分表")
                if name in schema.SHARED_STORES:
                    incidental = schema.validate(source, name)
                    if incidental:
                        require_no_sidecars(path)
                        expected_incidental = (DESK_TABLES | RECOVERY) - {"verdicts"}
                        if schema.has_points(tables):
                            expected_incidental |= schema.POINT_TABLES
                        require(set(incidental) == expected_incidental,
                                f"{name} 附带研究桌表清单不符")
                        require(views == VIEWS, f"{name} 附带研究桌视图清单不符")
                        tables -= set(incidental)
                        views -= VIEWS
                require(desk_inventory(desk, tables - schema.POINT_TABLES) if desk else tables == global_tables[name],
                        f"{name} 来源表清单不符")
                require(views == (VIEWS if desk else set()), f"{name} 来源视图清单不符")
                seq = sequences(source, db, tables, desk)
                record = dict(target=target, desk=desk, tables={}, views={}, sequences=seq,
                              verified_empty_desk_tables=incidental)
                report["sources"][name] = record
                for table in sorted(tables | views):
                    dest = "desk_reductions" if desk and table == "reductions" else table
                    check = compare(source, db, table, dest, desk)
                    record["views" if table in views else "tables"][table] = dict(target_table=dest, **check)
                    missing += check["missing"]
                    extra += check["extra"]
                    totals[target][dest] += check["source_rows"]
                    values = check["fields_per_row"] * check["source_rows"]
                    if table in views:
                        view_checks += 1
                        view_rows += check["source_rows"]
                        view_fields += values
                    else:
                        table_checks += 1
                        fields += values
                if desk:
                    absent = (DYNAMIC | REPLAYS | RECOVERY | {"verdicts"}) - tables
                    record["absent"] = {t: db.execute(f"SELECT count(*) FROM {q(t)} WHERE desk=?", (desk,))
                                        .fetchone()[0] for t in sorted(absent)}
                    require(not any(record["absent"].values()), f"{name} 未提供的表在目标桌下有记录")
                if name == "task-display":
                    counts = history(source)
                    require(counts == history(db), "积分历史不符")
                    report["credits"] = dict(rows=counts[0], points=counts[1], without_lease=counts[2])
        for name, db in dbs.items():
            counts = {}
            for table in sorted(expected[name] | (VIEWS if name == CORE else set())):
                count = db.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0]
                counts[table] = dict(expected=totals[name][table], actual=count)
            report["targets"][name]["physical_counts"] = counts
        require(before[GRAPH] == before["fact-graph"], "只读图谱文件摘要不同")
        require(not (inputs[GRAPH].stat().st_mode & 0o222), "图谱文件允许写入")
        require(not dbs[GRAPH].execute("""
            SELECT 1 FROM edges e LEFT JOIN nodes a ON e.src=a.id LEFT JOIN nodes b ON e.dst=b.id
            WHERE a.id IS NULL OR b.id IS NULL LIMIT 1
        """).fetchone(), "图谱边存在悬空端点")
    report["sha256_after"] = snapshot(inputs)
    require(before == report["sha256_after"], "核对期间输入发生变化")
    all_seq = [item for record in report["sources"].values() for item in record["sequences"].values()]
    discrepancies = sum(row["expected"] != row["actual"] for db in report["targets"].values()
                        for row in db["physical_counts"].values())
    sequence_errors = sum(not item["ok"] for item in all_seq)
    report["summary"] = dict(
        source_files=len(sources), target_files=len(dbs), tables=table_checks,
        business_rows=sum(n for name, counts in totals.items() for t, n in counts.items() if t not in VIEWS),
        values=fields, views=view_checks, view_rows=view_rows, view_values=view_fields,
        missing_rows=missing, extra_rows=extra, physical_count_errors=discrepancies,
        sequences=len(all_seq), sequence_errors=sequence_errors, graph_byte_identical=True,
        graph_missing_endpoints=0, input_files_unchanged=True,
    )
    require(not (missing or extra or discrepancies or sequence_errors), "逐值、全表行数或序列有差异")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("backup-root", "merged-dir", "report"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    root, merged = args.backup_root.resolve(), args.merged_dir.resolve()
    output = args.report.parent.resolve() / args.report.name
    if os.path.lexists(output) or any(path in output.parents for path in (root, merged)):
        parser.error("报告必须是两个输入目录之外的新文件")
    report = dict(status="failed", checked_at=datetime.now(timezone.utc).isoformat(),
                  method="exact typed row multiset", sources={}, targets={}, integrity={})
    try:
        verify(root, merged, report)
        report["status"] = "ok"
    except (OSError, sqlite3.Error, ValueError) as exc:
        # SQLite errors can include values. Keep the report free of application data.
        report["error"] = str(exc) if type(exc) is ValueError else type(exc).__name__
    with tempfile.NamedTemporaryFile("w", dir=output.parent, encoding="utf-8", delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.link(temp, output)  # Do not replace an existing report, even on a race.
    finally:
        temp.unlink()
    print(json.dumps(report.get("summary", {}), ensure_ascii=False))
    if report["status"] != "ok":
        print(report["error"], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
