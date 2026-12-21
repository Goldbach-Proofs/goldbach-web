# 三库接入前的代码与数据核对

核对基线为 `dev` 的 `ef4200bd2237a8dcb66569403aca4f1d41a4a751` 和 2026-12-08 23:13:48 的 SQLite 备份。方案中的次日盘点与这份快照不在同一时点。下列路径均相对仓库根目录。

本次独立克隆从 `937f0d4` 快进至 `ef4200b`。新增补丁把组装锁查询中的 `rp.premise_task_id` 更正为源表已有的 `rp.child_task_id`，并补了测试，没有修改表结构。

**不要用旧服务启动三库，也不要把旧文件名软链接到三库。** 旧程序从文件名推断研究桌，启动时就可能写入。离线对账通过只能说明此批数据完成了转换。以下清单记录基线风险。已实现的本地适配与剩余接入范围见[本地复测手册](sqlite-3db-local.md)和[关题协议](sqlite-3db-lifecycle.md)。

本分支已合并 dev 的 dbf6a52，兼容目的地点击表及经审计的空桌表，并接入工作副本读写、维护排空和重启恢复。部署时按[第一阶段手册](phase1-maintenance.md)操作。下文保留早期基线，仅用于追踪历史风险。

## 源结构与 dev 的差异

| 范围 | 实际情况 | 迁移和接入要求 |
| --- | --- | --- |
| 平台 14 张表 | `deploy/web/control_plane/persistence/schema.py` 的 `SCHEMA_SQL` 和增量升级逻辑生成的列集合与快照相同。旧 `jobs` 的六个 `ci_*` 字段在末尾，新建库放在 `payload_json` 前。旧 `verified_proofs.ci_backend` 在末尾，新建库放在归档列前。 | 保留作业、事件、提交、证明、票据和审计编号。按列名读写，保留 `idx_jobs_desk_sub` 对 JSON 的表达式索引，运行环境须支持 SQLite JSON 函数。 |
| 社区 11 张、设备 2 张、管理 4 张 | `deploy/sponsors.py` 的新建表把 `sponsor_logos.kind` 放在 `website` 后，快照位于 `owner_avatar` 后。`deploy/web/logo_publication.py` 只在预发环境创建 `mirrored_cdn_logos`，还兼容部分历史 `sponsor_cdn_*` 账本，本批没有这些表。 | 不按列位置搬运。出现未登记的环境专用表或历史账本时，停止并核实来源与映射。保留 `device_starts.rowid`，设备授权失败会按这项标识撤销限流记录，见 `deploy/github_identity.py`。 |
| 13 个研究桌 | `verdicts.sqlite3` 对应 `goldbach`，其余文件名去扩展名对应 `desks.slug`。13 桌的 `goldbach_leases` 都有 38 列，包含三种顺序。所有桌都缺少 dev 在 `deploy/web/desk/schema.py` 新增的 `consumed_recover_challenges`。 | 缺失的找回凭据表建空结构，已有的消费记录须完整保留。不能从本批推断后来签发的挑战是否已消费。正式切换时需覆盖仍有效的挑战并验证重复使用被拒。 |
| 研究桌历史表 | `dynamic_routes`、`dynamic_tasks`、`dynamic_task_audit` 在 11 桌存在，`goldbach_baseline_replays` 在 8 桌存在。 | 保存每桌原表清单，区分原表不存在与原表存在但为空。保留旧记录，不由当前平台的任务列表反推。 |
| 活动 8 张、图谱 3 张 | 对照 `deploy/web/desk/schema.py`、`deploy/web/storage.py` 和 `deploy/web/graph.py`，表列与 dev 一致。本批有 65 条展示租约和 2,786 条积分，其中 2,636 条已无当前租约。 | 租约到期后积分仍然有效。保留整笔流水和 `(lease_id, hour_index)` 唯一约束，不得为清理展示而级联删除积分。图谱的边没有声明外键，另查两端节点。 |

## 基线下必须检查的应用路径

1. **统一连接和启动流程。** `deploy/server.py` 创建多个 `Desk` 和账号库，`deploy/desk.py` 再按路径推导展示库与管理库。`PlatformStore.__init__` 建表、写默认桌、重建证明索引，`init_desk_db` 还回填租约。改造时要把三库位置与文件目录分离，显式传入桌号，给所有写连接开启外键检查。核心库内的跨模块更新应共用一个事务和连接，避免多个写连接互等。只读试查须绕开上述启动写入。
2. **逐桌隔离所有查询。** `deploy/web/desk/sqlite_util.py` 的快速同步、`deploy/reductions.py` 的目录缓存与递归查询，以及 `deploy/web/desk/{claim,verdicts,auth_recover}.py` 都依赖旧文件隔离。检查读取、更新、删除、冲突处理、关联、分组和缓存键的桌号。显式写列名。桌内 `reductions` 改查 `desk_reductions`，平台 `reductions` 保持原名。`deploy/web/control_plane/bridge.py` 同时访问这两种结构，不能全局替换。重写 `migrate_task_records_between_desks`，保留来源桌的历史，不得把合库后的整表当成单桌再次复制。
3. **按桌分配编号和核算奖励。** `deploy/web/desk/verdicts.py` 中的轮询、分页与最近记录及 `claim.py` 的排序要使用桌内 `lease_seq`。同一写事务内更新 `desk_sequences` 并显式写入新编号，覆盖租约、奖池、调分、额外证明与历史审计。同步改造 `deploy/credit_points.py`、`deploy/record_additional_proof.py` 的 `lastrowid` 假设和 `deploy/ban_actor.py` 的按文件遍历。`rewards.py`、`scoring.py`、`deploy/web/board.py`、`deploy/web/share.py` 查询两张奖励视图时须限定桌号，同桌关联奖池、份额和回执，按原分子分母入账。
4. **实现跨库待办和回执。** 当前 `bridge._release_closed_task_leases` 分别提交释放与展示删除，并吞掉部分 SQLite 异常。改为在核心事务内关闭任务、释放正式租约并写 `core_outbox`。消费者须核对桌号、题号、命题摘要、旧租约号和版本，在活动事务中按事件号去重、登记 `op_receipts`，再确认处理进度。迟到事件不能删除新租约。`deploy/web/desk/display.py` 的续租、整小时发分、请求回执及 `activity_outbox` 应同事务完成。现有展示表没有独立版本列，需先定义版本与幂等协议、重试和积压告警。预建空表不会自动提供这些能力。首阶段保持缓存发布关闭。
5. **同步更新周边读写端。** 账号登录、赞助与订单、内容发布、管理命令及快照同步仍使用旧路径。检查 `deploy/zhihu_oauth.py`、`deploy/donations.py`、`deploy/web/logo_publication.py`、`ops/afdian.py` 和 `ops/snapshots/`。禁止为了导出公开数据而复制整个核心库，需显式限定可导出的表和字段。同步脚本、回调与后台作业都要参与停写和单写端切换。

## 本批不能证明的事项

- 备份未提供 `ip-count.key`。`deploy/web/storage.py` 会在缺失时生成新的 32 字节密钥，导致访客摘要失去可比性。正式切换需单独安全保留原密钥，校验后再启动统计。按原 UTC 日期和链接白名单核对累计与每日数据。
- 本批未提供证明文件、上传包、题库版本文件和完整配置，无法独立复核外部文件摘要。图谱元数据的构建时间为 `2026-12-07T15:28:37Z`，包含 3,348 个节点和 1,838 条边。它不含题库提交号。正式接入需将只读图谱与相同版本的题库、依赖覆盖层及证明索引一起核对和回退。检查 `ops/runtime.py` 的图谱缓存回退，避免静默换图。
- 仍需在隔离副本上重放跨桌切题、重复回调、找回凭据二次使用、撤销绑定、订单重试、整小时续租、超时与 UTC 换日，并验证新写入、修改和删除后能反向恢复。启动回填或测试写入也算新写入。只要发生过新写入或无法排除该情况，就保全最新状态，不得用旧快照覆盖新账。
