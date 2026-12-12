# 在 staging 演练核心库停机切换

只迁移 `goldbach.sqlite3`。活动库和图谱库继续使用 SQLite。下面命令按段执行，任一步出错就先检查当前绑定和维护状态。正式入口为 `ops/switch_core_database.py`，预发全程使用 `--environment staging`。

## 1. 在开维护页前准备好

通过 PR 合入 dev 发布。在预发主机的 root Bash 中运行下列命令，将活动版本与 dev 发布 SHA 核对。先准备两个验收专用题号、已认证账号及匹配题目的证明、可用备份空间。全程保持这个终端。测试账号在两轮分别使用干净的题库工作区。

```bash
set -o pipefail
base=/var/lib/goldbach-compose
slot=$(basename "$(dirname "$(readlink -f "$base/active.sock")")")
web="goldbach-$slot-web-1"
mountsrc() {
  docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$1\"}}{{.Source}}{{end}}{{end}}" "$web"
}
app=$(mountsrc /app)
state=$(mountsrc /state)
cred=$(mountsrc /credentials)
sha=${app##*/}
image=$(docker inspect -f '{{.Image}}' "$web")
runas=$(docker inspect -f '{{.Config.User}}' "$web")
site() { python3 -B "$app/ops/phase1_site.py" --environment staging "$@"; }
health() {
  { printf 'Authorization: Basic '; printf %s "$(cat "$cred/staging-basic")" | base64 -w0; printf '\n'; } |
    curl -fsS -H @- https://staging.goldbach.tech/health
}
site status
health
```

确认 `environment=staging`、`site_revision=$sha`、`core_database=sqlite`，当前允许写入。若 `core_database` 字段缺失、版本不匹配或帮助里仍只列 staging/local，先等待新版本部署。请勿将旧 release 目录替换为候选文件。

操作容器使用活动镜像及版本、相同的工作集和应用凭据。预发利用已挂载的私有数据库套接字。`goldbach-core-owner` 只挂到短时操作容器。校对目标清单后再继续。`run/backup` 用于预发演练，生产应指向独立备份存储。

```bash
pgroot=/srv/goldbach-staging/postgres-core
run=$(mktemp -d "$pgroot/cutover-XXXXXXXX")
install -d -m 700 -o "${runas%:*}" -g "${runas#*:}" "$run/backup"
printf '%s\n' '{"environment":"staging","host":"/credentials/core-pg","port":5432,"dbname":"goldbach_core"}' > "$run/target"
chmod 444 "$run/target"
op() {
  docker run --rm -i --network none --read-only --tmpfs /tmp --user "$runas" \
    -e WEB_ENV=staging -e SITE_SHA="$sha" -e STATE_DIRECTORY=/state \
    -e CREDENTIALS_DIRECTORY=/credentials \
    -v "$app:/app:ro" -v "$state:/state" -v "$cred:/credentials:ro" \
    -v "$pgroot/operator-dsn:/run/secrets/goldbach-core-owner:ro" \
    -v "$run/target:/run/secrets/goldbach-core-target:ro" \
    -v "$run/backup:/backup" -w /app --entrypoint python "$image" -B "$@"
}
op ops/switch_core_database.py --help
op -c 'from ops.postgres_core.workspace import operator_connections
with operator_connections("staging") as (app, owner):
    print(app.info.dbname, app.info.user, owner.info.user)'
```

预期得到 `goldbach_core goldbach_stage_web goldbach_stage_migrator`。这里验证实际应用和迁移连接落在同一个数据库。冻结发布，登记并暂停原先活动的发布、同步及独立写任务，等待在途任务结束。预发需要核对 `goldbach-compose-update`、`goldbach-data`、`goldbach-public-pull`、`goldbach-logo-sync`。示例只暂停已活动的 timer；有运行中的 service 时等待其完成，并核对队列可以重试。若活动槽或镜像发生变化，重新从第 1 步获取参数。

```bash
timers=()
for u in goldbach-compose-update goldbach-data goldbach-public-pull goldbach-logo-sync; do
  if systemctl is-active --quiet "$u.timer"; then
    timers+=("$u.timer")
    systemctl stop "$u.timer"
  fi
  systemctl show "$u.service" -p ActiveState
done
site status
```

## 2. 维护、备份、全量导入

```bash
site hold
health
```

从普通用户首次看到维护页开始计时。确认活动与备用槽均停写、后台无写者，`mode=maintenance`、`writes_enabled=false`。以下函数将备份与验证回执保存在本轮备份目录旁，收到 `verified=true` 才切库。

```bash
backup() {
  local tag="$1" digest
  if [[ -e "$run/$tag.receipt" ]]; then echo "请为重试选择新的备份名" >&2; return 1; fi
  op ops/phase1_recovery.py backup --environment staging --state-dir /state \
    --output "/backup/$tag" > "$run/$tag.receipt" || return 1
  digest=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["manifest_sha256"])' \
    < "$run/$tag.receipt") || return 1
  op ops/phase1_recovery.py verify --environment staging \
    --backup "/backup/$tag" --manifest-sha256 "$digest" | tee "$run/$tag.verified.json"
}
switch_core() {
  op ops/switch_core_database.py --environment staging --state-dir /state --to "$1"
}
backup before-pg
```

```bash
switch_core postgresql
```

应返回 `core=postgresql`、`held=true`。读取当前工作集的 schema，留给第 3 步使用。

```bash
op -c 'from pathlib import Path
import json
from ops import phase1_writer as w
s=Path("/state")
d=w.read_binding(w.writer_path(s,"staging"),"staging")
print(json.loads((w.working_root(s,d)/"work/workspace.json").read_bytes())["postgres_schema"])'
site open --confirm-writers-stopped
health
```

应见 `core_database=postgresql` 和 `writes_enabled=true`。开闸后即可能有用户写入。

### 已绑定 PostgreSQL 的工作区升级提交统计

已有 PostgreSQL 核心库应在启动新版 Web 前完成附加字段迁移；新导入的核心库由导入工具自动补列。先进入维护状态、停止写入并备份，再用前述 `op` 的方式运行**包含本次改动的版本**。第二个参数必须是待升级工作区中 `workspace.json` 旁的 `goldbach.sqlite3`，不能用其他环境的工作区。

```bash
op -c 'import sys
from deploy.web.core_postgres import binding
from ops.postgres_core.transfer import migrate_submission_telemetry
from ops.postgres_core.workspace import operator_connections
binding_info = binding(sys.argv[2])
if not binding_info:
    raise SystemExit("Workspace is not bound to PostgreSQL")
schema, _ = binding_info
with operator_connections(sys.argv[1]) as (_, owner):
    migrate_submission_telemetry(owner, schema)' staging "$core_template_in_container"
```

迁移可以重复执行，不需要给 Web 应用账号授予 DDL 权限。命令成功后再启动新版并核对提交链路。

## 3. 从公网领题、提交、上传并核对入库

在验收机的干净题库工作区执行，`CLI` 为官方 CLI 的绝对路径，`GAP` 为 Goldbach 桌本次题号。`PROOF` 为预先验证过的单文件证明，`ENTRY` 为领题返回的目标文件路径。`MODEL` 和 `HARNESS` 使用真实标识。CLI 的站点地址须为 staging，使用该站账号。执行 SSH 的主机变量应指向本次预发主机。

```bash
export GOLDBACH_SITE=https://staging.goldbach.tech
GOLDBACH_STAGING_AUTH=$(ssh "$STAGE_SSH" 'sudo -n cat /srv/goldbach-staging/credentials/staging-basic') || exit 1
export GOLDBACH_STAGING_AUTH
python3 "$CLI" claim "$GAP" --problem goldbach
cp "$PROOF" "$ENTRY" && git add -- "$ENTRY" && git commit -qm 'staging cutover probe' -- "$ENTRY"
python3 "$CLI" submit --model "$MODEL" --harness "$HARNESS"
```

CLI 在提交后上传证明。用第 2 步的 schema 和 CLI 返回的 `submission_id`，在第 5 节的 psql 中执行以下查询。须得到本题的一行提交和 verify 任务，并核对附件。此刻停止正向计时。保存题号、提交 ID、任务 ID 及摘要。

```sql
\prompt 'postgres_schema: ' ns
\prompt 'CLI submission_id: ' sid
SELECT s.task_id, s.id, j.id, s.bundle_sha256
FROM :"ns".jobs j JOIN :"ns".submissions s ON s.id=j.target_id AND s.desk=j.desk
WHERE j.kind='verify' AND j.payload_json::jsonb->>'desk_submission_id'=:'sid';
```

## 4. 回退并保留刚才的提交

在原宿主机终端执行。公网再次出现维护页时单独开始回退计时，确认所有写者已停。

```bash
site hold
health
backup before-return
```

```bash
switch_core sqlite
```

看到 `core=sqlite`、`held=true` 后，从新绑定的 SQLite 读回 PostgreSQL 期间的记录。输入上一步查到的**平台提交 ID**，核对返回的 job、题号、附件摘要。随后开闸，`/health` 应显示 SQLite 可写。在新的工作区用第二道题重复领题和上传，验证新的 SQLite 写入并记录回退耗时。

```bash
read -r -p '平台提交 ID: ' sub
op -c 'from pathlib import Path
from contextlib import closing
import sqlite3,sys
from ops import phase1_writer as w
s=Path("/state")
d=w.read_binding(w.writer_path(s,"staging"),"staging")
f=w.working_root(s,d)/"work/goldbach.sqlite3"
with closing(sqlite3.connect(f.as_uri()+"?mode=ro",uri=True)) as c:
    rows=c.execute("SELECT s.task_id,s.id,j.id,s.bundle_sha256 FROM submissions s JOIN jobs j ON j.target_id=s.id AND j.desk=s.desk WHERE s.id=? AND j.kind=?", (sys.argv[1],"verify")).fetchall()
    if len(rows)!=1: raise SystemExit("Unexpected submission/job count")
    print(rows[0])' "$sub"
site open --confirm-writers-stopped
health
```

确认恢复后在原终端运行 `if ((${#timers[@]})); then systemctl start "${timers[@]}"; fi`，恢复另行暂停的后台任务并核对回调。验收机执行 `unset GOLDBACH_STAGING_AUTH GOLDBACH_SITE`。保留本轮备份与两次计时。若导入失败且仍绑定完好的旧 SQLite、PG 从未接收写入，可直接 open 原批次。若绑定不明、RDS 不可读或新写入未对账，保持维护。

## 5. staging 数据库登录和密码

从可登录预发机的终端执行。主机上的 PostgreSQL 17 容器仅监听私有 Unix 套接字。下列命令在 SSH 内运行 psql，自行输入应用账号密码。`STAGE_SSH` 设为预发机的 SSH 登录目标。

```bash
ssh -t "$STAGE_SSH" 'sudo -n docker exec -it goldbach-staging-core-postgres psql -X -W -h /var/run/postgresql -p 5432 -U goldbach_stage_web -d goldbach_core'
```

在自己的终端读取当前应用账号连接串，`password=` 后即为密码。容器内 Web 使用 `host=/credentials/core-pg`，psql 在数据库容器内使用 `/var/run/postgresql`。公网 IP 的 5432 没有映射。迁移专用账号凭据由操作容器挂载。

```bash
ssh "$STAGE_SSH" 'sudo -n cat /srv/goldbach-staging/credentials/core-postgres'
```

## 生产与此次预发的差异

生产只在持有活动版本人工维护回执的操作容器内运行。设置 `WEB_ENV=production`、`STATE_DIRECTORY=/state`、活动 `SITE_SHA`。用正常发布的新版在宿主机执行 hold。将 DBA 独立核准的目标清单只读挂至 `/run/secrets/goldbach-core-target`。

```json
{"environment":"production","host":"<RDS 主实例私网 DNS>","port":5432,"dbname":"goldbach_core"}
```

应用和迁移 DSN 均显式填写相同的主端点、端口和数据库名，使用不同角色、`sslmode=verify-full` 和受信任 CA。须给操作容器接入 RDS 私网。本页的 `--network none` 适用于同机 Unix 套接字。正式维护窗口以生产同规模副本和同规格测试 RDS 的完整演练结果为准。
