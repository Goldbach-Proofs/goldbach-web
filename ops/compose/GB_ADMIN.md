# `gb-admin` 本机系统运维 CLI

面向已 SSH 登录宿主机的网站维护者，提供**零应用层鉴权**的底层系统运维与应急控制能力。停写、复核并恢复写入、数据库直连及令牌管理使用一次性运维容器。运维容器使用活动槽的镜像和状态目录，并有单独的 1 GiB 内存额度。业务面操作统一通过本机签发临时 Token 后调用正式 REST API 完成。

## 安装宿主机快捷入口（一次性）

```bash
# 生产宿主机（自动追踪当前活动槽版本，发版无需重装）
sha=$(basename "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app"}}{{.Source}}{{end}}{{end}}' "goldbach-prod-$(basename "$(dirname "$(readlink -f /opt/goldbach-web-compose/active.sock)")")-web-1")")
sudo install -m 0755 "/opt/goldbach-web-compose/releases/$sha/ops/compose/gb-admin" /usr/local/bin/gb-admin
```

未安装时也可直接运行活动发布目录里的 `sudo python3 -B <release>/ops/gb_admin.py ...`。所有非交互命令均支持 `--json`。

## 常用命令速查

### 1. 运行状态、健康与日志
```bash
sudo gb-admin status                      # 活动槽/备槽、SHA、模式、PG schema、队列摘要
sudo gb-admin health                      # 活动槽 /health
sudo gb-admin metrics                     # /api/metrics（PG 连接池、请求计数、限流）
sudo gb-admin timers                      # goldbach-* systemd 定时器状态
sudo gb-admin site logs -n 200            # 当前活动槽最近 200 行日志（加 --slot standby 看备槽）
sudo gb-admin site hold                   # 开启维护页并停写排空
sudo gb-admin site open --confirm-writers-stopped
sudo gb-admin site restart                # 安全重启活动槽
```

### 2. Token 与 Fleet Pass 管理（在线直连 PG，无需停站）
```bash
# 签发 1 天有效的 admin Token（或 super_admin）
sudo gb-admin token issue --handle alice --scopes admin --ttl-days 1 --label "hotfix"

# 列出有效 Token / 按账号过滤
sudo gb-admin token list --active-only
sudo gb-admin token list --handle alice

# 调整权限 / 吊销单个或某人全部 Token
sudo gb-admin token set-scopes tok_xxxx --scopes submit,publish
sudo gb-admin token revoke tok_xxxx
sudo gb-admin token revoke --handle alice --all

# 签发 7 天工作台 Fleet Pass
sudo gb-admin fleet-pass issue --handle alice --days 7
```

> 旧入口 `python -m deploy.web.control_plane.admin` 也已同步支持 PostgreSQL / 三库绑定目录。

### 3. PG / SQLite 底层诊断与直连
```bash
sudo gb-admin db info                     # 核心库引擎、活跃 schema、authority、残留 schema
sudo gb-admin db psql                     # 只读交互式 SQL（无 psql 客户端时自动启内置 Python REPL）
sudo gb-admin db psql --write             # 读写交互式 SQL
sudo gb-admin db sql "SELECT count(*) FROM tasks WHERE status='open'"
sudo gb-admin db sql "UPDATE ..." --write # 显式单事务写入并记审计日志
sudo gb-admin db locks                    # 查看 PG 活跃查询与锁阻塞（加 --all 看含 idle）
sudo gb-admin db kill <pid>               # pg_cancel_backend（加 --terminate 强断连接）
```

## 审计留痕
- 宿主机写命令自动追加记录到 `/var/log/goldbach-local-cli.jsonl`（不记录明文 Token 或数据库密码）。
- Token 签发、改权与吊销同时写入核心库 `audit_log`（`actor_handle='local-cli:<ssh_user>'`）。
