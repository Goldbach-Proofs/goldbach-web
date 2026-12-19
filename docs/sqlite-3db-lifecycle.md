# 三库工作副本的关题、重开和心跳

以下手工命令仅在本地独立工作副本运行。网站放行由[维护入口](phase1-maintenance.md)创建和管理工作副本。迁移成品、老库、备份和图谱都不参与写事务。关题和重开分三次提交，允许中断，不提供跨库的原子可见性。

## 准备和复测

从仓库根目录运行，使用 Python 3.10 以上及支持 JSON、RETURNING 的 SQLite。将两个环境变量指向已经停写并通过验收的迁移批次和一个尚不存在的新目录。

```sh
export MERGED_DIR='/path/to/已验收三库'
export WORK_DIR='/path/to/新的本地工作副本'
python3 -B ops/prepare_sqlite_3db.py --merged-dir "$MERGED_DIR" --output "$WORK_DIR"
python3 -B -m unittest discover -s tests -t . -p 'test_sqlite_3db_lifecycle.py' -v
```

准备工具核对成品与报告摘要，复制到独立暂存目录，再显式调用 `initialize_working_copy(directory, confirm_working_copy=True)`。初始化只接受停写、无旁文件、DELETE 日志模式的独立副本。它在一次离线 ATTACH 事务内为两库写入同一批次号并建立协议对象。准备工具接着对比迁移前已存在的所有列、序列和只读图谱，切换两库到 WAL 后发布工作目录。初始化会拒绝成品标记、链接库或重复初始化。不要手工去除保护标记、复制单个库覆盖另一个批次或把旧服务指到工作副本。

运行时 `Lifecycle(directory)` 校验两库的批次号，逐操作打开短连接。读连接用 `mode=rw` 加 `query_only=ON`，便于系统 SQLite 在首次读取 WAL 时创建必要的旁文件。写连接显式启用外键、FULL 同步及 `BEGIN IMMEDIATE`。各提交只锁一个库。目录需保持私有，运行中禁止替换文件。每进程同批次最多四次展示请求并行进入查询和写入，跨进程仍靠 SQLite 写锁和版本校验。

## 协议和使用

只把服务端授权后的操作交给本模块。实际 Desk 可通过 `Desk.from_three_db(directory, gaps, secret, slug=desk)` 使用。原有 `DisplayMixin` 先验签，注入属性为 `three_db_lifecycle`。直接调用 `Lifecycle.display` 的代码必须先验证用户身份。这里没有新增 HTTP 接口、部署开关或常驻重试进程。

以下函数供本地管理代码调用。调用方在接收操作时固定桌、题、版本、原因和事件号。重试同一请求时原样传回，禁止现场重查版本并替换旧请求的预期版本。

```python
from deploy.web.desk.three_db_lifecycle import Lifecycle

def close_task(directory, desk, gap, event_id, expected_rev):
    service = Lifecycle(directory)
    return service.close(desk, gap, event_id=event_id, expected_rev=expected_rev,
                         reason="local-review")

def reopen_task(directory, desk, gap, event_id, expected_rev):
    return Lifecycle(directory).reopen(desk, gap, event_id=event_id,
                                       expected_rev=expected_rev)
```

- `ticket(desk, gap)` 返回桌、题、摘要、`status`、`task_rev` 与绑定来源。版本从 1 开始，每次关题或重开加 1，同题同摘要重开也使用新版本。重开应使用新的事件号和已关闭的版本。
- `begin_close(...)` 只提交第一步。随后调用 `process(event_id)` 推进该事件。`close(...)` 和 `reopen(...)` 自动走完三步。事件号全库唯一，同号异内容拒绝。精确重放返回当时的结果，当前状态另查 `ticket`。
- 中断后执行 `Lifecycle(directory).recover()`，按序处理 `core_outbox` 中本协议未完成的记录。首次提交前中断时没有待办，需调用方重发同一请求。遇到回执冲突、摘要或版本异常则停止并保留现场，人工核对两库，禁止手工标为成功。所有未决项应在继续演练前处理。回执和待办需成对保留。
- `display("register", uid=..., handle=..., desk=..., gap=...)` 可附原始 `ticket` 来拒绝跨版本的迟到请求。跨桌切换用 `"switch"` 并附本人旧 `lease_id`，续租用 `"renew"` 和本人当前 `lease_id`。显式 `now` 为服务端给定的固定时刻，适合复测。直接调用省略 `now` 会在取得活动写锁后再次读时钟。

| 提交 | 关题 | 重开 | 故障恢复 |
| --- | --- | --- | --- |
| 核心意图 | open → closing，递增版本并写待办 | closed → opening，递增版本并写待办 | 新请求读到过渡态就拒绝，已提交需裁决的回调仍能继续 |
| 活动确认 | 旧版本改为新版本 closed，只删除同桌、题、摘要、旧版本的展示租约 | 活动端进入新版本 open，核心此时仍拒绝领题 | 在同一活动事务写入含请求哈希的 op_receipts，丢确认可重复读取 |
| 核心完成 | 核验活动回执与版本，释放无提交、无回执、无核验或积分记录的原版本正式租约，写 closed | 核心写 open 后才允许新版本领题 | 状态与 processed_at 同事务提交，重放不会再次清理 |

**截止口径**　在核心进入 closing 前已读到 open 的在途心跳，若先拿到活动写锁，仍可在活动封锁前按旧规则结算。其后活动事务必须等这次提交才可确认。活动封锁生效后，所有旧版本写入都会被拒绝，核心最终 closed 后不会再为旧版本新发心跳积分。已有小时积分和已提交待裁决记录始终保留。关题请求到达时间不作为追溯扣分时间。未提交且只有奖池编号的租约可以释放，奖池与已登记回执原样保留。

## 绑定、保护和限制

- 工作副本为平台任务、正式租约和展示租约增加 `task_rev`，为平台任务增加 `closing_event`。核心的 `lifecycle_tasks` 视图统一平台任务与 `lifecycle_cut_tasks`，活动的 `task_fences` 保存可写版本及摘要。正式领取由同一核心事务查版本再插入，触发器核对同桌开题、摘要、状态、版本和拆题活跃关系，并拒绝改写已绑定的身份。正式提交也会复核，已提交工作仍可写入裁决。
- 无平台行的旧拆题需同时满足同桌开题、live 父关系、dev 描述解析、按桌与命题计算的题号一致、未停领且无反驳。其他仅有动态表、移桌、摘要不符或无开题证据的项目不能凭题号猜测归属。见 `workspace.json` 的 `unmapped_tasks`、`unmapped_leases`、`mapped_formal_leases`、`legacy_cut_bindings`。未绑定租约保持原值，版本为空，不自动删除、挪桌或补分。若未绑定的展示行占用 UID，需要先独立核实归属。
- 心跳验证用户、桌、题、摘要、版本、180 秒有效期、奖池截止以及本地可见的已解决状态。每满 3600 秒在续租同一事务记分，按 `(lease_id, hour_index)` 防重。切题与续租不转移旧积分。此逻辑沿用历史明细和累计小时字段，未修复历史账目。展示人数在活动封锁前仍可能包含旧版本用户。
- 该协议只覆盖通过这些入口执行的关题、重开和租约操作。新建、移桌、改命题、变更奖池截止或外部反驳状态不自动生成新版本，禁止运行中使用旧管理路径直接改库。转移和重开也不会清除已接受证明、既有反驳或已过期奖池。未经版本绑定的全新 register 只表达“申请当前版本”，无法识别同内容的旧网络请求。当前协议未提供通用消息总线、灾备恢复或生产 HTTP 切流。

测试在临时目录创建真实目标表和两个 WAL 文件。在三次提交前后各强制退出一次子进程，再验证恢复、幂等、完整性及外键。另覆盖同题多人、跨桌切换、旧回执冲突、重开中断、整点并发、截止时刻、迟到心跳、正式租约和拆题保护。
