# 故障症状 → 根因定位 → 最小修复与回滚速查表

在大量 PR 合入后或线上出现延迟/报错时，先跑 `perf_triage.py` 与 `probe_endpoints.py`，再按症状对号入座：

| 现象（`perf_triage.py` / `probe_endpoints.py` / Admin 看板） | 优先排查指标 | 高概率根因 | 最小化定位与修复动作 |
|---|---|---|---|
| **全站所有接口（含 `/health`、`/`、404）一起变慢（>200ms）** | `BoardCache` `duty > 35%`、`fg_builds` 持续涨、容器 CPU > 100% | 1. 新 PR 降低了 `SNAPSHOT_TTL`、对高频事件误开 `trigger_refresh=True`，或心跳重新清了全桌快照/全站图而非 `invalidate_rankings`；<br>2. 某冷研究桌在前台同步构建快照或切槽跳过 `warm_desks()`；<br>3. 每小时 `:05–:08` 整点快照 + `restic prune` 在 4C8G 单机引发短时 IO/CPU 抖动（通常 3–4 分钟自愈且 `5xx=0`） | 1. 核对 `board.py`、`handler_post.py` 与 `bridge.py` 近期 diff；<br>2. 检查 `_dependency_nodes` / `_desk_gap_map` 冷桌守卫与 `Site.warm_board()`；<br>3. 查 `gb_query.py infra backups` 排除整点快照时间窗 |
| **`control_plane` / `tasks` / `task_detail` 突然飙高（>100–200ms）或 `tasks.idx_tasks_visibility` 翻倍** | `pg_pool.wait_ms`、`tasks.idx_tasks_visibility` 速率、`404` 占比 | 1. 新 `GET` 路由误用 `authenticate_token()` 或 `with self._lock:` 读库；<br>2. `_postgres_ranked_ids` 退回相关子查询或公开路由漏传 `use_ranked_cache=True`；<br>3. `_task_missing_cache` 与 `_task_detail_cache` 混用导致 404 扫描踢出 200 热详情；<br>4. 某操作在 `_tx()` 内未标记 `catalogue=False, points=False` 导致缓存频繁失效 | 1. `git diff` 查新增 `self._lock` / `self._tx` / `authenticate_token(`；<br>2. 核对 `_task_reads.py` `LEFT JOIN verified_proofs`、`routes/tasks.py` `use_ranked_cache=True` 与 `store.py` `_task_missing_cache`；<br>3. 写锁外移 I/O 并补齐 `catalogue=False, points=False` |
| **`/api/v1/submissions` 或 `/api/v1/projects/<slug>` 慢或 `304` 率归零** | `probe_endpoints.py` `304` 失败或 `etag=False`、`submissions.seq_scan` 飙升 | 1. 缓存键误绑回全局高变 `_write_epoch`（而非 `_catalogue_epoch` / `_project_epoch`）；<br>2. `idx_submissions_created_id` 等 PG 热路径索引缺失或 `indisvalid=false` | 1. 检查 `store.py`、`routes/submissions.py`、`routes/projects.py` 的 epoch 绑定；<br>2. 核对 `perf_triage.py` 第 4 节 5 个热路径索引状态 |
| **`ci_callback`（`/ci-v4/events` / `/ci-v4/archived`）延迟飙高** | `leck_observation_events` `seq_scan` 速率、webhook 耗时分布 | 1. `archived` 回调里加入了同步跨桌扫描；<br>2. `events` 回调里触发了大表全扫或阻塞在 `_tx()` 全局锁上 | 1. 检查 `router.py` 的 `_handle_ci_v4_archived_outcome` 是否保持异步扫描；<br>2. 检查 `store.py` `apply_ci_v4_event` 与 `record_leck_observation` 预算缓存是否失效 |
| **`desk_write`（`display-renew` / `desk/status` / `submit-direct` / 上传）出现 503 或高延迟** | `db.sqlite_errors > 0`、`desk_write` 5xx、`goldbach_leases` 扫描、CI 日志超时 | 1. `activity.sqlite3` 写锁未走 `db_write_lock` 或在写事务内做了大表聚合读；<br>2. `desk/status` 并发打穿 CI 日志 single-flight，或 `_CI_LOG_STATUS_TIMEOUT_S=0.75` / 活跃 SWR 失效；<br>3. `goldbach_leases_direct_uid_time` 索引异常或上传路径新增同步压缩重 I/O | 1. 核对 `three_db_lifecycle.py` 写锁与 post-commit 读；<br>2. 核对 `router.py` `_ci_log_inflight`、`0.75s` 超时与活跃 SWR，以及 `submissions.py` `lease_status` 单事务；<br>3. 核对 `store.py` `create_submission` 压缩快路径 |
| **`other`（`/api/records`、`/api/frontend/my-proofs`、`/api/share-card`）变慢或 499 超时** | `probe_endpoints.py` 中 `records` 无 `304` 或 `my-proofs`（`limit=36`）热命中 > 1s | 1. 跨桌循环退化为逐桌 `desk.transaction()`；<br>2. `/api/records` 退化为逐条 `certificate_record` / `annotate_verdicts` 或丢失 `public_json` `ETag`；<br>3. `my-proofs` / `handle_card_ratings` 丢失 `180s` SWR 结构键缓存，或 `idx_submissions_accepted_lower_handle` 异常 | 1. 核对 `share.py` / `my_proofs.py` / `server.py` 批量回调与 `180s` SWR 缓存；<br>2. 核对 `handler_get.py` `_get_api_records` 的 `certificate_eligible_keys`、`public_json` 与总数缓存 |
| **浏览器首页 `/` 或切换页面体感慢，但后端 API 很快** | `probe_endpoints.py` `/` 大小 > 30 KB 或 TTFB > 1s；浏览器 DevTools Network | 1. Nginx `auth_request` 丢失 `X-Goldbach-Frontend-Gate: 1` 回退到 145 KB 旧 SSR；<br>2. 前端引入大页码请求（如 `limit=200`）、每卡急切挂载 `<dialog>`、千级 `<option>` 或串行请求瀑布流 | 1. 核对 `goldbach-frontend` `deploy/production/nginx-entry.inc` 并运行 `python3 -m unittest discover -s deploy/production -p 'test_*.py'`；<br>2. 按 `goldbach-frontend-perf` 护栏排查 Network 瀑布流、DOM 体量与分页大小 |

---

## 快速止血与回滚命令

1. **生产秒级回滚（双槽回切，不改代码、不丢数据）**：
   在生产边缘主机上执行：
   ```bash
   sudo /usr/local/sbin/goldbach-prod-slot.sh rollback
   ```
   *(回滚后会写 `hold_sha` 暂停自动发布；修复合入 `main` 且 CI 绿后，再运行 `sudo /usr/local/sbin/goldbach-prod-release.py --resume` 恢复自动切槽。)*
2. **GitHub 标准代码回滚（首选）**：
   - 回滚整批 `dev → main` 合并提交：`git revert -m 1 <main_merge_sha>` → PR 到 `main`（并同步回 `dev`）。
   - 精准回滚单个问题 PR：`git revert <squash_commit_sha>` → PR 到 `dev` → 预发验收 → 合并 `main`。
3. **PG 在线索引回滚**：
   - 仅当手工建了 `CONCURRENTLY` 索引且需撤销时执行 `DROP INDEX CONCURRENTLY IF EXISTS <schema>.<index_name>;`（无写锁阻塞）。
