# Goldbach 第一阶段维护与放行手册

**发布影响**　此版本合入 dev 后，预发会自动进入维护。另一次经批准的 dev → main 发布才会影响生产。每个新部署提交首次启动均默认维护。先确定窗口、负责人、暂停外部写入的权限、最晚放行时刻和回退时限，再安排合并。不要在非维护窗口合并到生产。

完成迁移并验收后，按第 5 节一次开放浏览和写入。需要临时预览时才选择只读。首次开放后，后续维护和发布使用第 6 节的恢复命令，始终沿用当前工作库。

## 1　部署前准备

- 在隔离机演练 [离线迁移](sqlite-3db.md) 和 [业务复核](sqlite-3db-local.md)。记录迁移、复核、恢复的实测时间，预留故障处理和回退余量。确认备份可恢复到一套独立的 21 库。
- 提前通知参与者保存证明和任务记录。安排暂停新作业派发，排空在途工作或将回调保存在有持久重试能力的上游。保存 CI、支付和归档的事件号、最后确认位置和未完成队列。维护服务只返回 503，不接收或保存回调。没有可靠重放能力时先解决这一点。
- 预发使用独立的脱敏演练数据。不得将生产备份、账户、密钥、报告或工作副本推送到仓库或复制给预发。核对部署确实由当前发布包中的 ops/runtime.py 提供服务。确认网关不会缓存、重写维护响应或把 503 转交旧槽，检查镜像域名及旁路。
- 将当前槽、运行版本、配置、定时器和后台进程清单保存到受限目录。确认运行环境、临时空间和归档盘权限。命令使用 Bash、Python 3.12 及项目依赖，示例路径按实际映射调整。放行工具使用与网站相同的 UID，状态目录只授权给受信任的维护人员和服务账号。

- 确认使用本版 ops/compose/socket_server.py 构建运行镜像，部署匹配的 Compose 配置，且 /routing/active.sock 为指向当前槽 site.sock 的相对链接。旧镜像即使更新了挂载的站点代码也可能没有写端保护，工具会拒绝放行。生产助手按 /opt/goldbach-web-compose 和 blue/green 双槽设计。宿主机需 Python 3.9 以上、Docker 和 curl。使用其它布局时先适配并测试。

## 2　部署后先确认流量已经进入维护

生产示例在宿主机执行。先根据发布回执独立取得目标提交 EXPECTED_SHA，再核对当前活动套接字。只要未确认新槽生效，就按旧服务仍在写入处理。

~~~bash
set -euo pipefail
umask 077
: "${EXPECTED_SHA:?需提供本次已批准的 40 位发布提交}"
SOCK=/opt/goldbach-web-compose/active.sock
sudo /usr/local/sbin/goldbach-prod-slot.sh status
curl -fsS --unix-socket "$SOCK" http://localhost/health |
  python3 -c 'import sys,json; h=json.load(sys.stdin); assert h["site_revision"]==sys.argv[1] and h["environment"]=="production" and h["status"]=="ok" and h["maintenance"] is True and h["writes_enabled"] is False; print(h)' "$EXPECTED_SHA"
curl -fsS --unix-socket "$SOCK" http://localhost/ | grep '服务器维护中'
curl -sS --unix-socket "$SOCK" -i http://localhost/api/overview
~~~

首页按现有双槽探针约定返回 200 和维护提示。普通业务页、所有写请求和 API 应为 503，含 Retry-After 和 no-store。维护页每 120 秒自动刷新。健康接口的 ok 只说明发布服务及静态资源可用。预发仍需 Basic 认证。检查站外入口和镜像入口显示相同页面，清理曾缓存的业务 HTML，不要用真实订单或回调试写。

## 3　切断旧槽和独立写入

1. 暂停后续发布，避免迁移时换槽。核对旧槽没有流量，等待在途事务排空，停止旧槽的 web 容器和其他旧实例，保留其目录与配置。确认旧 TLS 进程、旧 systemd 实例、直连入口和回调客户端都已停止或隔离。不要停止当前提供维护页的槽。
2. 逐项核对实际存在的 goldbach-prod-release.timer、goldbach-afdian-sync.timer 及 service、goldbach-catalogue.timer、goldbach-data.timer、goldbach-compose-data.service、快照同步、备份调度、积分脚本、管理命令和外部任务。逐个暂停相关任务，检查已运行的 service 是否真的退出。单停 timer 不会终止已在执行的写入。
3. 可用下列只读命令盘点。核对其他宿主机、容器与共享磁盘写端，重复观察旧库及 WAL 大小、摘要和文件句柄。不能用一次空结果代替停写证明。若无法确认全局停写，保留维护页，暂不备份切库。

~~~bash
readlink -f "$SOCK"
docker ps --format '{{.Names}}  {{.Status}}'
systemctl list-timers --all | grep goldbach || true
systemctl list-units --all | grep goldbach || true
sudo lsof +D /var/lib/goldbach-web
~~~

## 4　同一个停写窗口内重新备份、迁移和核账

- 完整封存旧目录、WAL、SHM、历史文件、原 32 字节 ip-count.key、密钥、配置、上传包、归档证明以及配套题库、图谱、依赖覆盖层和证明索引。另存异机副本及 SHA-256 清单。在新目录实际恢复验证。不能使用之前的开发快照替代最终备份。
- 用受审计的备份工具在持续停写的窗口内取得独立 SQLite 一致快照。原库和原始归档保持不动。若有日志，在可丢弃还原副本上用 SQLite backup 接口导出自包含的快照，不得单拷活库主文件或在源库删除日志。独立快照目录应有 state/、state/control-plane/platform.sqlite3 与 content/current/fact-graph.sqlite。CAT 必须指向同批已冻结的实际题库目录，包含 revision、gaps.json、problems.json、history.json、fact-graph.sqlite、openings.json、verified-imports.json、proof-base-revision 和 dependency-overlay.json。持久状态目录中的 control-plane/proofs 与 control-plane/submissions 须保留原文件及目录层级。生产和预发会检查文件内容与清单，只有数据库的本地副本不能直接用于放行。
- 在同版发布包根目录运行。STATE 必须是当前 web 槽挂载的持久状态目录。生产 Compose 容器内为 /state，宿主机路径从实际挂载确认。SNAP 和 DEST 位于仓库与 STATE 之外。不要把旧服务指向新文件。

~~~bash
PY=python3
STATE=/var/lib/goldbach-web
SNAP=/mnt/goldbach-backups/frozen-snapshot
CAT="$SNAP/content/current"
DEST=/mnt/goldbach-migration
mkdir -p "$DEST"
RUN="$(mktemp -d "$DEST/phase1-XXXXXXXX")"
MERGED="$RUN/merged"
"$PY" -B ops/migrate_sqlite_3db.py --backup-root "$SNAP" --output "$MERGED"
INPUT=(--backup-root "$SNAP" --merged-dir "$MERGED")
"$PY" -B ops/verify_sqlite_3db.py "${INPUT[@]}" --report "$RUN/values.json"
"$PY" -B ops/audit_sqlite_3db_history.py "${INPUT[@]}" --report "$RUN/history.json" --review "$RUN/review.json"
"$PY" -B ops/compare_sqlite_3db_results.py "${INPUT[@]}" --with-runtime --report "$RUN/business.json"
~~~

确认 13 桌有 21 个输入，15 桌有 23 个输入。输出均为 3 个库，核心 50 张业务表，存在镜像 Logo 表时为 51 张，活动库由旧版 8 张或新版 10 张业务表组成，图谱 3 张表。目标点击统计两张表需同时存在或同时缺失。按快照实际表数和数据量验收。所有输入和输出库完整性通过，外键违规、丢行、多行、序列差异、图谱差异及业务输出差异均为零。检查全部 13 或 15 桌的归属、原游标、积分、奖励与找回记录。逐条核准未关联的历史记录、缺失路线及在途旧任务，不能靠自动删行、改归属或补分消除告警。未提供原密钥、外部文件版本不符或无法重放回调时保持停写。

如有缺父任务的草稿，按[异常草稿保留方案](phase1-drafts.md)核对原快照、独立归档及合库成品。后续命令的 `SNAP` 和 `CAT` 应指向经复核的新副本和其中的内容目录。未经处置的源库不得放行。

## 5　迁移验收后，一条命令恢复读写

在生产 Compose 宿主机的同版发布目录执行。先完成上面的停写、迁移和人工复核。以下两个变量是宿主机上可由 Web 服务用户读取的独立绝对路径。首次可直接从维护状态开放读写，无需先切只读或重启。

~~~bash
sudo python3 -B ops/phase1_site.py open "$SNAP" "$MERGED" --confirm-writers-stopped
~~~

命令核对活动槽、容器、发布号、维护状态及备用槽停机情况。它以 Web 容器的镜像和用户在断网容器中只读挂载发布包、快照与成品，只允许写入持久状态目录。复跑逐值、历史与业务核对，创建独立工作副本，检查图谱、题库、原访客密钥、历史证明及在途提交，再绑定可写工作集。最后通过实际活动套接字检查健康状态。切换后探针失败会尝试撤回授权，请立即核对状态和日志，保留新工作库。

**成功标志为 `three-db-readwrite`、`writes_enabled=true` 和预期发布号。** 网站读写核心库和活动库，事实图谱保持只读。检查首页、研究桌、历史记录、旧分页和图谱。逐批重放维护窗口中上游留存的回调并按事件号核账。写入后台和请求由同一个活动进程负责。不能重开旧库同步脚本或把旧备份任务当作新库备份。新备份须覆盖当前工作副本、WAL、绑定及审批记录、原密钥、证明、提交与配套题库，异机验证可恢复。

如果只想在首次开放前预览，可将命令中的 `open` 换成 `open-readonly`，之后仍执行上面的首次开放命令。预览副本不会转成写库。已绑定工作库后禁止重新导入、改绑其它批次或倒回旧只读副本。

## 6　再次维护、重启和恢复

以下命令单独按需执行。后续发布前先用 `hold` 等待在途请求和后台退出，再停掉旧槽及独立作业。新提交默认维护，确认切槽且旧槽已停，再执行不带目录的 `open`。同一提交重启后会复查既有授权。

~~~bash
# 查看当前槽、版本和模式
sudo python3 -B ops/phase1_site.py status
# 撤销当前环境放行，等待网站写端排空
sudo python3 -B ops/phase1_site.py hold
# 保留当前模式，仅重启活动槽 Web 容器并检查健康状态
sudo python3 -B ops/phase1_site.py restart
# 恢复已绑定的同一批工作库，保留迁移以来所有写入
sudo python3 -B ops/phase1_site.py open --confirm-writers-stopped
~~~

- `hold` 只管理本站进程，无法停止其它主机、旧服务、定时器或外部回调。超时或报错时继续排查，不得假定已停写。部署后若忘记先撤销旧版本，可在新活动槽执行 `hold` 撤销该环境的原授权，确认退役槽彻底退出后再恢复。
- 工作库位于持久状态目录下 `phase1-环境-首次提交号/批次/work`。保留同目录的 catalogue、approval.json 和状态目录里的 `phase1-环境-origin.json`、`phase1-环境-writer.json`。丢失、损坏或摘要不符时停止操作，从受信备份复核恢复整批数据。禁止手改、删除绑定、清理首次提交号的状态目录，或复制旧的放行文件去覆盖新写入。题库和图谱固定在生效批次。后续新增猜想或题目按[增量发布流程](phase1-recovery.md)先预览再发布。
- 在未产生任何新写入时，经确认可恢复匹配的旧代码、原 21 库、配置与外部文件。初始化、任务恢复及后台同步也可能写入。已经开放或情况不明时先撤销授权、备份最新完整状态，优先就地修复。使用[整组恢复与离线拆回](phase1-recovery.md)保留恢复点内的新业务写入。不能直接回滚到旧槽或用旧快照覆盖。
- 两个业务库分别提交，关题、裁决和活动同步依靠持久待办和幂等回执恢复。确认未完成的操作和回调都已核清。停机超过 180 秒可按规则重新报备，维护时长不自动补记。首次上线前仍需演练外部 OAuth、核验派发、支付、回调重放、恢复和同规格磁盘压力。此阶段未迁移到 PostgreSQL。

## 7　后续运维

- [整组备份、独立恢复、题库发布和回退](phase1-recovery.md)。每次变更前先验证恢复点，使用同版宿主机工具。
- [题库新增规则](phase1-catalogue.md)。预留桌按后台权限切换，主桌不可隐藏。
- [积分、追加证明、封禁与预发导出](sqlite-3db-admin.md)。旧命令不可绕过当前绑定。

## 8　与新版任务列表和限流配置一起验收

- 先确认维护期间普通写入仍返回 503。首次只读预览和读写放行后都要核对主桌、子桌的任务列表。按同一时间、同一页比较 `/api/tasks?view=full` 与 `/api/tasks?view=compact` 的任务 ID、顺序和可领取数量。精简模式不返回完整题面，不能同时指定 `full_statement=1`。
- 旧客户端未指定 view 时沿用 dev 的升级提示。若该页序列化后超过 256 KiB，会收到 `upgrade_required=true` 和空 tasks。出现提示请更新 CLI 或改用精简视图，验收时不能据此判定迁移丢题。
- 核对活动槽加载了同版 Compose、套接字服务和应用。检查 `GOLDBACH_RATE_LIMIT`、`GOLDBACH_RATE_LIMIT_SCALE`、`GOLDBACH_ALLOWED_ORIGINS` 和 `GOLDBACH_MAX_QUEUED` 的实际配置，验收主站和镜像的正常心跳、点击及任务访问。若生产使用外部网关，应单独核对其配置，仓库中的 Nginx 示例不会自动生效。
- 读写开放后在 `/api/metrics` 查看 rate_limit，维护及只读期间不启动完整应用。相同进程执行 hold 后再 open 会沿用限流统计，进程重启后重新计数。429 和排队饱和的 503 均需按 Retry-After 等待，再核对实际服务模式和数据库写入结果。
