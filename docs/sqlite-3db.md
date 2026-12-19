# Goldbach 三库离线迁移操作手册

本工具把同一停写窗口的 21 个或 23 个 SQLite 快照转换成一批经核对的本地文件。入口为 `ops/migrate_sqlite_3db.py`。它不启动服务、不改配置、不接 Redis，也不切换文件指针。旧服务不能直接打开新库。部署后由维护入口另建工作副本并核准写入。原接入风险记录见[接入清单](sqlite-3db-integration.md)。

迁移完成后按[本地复测手册](sqlite-3db-local.md)做独立逐值核查、业务对照、性能测试与工作副本初始化。关题和重开的操作约定见[跨库协议](sqlite-3db-lifecycle.md)。

部署与放行按[第一阶段维护手册](phase1-maintenance.md)执行。新版本的点击来源累计与每日明细表成对迁移，活动业务表相应增至 10 张，旧版仍为 8 张。

## 先准备可恢复的输入

1. 正式操作前先验证备份可恢复，定好最晚放行和回退时刻。保存核验、支付回调的事件号和重放位置，确认可排队或可重试。暂停发布、迁桌、自动修复、同步脚本、作业、所有实例及提交、心跳、登录、计数等写入。排空事务并记录停写时间。
2. 在**同一个持续停写的窗口**内，用 SQLite 在线备份接口逐库生成独立快照。新建批次，保留原库、WAL、SHM、历史文件、权限和旧配置。不要只拷贝活库主文件，不要在源目录删除日志或做 checkpoint。多个文件的独立备份不能自行保证跨库一致，脚本也不能证明它们来自同一时点。
3. 一并封存当时的题库、图谱、证明文件、上传包、`ip-count.key` 和配置。用外部清单验证文件摘要及题库版本。此工具只转换 SQLite，在报告中标明密钥文件是否存在，不复制或生成该密钥。没有原 32 字节密钥时不能恢复原访客去重口径。
4. 在隔离主机上只读挂载已完成的快照。使用 Python 3.9 以上和带 JSON 函数的现代 SQLite，建议 SQLite 3.38 或更高。只用 Python 标准库。目标为本地 macOS 或支持 libc `renameat2` 的 Linux 文件系统，须支持排他目录重命名。输出父目录须存在且私有，且在备份、仓库之外。预留三库、最大单库拆回副本、索引和日志空间。哈希排序占用的内存随最大单表行数增长。

## 可复制的本地演练命令

从仓库根目录执行，先把示例路径改为本地已停写的快照和输出目录。每次生成全新的批次名，入口会拒绝覆盖，含空目录和悬空软链接。

```sh
set -eu
umask 077
ROOT='/mnt/goldbach-offline'  # 替换为仓库之外的私有目录
SNAP="$ROOT/frozen-snapshot"
DEST="$ROOT/Goldbach三库演练"
mkdir -p "$DEST"
OUT="$DEST/本地-$(date +%Y%m%d-%H%M%S)-$$"
python3 ops/migrate_sqlite_3db.py --backup-root "$SNAP" --output "$OUT"
```

正式离线转换时在包含完整 `ops/` 的已核对代码目录执行。将下面的示例绝对路径替换为**已停写备份的副本**和独立输出父目录。无须把脚本放进服务目录。不要使用运行中实例的路径。

```sh
set -eu
umask 077
SNAP='/mnt/goldbach-backups/frozen-batch'
DEST='/mnt/goldbach-migration'
mkdir -p "$DEST"
OUT="$DEST/verified-$(date -u +%Y%m%dT%H%M%SZ)-$$"
python3 ops/migrate_sqlite_3db.py \
  --state-dir "$SNAP/state" \
  --platform "$SNAP/state/control-plane/platform.sqlite3" \
  --fact-graph "$SNAP/content/current/fact-graph.sqlite" \
  --output "$OUT"
```

`--backup-root` 使用上述相对布局。单独指定时，`--state-dir` 必须配 `--fact-graph`，省略 `--platform` 默认取该 state 下的 `control-plane/platform.sqlite3`。不扫描归档子目录。只接受既定的文件与来源映射，不根据数据库中当前任务所在桌猜测历史归属。

## 文件及数据口径

| 目标 | 源文件和业务表 | 辅助表 |
| --- | --- | --- |
| `goldbach.sqlite3` | 平台 14，13 或 15 桌合为 19 表，`contributor-links` 11 或 12 表，`github-device` 2，`actor-moderation` 4。17 或 19 库合为 50 或 51 表 | `desk_sequences` 65 或 75 行，`core_outbox` 空 |
| `activity.sqlite3` | `task-display` 2，`page-views` 4，`link-clicks` 2。3 库合为 8 表 | `op_receipts`、`activity_outbox` 均空 |
| `fact-graph.sqlite` | 1 库 3 表，按字节复制，权限 0400 | 无 |

- 源文件名以 `.sqlite3` 结尾，图谱除外。研究桌的 `verdicts` 对应 `goldbach`。其余为 `erdos`、`hash-collision-lab`、`joshi-abc`、`legendre`、`log-rank`、`neg-moments`、`no-three-in-line`、`odd-perfect`、`quadratic-primes`、`sieve-parity`、`square-packing`、`twin-primes`。扩展版必须同时提供 `planar-jacobian` 和 `tfc`。文件清单必须与平台的 13 或 15 个 `desks.slug` 完全一致，保留桌也要迁移。
- 对已知辅助库中附带的一整套 14 张空桌表，逐项核对结构、索引、数据与自增序列。另行审计 state 根目录的零字节 platform.sqlite3 和只有相同空表的 control_plane.sqlite3。它们不计入 21 或 23 个业务源。真正的平台库仍为 state/control-plane/platform.sqlite3。仅接受白名单中的完整空结构，不删除文件。有数据、旧序列、异常结构或这些兼容项带旁文件时中止。
- 以平台的 SQLite 备份为核心起点，保留平台 `reductions`。桌内同名表写入 `desk_reductions`。租约 38 列有多种顺序，显式按字段名迁入。原 `rowid` 存为 `lease_seq`。保留 `device_starts.rowid`。每个桌内主键、唯一约束和奖励关联都包含桌号，奖池份额引用同桌奖池，两个奖励视图逐桌比对。每个业务写连接都须开启 `PRAGMA foreign_keys=ON`。
- `goldbach_leases`、`reward_pools`、`point_adjustments`、`additional_proofs`、`dynamic_task_audit` 每桌分别记录高水位，取原自增序列与现存最大编号的较大值，空表无旧序列时取 0。用原生自增的全局表也核对序列。展示租约另取全部历史积分引用的最大租约号参与比较。积分不设指向当前展示租约的级联外键。
- 已审核的源结构在 `ops/sqlite_3db/source_schemas.sql`，目标桌结构在 `ops/sqlite_3db/desks.sql`。兼容缺少 `consumed_recover_challenges` 的旧桌，该桌目标分区留空。有表时逐条复制。旧 `hash-collision-lab` 可缺非唯一索引 `accepted_lemma`，目标统一建索引。按桌验证历史表组合并保存清单。全新 dev 布局须全批均无历史表且已有找回表。对 `legendre`、`sieve-parity`、`planar-jacobian`、`tfc`，仅当已建找回表、除开题记录外的业务表与自增序列均为空、其余结构均匹配时，才接受尚未创建的 `verdicts` 及其索引。合库后对应分区必须为空，反向拆库时创建完整表结构。
- 可选的 `goldbach_leases_open_gap` 按完整索引定义校验。核心库使用带桌号的对应索引。预发的 `mirrored_cdn_logos` 如存在，按原始 ID 和版本号逐行迁移并纳入反向拆库，空表也保留。未识别的表、索引、桌或缺少一张扩展桌均拒绝。
- 草稿缺少父任务仍会阻止正常迁移。需要离线保全时，先按[异常草稿保留方案](phase1-drafts.md)复核，单独生成可迁移副本并保存归档。
- 图谱的 `nodes` 在旧代码中按列位置读取，图谱禁止列错序。核对构建时间、元数据计数、所有边的两端节点和整文件摘要。只读连接使用 URI 参数 `mode=ro&immutable=1`，只用于彻底冻结的单文件快照。

## 识别成功和失败

退出码 0 才可进入人工复核。脚本在输出的同级私有临时目录构建、关闭并重新打开三库。验证通过后整目录排他重命名。批次目录权限 0700，图谱以外的文件 0600。报告含本地路径与摘要，也应按敏感数据保管。不要把数据库或报告提交到版本库。

- 检查 `report.json` 的 `summary`、`inputs`、`source_sha256_before/after` 和 `converter_sha256`。每个源库列出原表清单、目标、桌号、序列和各表的行数、源与目标摘要。按字段区分 NULL、整数、浮点、文本及 BLOB，逐行做 SHA-256，再将行摘要排序后整体哈希，保留重复行。分页游标纳入比较。源、目标及拆回副本均须通过 `integrity_check` 和 `foreign_key_check`。
- 20 或 22 个可写源逐一按原结构拆回临时库，核对数据、视图与续编高水位后丢弃临时副本。图谱保持原文件内容。**静态拆回不能用于切库后新写入的回退**，已有新写入请从[最新整组停写备份](phase1-recovery.md)导出独立的旧版业务库，另行核对外部事件。迁移成品的待办与回执为空，关题协议只在另建的工作副本启用。
- 非空 WAL、回滚日志、源文件变化、结构漂移、未知库、重复文件、断边、冲突、摘要不符或检查异常均中止。不要删日志强行重试。重新获取同一停写窗口的完整快照，调查差异后换新批次名。常规失败会清理本次临时目录。断电或强杀后可能留下隐藏的 `.3db-*`，禁止当成成品或自动接管。
- 停写期间保留旧数据及原配置。尚无新写入时才可按原批次恢复旧环境。启动自动回填、回调、试写均算新写入。已写入或状态不明时继续停写并保全最新数据，核实回调位置，演练反向恢复，禁止用旧备份覆盖。

可在上面同一个 shell 中复核已交付的文件。以下只读操作不调用应用。

```sh
python3 - "$OUT" <<'PY'
import hashlib, json, sqlite3, sys
from contextlib import closing
from pathlib import Path
root = Path(sys.argv[1]).resolve()
r = json.loads((root / "report.json").read_text(encoding="utf-8"))
if r["source_sha256_before"] != r["source_sha256_after"]:
    raise SystemExit("源摘要不一致")
print(r["summary"])
for name, item in r["outputs"].items():
    path = root / name
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    if h.hexdigest() != item["sha256"]:
        raise SystemExit(name + " 文件摘要不符")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise SystemExit(name + " 校验失败")
    print(name, item["business_tables"], item["business_rows"], "OK")
PY
```

## 开发验证

在仓库根目录执行 `python3 -m unittest discover -s tests -t . -p 'test_sqlite_3db*.py' -v`。测试只用内存或自动清理的合成库，涵盖非空奖励视图、跨桌同号、约束、历史积分、异常结构、输出抢占、真实 WAL 和失败清理。仓库全量检查按项目环境安装 `requirements.txt` 后执行 `bash ops/check.sh`。
