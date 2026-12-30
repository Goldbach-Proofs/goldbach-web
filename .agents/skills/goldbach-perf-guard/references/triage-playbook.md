# 故障症状 → 根因定位 → 最小修复与回滚速查表

在大量 PR 合入后或线上出现延迟/报错时，先跑 `perf_triage.py` 与 `probe_endpoints.py`，再按症状对号入座：

| 现象（`perf_triage.py` / `probe_endpoints.py` / Admin 看板） | 优先排查指标 | 高概率根因 | 最小化定位与修复动作 |
|---|---|---|---|
| **全站所有接口（含 `/health`、`/`、404）一起变慢（>300ms）** | `BoardCache` `duty > 50%`、`fg_builds` 持续涨、宿主机 CPU > 140% | 1. 新 PR 降低了 `SNAPSHOT_TTL` 或对高频事件误开 `trigger_refresh=True`；<br>2. 某冷研究桌在前台同步构建快照；<br>3. `request_queue_size` 排队或重压缩占用 GIL | 1. 核对 `board.py` 与 `bridge.py` 近期 diff；<br>2. 检查 `_dependency_nodes` / `_desk_gap_map` 是否绕过了冷桌守卫；<br>3. 查是否有同步 gzip/大 JSON 序列化阻塞 GIL |
| **`control_plane` / `console` 突然飙高（>500ms）或 `>10s` 堆积** | `pg_pool.wait_ms`、`api_tokens` `n_tup_upd` 暴涨、`inflight` 堆积 | 1. 新 `GET` 路由误用 `authenticate_token()` 或 `with self._lock:` 读库；<br>2. 某操作在 `_tx()` 内执行了重计算/HTTP 调用/未标记 `catalogue=False, points=False` 导致积分缓存抖动 | 1. `git diff` 查新增 `self._lock` / `self._tx` / `authenticate_token(`；<br>2. 读操作改走 `_read_core(short=True)` 与 `authenticate_token_read_only()`；<br>3. 写锁外移 I/O |
| **`ci_callback`（`/ci-v4/events` / `/ci-v4/archived`）延迟飙高** | `leck_observation_events` `seq_scan` 速率、webhook 耗时分布 | 1. `archived` 回调里加入了同步跨桌扫描；<br>2. `events` 回调里触发了大表全扫或阻塞在 `_tx()` 全局锁上 | 1. 检查 `router.py` 的 `_handle_ci_v4_archived_outcome` 是否保持异步扫描；<br>2. 检查 `store.py` `apply_ci_v4_event` 与 `record_leck_observation` 预算缓存是否失效 |
| **`desk_write`（`display-renew` / `desk/status` / 上传）出现 503 或高延迟** | `db.sqlite_errors > 0`、`desk_write` 5xx、CI 日志拉取超时 | 1. `activity.sqlite3` 写锁未走 `db_write_lock` 或在写事务内做了大表聚合读；<br>2. `desk/status` 并发打穿 CI 日志拉取（single-flight 失效）或开启多次 `desk.transaction()`；<br>3. 上传路径新增同步压缩/磁盘重 I/O | 1. 核对 `three_db_lifecycle.py` 写锁与 post-commit 读；<br>2. 核对 `router.py` `_ci_log_inflight` single-flight 与 `submissions.py` `lease_status` 单事务；<br>3. 核对 `store.py` `create_submission` 压缩快路径 |
| **`other`（`/api/records`、`/api/frontend/my-proofs`、`/api/share-card`）变慢或 499 超时** | `probe_endpoints.py` 中 `records` 无 `304` 或 `my-proofs` 冷/热均慢 | 1. 跨桌循环又退化为逐桌 `desk.transaction()`；<br>2. `/api/records` 退化为逐条 `certificate_record` / `annotate_verdicts` 或丢失 `public_json` `ETag`；<br>3. `handle_card_ratings` 缓存未命中或频繁被无关写失效 | 1. 核对 `share.py` / `my_proofs.py` / `server.py` 是否传入 `credited_gaps` & `top_lemmas` 批量回调；<br>2. 核对 `handler_get.py` `_get_api_records` 的 `certificate_eligible_keys`、`public_json` 与总数缓存 |
| **浏览器首页 `/` 或切换页面体感慢，但 API 很快** | `probe_endpoints.py` `/` 大小 > 50 KB 或 TTFB > 1s；浏览器 DevTools Network | 1. Nginx `auth_request` 丢失 `X-Goldbach-Frontend-Gate: 1` 回退到 145 KB 旧 SSR；<br>2. 前端新 PR 在切换视图时并发发起大量未分页/重复请求 | 1. 核对 `goldbach-frontend` `deploy/production/nginx-entry.inc`；<br>2. 在浏览器 Network 面板找最慢 XHR 与重复请求，改前端按需加载或补后端缓存 |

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
