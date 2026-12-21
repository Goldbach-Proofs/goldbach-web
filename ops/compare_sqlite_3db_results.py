#!/usr/bin/env python3
"""对照离线快照与三库的 dev 读查询，限 Python 3.10+，不启动服务或执行初始化。"""
import argparse
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

if sys.version_info < (3, 10):
    raise SystemExit("dev 业务模块需要 Python 3.10 或更新版本")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from deploy import donations, reductions
from deploy.web import graph, storage
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk import display, models, scoring, verdicts
from deploy.web.desk.three_db import scoped_connection, transaction as working_transaction
from deploy.web.desk.three_db_lifecycle import Lifecycle
from ops.prepare_sqlite_3db import prepare
from ops.sqlite_3db import convert, files, schema


def frozen(path, *, timeout=10, desk=None):
    """Keep the physical database read-only. Only TEMP objects live in memory."""
    db = sqlite3.connect(convert.uri(path), uri=True, timeout=timeout)
    try:
        db.execute("PRAGMA temp_store=MEMORY")
        db.row_factory = sqlite3.Row
        if desk:
            return scoped_connection(db, desk)
        db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


class DeskReads(scoring.ScoringMixin, verdicts.VerdictsMixin, display.DisplayMixin):
    """No service instance, paths, secret or write transaction available to the desk code."""
    _DESK_MOD = models

    def __init__(self, db, desk, activity):
        self.db, self.slug, self.display_db = db, desk, activity

    def transaction(self):
        return nullcontext(self.db)

    @staticmethod
    def signed(supplied, raw):
        # This offline probe exercises proof_siblings' SELECT only, never its HTTP auth.
        return supplied is None and raw is None

    def sibling_pages(self):
        pages = []
        winners = self.db.execute("""
            SELECT run_id,gap FROM goldbach_leases WHERE kind='prove' AND verdict='ACCEPTED'
            AND run_id>0 ORDER BY run_id
        """)
        for run, gap in winners:
            after = 0
            while True:
                status, data = self.proof_siblings({"run_id": run, "gap": gap, "after": after}, None, None)
                if status != 200:
                    raise ValueError("同题提交分页查询失败")
                rows = data["siblings"]
                pages.append((run, after, rows))
                if len(rows) < 20:
                    break
                if rows[-1]["cursor"] <= after:
                    raise ValueError("同题提交游标没有前进")
                after = rows[-1]["cursor"]
        return pages

    def resumes(self, requests):
        """Use the same old client cursors on both sides, including end-of-list requests."""
        results = []
        for body in requests:
            status, data = self.proof_siblings(body, None, None)
            if status != 200:
                raise ValueError("按旧游标续查失败")
            rows = data["siblings"]
            if any(row["cursor"] <= body["after"] for row in rows):
                raise ValueError("续查包含已读记录")
            results.append((body["run_id"], body["after"], rows))
        return results


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def compare(checks, label, old, new):
    """Only hashes and result sizes leave memory. List order is significant."""
    left, right = encode(old), encode(new)
    checks[label] = dict(equal=left == right, old_items=len(old), new_items=len(new),
                         old_sha256=sha256(left).hexdigest(), new_sha256=sha256(right).hexdigest())
    if label.endswith("/最近活动明细"):
        a, b = Counter(map(encode, old)), Counter(map(encode, new))
        checks[label].update(
            same_multiset=a == b, order_only=left != right and a == b,
            old_only=sum((a-b).values()), new_only=sum((b-a).values()),
            different_positions=[i+1 for i in range(max(len(old), len(new)))
                                 if i >= min(len(old), len(new)) or encode(old[i]) != encode(new[i])],
        )


def query(db, sql, params=()):
    return [tuple(row) for row in db.execute(sql, params)]


def desk_results(reader, now):
    status = reader.public_status()
    ranking = status["rankings"]
    db = reader.db
    return {
        "总榜含心跳与调整": ranking["all_time"],
        "贡献榜前20": status["leaderboard"],
        "最近活动明细": status["activities"],
        "小时榜": ranking["hour"],
        "贡献者与证明汇总": {k: ranking[k] for k in ("contributors", "proofs", "latest_accepted_at")},
        "模型厂商和工具榜": status["agent_rankings"],
        "领取与活跃数量": [status["sessions"], status["active"]],
        "活跃任务状态": status["assignments"],
        "在线展示按命题分组": sorted((gap, sha, n) for (gap, sha), n in reader.display_counts(now).items()),
        "心跳积分分用户汇总": reader.heartbeat_ranking_totals(now),
        "已证明任务": sorted(reader.proved_gaps(db)),
        "已反驳任务": reductions.refutations(db),
        "拆题与子项": reductions.public_records(db),
        "正式租约按原游标排序": query(db, """
            SELECT rowid,gap,handle,claimed_at,run_id,pr,head,verdict FROM goldbach_leases ORDER BY rowid
        """),
        "已通过证明的同题分页": reader.sibling_pages(),
    }


# Same read predicates as control_plane/store.py, zhihu_oauth.py and storage.py,
# with deterministic ordering and added grouping for whole-database checks.
READS = {
    "platform": {
        "任务分桌状态与可见性": "SELECT desk,status,visibility,count(*) FROM tasks GROUP BY 1,2,3 ORDER BY 1,2,3",
        "平台拆题活跃依赖": """SELECT r.desk,r.parent_id,rp.child_task_id FROM reductions r
            JOIN reduction_premises rp ON rp.reduction_id=r.id WHERE r.state='live' ORDER BY 1,2,3""",
        "提交分桌状态和授分": """SELECT desk,state,count(*),sum(points_awarded)
            FROM submissions GROUP BY 1,2 ORDER BY 1,2""",
        "作业状态及后端": "SELECT desk,state,ci_backend,count(*) FROM jobs GROUP BY 1,2,3 ORDER BY 1,2,3",
        "已核验证明索引": """SELECT desk,task_id,module,entry_sha256,submission_id
            FROM verified_proofs ORDER BY module""",
    },
    "contributor-links": {
        "公开账号资料": "SELECT handle,name,avatar_url,profile_url,github_id FROM links ORDER BY handle",
        "有效会话与绑定": """SELECT s.subject,l.github_id,l.handle,count(*) FROM sessions s
            LEFT JOIN links l ON l.subject=s.subject WHERE s.subject IS NOT NULL AND s.expires>:now
            GROUP BY s.subject,l.github_id,l.handle ORDER BY s.subject""",
        "订单确认与状态分组": """SELECT confirmed,status,count(*),sum(total_cents)
            FROM afdian_orders GROUP BY 1,2 ORDER BY 1,2""",
    },
    "actor-moderation": {
        "用户身份与封禁": """SELECT i.github_uid,i.handle,b.expires_at FROM actor_identities i
            LEFT JOIN actor_bans b ON b.github_uid=i.github_uid ORDER BY 1,2,3""",
    },
    "github-device": {
        "设备登录请求按用途": """SELECT purpose,count(*),sum(expires>:now) FROM device_requests
            GROUP BY purpose ORDER BY purpose""",
    },
    "task-display": {
        "历史积分保留与租约关联": """SELECT c.desk,l.lease_id IS NULL,count(*),sum(c.points)
            FROM display_heartbeat_credits c LEFT JOIN task_display_leases l USING(lease_id)
            GROUP BY 1,2 ORDER BY 1,2""",
        "展示租约与已计小时": """SELECT github_uid,desk,gap,statement_sha256,expires_at,credited_hours
            FROM task_display_leases ORDER BY github_uid""",
    },
    "page-views": {
        "累计访问及独立访客": "SELECT sum(total),(SELECT count(*) FROM visitor_ips) FROM page_views",
        "每日访问": "SELECT day,total FROM page_views_daily ORDER BY day",
        "每日访客": "SELECT day,count(*) FROM visitor_ips_daily GROUP BY day ORDER BY day",
    },
    "link-clicks": {
        "累计点击含历史键": "SELECT key,total FROM link_clicks ORDER BY key",
        "每日点击含历史键": "SELECT day,key,total FROM link_clicks_daily ORDER BY day,key",
    },
    "fact-graph": {
        "跨桌图谱边分组": """SELECT a.desk,b.desk,e.kind,count(*) FROM edges e JOIN nodes a ON e.src=a.id
            JOIN nodes b ON e.dst=b.id GROUP BY 1,2,3 ORDER BY 1,2,3""",
    },
}


def shared_results(name, path, now):
    with closing(frozen(path)) as db:
        result = {label: query(db, sql, {"now": now}) for label, sql in READS[name].items()}
        if name == "page-views" and "account_views_daily" in convert.tables(db):
            result["每日账号访问"] = query(db, """
                SELECT day,SUM(views),COUNT(*) FILTER (WHERE length(account)>0),
                       SUM(views) FILTER (WHERE length(account)>0)
                FROM account_views_daily GROUP BY day ORDER BY day""")
        if name == "page-views" and "client_views_daily" in convert.tables(db):
            result["每日客户端访问"] = query(db, """
                SELECT day,SUM(browser),SUM(bot),SUM(other),
                       COUNT(*) FILTER (WHERE length(visitor)>0 AND browser>0),
                       COUNT(*) FILTER (WHERE length(visitor)>0 AND bot>0 AND browser=0 AND other=0)
                FROM client_views_daily GROUP BY day ORDER BY day""")
        if name == "link-clicks" and schema.has_click_targets(convert.tables(db)):
            result["累计目标点击含历史键"] = query(db, """
                SELECT key,target,total FROM link_click_targets ORDER BY key,target""")
            result["每日目标点击含历史键"] = query(db, """
                SELECT day,key,target,total FROM link_click_targets_daily ORDER BY day,key,target""")
        if name == "platform":
            store = SimpleNamespace(_conn=db, _lock=nullcontext())
            result["平台跨桌贡献榜前200"] = PlatformStore.rankings(store, limit=200)
        if name == "contributor-links":
            if "mirrored_cdn_logos" in convert.tables(db):
                result["预发镜像标志及版本"] = query(db, """
                    SELECT m.logo_id,m.revision,s.id IS NOT NULL FROM mirrored_cdn_logos m
                    LEFT JOIN sponsor_logos s ON s.id=m.logo_id AND s.revision=m.revision
                    ORDER BY m.logo_id""")
            result["已支付订单数和总额"] = tuple(donations._orders_total(db, 0))
            result["已支付订单首屏"] = [tuple(row) for row in donations._orders_page(db, 0, 1, 20)]
            result["支持者按匿名状态分组"] = [[tuple(row) for row in group] for group in donations._supporters(db)]
        return result


def inventory(root, merged):
    state = root / "state"
    paths, hashes = files.inputs(state, state / "control-plane/platform.sqlite3",
                                 root / "content/current/fact-graph.sqlite")
    outputs = {name: merged / name for name in (convert.CORE, convert.ACTIVITY, convert.GRAPH)}
    for name, path in {**paths, **outputs}.items():
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"输入不是普通文件 {name}")
        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.lexists(str(path) + suffix):
                raise ValueError(f"存在旁文件，须先取得停写一致快照 {name}{suffix}")
    hashes.update({name: files.digest(path) for name, path in outputs.items()})
    return paths, outputs, hashes


def run(root, merged, *, lifecycle=None):
    old, new, before = inventory(root, merged)
    desks = schema.desk_names(old)
    expected = set(map(convert.slug, desks))
    for path in (old["platform"], new[convert.CORE]):
        with closing(frozen(path)) as db:
            if {r[0] for r in db.execute("SELECT slug FROM desks")} != expected:
                raise ValueError("平台桌号与来源桌不一致")
    # Use only the legacy event clock, so both sides include the same last hour and live leases.
    with closing(frozen(old["task-display"])) as db:
        times = [db.execute(f"SELECT max({column}) FROM {table}").fetchone()[0]
                 for table, column in (("task_display_leases", "renewed_at"),
                                       ("display_heartbeat_credits", "credited_at"))]
    for name in desks:
        with closing(frozen(old[name])) as db:
            if "verdicts" not in convert.tables(db):
                schema.validate(db, name)
            times.extend(db.execute("SELECT max(claimed_at),max(finished_at) FROM goldbach_leases").fetchone())
    now = max((t for t in times if t is not None), default=0)
    checks, coverage = {}, {}
    core, activity, graph_db = new[convert.CORE], new[convert.ACTIVITY], new[convert.GRAPH]
    # Redirect only these modules' connection factories; no global monkey-patch of sqlite3.
    factory = SimpleNamespace(connect=frozen)
    with patch.object(scoring, "time", SimpleNamespace(time=lambda: now)), \
            patch.object(display, "sqlite3", factory), patch.object(storage, "sqlite3", factory):
        for name in desks:
            desk = convert.slug(name)
            target = (working_transaction(lifecycle, desk) if lifecycle is not None
                      else closing(frozen(core, desk=desk)))
            with closing(frozen(old[name])) as left, target as right:
                legacy = DeskReads(left, desk, old["task-display"])
                merged_desk = DeskReads(right, desk, activity)
                merged_desk.three_db_lifecycle = lifecycle
                a = desk_results(legacy, now)
                b = desk_results(merged_desk, now)
                pages = a["已通过证明的同题分页"]
                gaps = dict(left.execute("""SELECT run_id,gap FROM goldbach_leases
                    WHERE kind='prove' AND verdict='ACCEPTED' AND run_id>0"""))
                requests = [
                    {"run_id": run, "gap": gaps[run], "after": rows[(len(rows)-1)//2]["cursor"]}
                    for run, _, rows in pages if rows
                ]
                resumed = legacy.resumes(requests)
                if requests:
                    a["同题提交按旧游标断点续查"] = resumed
                    b["同题提交按旧游标断点续查"] = merged_desk.resumes(requests)
            for key in a:
                compare(checks, f"{desk}/{key}", a[key], b[key])
            coverage[desk] = dict(leases=len(a["正式租约按原游标排序"]), contributors=len(a["总榜含心跳与调整"]),
                                  recent_activities=len(a["最近活动明细"]),
                                  hourly=len(a["小时榜"]), sibling_pages=len(pages),
                                  sibling_rows=sum(len(rows) for _, _, rows in pages),
                                  continuation_pages=sum(after > 0 for _, after, _ in pages),
                                  resume_requests=len(resumed),
                                  resume_nonempty=sum(bool(rows) for _, _, rows in resumed),
                                  resume_rows=sum(len(rows) for _, _, rows in resumed))
            compare(checks, f"{desk}/图谱概览和前20枢纽", graph.query_graph_summary(old["fact-graph"], desk),
                    graph.query_graph_summary(graph_db, desk))
        compare(checks, "全站/图谱概览和前20枢纽", graph.query_graph_summary(old["fact-graph"]),
                graph.query_graph_summary(graph_db))
        compare(checks, "全站/白名单累计点击", storage.read_link_clicks(old["link-clicks"]),
                storage.read_link_clicks(activity))
        compare(checks, "全站/近90天UTC访问访客和白名单点击",
                storage.read_daily_telemetry(old["page-views"], old["link-clicks"], days=90, now=now),
                storage.read_daily_telemetry(activity, activity, days=90, now=now))
    for name in READS:
        a = shared_results(name, old[name], now)
        b = shared_results(name, new[convert.DESTINATIONS[name]], now)
        if a.keys() != b.keys():
            raise ValueError(f"{name} 业务查询项目不一致")
        for key in a:
            compare(checks, f"全站/{key}", a[key], b[key])
    if before != inventory(root, merged)[2]:
        raise ValueError("输入发生变化，本次查询无效")
    failures = [key for key, row in checks.items() if not row["equal"]]
    return dict(checked_at=datetime.now(timezone.utc).isoformat(), as_of_utc=datetime.fromtimestamp(
        now, timezone.utc).isoformat(), as_of_epoch=now, sqlite=sqlite3.sqlite_version,
        python=sys.version.split()[0], input_sha256=before, input_files_unchanged=True,
        methodology=[
            "使用旧库领取、完成、续租、心跳入账时间的最大值，无事件时使用 Unix 纪元。两侧复用相同的 dev 只读方法和时间。",
            "在三库只读连接的内存临时视图中按原桌过滤，映射 desk_reductions 和 lease_seq AS rowid。",
            "列表按原顺序比对，字典按键排序，比较完整 JSON 字节。items 是顶层元素数，非业务表行数。",
            "最近活动取 public_status 原始返回的最多 30 项，逐项比较全部字段，另按多重集区分顺序和内容差异。",
            "同题分页覆盖每个已通过且 run_id 为正的 prove，逐页至尾，含无同题提交的空页。",
            "断点取每个旧非空页的中间游标（偶数取左侧），两侧用相同 after 续查。单条页验证返回空，"
            "无同题记录的桌不计断点检查。此项与满 20 条后自然翻页的 continuation_pages 分开统计。",
            "仅验证选定的读结果。未测试服务路由、验签、新写入、回调、缓存、外部文件或并发。"
        ], total=len(checks), differences=failures, desk_coverage=coverage, checks=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root", type=Path, required=True)
    parser.add_argument("--merged-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--baseline-report", type=Path, help="逐项核对改动前固化的旧库业务结果摘要")
    parser.add_argument("--with-runtime", action="store_true", help="临时建立有版本校验的工作副本，额外重跑研究桌和心跳对照")
    args = parser.parse_args()
    root, merged = args.backup_root.resolve(strict=True), args.merged_dir.resolve(strict=True)
    output = files.safe_output(args.report.absolute(), (root, merged))
    result = run(root, merged)
    if args.with_runtime:
        with tempfile.TemporaryDirectory(dir=output.parent) as folder:
            work = Path(folder) / 'work'
            info = prepare(merged, work)
            runtime = run(root, merged, lifecycle=Lifecycle(work))
        result['runtime'] = dict(original_columns=info['original_columns'],
                                 total=runtime['total'], differences=runtime['differences'],
                                 checks=runtime['checks'])
        result['differences'].extend('工作副本/' + k for k in runtime['differences'])
        result['methodology'].append('工作副本检查包括分桌读连接和真实展示及积分读取。其余全站查询复用冻结成品，另对初始化前后的所有原列逐值比较。')
    if args.baseline_report:
        baseline = json.loads(args.baseline_report.read_text(encoding='utf-8'))
        if (baseline['as_of_epoch'] != result['as_of_epoch'] or baseline['differences']
                or set(baseline['checks']) != set(result['checks'])):
            raise ValueError('旧报告的基准时钟、检查项或通过状态不符')
        old, _, _ = inventory(root, merged)
        if any(result['input_sha256'][k] != baseline['input_sha256'][k] for k in old):
            raise ValueError('旧报告的源库不是本批次快照')
        differences = [key for key, row in baseline['checks'].items()
                       if row['old_sha256'] != result['checks'][key]['new_sha256']]
        result['baseline'] = dict(sha256=files.digest(args.baseline_report), total=len(baseline['checks']),
                                  differences=differences)
        result['differences'].extend('旧版基线/' + k for k in differences)
    with output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"共 {result['total']} 项，差异 {len(result['differences'])} 项，报告 {output}")
    return 1 if result["differences"] else 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
