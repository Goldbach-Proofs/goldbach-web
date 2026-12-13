"""Compare logical rows, including SQLite storage types, duplicates and cursors."""
from collections import Counter
from contextlib import closing, ExitStack
from datetime import datetime
import hashlib
from pathlib import Path
import sqlite3
import struct
import tempfile

from . import schema
from .business import check_desk, verify_contract
from .convert import (ACTIVITY, AUX, CORE, DESK_KEYS, DESTINATIONS, GRAPH, check, columns, expected_counts,
                      fields, high_water, mapping, quote, reader, require, sequences,
                      set_sequence, slug, tables, uri)
from .files import digest


def signature(db, table, names, desk=None):
    sql = f"SELECT {fields(names)} FROM {quote(table)}"
    if desk:
        sql += " WHERE desk=?"
    rows = []
    for row in db.execute(sql, (desk,) if desk else ()):
        h = hashlib.sha256()
        for value in row:
            if value is None:
                h.update(b"N")
            elif isinstance(value, int):
                h.update(b"I" + struct.pack(">q", value))
            elif isinstance(value, float):
                h.update(b"F" + struct.pack(">d", value))
            else:
                data = value.encode("utf-8") if isinstance(value, str) else value
                h.update((b"T" if isinstance(value, str) else b"B") + struct.pack(">Q", len(data)))
                h.update(data)
        rows.append(h.digest())
    # Hash a sorted multiset, not a set or XOR: identical rows must not cancel.
    rows.sort()
    result = hashlib.sha256()
    for row_hash in rows:
        result.update(row_hash)
    return len(rows), result.hexdigest()


def graph_info(db):
    meta = dict(db.execute("SELECT key,value FROM meta"))
    info = {"built_at": meta.get("built_at"), "missing_endpoints": 0}
    require(isinstance(info["built_at"], str) and info["built_at"], "缺少图谱构建时间")
    datetime.fromisoformat(info["built_at"].replace("Z", "+00:00"))
    for key, table in (("node_count", "nodes"), ("edge_count", "edges")):
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        require(str(count) == meta.get(key), f"图谱 {key} 与元数据不符")
        info[key] = count
    missing = db.execute("""
        SELECT 1 FROM edges e LEFT JOIN nodes s ON e.src=s.id LEFT JOIN nodes d ON e.dst=d.id
        WHERE s.id IS NULL OR d.id IS NULL LIMIT 1
    """).fetchone()
    require(missing is None, "图谱存在悬空边")
    return info


def inspect_sources(paths):
    require(set(paths) in (set(schema.SOURCES), set(schema.ALL_SOURCES)), "源库映射不完整")
    desks = set(map(slug, schema.desk_names(paths)))
    records = {}
    for name, path in paths.items():
        with reader(path) as db:
            incidental = schema.validate(db, name)
            business = [t for t in tables(db) if t not in incidental]
            info = dict(target=DESTINATIONS[name], desk=slug(name), tables=business,
                        verified_empty_desk_tables=incidental,
                        sequences=high_water(db, name), **check(db, name))
            if name == "platform":
                slugs = [r[0] for r in db.execute("SELECT slug FROM desks")]
                require(len(slugs) == len(desks) and set(slugs) == desks,
                        "平台 desks.slug 与来源桌不一致")
            elif name == "fact-graph":
                info["graph"] = graph_info(db)
            elif slug(name):
                info["lease_columns"] = columns(db, "goldbach_leases")
                info["missing_recovery"] = "consumed_recover_challenges" not in info["tables"]
                info["missing_verdicts"] = "verdicts" not in info["tables"]
            records[name] = info
    schema.validate_history(records)
    return records


def restore(source, name, target_path, split, info):
    """Reconstruct one frozen source in disposable storage. Never a live rollback."""
    for (sql,) in source.execute("""
        SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'
        ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END
    """):
        split.execute(sql)  # Single DDL statements already matched the reviewed catalog.
    split.execute("ATTACH DATABASE ? AS merged", (uri(target_path),))
    desk = slug(name)
    water = info["sequences"]
    with split:
        split.execute("BEGIN")
        split.execute("PRAGMA defer_foreign_keys=ON")
        for table in info["tables"]:
            dest, old, new = mapping(source, name, table)
            split.execute(
                f"INSERT INTO main.{quote(table)} ({fields(old)}) "
                f"SELECT {fields(new)} FROM merged.{quote(dest)}" + (" WHERE desk=?" if desk else ""),
                (desk,) if desk else ())
        for table, item in water.items():
            if table in tables(source) and table not in ("goldbach_leases", "reward_pools"):
                if item["source_sequence"] is None and item["last_id"] == 0:
                    # Even an empty INSERT SELECT can create a zero counter.
                    # Restore absence for never-used AUTOINCREMENT tables.
                    split.execute("DELETE FROM sqlite_sequence WHERE name=? AND seq=0", (table,))
                else:
                    set_sequence(split, table, item["last_id"])
    split.execute("DETACH DATABASE merged")
    require(schema.validate(split, name) == info["verified_empty_desk_tables"],
            f"{name} 拆回附带研究桌表不一致")
    restored = high_water(split, name)
    for key, item in water.items():
        require(restored[key]["last_id"] == item["last_id"], f"{name}.{key} 拆回序列异常")
    return check(split, f"{name} 拆回")


def verify_one(source, target, split, name, info):
    desk = slug(name)
    actual_seq = (dict(target.execute("SELECT entity,last_id FROM desk_sequences WHERE desk=?", (desk,)))
                  if desk else sequences(target))
    for key, item in info["sequences"].items():
        require(actual_seq.get(key) == item["last_id"], f"{name}.{key} 高水位错误")
    if desk:
        if info["missing_verdicts"]:
            require(not target.execute("SELECT 1 FROM verdicts WHERE desk=? LIMIT 1", (desk,)).fetchone(),
                    f"{name} 未初始化的裁决表在目标中出现记录")
        info["reward_recovery"] = check_desk(source, target, desk, info["missing_recovery"])
    info["checks"] = {}
    for table in info["tables"] + (["public_reward_pools", "posted_reward_shares"] if desk else []):
        dest, old, new = mapping(source, name, table)
        count, before = signature(source, table, old)
        copied, after = signature(target, dest, new, desk)
        require((count, before) == (copied, after), f"{name}.{table} 行数或内容不一致")
        result = dict(target_table=dest, rows=count, source_sha256=before, target_sha256=after)
        if split is not None:
            recovered, back = signature(split, table, old)
            require((count, before) == (recovered, back), f"{name}.{table} 拆回不一致")
            result["split_sha256"] = back
        info["checks"][table] = result


def verify_statistics(db, counts):
    # A complete ANALYZE provides one full cardinality per populated table,
    # either via a full index or the table itself. Partial indexes may be smaller.
    require(db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone(),
            "核心库缺少 ANALYZE 统计")
    cardinality = dict(db.execute(
        "SELECT tbl,max(CAST(stat AS INTEGER)) FROM sqlite_stat1 GROUP BY tbl"))
    expected = {name: n for name, n in counts.items() if n}
    # Some SQLite builds retain zero-cardinality rows for empty partial indexes.
    require(all(cardinality.get(table, 0) == n for table, n in counts.items()),
            "核心库 ANALYZE 统计与实际行数不一致")
    return {"command": "ANALYZE main", "populated_tables": len(expected),
            "stat1_rows": db.execute("SELECT count(*) FROM sqlite_stat1").fetchone()[0]}


def verify(paths, directory, records):
    outputs = {}
    with reader(directory / CORE) as db:
        points = schema.validate_points(db)
    expected = expected_counts(records, points=points)
    desk_count = len(schema.desk_names(paths))
    totals = {filename: Counter() for filename in expected}
    with ExitStack() as stack:
        targets = {file: stack.enter_context(reader(directory / file)) for file in expected}
        contract = verify_contract(targets[CORE])
        for name, path in paths.items():
            info = records[name]
            file = info["target"]
            target = targets[file]
            with reader(path) as source:
                if file == GRAPH:
                    require(graph_info(target) == info["graph"], "图谱版本不一致")
                    require(digest(directory / file) == digest(path), "图谱文件摘要不一致")
                    verify_one(source, target, None, name, info)
                else:
                    with tempfile.TemporaryDirectory(dir=directory) as scratch, closing(
                            sqlite3.connect(Path(scratch) / "split.db", uri=True)) as split:
                        split.execute("PRAGMA foreign_keys=ON")
                        info["split"] = restore(source, name, directory / file, split, info)
                        verify_one(source, target, split, name, info)
                for table in info["tables"]:
                    item = info["checks"][table]
                    totals[file][item["target_table"]] += item["rows"]
        for file, db in targets.items():
            inventory = set(tables(db))
            business = inventory - AUX[file]
            require(AUX[file] <= inventory and len(business) == expected[file], f"{file} 表清单异常")
            require(totals[file].keys() <= business, f"{file} 有未映射的源表")
            counts = {t: db.execute(f"SELECT count(*) FROM {quote(t)}").fetchone()[0]
                      for t in sorted(inventory)}
            for table in business:
                require(counts[table] == totals[file][table], f"{file}.{table} 物理行数异常")
            for table in AUX[file]:
                required_rows = desk_count * len(DESK_KEYS) if table == "desk_sequences" else 0
                require(counts[table] == required_rows, f"{table} 初始化错误")
            outputs[file] = dict(business_tables=len(business), business_rows=sum(totals[file].values()),
                                 table_rows=counts, auxiliary=sorted(AUX[file]),
                                 sha256=digest(directory / file), **check(db, file))
        outputs[CORE]["reward_recovery_contract"] = contract
        outputs[CORE]["statistics"] = verify_statistics(targets[CORE], outputs[CORE]["table_rows"])
        activity = targets[ACTIVITY]
        credits, points, historical = activity.execute("""
            SELECT count(*), coalesce(sum(c.points),0), count(*)-count(l.lease_id)
            FROM display_heartbeat_credits c LEFT JOIN task_display_leases l USING(lease_id)
        """).fetchone()
        outputs[ACTIVITY]["credits"] = dict(rows=credits, points=points, without_current_lease=historical)
        require(targets[CORE].execute("SELECT count(*) FROM desks").fetchone()[0] == desk_count,
                "平台桌数异常")
    return outputs
