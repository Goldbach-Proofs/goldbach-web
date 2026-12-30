# 前后端性能不变量与 PR Review 红线

沉淀自 2026-12-29 至 12-30 全量性能治理（Wave 0 + Batch 1–4：PR #557–#581 及前端 PR #195–#196）。任何后续功能或优化 PR 都必须守住以下 7 条不变量，避免「一个新功能拖慢整站」。

---

## 1. 读路径绝不争抢全局写锁（`PlatformStore._lock`）

- **背景**：单进程 Python 服务（64 HTTP 线程）下，`PlatformStore._lock` 与 PG `core_authority` 单行写栅栏锁是全局串行点。只要有高频 `GET` 接口或只读鉴权走了 `self._lock` 或 `_tx()`，高 QPS 下立即拖死所有接口并引发 503 雪崩。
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

## 3. 保护 `BoardCache` 占空比与精准缓存失效

- **背景**：全量快照单次构建耗时 ~1.4–3.7s；若 TTL 过短或每次拒绝/取消/常规写都触发后台重建，会把 `status_build` 信号量与 CPython GIL 压到 99% 占空比。
- **不变量**：
  - 常规运维/任务状态写（不改任务目录、不改积分）在 `_tx()` 必须显式传 `catalogue=False, points=False`，严禁无故递增 `_catalogue_epoch` 或 `_points_epoch`。
  - 拒绝、取消、错误、次级依赖桌变更只做软失效（`trigger_refresh=False`），不得主动拉起后台重建线程。
  - 新增热点读缓存必须配套：有界 `OrderedDict` LRU + 单飞合并（Single-Flight）+ 写 epoch 校验（防旧读覆盖新写），且不得使用全站共享无抖动同时过期 TTL。

## 4. 保护 PG 18.7 查询计划与单表扫描

- **不变量**：
  - 禁止在写回调/高频轮询中对大表做全表聚合（如 `leck_observation_events` 的 `SUM(payload_bytes)` 必须走 60s 预算缓存；`nudge_waiting_ci_v4_assemblies` 必须先无锁 `LIMIT 1` 预检）。
  - 新增按 `lower(handle)`、`state`、`created_at DESC` 等过滤的查询，先检查 `ops/postgres_core/schema.py` 与 `ops/sqlite_3db/source_schemas.sql` 是否已有索引；SQL 写法需同时兼容 SQLite（供 `PostgresDesk.validate_select` 校验）与 PG。
  - PG `core_postgres` 池容量在单测中可能低至 `GOLDBACH_PG_POOL_SIZE=1`：**严禁在已持有一个池化连接/事务的上下文内再申请第二个池化连接**（例如 `lease_status` 必须复用同一个 `conn` 调 `_lease_moderation(conn, ...)`）。

## 5. 保护 `activity.sqlite3` 短写锁

- **不变量**：
  - 所有 `activity.sqlite3` 写事务必须经 `db_write_lock(path)` 进程内串行化并带瞬态 `locked`/`busy` 重试。
  - `BEGIN IMMEDIATE` 内只执行最小写语句；`SUM(points)` / `COUNT(*)` 等汇总查询一律放到提交后经 `activity_reader()` 并发 WAL 读取。

## 6. 保护前端入口、`ETag`/`304` 与最小回源

- **不变量**：
  - Nginx `auth_request /_gb_frontend_document` 必须保留 `X-Goldbach-Frontend-Gate: 1` 快路径，全部对外 HTML 回源 proxy 必须显式清空 `X-Goldbach-Frontend-Gate ""` 防伪造；切勿在 Gate 快路径里引入新的数据库查询。
  - 公开 JSON 接口优先走 `self.public_json(payload, cache="public, max-age=...")`，保证 gzip + `ETag` + `304 Not Modified` 开箱生效。
  - 前端新增页面/面板必须默认分页或折叠懒加载，禁止在首页/切页时一次性并发拉取未展开列表的详情。

## 7. 最小化修改与回归测试契约

- **最小化修改准则**：
  - 一个分支 / PR 只做一个明确主题；不混入格式化重排或无关重构。
  - 不为追求极端缓存而打破既有语义契约，修改前先 grep 相关单测：
    - `tests/operations/test_repository_layout.py`（禁止 `test_*.py` 互相 import）
    - `tests/legacy/test_share_card.py`（验证 `verdict_gen` 刷新与 mid-flight SWR 契约）
    - `tests/control_plane/test_batch2_perf.py`（验证 `handle_card_ratings` 与 `_postgres_ranked_ids`）
    - `tests/control_plane/test_queue_read_perf.py` & `test_pending_reads.py`（验证 `sync_task_fences` 投递与 `POOL_SIZE=1` 无死锁）
    - `tests/research/test_rankings_refresh.py` & `test_desk_status_log_cache.py`（改 TTL 常数时同步检查单测是否硬编码超时数值）
    - `tests/storage/test_sqlite_3db_bridge.py` & `tests/research/test_board_latest.py`（验证 `global_graph` 失效与大规模隐藏任务分页）
  - 每次变更保留完整回滚台账（基线 SHA、每个 PR 的 `dev` SHA、`main` 合并 SHA、对应 `git revert` 命令与可选 SQL 回滚语句）。
