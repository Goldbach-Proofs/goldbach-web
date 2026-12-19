# Goldbach 三库本地复测

[迁移手册](sqlite-3db.md)说明停写、备份、校验和回退条件。本轮增加显式调用的本地研究桌与控制面回调适配，部署入口默认进入[第一阶段维护模式](phase1-maintenance.md)，首次开放读写时另建独立工作副本，只读预览可选。禁止把现有服务、定时任务或旧管理命令指向迁移成品或工作副本。

## 从同一批停写快照复跑

在独立克隆根目录运行。使用装有项目依赖的 Python 3.10 以上环境，本地验证使用 3.12 和启用 JSON、RETURNING 的 SQLite。全仓检查还需 Node。输出父目录必须在仓库和冻结快照之外。以下命令会新建私有目录，测试写入只落到临时副本。压测时请停止本机其他性能测试。

~~~bash
set -eu
umask 077
ROOT='/mnt/goldbach-offline'  # 替换为仓库之外的私有目录
SRC="$ROOT/frozen-snapshot"
DEST="$ROOT/Goldbach三库演练"
mkdir -p "$DEST"
BATCH="$(mktemp -d "$DEST/复测-XXXXXXXX")"
FROZEN="$BATCH/三库"
PY=python3
"$PY" -B ops/migrate_sqlite_3db.py --backup-root "$SRC" --output "$FROZEN"
"$PY" -B ops/verify_sqlite_3db.py --backup-root "$SRC" --merged-dir "$FROZEN" --report "$BATCH/逐值.json"
"$PY" -B ops/audit_sqlite_3db_history.py --backup-root "$SRC" --merged-dir "$FROZEN" \
  --report "$BATCH/历史关联.json" --review "$BATCH/待核路线.json"
"$PY" -B ops/compare_sqlite_3db_results.py --backup-root "$SRC" --merged-dir "$FROZEN" \
  --with-runtime --report "$BATCH/业务.json"
"$PY" -B ops/prepare_sqlite_3db.py --merged-dir "$FROZEN" --output "$BATCH/本地工作副本"
"$PY" -B ops/benchmark_sqlite_3db.py --backup-root "$SRC" --merged-dir "$FROZEN" \
  --rounds 6 --report "$BATCH/性能.json"
"$PY" -B -m unittest discover -s tests -t . -p 'test_sqlite_3db*.py' -v
bash ops/check.sh
printf '%s\n' "$BATCH"
~~~

如有改动前的业务报告，在上面的业务对照命令中增加 `--baseline-report "$BASELINE"`。该文件需要同一套旧库、同一时刻和相同检查项目。报告会再次比较已归档的原业务摘要，避免两侧同时改了代码而漏检。只读对照用最近的历史事件时间，不以当天时间判定租约。新快照若缺少基准程序使用的有效样本，先检查样本选择条件，禁止给源库补数据。所有报告、待核清单和工作目录按敏感数据管理。

## 如何判读

- 迁移器在暂存库导入后执行 ANALYZE，并检查统计信息。原输入、已验收批次和图谱不做原地优化。独立核查比较类型、字段值、重复行、旧游标、序列、图谱、完整性与外键。奖励视图没有真实样本时，还需依靠合成的非空测试。
- 业务核对检查排行榜、活动、展示人数、积分、同题分页与旧游标、平台、访问统计和图谱。启用 `--with-runtime` 后会初始化新的临时工作副本，再次比较研究桌与展示路径。其余共享查询仍复用冻结库。检查报告的 differences、runtime.differences 和可选的 baseline.differences。
- 历史关联按原身份和证据比较。保留原来无匹配的记录，禁止猜测路线、合并不同桌的令牌、自动补发积分或删除找不到当前租约的历史积分。检查 workspace.json 的未绑定项目。旧租约无法验证当前命题时不得以原令牌提交。
- 性能脚本比较原分库和指定三库。14 类 SQL 分别记录每轮耗时及计划，六进程定速与不限速写入使用 WAL、NORMAL、外键及临时副本，逐轮检查相关业务末态。用于比较数据库布局。含排队、版本检查和小时积分的续租应另外调用真实 Lifecycle.display 方法在 WAL、FULL 下计时。两组吞吐不能直接换算成 HTTP 容量。
- 失败时保留现场，查明差异再创建新批次。不要清理源日志，不得用冻结快照覆盖发生过写入的工作集。离线拆回没有覆盖切流后的增量。

## 本地适配和边界

`Desk.from_three_db(directory, gaps, secret, slug=desk)` 只打开已配对的工作副本。桌号来自可信调用方。按桌隔离读取、写入、编号、奖励、恢复凭据与原分页游标。适配器只接受已审核的内部 SQL 模式，不能用作任意 SQL 的安全沙箱。不得把用户输入拼成 SQL。旧 Desk 与 PlatformStore 入口在识别到三库目录时拒绝初始化。该检查不能代替目录隔离。

控制面使用 `deploy.web.control_plane.three_db.callback_reader(directory)` 作为上下文管理器，读取同批次的作业与提交，交由已验证的本地回调路径复核身份后写入。禁止在旧 PlatformStore 启动流程中自动建表、重建索引或重放任务。跨桌搬迁和旧初始化路径拒绝执行。关题、重开、在途续租截止点和按原事件号恢复见[操作说明](sqlite-3db-lifecycle.md)。

部署入口已接入三库读写，按[第一阶段手册](phase1-maintenance.md)显式放行。上面的本地预览服务仍只接受读取。正式切换前须核实原访客密钥、题库、外部附件、在途作业、有效找回挑战及未绑定数据，联调认证、支付、归档和回调，适配独立导出与定时任务，用同规格磁盘测试锁等待和超时，并完成增量回退演练。
