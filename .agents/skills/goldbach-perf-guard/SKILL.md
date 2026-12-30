---
name: goldbach-perf-guard
description: >-
  Diagnose, monitor, and protect Goldbach frontend and backend API functionality and latency
  across goldbach-frontend and goldbach-web. Use after large batches of PRs, before or after
  staging/production releases, whenever pages or endpoints feel slow, or when reviewing and
  making minimal, regression-safe changes to frontend routes, control plane, desk, or database paths.
---

# Goldbach 前后端性能体检、排障与最小化变更护栏

用于在大量 PR 合入前后、预发/生产发布验收、或线上出现卡顿时，快速完成「功能 + 延迟检测 → 根因定位 → 最小化安全修复与回归保护」。本 Skill 内置脚本全部基于 Python 3 标准库（零第三方依赖），可在 Linux / macOS / Windows 任意维护者环境直接运行。

---

## 1. 快速体检（先跑这两条只读脚本）

> 下方路径均相对于本 `SKILL.md` 所在目录（执行时以当前 Skill 目录为准）。

### A. 外部端到端功能、缓存与延迟探针（无需任何凭据）

```bash
python3 scripts/probe_endpoints.py --env prod
python3 scripts/probe_endpoints.py --env staging
# 或指定自定义基址 / 告警阈值：
python3 scripts/probe_endpoints.py --base https://www.goldbach.tech --warn-ms 2000
```

覆盖检查项：
- **基础健康**：`/health` 的 `status=ok`、`site_revision`、`writes_enabled`、`core_database`。
- **前端入口**：`/`、`/problems/legendre/` 响应速度与体量（核验 `X-Goldbach-Frontend-Gate` 生效，页面壳 `< 30 KB`，未回退 145 KB 旧 SSR）。
- **核心读接口与缓存契约**：`/api/v1/desks`、`/api/records?view=summary`、`/api/v1/submissions?limit=10`、`/api/v1/projects/liuxiv?lang=zh&view=board`（均校验 `ETag` 与 `If-None-Match` → `304`）、`/api/overview`、`/api/task-page`、`/api/task`、`/api/frontend/site`、`/api/rankings`、`/api/frontend/my-proofs?handle=...&limit=36`（对齐前端真实 `PAGE_SIZE=36`，冷/热两次耗时）。
- **404 隔离与鉴权写接口防崩溃**：探测 `/api/v1/tasks/nonexistent-perf-guard-probe`（核验干净 `404` 负缓存快路径），以及无凭证探测 `/api/v1/tasks`、`/api/v1/console/session`、`/api/desk/status`、`/api/desk/display-renew`、`/api/v1/ci-v4/archived`，确保返回干净 `401/403`（零 `500/503`）。

> 排查真实浏览器渲染、页面切换或 `goldbach.tech/admin` 看板面板时，配合浏览器 DevTools 检查 Network 瀑布流与 Console 零报错；前端仓库单仓开发可同时对照 `goldbach-frontend/.agents/skills/goldbach-frontend-perf/SKILL.md`。

### B. 内部全链路延迟与数据库红灯体检（可选只读数据网关）

```bash
python3 scripts/perf_triage.py
# 指定 Nginx 分析窗口（默认 1 小时）
python3 scripts/perf_triage.py --hours 2
```

- **凭据自动发现**（与 `goldbach-data-query` 兼容，零硬编码路径）：优先读取环境变量 `GOLDBACH_DQ_URL` / `GOLDBACH_DQ_TOKEN`，其次读取 `~/.config/goldbach-data-query/client.env` 或 `/etc/goldbach-data-query/client.env`。
- **无网关凭据时自动降级**：若维护者本机未配置数据网关 Token，脚本不会报错崩溃，而是自动执行公网 `/health` 检查并提示如何配置只读网关或使用无需凭据的 `scripts/probe_endpoints.py`。
- **已配置网关时一次输出并自动标红（按 Batch 7 + PG 索引基线校准）**：11 个路由组均值 / `>1s` / `>10s` / `5xx` / `429`、`BoardCache` 占空比（阈值 `35%`）、PG 连接池与 `sqlite_errors`、基于 `current_schema()` 的活跃核心表扫描统计与 5 个热路径索引 `indisvalid` / 命中数校验、Nginx 近窗口 Top 慢接口。

---

## 2. 大量 PR 后快速排障工作流

发现任何告警或体感变慢时，按 4 步收敛（勿盲目猜因）：

1. **先定边界（2 分钟）**：运行 [scripts/perf_triage.py](./scripts/perf_triage.py) + [scripts/probe_endpoints.py](./scripts/probe_endpoints.py)。区分是**全站变慢**（GIL / `BoardCache` 风暴 / 全局写锁 / 整点备份竞争）还是**单路由变慢**（N+1 SQL / 缺索引 / 缓存键误绑 `_write_epoch` / 上游超时）。
2. **查变更差分（2 分钟）**：对照最近合入的提交 `git log --oneline <good_sha>..HEAD`，重点筛查是否触碰 `store.py`、`board.py`、`share.py`、`my_proofs.py`、`router.py`、`_task_reads.py`、`three_db_lifecycle.py`、`handler_get.py`、`handler_post.py` 或 `nginx-entry.inc`。
3. **按症寻方**：查阅 [故障症状→根因→最小修复速查表](./references/triage-playbook.md) 定位具体瓶颈。
4. **回滚优先于线上硬扛**：若出现 `5xx` 持续增长、`sqlite_errors > 0` 或核心接口 `>10s` 堆积，优先执行受控回滚（双槽 `goldbach-prod-slot.sh rollback` 或 GitHub `git revert` PR），稳住线上再修。

---

## 3. 保护前端/接口与「最小化修改」硬准则

做任何功能开发或性能优化前，必须先对照 [前后端性能不变量与 PR Review 红线](./references/perf-invariants.md)，核心原则：

1. **严守只读无锁边界**：`GET`/`HEAD` 读路径与只读鉴权必须走 `_read_core(short=True)` / `authenticate_token_read_only()`，绝不碰 `PlatformStore._lock` 或在读路径里写库。
2. **禁止在热路径引入 N+1、相关子查询或全表扫**：严禁 `for desk in desks:` 循环开 `desk.transaction()`；聚合/证书/归因必须单查询批量化；PG 查询不得对大表无索引过滤、不得在任务排行里对 `verified_proofs` 做每行相关子查询。
3. **保护缓存、域级 Epoch 与反惊群机制**：常规写显式传 `catalogue=False, points=False`；公开缓存绑定最小域 Epoch（`_catalogue_epoch` / `_project_epoch` / `_points_epoch`），禁绑全局 `_write_epoch`；404 与 200 缓存物理隔离；心跳仅软失效 `rankings`；不为拒绝/取消/次级桌拉起 `trigger_refresh=True`。
4. **保护 `activity.sqlite3` 短写锁**：写事务只做 `INSERT/UPDATE/DELETE`，汇总读移到提交后走 `activity_reader()`，写锁经 `db_write_lock`。
5. **保护前端入口与零回源膨胀**：保持 `X-Goldbach-Frontend-Gate: 1` 快路径与防伪造清空头；前端视图默认分页（`<=36`）、懒挂载详情弹窗、并行无依赖请求、复用数字 `<Pager>`。
6. **最小化修改 & 独立回滚粒度**：
   - 一个 PR 只解决一类独立问题，不混入无关重构。
   - 全部业务代码走 `功能分支 → PR → dev → 预发探针验收 → dev→main`，绝不在服务器原地热补丁。
   - 提交前记录基线 SHA、合并 SHA 与一键 `git revert` 回滚命令。

---

## 4. 合并前最小必跑验证清单

- **`goldbach-web` 本地必跑**（在 `goldbach-web` 仓库根目录，支持 `uv run` 或本机已装依赖的 `python3`）：
  ```bash
  PUBLIC_ORIGIN=https://www.goldbach.tech uv run --with-requirements requirements.txt python3 -B -m compileall -q deploy ops tools
  PUBLIC_ORIGIN=https://www.goldbach.tech uv run --with-requirements requirements.txt python3 -B tools/build_assets.py --check
  PUBLIC_ORIGIN=https://www.goldbach.tech uv run --with-requirements requirements.txt python3 -B -m unittest \
    tests.operations.test_repository_layout \
    tests.control_plane.test_batch2_perf \
    tests.control_plane.test_batch3_perf \
    tests.control_plane.test_batch4_p0a_auth_points \
    tests.control_plane.test_batch4_p0d_ci_desk_status \
    tests.control_plane.test_batch4_p1_activity_upload \
    tests.control_plane.test_batch5_myproofs_submissions_cache \
    tests.control_plane.test_batch5_desk_status_projects_cache \
    tests.control_plane.test_batch7_task_reads_perf \
    tests.control_plane.test_queue_read_perf \
    tests.control_plane.test_pending_reads \
    tests.legacy.test_share_card \
    tests.research.test_batch4_p0b_socket_boardcache \
    tests.research.test_batch7_boardcache_perf \
    tests.research.test_rankings_refresh \
    tests.research.test_desk_status_log_cache \
    tests.research.test_board_latest \
    tests.site.test_batch4_p0c_share_records
  ```
  *(改了哪个域就补跑对应测试；切勿在 `test_*.py` 之间互相 import，避免触犯 `test_repository_layout`。)*
- **`goldbach-frontend` 本地必跑**：`npm ci && npm run check`（改动 `deploy/production/**` 时同步运行 `python3 -m unittest discover -s deploy/production -p 'test_*.py'`）。
- **预发/生产上线后必跑**：`python3 scripts/probe_endpoints.py --env staging|prod` + `python3 scripts/perf_triage.py`，确认 5xx=0、目标接口延迟达标、5 个 PG 热路径索引有效。

---

## 延伸参考

- [前后端性能不变量与 PR Review 红线](./references/perf-invariants.md)
- [故障症状 → 根因 → 最小修复与回滚速查表](./references/triage-playbook.md)
