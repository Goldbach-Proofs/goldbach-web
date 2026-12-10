# 三库停写备份、题库发布与故障恢复

本文用于已经首次开放过读写的站点。首次迁移按[维护手册](phase1-maintenance.md)操作。所有命令在与活动槽一致的发布包根目录执行。只有站点控制命令使用 sudo。文件操作使用 Web 服务账号及其 Python 环境，避免产生站点无法读取的文件。

## 先关站并确认现场

1. 暂停自动发布、旧槽、定时器和其他写端，保留维护期间待重放的外部回调。记录活动代码、镜像、槽位、配置、题库版本及外部队列位置。停写确认范围见维护手册第 3 节。
2. 运行下列命令。要求 hold 成功，且 status 返回 maintenance 和 writes_enabled=false。hold 会先撤销授权，再等待站点退出写入，最后把两份工作库各自的 WAL 合并到主文件并一起登记摘要。它不会修改迁移输入、历史快照或原有老库。
3. 超时、断电或放行命令失败时，实际状态可能不明。立即核对 status、活动槽、容器、独立写端和日志。宿主机尝试按本次操作号撤销失败的授权，不会代替人工确认。确认旧进程退出后可以重试 hold。若摘要或文件身份不符，冻结现场，保留所有旁文件，转到整组恢复。不得通过改 JSON、复制某一个库、删除 WAL 或重新导入初始快照修复。

~~~bash
sudo python3 -B ops/phase1_site.py hold
sudo python3 -B ops/phase1_site.py status
~~~

## 制作恢复点

下面使用 Bash。将 STATE 改成当前活动容器 /state 对应的宿主机绝对路径。SAFE 为仓库、其他恢复点和 STATE 之外已存在的私有目录，预留多份完整数据空间。演练环境请同步改用 local 或 staging，禁止混用不同环境的恢复点。

~~~bash
set -euo pipefail
umask 077
STATE=/var/lib/goldbach-web
SAFE=/mnt/goldbach-backups
RUN=$(mktemp -d "$SAFE/phase1-XXXXXXXX")
REC=(python3 -B ops/phase1_recovery.py)
ENV_ARGS=(--environment production)
SITE=("${ENV_ARGS[@]}" --state-dir "$STATE")
"${REC[@]}" backup "${SITE[@]}" --output "$RUN/backup" > "$RUN/receipt.json"
SHA=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["manifest_sha256"])' "$RUN/receipt.json")
SNAP=("${ENV_ARGS[@]}" --backup "$RUN/backup" --manifest-sha256 "$SHA")
"${REC[@]}" verify "${SNAP[@]}"
~~~

把 receipt.json 及恢复点标识独立保存在可信位置。异机验收从独立记录取 SHA，禁止依据待验的 manifest.json 重新算一个作为凭据。备份含真实业务数据、原访客密钥及附件，应限制访问并加密保存。备份覆盖当前绑定、审批凭据、工作库、图谱、题库、工作集元数据、证明目录、提交目录和存在的 verified-imports.json。清单记录文件摘要和审计、回调、提交、跨库待办的计数或序号。只备当前生效批次，原始老库和各历史批次仍需独立保存。另行备份发布包、配置、外部凭据、上游事件和日志。

## 在独立目录恢复

~~~bash
"${REC[@]}" restore "${SNAP[@]}" --output "$RUN/restored-state"
~~~

恢复命令校验清单、目录、文件摘要、恢复点、两库身份、附件、题库加载和数据库检查。输出是可独立挂载的状态目录，重新登记新文件身份并保持维护。它不会替换现有挂载、修改路由或自动开放。输出目录必须全新。

- 在断网隔离环境按相同版本恢复，核对关键记录、点击、身份、租约、提交、回调和待办。先核实恢复点之后有无新写入，再对账并补齐差额。检查原生产附件、配置与外部凭据的匹配情况。生产验收不能降级为 local。
- 确认恢复结果后，停掉所有挂载旧状态的服务，按发布流程把新目录挂到 /state，保留原状态和原卷。不要将目录逐文件复制回现有工作集。复核活动槽、版本及维护状态后，按下方命令放行。
- 早期演练若只有旧版停写标记而缺少整组摘要，本版拒绝直接放行。纯测试副本可从已验证快照在新目录重做。若已发生真实写入，保留原现场，先在原版本隔离核账，不能猜测两个文件属于同一恢复点。

## 预览、发布和撤回新题库

按[题库说明](phase1-catalogue.md)准备完整版本目录。通过验证后只追加新内容，保留现有任务、历史写入和租约。先完成上面的停写备份。下列操作不会直接跟随 current，传入独立且固定的版本目录。

~~~bash
CAT=/mnt/goldbach-content/verified-release
"${REC[@]}" plan-catalogue "${SITE[@]}" --catalogue "$CAT" > "$RUN/plan.json"
cat "$RUN/plan.json"
~~~

人工核对新旧版本、增量、题目归属与图谱，确认后执行。若输入或当前批次发生变化，必须重新预览。

~~~bash
PLAN=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_sha256"])' "$RUN/plan.json")
"${REC[@]}" publish-catalogue "${SITE[@]}" --catalogue "$CAT" --plan-sha256 "$PLAN"
~~~

预览结束清除候选副本。真正发布在新副本执行同样的校验，再原子切换当前绑定。发布及[管理工具写入](sqlite-3db-admin.md)后仍处于维护。若需撤销最后一步，在未产生后续写入且前一批次仍完整时执行下列命令。撤销会丢弃本次候选中的修改，原批次和候选文件均保留。恢复出的独立目录不包含更早的批次链。

~~~bash
"${REC[@]}" revert "${SITE[@]}"
~~~

## 必须退回旧版多库时

~~~bash
"${REC[@]}" reverse "${SNAP[@]}" --output "$RUN/legacy"
cat "$RUN/legacy/reverse-report.json"
~~~

- 使用最新成功停写的整组备份。按研究桌拆出旧库布局，保留恢复点内已提交的业务写入，核对字段及类型、各桌游标、续号、奖励视图、外键和完整性。13 桌会拆出 17 个核心来源，15 桌会拆出 19 个核心来源，另有 3 个活动来源和 1 个图谱。出现不能无损表示的序列、未投影记录、未处理跨库消息或在途关题时拒绝发布。不要删除这些记录强行导出。
- 这是离线业务数据导出。原始历史空壳文件仍在原备份，三库特有的幂等回执、队列和任务围栏留在整组备份。无持续增量复制，也不自动重放上游事件。本版支持对 tfc、planar-jacobian 和原 13 桌重新合库。其他新增桌即使拆出成功，也必须先适配正向迁移工具。请用拟回退的旧版本在隔离环境核对新增桌、数据结构和配套题库，禁止删桌绕过检查。
- 按当前工作库重建旧版业务表。若工作库有 mirrored_cdn_logos，空表和记录均回到 contributor-links.sqlite3。即使某桌最初未初始化 verdicts，拆回时也会创建完整判决表并保留迁移后的新增判决。旧库文件与索引布局可能不同，原件仍以停写备份为准。
- 若迁移时曾将缺少父任务的草稿单独归档，务必同时保留原始备份、私有归档和核验记录。三库整组备份及反向导出均不含这批独立归档。找回真实父任务并核对后再独立恢复，禁止把孤立草稿直接写回旧库。
- 核对报告的 jobs_to_reconcile、submissions_to_reconcile、各类在途任务、外部提交、支付和回调，避免重复执行。即使计数为零也应核对恢复点以后的事件。用隔离副本和目标代码验收通过后再另行安排停机切换。仅翻转蓝绿槽无法恢复数据。

## 确认后恢复当前三库读写

~~~bash
sudo python3 -B ops/phase1_site.py open --confirm-writers-stopped
sudo python3 -B ops/phase1_site.py status
~~~

预期为 three-db-readwrite 和 writes_enabled=true。核对首页、各桌目录与直达页、题目顺序、领取、图谱、历史分数及回调，再逐项恢复已适配的独立作业。旧写端保持停用。若授权结果不明，回到第一节。
