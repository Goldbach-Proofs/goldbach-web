#!/usr/bin/env python3
"""对同一冻结时点的旧库及三库比较历史未关联身份，报告不包含业务标识。"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

if __package__:
    from .sqlite_3db import convert, files, schema
else:
    from sqlite_3db import convert, files, schema


RULES = {
    "裁决无租约": "(desk, run_id, attempt)",
    "拆题无租约": "(desk, run, parent)",
    "租约无开题": "(desk, token_hash, gap, 原 rowid 或 lease_seq)",
    "平台任务无路线": "(desk, id, route_id)",
    "有结果的运行无裁决": "(desk, run_id, token_hash)",
    "前提无拆题": "(desk, run, position, child)",
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def hashes(paths):
    seen = set()
    inspected = list(paths)
    for path in paths:
        require(path.is_file() and not path.is_symlink(), "输入不完整或包含链接")
        stat = path.stat()
        require((stat.st_dev, stat.st_ino) not in seen, "存在重复的源库或目标库")
        seen.add((stat.st_dev, stat.st_ino))
        for suffix in ("-wal", "-shm", "-journal"):
            side = path.with_name(path.name + suffix)
            if os.path.lexists(side):
                require(not side.is_symlink() and side.is_file(), "检测到异常旁文件")
                require(suffix == "-shm" or side.stat().st_size == 0,
                        "检测到未合并日志，请使用停写后的一致性快照")
                inspected.append(side)
    return {path: files.digest(path) for path in inspected}


def reader(path):
    db = sqlite3.connect(convert.uri(path), uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    return closing(db)


def collect(platform, desks, graph, merged):
    # Keys contain the referenced identity too. Changing a dangling reference under the
    # same subject must never be hidden by an unchanged number of exceptions.
    records = {k: {} for k in RULES}
    evidence = Counter()
    routes = Counter()
    matched_runs = set()
    missing_topics = set()
    claim_times = []
    with reader(platform) as db:
        require({r[0] for r in db.execute("SELECT slug FROM desks")} == set(desks), "桌号清单不符")
        tasks = {(d, task) for d, task in db.execute("SELECT desk,id FROM tasks")}
        absent = list(db.execute("""
            SELECT t.desk,t.id,t.route_id,t.origin,t.status FROM tasks t
            WHERE NOT EXISTS (SELECT 1 FROM routes r WHERE r.desk=t.desk AND r.id=t.route_id)
        """))
        require(all(row[0] in desks for row in absent), "未匹配路线的任务含未知桌号")
        drafts = set()
        for d, body in db.execute("SELECT desk,tasks_json FROM pending_task_drafts"):
            for t in json.loads(body):
                drafts.add((d, t["id"], t.get("route_id") or t.get("track") or "default"))
    with reader(graph) as db:
        nodes = {(d, task): track for d, task, track in db.execute("SELECT desk,id,track FROM nodes")}
    if merged:
        with reader(platform) as db:
            for name in ("goldbach_leases", "verdicts", "desk_reductions", "cut_premises",
                         "goldbach_task_openings", "goldbach_baseline_replays", "cut_tasks"):
                require({r[0] for r in db.execute(f"SELECT DISTINCT desk FROM {name}")} <= set(desks),
                        "存在未知归属桌")
    for d, path in desks.items():
        with reader(path) as db:
            def rows(table, fields):
                sql = f"SELECT {fields} FROM {table}"
                return db.execute(sql + " WHERE desk=?", (d,)) if merged else db.execute(sql)

            local = {t for t, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            replays = (dict(rows("goldbach_baseline_replays", "run_id,used_run"))
                       if "goldbach_baseline_replays" in local else {})
            cuts = {r: (p, m, s, why) for r, p, m, s, why in rows(
                "desk_reductions" if merged else "reductions", "run,parent,module,state,reason")}
            premises = defaultdict(list)
            for run, pos, child in rows("cut_premises", "run,position,child"):
                premises[run].append((pos, child))
                if run not in cuts:
                    records["前提无拆题"][d, run, pos, child] = ()
            track = {key: json.loads(body).get("track") for key, body in rows("cut_tasks", "id,descriptor")}
            openings = {r[0] for r in rows("goldbach_task_openings", "gap")}
            leases = {}
            for token, seq, gap, run, kind, claimed, released, finished, verdict, points in rows(
                    "goldbach_leases", "token_hash," + ("lease_seq" if merged else "rowid") +
                    ",gap,run_id,kind,claimed_at,released_at,finished_at,verdict,points"):
                if run is not None:
                    require(run not in leases, "同桌运行号不唯一")
                    leases[run] = (gap, kind, verdict, token)
                if gap not in openings:
                    records["租约无开题"][d, token, gap, seq] = (run, kind, claimed, released, finished, verdict, points)
                    missing_topics.add((d, gap))
                    claim_times.append(claimed)
                    evidence["无开题_已释放"] += released is not None
                    evidence["无开题_已结束"] += finished is not None
                    evidence["无开题_仍活动"] += released is None and finished is None
                    evidence["无开题_有通过结果且有正分值"] += verdict == "ACCEPTED" and (points or 0) > 0
                    evidence["无开题_同桌平台任务存在"] += (d, gap) in tasks
                    evidence["无开题_同桌图谱节点存在"] += (d, gap) in nodes
                    evidence["无开题_同桌拆题子题存在"] += gap in track
            seen_runs = set()
            unmatched = set()
            if not merged and "verdicts" not in local:
                # Only reviewed, never-initialized desks can have no verdicts table.
                schema.validate(db, d)
                verdicts = ()
            else:
                verdicts = rows("verdicts", "run_id,attempt,body")
            for run, attempt, blob in verdicts:
                seen_runs.add(run)
                if run in leases:
                    continue
                record = json.loads(blob)
                lemma, kind = record["lemma_id"], record.get("kind", "prove")
                unmatched.add((run, lemma, kind, record["verdict"]))
                chain, end = [], run
                while end in replays:
                    require(end not in chain, "重放链存在环")
                    chain.append(end)
                    end = replays[end]
                terminal = leases.get(end)
                require((d, run, attempt) not in records["裁决无租约"], "裁决身份重复")
                records["裁决无租约"][d, run, attempt] = (blob, tuple(chain), end, terminal)
                if chain:
                    evidence["裁决_重放链可见"] += 1
                    evidence["裁决_一跳"] += len(chain) == 1
                    evidence["裁决_两跳"] += len(chain) == 2
                    evidence["裁决_末端同桌同题同类型"] += bool(terminal and terminal[:2] == (lemma, kind))
                    if terminal:
                        matched_runs.add((d, end))
                        evidence["裁决_旧拒绝到末端通过"] += record["verdict"] == "REJECTED" and terminal[2] == "ACCEPTED"
                else:
                    evidence["裁决_无重放链"] += 1
                    evidence["裁决_兼容旧主桌无头证明形态"] += (
                        d == "goldbach" and record["verdict"] == "ACCEPTED" and "kind" not in record
                        and "head_sha" not in record and "files" not in (record.get("manifest") or {}))
            for run, (_, _, verdict, token) in leases.items():
                if verdict is not None and run not in seen_runs:
                    records["有结果的运行无裁决"][d, run, token] = (verdict,)
            for run, (parent, module, state, reason) in cuts.items():
                if run in leases:
                    continue
                successor = replays.get(run)
                new = cuts.get(successor)
                old_links, new_links = tuple(sorted(premises[run])), tuple(sorted(premises[successor]))
                records["拆题无租约"][d, run, parent] = (module, state, reason, old_links, successor, new, new_links)
                evidence["拆题_命中同父题通过的旧拆题裁决"] += (run, parent, "cut", "ACCEPTED") in unmatched
                evidence["拆题_重放后同父题同模块"] += bool(new and new[:2] == (parent, module))
                evidence["拆题_旧前提数"] += len(old_links)
                evidence["拆题_重放记录前提数"] += len(new_links)
                evidence["拆题_旧有前提"] += bool(old_links)
                evidence["拆题_旧无前提且有剩余原因"] += not old_links and state == "surplus" and bool(reason)
                if state == "live":
                    evidence["拆题_旧活跃"] += 1
                    evidence["拆题_旧活跃前提数"] += len(old_links)
                    evidence["拆题_旧活跃而重放判重复"] += bool(new and new[2:] == ("surplus", "duplicate_cut"))
            for desk, task, rid, origin, status in absent:
                if desk != d:
                    continue
                graph_match = nodes.get((d, task)) == rid
                cut_match = track.get(task) == rid
                draft_match = (d, task, rid) in drafts
                records["平台任务无路线"][d, task, rid] = (origin, status, graph_match, cut_match, draft_match)
                if rid == "default":
                    routes["默认"] += 1
                    routes["默认_开放"] += status == "open"
                    continue
                routes["非默认"] += 1
                routes["非默认_开放"] += status == "open"
                routes["非默认_来源seed"] += origin == "seed"
                routes["非默认_来源dynamic"] += origin == "dynamic"
                # These are mutually exclusive by priority, not a count of route definitions.
                if graph_match:
                    routes["非默认_图谱标签吻合"] += 1
                elif cut_match:
                    routes["非默认_旧拆题标签吻合"] += 1
                elif draft_match:
                    routes["非默认_仅草稿标签吻合"] += 1
                else:
                    routes["非默认_无三类旁证"] += 1
                    routes["非默认_无旁证且开放"] += status == "open"
    evidence["裁决_不同末端租约数"] = len(matched_runs)
    evidence["无开题_涉及桌题数"] = len(missing_topics)
    if claim_times:
        zone = timezone(timedelta(hours=8))
        evidence["无开题_领题日期范围_北京"] = [
            datetime.fromtimestamp(t, zone).date().isoformat() for t in (min(claim_times), max(claim_times))]
    routes["非默认_桌路线组合数"] = len({(d, r) for d, _, r, _, _ in absent if r != "default"})
    return records, {"证据": dict(evidence), "路线": dict(routes)}


def diff(old, new):
    a, b = old.keys(), new.keys()
    return {"原有": len(a), "现有": len(b), "新增": len(b - a), "消失": len(a - b),
            "同身份所查证据变化": sum(old[k] != new[k] for k in a & b)}


def write_private(path, data):
    # Publish a complete 0600 report. Hard linking within one directory cannot
    # replace an existing destination if a concurrent audit wins the race.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".history-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def audit(root, merged, report, review=None):
    root = root.resolve(strict=True)
    merged = merged.resolve(strict=True)
    state = root / "state"
    core = merged / convert.CORE
    old_desks = {convert.slug(name): state / (name + ".sqlite3")
                 for name in schema.desk_names(schema.source_names(state))}
    old_platform = state / "control-plane/platform.sqlite3"
    old_graph = root / "content/current" / convert.GRAPH
    graph = merged / convert.GRAPH
    paths = [old_platform, *old_desks.values(), old_graph, core, graph]
    protected = {root, merged, *(p.parent for p in paths)}
    report = files.safe_output(report, protected)
    if review is not None:
        review = files.safe_output(review, protected)
        require(report != review, "脱敏汇总与受控清单必须分开保存")
    initial = hashes(paths)
    old, old_info = collect(old_platform, old_desks, old_graph, False)
    new, new_info = collect(core, dict.fromkeys(old_desks, core), graph, True)
    require(initial == hashes(paths), "审计期间输入文件已变化")
    result = {rule: {"身份": spec, **diff(old[rule], new[rule])} for rule, spec in RULES.items()}
    ok = old_info == new_info and old == new
    data = {"通过": ok, "核对输入文件数": len(paths), "前后文件摘要一致": True,
            "身份差异": result, "源库解释线索": old_info, "三库解释线索": new_info,
            "边界": [
                "仅比较同一冻结时点。新增、消失及同身份所查证据变化都需复核。",
                "脱敏汇总不含业务标识。复验须保留受控基线库。",
                "重放链不会替换旧运行号，标签匹配不能证明路线已获批。",
            ]}
    write_private(report, data)
    if review is not None and ok:
        # Only the explicitly requested list contains task identifiers. Never
        # publish the list if the two snapshots disagree about its evidence.
        pending = [
            dict(desk=d, id=task, route_id=rid, status=status)
            for (d, task, rid), (_, status, graph_hit, cut_hit, draft_hit)
            in sorted(old["平台任务无路线"].items())
            if rid != "default" and not (graph_hit or cut_hit or draft_hit)
        ]
        write_private(review, pending)
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root", type=Path, required=True)
    parser.add_argument("--merged-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True, help="新建脱敏汇总文件")
    parser.add_argument("--review", type=Path, help="核对通过后另存 0600 的桌、题、路线和状态清单")
    args = parser.parse_args(argv)
    try:
        data = audit(args.backup_root, args.merged_dir, args.report, args.review)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        # Malformed data and SQLite exceptions can include untrusted row content.
        reason = str(exc) if type(exc) in (ValueError, FileExistsError) else type(exc).__name__
        print(f"历史关联核对中止。{reason}", file=sys.stderr)
        return 1
    if not data["通过"]:
        print("历史关联发生变化，请核查脱敏报告。未输出待核清单。", file=sys.stderr)
        return 1
    print(f"源库和三库的历史关联身份与所查证据一致。报告见 {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
