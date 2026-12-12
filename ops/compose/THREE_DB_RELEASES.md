# 普通发版与手动维护

预发随 `dev`、生产随通过检查的 `main` 自动发布。已迁移并开放读写的站点在普通发版期间继续展示业务首页，沿用现有三库和当前人工授权。两个环境使用各自的状态目录。

## 手动开启和关闭维护页

在对应主机上，从已审核的发布包根目录执行。生产命令如下，预发将 `production` 改为 `staging`。

```bash
# 开启维护页，停止接受业务写入，等待已接收的请求和后台写端排空
sudo python3 -B ops/phase1_site.py --environment production hold

# 查看活动版本和读写模式
sudo python3 -B ops/phase1_site.py --environment production status

# 确认其它写端已停止后，关闭维护页并恢复当前批次读写
sudo python3 -B ops/phase1_site.py --environment production open --confirm-writers-stopped
```

`hold` 的作用范围是整个环境，跨提交、换槽和重启持续生效。开启后首页显示“服务器维护中”，业务写入返回 503。`open` 在复核绑定和当前批次后恢复浏览和写入。已绑定的批次直接使用上面的命令。首次导入需要按[迁移手册](../../docs/phase1-maintenance.md)提供快照和迁移结果。操作助手在发布锁内核实活动容器，预发沿用现有 Basic 认证。

全新环境还没有活动槽时，可先用 Web 服务账号从已审核的发布包执行下列命令，在持久状态目录中显式开启维护。随后候选探针即可验收人工维护页。

```bash
python3 -B ops/phase1_gate.py hold --environment production \
  --state-dir "${SITE_STATE:?当前站点的持久状态目录}" --site-sha "${RELEASE_SHA:?已核准的完整提交号}"
```

## 普通发版的请求如何交接

1. 发布器在另一槽启动新代码。旧槽继续响应正常页面和写请求。候选槽检查现有绑定、文件身份、SQLite 完整性与外键、题库和附件。在候选槽自己的私有临时目录内通过 SQLite 在线备份复制两份业务库，复制固定图谱和题库，加载研究桌、渲染首页，并检查候选加载过程中三库的表结构和数据均未被写入。临时副本只用于本次检查，结束即清理。
2. 发布器从候选套接字检查健康和首页样式。兼容的候选报告 `three-db-standby`，尚未启动业务写端。检查完成后发布器原子切换活动套接字。已经开始处理的请求由原写端完成。退役槽在排空期间可把尚未分派的连接交给活动套接字。新运行器还会识别切槽前就已排队的连接。每个连接只转交一次，已开始业务处理的请求不会重放。
3. 新活动槽以实际套接字身份和独占写锁使用原来的可写库，图谱继续只读。活动健康响应为 `three-db-readwrite`、`maintenance=false`、`writes_enabled=true`。自动发版沿用已批准的批次，数据库管理命令由运维人员执行。

切槽后，已预检的新槽可在等待写锁和启动应用期间提供中文首页、看板、常见任务分页等匿名 GET 和 HEAD 快照。响应带有 `X-Goldbach-Mode: three-db-handoff` 和 `Cache-Control: no-store`。快照从预检完成起最多保留 180 秒，统计数字可能滞后。每批读取都重新核对活动槽、授权、维护开关和公开研究桌及任务范围。复核失败返回 503。预发仍需要认证。

写端接管后立即处理健康检查和写请求，同时在后台构建主看板。预热期间只有已批准的看板概览、任务列表、任务分页和目录查询继续使用快照，沿用原有的有效期和公开范围复核。预热耗时单独记录为 `board_warmup`，不计入写端接管耗时。预热失败或快照过期后由正常业务接口处理。

活动槽的 `/health` 最多允许 4 个请求等待写端就绪，每个最多等待 120 秒。CI v4 的 events 和 archived 回调单独保留 8 个等待名额，最多等待 25 秒。其他未命中快照的请求共用 24 个名额，最多等待 2 秒。超额或超时返回 503 和 `Retry-After`。回调在业务处理前不会确认成功，等待队列不持久化。

排查时在两槽的容器日志中按 `writer_handoff` 筛选，查看 `ok` 和 `elapsed_ms`。旧槽看 `requests_drain` 和 `background_stop`，新槽看 `writer_lock_wait`、`writer_validation` 和 `application_start`。新槽的 `promotion` 是交接总耗时，已包含上述等待和启动过程。旧版容器首次退役时可能没有分段日志。

`ops/compose/three-db-release.json` 声明代码兼容的数据代际。普通版本使用 `{"action":"reuse","data_epoch":1}`。已有的 v2 读写授权缺少 `data_epoch` 时按第 1 代处理。真正要迁库的版本声明 `"action":"migration"`，不兼容的格式递增代际。请在安排好的窗口**先手动开启维护**，再发布、迁移、验证并手动关闭维护。候选版本发现迁库声明、代际不匹配、数据校验或渲染失败时，私有健康检查返回 503，原活动槽继续服务。活动进程本身遭遇数据损坏或启动失败时，业务请求返回 503，健康模式为 `unavailable`，可用 `hold` 显示人工维护页。

普通发版沿用现有 CI 与双槽发布器。使用本版 `ops/compose/socket_server.py` 构建运行镜像以覆盖已排队的连接。部署中的旧进程使用其原有请求处理逻辑，运行旧版首次切到本版时，极少数已抵达旧槽的请求可能按旧规则响应。预发和生产的 Compose 中已有相应挂载。预检需要候选槽卷能容纳一份业务库、图谱和题库副本。若进程被强制终止，可在对应槽完全停止后清理它残留的私有 `.phase1-preview-*` 临时目录。逐库在线副本用于预检，业务恢复使用单独制作的[整组停写备份](../../docs/phase1-recovery.md)。

## 曾安装旧版自动放行钩子的主机

首次采用本版前，先查看原发布单元是否装过 `30-staging-handoff.conf` 或 `30-production-handoff.conf`。旧钩子会在代码部署后执行 `hold/open`，应在该单元空闲时撤下对应的 drop-in，再恢复原发布定时器原有状态。普通 CI 发布器继续使用。保留现有策略、恢复点、凭据和日志。

```bash
# 预发示例。生产对应 goldbach-prod-release.service 和 30-production-handoff.conf
UNIT=goldbach-compose-update.service
sudo systemctl show "$UNIT" -p DropInPaths -p ActiveState
sudo ls -ld /var/lib/goldbach-compose/staging-handoff-pending.json
```

上述记录路径不存在表示旧钩子没有留下待确认操作。生产的记录路径是 `/opt/goldbach-web-compose/production-handoff-pending.json`。若存在，先用已安装的旧版清理入口核对本次操作号和实际写入状态，保存结果后再撤下钩子。不要通过删除待确认记录跳过校验。

以下两条命令只用于已安装旧预发钩子的主机，在发布单元空闲、原定时器已临时暂停时执行。生产如曾安装，替换为对应的生产单元和文件名。备份文件名带时间戳，systemd 只加载以 `.conf` 结尾的文件。

```bash
DROP=/etc/systemd/system/goldbach-compose-update.service.d/30-staging-handoff.conf
sudo mv --no-clobber -- "$DROP" "$DROP.retired-$(date -u +%Y%m%dT%H%M%SZ)"
sudo systemctl daemon-reload
```

## 验收与回退

发布后检查活动槽的 `/health`、真实首页和任务接口。手动维护开启时应持续显示维护页，直到人工关闭。整组恢复会保留备份时的手动停写状态。旧版已停写的历史 v2 批次仍按原停写状态处理。回滚代码前检查数据代际兼容性。如需修复数据，先停写，保留最新工作库、附件和 WAL，按[整组恢复流程](../../docs/phase1-recovery.md)在独立目录验收。
