# RFC: 归档后出站任务事件（task.proved / task.refuted）与游标事件流

- **状态**：草案（Draft / RFC，待维护者确认后进入实现）
- **关联 Issue**：[Goldbach-Proofs/goldbach-web#362](https://github.com/Goldbach-Proofs/goldbach-web/issues/362)
- **消费方参考**：[OurGoldbachProofs/goldbach-harvest](https://github.com/OurGoldbachProofs/goldbach-harvest)
- **Phase 1 实现 PR（Draft）**：[goldbach-web#371](https://github.com/Goldbach-Proofs/goldbach-web/pull/371)
- **消费方配套 PR**：[goldbach-harvest#2](https://github.com/OurGoldbachProofs/goldbach-harvest/pull/2)
- **目标仓库**：`Goldbach-Proofs/goldbach-web`（平台 control plane；不修改 `goldbach-ci` 核验与主仓合并流程）

## 1. 背景与问题

`goldbach-harvest` 目前通过定时 GitHub Actions 轮询来发现任务从证明核验到归档完成的状态变化：

- 每订阅仓库每 30 分钟运行一次，即使没有新证明也会全量拉取 `/api/v1/tasks` 与 `verified-imports.json`；
- 单次真实运行约 2 分钟（sparse/blobless 上游 + 索引校验）；
- 新证明存在最多 30 分钟的额外延迟，对自动拆题/级联依赖较多的流水线会拖慢下游；
- 多仓库铺开后，会带来不必要的平台读流量和 Actions 配额消耗。

平台已有任务状态流转和归档记录（`verified_proof.entry_file` / `entry_sha256`），缺少的是
「归档完成后向外部发布者发出轻量唤醒事件」的稳定接口。

## 2. 设计原则

1. **Thin ping（轻量唤醒）**：事件只通知“某任务已归档为 proved/refuted”，不作为证明真实性
   的唯一来源；消费方仍回源 `goldbach-proofs` `main` 校验文件哈希与依赖闭包。
2. **先只读事件流，后可选推送**：优先提供无外部副作用的只读 cursor 事件流；需要推送时再增加
   HMAC 签名的 outbound webhook。避免让平台持有外部仓库写权限。
3. **不阻塞主链路**：事件写入/投递必须与任务核验、归档解耦，失败不影响任务状态落库与主仓合并。
4. **只发公开终态**：只对 `visibility=public` 且已归档的 proved/refuted 任务发事件；不包含证明
   源码正文、私有题面或 reserve 池任务。
5. **可恢复、可幂等**：事件有确定性 `event_id` 与稳定游标；消费端可重复消费，丢失可由游标或
   低频定时兜底补齐。

### Non-goals（首期不做）

- 不修改 `goldbach-ci` 的验证/合并训练逻辑；
- 不复用主仓合并用 GitHub App，不申请外部仓库 `contents: write`；
- 不发送证明正文或非公开任务信息；
- 不承诺 exactly-once 投递；不要求首期提供自助订阅管理 UI；
- 不把 `git` 证明正文打包进事件（消费端自行从 `goldbach-proofs` main 读取）。

## 3. 事件定义

### 3.1 事件类型与时机

| event_type | 触发时机 |
|---|---|
| `task.proved` | 任务的证明文件已归档到 `goldbach-proofs` `main`，任务记录 `status=proved` 且 `verified_proof.entry_file` / `entry_sha256` 可读 |
| `task.refuted` | 任务的反驳已归档，任务状态为 `refuted` 且对应归档字段可读 |

**不得**在仅 CI `accepted`、尚未归档到 `main` 时发事件。对于状态同步任务（如定时归档/补录），
若归档与状态更新在同一流程中完成，则在归档提交可读之后写入事件。

### 3.2 事件 JSON（schema_version = 1）

```json
{
  "schema_version": 1,
  "event_id": "sha256:<hex>",
  "event_type": "task.proved",
  "occurred_at": "2026-12-17T12:34:56Z",
  "task_id": "L-goldbach-ms18-...",
  "desk": "goldbach",
  "route_id": "ms18-...",
  "module": "Conjectures.Goldbach.Ms18...",
  "entry_file": "lean/Conjectures/Goldbach/Ms18....lean",
  "entry_sha256": "<64 hex>",
  "statement_sha256": "<64 hex>",
  "commit_sha": "<goldbach-proofs main commit sha>",
  "source": "<task.source，公开记录已有，可为空>"
}
```

约定：

- `event_id` 由 `(task_id, event_type, entry_sha256, commit_sha)` 做 SHA-256 确定性生成，
  同一次归档的重试/重放保持相同 ID（消费端可据此幂等）。
- `commit_sha` 为证明进入 `goldbach-proofs` `main` 的归档提交；`entry_file` 为相对仓库根路径。
- `source` 仅回显公开任务记录已有字段；对于动态题的 source 可为任意文本或省略。
- 载荷保持小型（建议 < 2 KiB）；单个任务一条事件，不做批量合并。

## 4. 接口设计

### 4.1 阶段一（MVP）：只读 cursor 事件流

```http
GET /api/v1/events?after=<cursor>&types=task.proved,task.refuted&limit=50
```

响应：

```json
{
  "schema_version": 1,
  "next_cursor": "<opaque>",
  "has_more": false,
  "events": [ { "schema_version": 1, "event_id": "...", "event_type": "task.proved", "...": "..." } ]
}
```

- 只返回公开已归档事件，无需鉴权；支持 `types` 过滤与 `limit` 上限（建议默认 50、最大 100）。
- 排序稳定（按事件写入顺序递增）；同一 `after` 游标重复请求返回相同结果。
- `next_cursor` 不透明；空结果时返回原游标或新位置均可，但不得丢事件。
- 事件保留期建议至少 30 天；过期策略在文档中明确。
- 可选附加过滤（非首期必须）：`desk`、`task_id`、`route_id`，便于单任务轮询。

### 4.1.1 低资源服务器性能要求

考虑到控制面服务器资源有限、任务数量会持续增长，Phase 1 实现应满足：

- 在 `verified_proofs` 上建立部分复合索引 `(archived_at, task_id) WHERE archived_at IS NOT NULL`（SQLite/3DB schema 与迁移同步；Postgres 部署需在请求路径外用 `CONCURRENTLY` 迁移应用同等索引）。
- 查询从归档证明集合（索引顺序）驱动并关联 `tasks`/`desks`，避免全扫 public 任务表与临时排序；游标为空/追平时仅走索引范围或短路。
- 默认 `limit=50`（最大 100）；支持 `ETag`/`If-None-Match` 304 与 `Cache-Control: public, max-age=5`，服务端可做短 TTL 响应缓存与最新水位短路（追平游标不查库）。
- 缓存造成的可见性延迟最多约 5 秒（与 `max-age=5` 一致），不得缓存私有/未归档任务。
- 客户端轮询建议 60–120 秒并带 ±20% 抖动，持久化 cursor，携带 `If-None-Match`，连续空页/304 可阶梯退避；GitHub Actions 端保留小时级打散 schedule 兜底。若未来公网订阅者大量增加，再由服务端定时原子导出静态事件 JSON 到 CDN，客户端优先读取静态流。

### 4.2 阶段二：HMAC-SHA256 Signed Webhook（可选推送）

首期订阅配置建议采用静态配置/单表最小登记（不做自助后台 UI），登记项：

- `callback_url`（HTTPS）、`secret`、`types`（默认两种）、过滤条件 `task_ids` / `source_prefixes` /
  `route_ids`（任一为空表示不限）、启用开关。

投递语义：

- 异步 Outbox 投递；单次超时 3 秒；不能阻塞归档/状态更新主链路；
- 仅对 429/5xx 做有限指数退避（建议最多 5 次，带 jitter）与连续失败熔断；4xx 不重试；
- 请求头：

```text
X-Goldbach-Event-Id: <event_id>
X-Goldbach-Event-Type: task.proved
X-Goldbach-Event-Timestamp: <unix seconds>
X-Goldbach-Signature: sha256=<HMAC-SHA256(secret, timestamp + "." + raw_body)>
Content-Type: application/json
```

- 校验签名与时间戳窗口（如 ±300 秒）防止重放；
- 安全：仅允许 HTTPS；登记/解析 callback 时拒绝 localhost、私有/链路本地/保留网段 DNS 解析结果（防
  SSRF）；可选 challenge 握手；回调响应体不信任、不执行。
- 投递记录可查询（成功/失败/状态码/重试次数）；失败事件可由 cursor feed 兜底或按 `event_id` 重发。

> 不建议复用主仓合并 GitHub App 调 `repository_dispatch`：该接口通常要求目标仓
> `contents: write`，外部发布者与平台安全边界都不合适。若未来确需 GitHub 原生直推，应另建最小
> 权限 Notifier App（仅 `workflow_dispatch` 所需 `actions: write`）并单独评审。

## 5. 实现位置与存储建议（goldbach-web control plane）

- 新表 `task_events`（或等价 Outbox 表）：`id` 自增主键 / `event_id` 唯一、`event_type`、
  `task_id`、`desk`、`route_id`、`payload_json`、`commit_sha`、`occurred_at`、`created_at`、
  `visibility`（或通过查询任务表校验 public）、投递状态字段（若做 webhook）。
- 在任务变为 proved/refuted 且归档字段落库的同一事务/紧邻步骤写入事件；唯一约束保证重复同步
  不产生重复 `event_id`。
- `GET /api/v1/events` 直接查询事件表，基于自增 id 或 `(occurred_at, id)` 生成不透明 cursor；
  查询时联表确认任务仍然是 public（避免任务后续降级/删除后泄露）。
- 实现与测试应覆盖：归档前无事件、proved/refuted 两类事件、private/reserve 过滤、游标分页/重复
  请求稳定性、确定性 event_id、归档写入失败与事件写入解耦、HMAC 签名与重试（若阶段二）、SSRF 拒绝。
- 不改变 `GET /api/v1/tasks` 现有行为；旧消费者可继续使用原有接口。

## 6. 分阶段落地

### Phase 1（建议先合入）

1. `task_events` 存储与归档/状态更新时写入事件；
2. `GET /api/v1/events` 只读游标接口 + 字段/分页文档；
3. 单测与本地/预发验证（用真实归档任务核对 `entry_sha256` 与 `commit_sha`）。

### Phase 2（可选）

1. 订阅登记（静态配置或最小表）+ HMAC outbox webhook 投递；
2. 重试/熔断、投递日志、失败重发；
3. 安全测试：HMAC、时间窗、SSRF、私有任务永不外发。

## 7. 消费方如何接入（已完成准备）

`goldbach-harvest` 已具备：

- per-task lock 幂等（重复事件不会重复开 PR）；
- API/上游 `deferred` 处理（事件早于 `main` 归档时延后，不报错中断）；
- PR #2：`repository_dispatch` 触发表单与 `--focus-task-id` 单题定向，保留定时 schedule 兜底。

平台先交付 Phase 1 cursor feed 时，消费端可直接轮询 cursor；若 Phase 2 webhook 上线，可由发布者的
小型转发层或后续 Notifier 方案触发单仓 workflow，事件丢失时由 cursor/低频 schedule 补齐。

## 8. 待维护者确认的问题

1. Phase 1 cursor feed 的端点路径、分页字段与保留期是否接受上述约定；
2. 是否将 `task.refuted` 纳入首期事件集，或先只发 `task.proved`；
3. Webhook 订阅首期采用静态配置还是最小登记表；是否需要 challenge 握手；
4. 事件写入是否可与归档状态更新同事务（若架构跨库/跨服务，则采用 Outbox + 重试补偿）；
5. 是否需要按 desk 隔离访问或维持全站 public 事件统一读取。
