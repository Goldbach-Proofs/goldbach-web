# ProofMesh 贡献榜接入

关联 [ProofMesh #507](https://github.com/ProofMesh-org/ProofMesh/issues/507)。缺少任一服务配置时，两个接口均返回 404。主站只信任指定服务确认的 GitHub UID、登录名、有效活动和贡献权重，使用研究台自己的租约、核验和计分记录决定是否发分。接入服务的凭据有代报能力，只能交给受控同步进程。与 CI、上传和用户登录的凭据分开管理。

## 启用

先在预发完成检查，按仓库 CI 流程从 dev 发布。每个环境单独配置 GOLDBACH_PROOFMESH_UID（集体提交账号的 GitHub 数字 ID）与 GOLDBACH_PROOFMESH_SECRET（两端专用随机密钥）。凭据由服务环境注入。客户端只连接主站 HTTPS 入口。两端需要同步时钟。移除凭据可停止新写入，已发积分仍显示。

旧版独立研究台由原有初始化流程创建附加表。新三库工作副本离线初始化时建立表。已绑定的 SQLite 三库需要由管理员在确认停写、备份并进入维护后执行 `python -m ops.proofmesh_points --state-dir "$STATE_DIRECTORY" --environment staging`。该命令通过 phase1_writer.offline_update 准备候选副本，按既有恢复手册验收和放行，禁止对运行库直接执行 DDL。已有 PostgreSQL 核心库的站点需在切换前完成含新增表和按桌视图的受控迁移。未升级的旧副本仍可读取已有榜单。

## 服务端接口

两条 POST 请求均发送 JSON，X-PM-Time 为 Unix 秒。X-PM-Signature 为 HMAC-SHA256 十六进制摘要，输入依次为 POST、路径、时间戳、原始正文，字段之间使用一个换行。验签时钟偏差上限 15 秒。批次重试重新签名。主站沿用租约及小时唯一性和按桌唯一的提交回执保证重复投递不增加奖励。

- `/api/internal/proofmesh/heartbeat` 每批最多 100 个 UID。start 列表每项含 uid、handle、desk、gap，切题带本服务上次收到的 lease_id。renew 列表仅传租约编号。站内个人报备优先，同题也不接管。正常返回 ok，变化项按 UID 放入 changes，已失效的租约列入 inactive。计时、单活、封禁、到期及关题沿用原处理流程。proofmesh_reports 保存本服务租约及其获奖小时数，个人接管后不再累加来源。
- `/api/internal/proofmesh/distributions` 接受 desk、gap、run_id、submission_id、version（1）、total（正整数总权重）、members（UID、登录名、正整数权重三元组数组）。核验集体账号的正式证明和回执。主站按实际合格行或奖池代表回执计算份额，逐 UID 向上取整。未绑定权重留在分母中，补绑仅能追加到剩余额度。已分配的原始份额从集体账号扣除，取整差额由主站承担。返回 pending、no_credit 或 posted，成功回执携带精确原始分数、各人所得与生效时间。重复请求不会累计积分。来源修正时总榜和小时榜按当前数据重新计算，原始解题数与模型归属不变。

公开 /api/rankings 的 points 已含分账。proofmesh_points 是来自 ProofMesh 的合计，分解为 proofmesh_solve_points 和 proofmesh_heartbeat_points。原 heartbeat_points 仍含所有保底分。前端扣除代报部分后单列其他保底，未新增浏览器请求。独立的控制面 /api/v1/rankings 保持原有语义。

## 验收

检查总榜和小时榜的中文及英文显示。覆盖同 UID 多实例、个人接管、过期、同一小时重试、共享池未决、同一提交重复分配、补绑和撤销。确认分配前后总解题数及模型榜不变。运行 bash ops/check.sh，预发发布后核对 /health 的 site_revision。
