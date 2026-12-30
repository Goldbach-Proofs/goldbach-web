# 前后端性能不变量与 PR Review 红线

沉淀自 2026-12-29 至 12-30 全天性能治理（Wave 0 + Batch 1–7：`goldbach-web` PR `#557–#591`、`goldbach-frontend` PR `#195–#198` 及 RDS PG 18.7 5 个热路径在线索引；最终稳态基线 `c0fe77f7`：全站 Web 均耗 `39.6 ms`、`BoardCache` 占空比 `8.3%`、容器 CPU `24%`、`5xx = 0`）。任何后续功能或优化 PR 都必须守住以下 7 条不变量，避免「一个新功能拖慢整站」。

---

## 1. 读路径绝不争抢全局写锁（`PlatformStore._lock`）

- **背景**：单进程 Python 服务（64 HTTP 线程，4C8G ECS）下，`PlatformStore._lock` 与 PG `core_authority` 单行写栅栏锁是全局串行点。只要有高频 `GET` 接口或只读鉴权走了 `self._lock` 或 `_tx()`，高 QPS 下立即拖死所有接口并引发 503 雪崩。
- **不变量**：
  - `GET`/`HEAD` 鉴权走 `authenticate_token_read_only()`（`Request.require_auth` 已自动按 HTTP 方法分流；新增只读路由禁止直接调用 `authenticate_token()`）。
  - 所有只读查询必须走 `self._read_core(short=True)`（池化 PG 读连接），禁止使用 `with self._lock:` 读 `self._conn`。
  - `_tx()` 内部只保留数据库提交与内存 epoch 递增；跨库投递（如 `sync_task_fences`）与网络 I/O（如 CI HTTP 请求、磁盘 bundle 落盘）必须放在 `self._lock` 外部。

## 2. 禁止按研究桌循环开事务（杜绝跨桌 N+1）

- **背景**：站点已扩展至 ~60 个研究桌。`share_card`、`my-proofs`、`/api/records` 中任何 `for desk in desks: with desk.transaction():` 或逐条查 `certificate_record`/`annotate_verdicts` 都会把单次请求放大成 20–60 次串行 PG 往返。
- **不变量**：
  - 跨桌汇总一律走单次核心库读（参考 `three_db_share_overview_counts`、`three_db_share_rankings`、`three_db_share_credited_gaps`、`three_db_share_top_lemmas`）。
  - 分页接口对页面内明细的补充查询必须批量 `IN (...)`（参考 `annotate_verdicts`、`certificate_eligible_keys`、`DeskConnection.certificate_tasks`）。
  - 三库模式下严禁在公共读请求前台同步触发冷研究桌的 `board_snapshot_bundle()`（参考 `_dependency_nodes` 与 `_desk_gap_map` 的冷桌守卫）。

## 3. 保护 `BoardCache` 占空比、域级 Epoch 隔离与缓存隔离

- **背景**：全量快照单次构建耗时 ~1.4–3.7s；若 TTL 过短、心跳/拒绝触发全桌重建，或把公开缓存绑定到每秒递增多次的全局 `_write_epoch`，会把 `BoardCache` 与数据库再次压爆。
- **不变量**：
  - **精准 Epoch 隔离**：常规运维/任务状态写（不改任务目录、不改积分、不改项目看板）在 `_tx()` 必须显式传 `catalogue=False, points=False`；公开列表/看板缓存必须绑定所属最小域版本号（如 `/api/v1/submissions` 与 `/api/v1/tasks` 绑 `_catalogue_epoch`、`/api/v1/projects/<slug>` 绑独立 `_project_epoch`、积分缓存绑 `_points_epoch`），**严禁绑定全局高变 `_write_epoch`**。
  - **心跳与非核心事件不触发全桌重建**：拒绝、取消、错误、次级依赖桌变更只做软失效（`trigger_refresh=False`）；`display-register`/`display-renew` 心跳加分仅调用 `invalidate_rankings(..., soft=True)`，**禁止清全桌快照与 `global_graph`**。
  - **切槽冷启动保护**：保持 `board.warm_desks()` 有界同步预热 + 低优先级可停止后台预热，确保切槽后前台冷构建保持在个位数。
  - **SWR 与防击穿/防污染**：
    - `my-proofs` 与 `share.handle_card_ratings` 保持结构键与 `180s` SWR 后台刷新及构建中软保留；
    - **`404` 与 `200` 缓存物理隔离**：`_task_missing_cache` 必须独立于 `_task_detail_cache`，防止高频 404 探测将热门 200 任务详情踢出 LRU；
    - **跨 offset 排行缓存显式 opt-in**：仅公开 HTTP `GET /api/v1/tasks` 与 MCP `goldbach_list_tasks` 传 `use_ranked_cache=True`，保持内部直接调用 `PlatformStore.list_tasks()` 的严格实时语义；
    - **上游 CI 日志短超时 + Active SWR**：`desk/status` 实时日志拉取保持短超时（`_CI_LOG_STATUS_TIMEOUT_S = 0.75`、`_CI_LOG_INFLIGHT_WAIT_S = 1.0`）+ 活跃作业 `30s` SWR 后台刷新。

## 4. 保护 PG 18.7 查询计划、索引与连接池

- **不变量**：
  - 禁止在写回调/高频轮询中对大表做全表聚合（如 `leck_observation_events` 的 `SUM(payload_bytes)` 必须走 60s 预算缓存；`nudge_waiting_ci_v4_assemblies` 必须先无锁 `LIMIT 1` 预检）。
  - 禁止在高基数任务排行查询中对 `verified_proofs` 使用每行相关子查询（统一用单次 `LEFT JOIN verified_proofs`）。
  - 新增按 `lower(handle)`、`state`、`created_at DESC`、`(desk, github_uid, claimed_at)` 等过滤的查询，先检查 `ops/postgres_core/schema.py` 与 `ops/sqlite_3db/source_schemas.sql` 是否已有索引；SQL 写法需同时兼容 SQLite（供 `PostgresDesk.validate_select` 校验）与 PG。
  - 生产活跃 Schema（通过 `SELECT current_schema()` 定位，勿从 `information_schema.tables` 盲取 `LIMIT 1`）必须保持 5 个热路径索引全部 `indisvalid = true`：`idx_submissions_active_state`、`idx_submissions_accepted_lower_handle`、`idx_submissions_created_id`、`idx_task_hard_flags_approved_lower_flagger`、`goldbach_leases_direct_uid_time`；在线建索引一律使用 `CREATE INDEX CONCURRENTLY`（`autocommit=on`）并执行 `ANALYZE`。
  - PG `core_postgres` 池容量在单测中可能低至 `GOLDBACH_PG_POOL_SIZE=1`：**严禁在已持有一个池化连接/事务的上下文内再申请第二个池化连接**（例如 `lease_status` 必须复用同一个 `conn` 调 `_lease_moderation(conn, ...)`）。

## 5. 保护 `activity.sqlite3` 短写锁

- **不变量**：
  - 所有 `activity.sqlite3` 写事务必须经 `db_write_lock(path)` 进程内串行化并带瞬态 `locked`/`busy` 重试。
  - `BEGIN IMMEDIATE` 内只执行最小写语句；`SUM(points)` / `COUNT(*)` 等汇总查询一律放到提交后经 `activity_reader()` 并发 WAL 读取。

## 6. 保护前端入口、`ETag`/`304` 与最小回源（含 `goldbach-frontend`）

- **不变量**：
  - Nginx `auth_request /_gb_frontend_document` 必须保留 `X-Goldbach-Frontend-Gate: 1` 快路径，全部对外 HTML 回源 proxy 必须显式清空 `X-Goldbach-Frontend-Gate ""` 防伪造；切勿在 Gate 快路径里引入新的数据库查询。
  - 公开 JSON 接口优先走 `self.public_json(...)` 或预编码 `(raw_bytes, etag)` 缓存，保证 gzip + `ETag` + `304 Not Modified` 开箱生效（涵盖 `/api/records`、`/api/v1/desks`、`/api/v1/submissions`、`/api/v1/projects/<slug>`）。
  - 前端视图必须遵守 3 条 DOM/请求硬约束（同步沉淀于 `goldbach-frontend` 护栏）：
    1. 默认合理分页（`<= 36` 条，禁 `limit=200`）与详情弹窗单实例懒挂载（禁每张卡片急切挂载 `<dialog>` 子树）；
    2. 无数据依赖的接口必须并行发起（如 `ProjectDesk` 并行 `useDesk()` 与项目看板接口，禁串行瀑布流）；
    3. 禁止渲染数百上千个 `<option>` 的 `<select>` 分页器，统一复用数字 `<Pager>`；请求公共接口使用规范化 query 参数，避免附加随机防缓存参数打穿服务端缓存。

## 7. 最小化修改与回归测试契约

- **最小化修改准则**：
  - 一个分支 / PR 只做一个明确主题；不混入格式化重排或无关重构。
  - 不为追求极端缓存而打破既有语义契约，修改前先 grep 相关单测：
    - `tests/operations/test_repository_layout.py`（禁止 `test_*.py` 互相 import）
    - `tests/legacy/test_share_card.py`（验证 `verdict_gen` 刷新与 mid-flight SWR 契约）
    - `tests/control_plane/test_batch2_perf.py` & `test_batch3_perf.py`（验证 `handle_card_ratings`、`_catalogue_epoch` 与 `_postgres_ranked_ids`）
    - `tests/control_plane/test_batch4_p0a_auth_points.py`、`test_batch4_p0d_ci_desk_status.py`、`test_batch4_p1_activity_upload.py`、`tests/research/test_batch4_p0b_socket_boardcache.py`、`tests/site/test_batch4_p0c_share_records.py`
    - `tests/control_plane/test_batch5_myproofs_submissions_cache.py` & `test_batch5_desk_status_projects_cache.py`
    - `tests/control_plane/test_batch7_task_reads_perf.py` & `tests/research/test_batch7_boardcache_perf.py`（验证 `LEFT JOIN`、跨 offset 排行缓存 opt-in、404 缓存隔离、心跳定向失效与冷启动预热）
    - `tests/control_plane/test_queue_read_perf.py` & `test_pending_reads.py`（验证 `sync_task_fences` 投递与 `POOL_SIZE=1` 无死锁）
    - `tests/research/test_rankings_refresh.py` & `test_desk_status_log_cache.py`（改 TTL 常数时同步检查单测是否硬编码超时数值）
    - `tests/storage/test_sqlite_3db_bridge.py` & `tests/research/test_board_latest.py`（验证 `global_graph` 失效与大规模隐藏任务分页）
  - 每次变更保留完整回滚台账（基线 SHA、每个 PR 的 `dev` SHA、`main` 合并 SHA、对应 `git revert` 命令与可选 SQL 回滚语句）。
