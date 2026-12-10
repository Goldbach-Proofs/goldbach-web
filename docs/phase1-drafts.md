# 第一阶段 · 缺失父任务的草稿如何保留

迁移器遇到外键错误仍会停止。先从同批备份或权威任务历史找回真实的 jobs 记录。没有可靠父任务时，可以把草稿全部原样封存在独立私有归档，只在全新副本中分离这些记录。原始快照、现用库、归档和后续工作库分别保管。

## 本次预发的处置依据

12 月 8 日的 neg-moments 有 7 条草稿缺失父任务。22 条草稿中另有 15 条父任务存在。7 条异常草稿含 11 份声明、7 个不同的题目 ID，声明摘要全部匹配，在当时 tasks 表中未发现相同 ID 或声明。部分 ID 对应多个版本，必须逐条保留。4 条草稿有 8 条 CI 事件，事件类型为 running 和 completed。仅有完成事件不足以证明通过、拒绝、获准发布或可以重新投递。

**不自动重放、不补造 jobs、不把 completed 当作审核通过、不按题目 ID 合并。** 归档保留全部草稿字段、原始 JSON 文本、源行号和相关 CI 事件，事件也保留在可迁移副本中。有效记录与归档的并集必须逐值等于原始草稿全集。迁移后的正常业务查询不展示归档草稿。另有在途任务需要单独核对，不能据此重新发起 7 次校验。

## 离线复核和隔离

从已停写、无 WAL 且含完整附件及内容快照的私有备份开始。以下路径是示例。目录中不能有链接。原始备份用只读挂载，输出父目录须独立且有足够空间再复制一份完整快照。命令从匹配版本的仓库根目录执行。

~~~bash
set -eu
umask 077
ORIGINAL=/mnt/goldbach-backups/frozen-snapshot
RUN=$(mktemp -d /mnt/goldbach-migration/review-XXXXXXXX)
BATCH="$RUN/preserved"
python3 -B ops/phase1_drafts.py plan --backup-root "$ORIGINAL" > "$RUN/plan.json"
cat "$RUN/plan.json"
~~~

核对桌号、草稿数、声明数、已发布匹配数及事件数。仅在确认本批每项异常均允许单独保留后，将这次复核的 plan_sha256 传入下一步。不要复用上次摘要，也不要把 plan 和 isolate 串成无人复核的自动放行。计划绑定整个源目录的文件摘要。若父任务已找到、存在其他外键错误、声明摘要不符或内容发生变化，停止操作并重新核查。

~~~bash
read -r -p '输入本批已复核的 plan_sha256：' PLAN
python3 -B ops/phase1_drafts.py isolate --backup-root "$ORIGINAL" \
  --output "$BATCH" --plan-sha256 "$PLAN" > "$RUN/isolation.json"
SNAP="$BATCH/backup"
MERGED="$RUN/merged"
python3 -B ops/migrate_sqlite_3db.py --backup-root "$SNAP" --output "$MERGED"
python3 -B ops/phase1_drafts.py verify --backup-root "$ORIGINAL" \
  --output "$BATCH" --plan-sha256 "$PLAN" --core "$MERGED/goldbach.sqlite3" > "$RUN/accounting.json"
cat "$RUN/accounting.json"
~~~

先写入并校验只读归档，再从临时副本中移出匹配的行。所有其他文件须与原始快照逐文件匹配，平台其余表和序列逐值比较，完整性和外键均须通过。失败不发布批次。verify 会重新计算原始归档并核对成品中的草稿、jobs 和 CI 事件，结果须有 verified=true 及 core_verified=true。**随后继续执行[完整逐值对账、历史审计和业务验证](phase1-maintenance.md)**，以这里的 SNAP 和 MERGED 为输入。此工具不会启动网站、执行恢复或授予写入。

## 保管与找回

- 将原始停写快照、整个 preserved 批次、复核报告、计划及归档摘要按同一批次保管，做受限、加密的异机备份并验证可恢复性。归档文件 orphaned-drafts.json 的权限为 0400，内容含用户提交和身份信息，不能发给第三方、提交 Git、暴露给站点或写入日志。
- 三库整组备份、反向拆库都不会自动携带外部归档。反向回退也要配对保留原始快照和独立归档。未发生新写入的演练中可把上述 --core 改为拆回目录的 state/control-plane/platform.sqlite3 再验证。发生新写入后要先按新增记录对账，原检查会拒绝不同的全集。
- 找到真实任务记录时，先在新副本核对原 job_id、作者、研究桌、提交时间、声明和导入内容、CI 结果及已发布任务。对同一 ID 的每个版本分别查证。恢复前处理与现存任务和回调的冲突，随后以事务写入确认的父任务和对应草稿，重新做外键、逐值和业务验证。不得直接回填孤立记录。缺证据时保留归档，不授予发布状态。
