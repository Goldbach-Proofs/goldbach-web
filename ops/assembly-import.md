# 登记自建 CI 已核验、已合入的 Lean 组装库

此流程只登记非任务型 `Conjectures.*.Assembly.*` 库。它不受理任务证明、不改变普通用户的导入或提交上限、不开放 HTTP 接口。它不生成任务、提交、积分、认领、作者或结算回执。任务证明仍须通过原有判题与冻结声明匹配流程。

## 前置条件

1. 仓库主审核本次 PR 的固定 `head`，杭州自建 CI 核验全部组装源码、外部依赖闭包及下游导入，完成正式合并后签发回执。仅使用受信 CI 产生的原件；本机编译、手填 JSON、GitHub 检查结果均不等同于回执。导入端验证 CI 签名，不在线调用 GitHub，也不独立证明 Git 历史。操作员须核对合并提交仍在 `main`，各模块源码未变化，审计记录及审批对应同一 PR 与提交。
2. 回执沿用 `import_owner_proof` 的签名封装和服务内 CI v4 密钥，独立域 `goldbach-assembly-v1` 后接一个 NUL 字节。正文固定字段：`repo`、`pr`、`owner`、`head`、`merge`、`base`、`approval_id`、`assembly_root`、`exports`、`support`、`audit_sha256`。`exports` 只含新组装根下的模块，`support` 只含根外、已随本次核验且已合入的完整 Conjectures 依赖。两者均为完整模块名到小写源码 SHA-256 的映射。签名文件仅通过受限管道送入标准输入；不得在日志、命令行或仓库写入密钥或回执正文。
3. 使用已部署此版本的正式活动容器，避开发版切槽、维护和数据迁移窗口。核对生产写入授权和当前工作集；禁止直接编辑数据库、目录快照或 CDN 索引。

## 操作与验收

在容器中，以下两次使用同一份只读签名回执。默认只读；显式 `--apply` 才允许写入。

```sh
python -m ops.import_assembly --dry-run < /protected/assembly.receipt
python -m ops.import_assembly --apply < /protected/assembly.receipt
```

- 核对 `pr`、`merge`、`new_exports`、`new_support` 和 `reused`。例如 475 份新组装与 739 份依赖中，若 724 份已登记、15 份 Liuxiv 旧依赖未登记，应新增 475 和 15，复用 724。实际以当前索引与数据库为准。所有同名异哈希、未归档记录和与未登记任务或拆题保留模块冲突的项均拒绝；先调查，不覆盖原记录。
- 同一事务按主键查重、批量补缺并记录合并 SHA、PR、审计摘要、审批和 `lib:assembly:` 来源。已有贡献不改写。回执只有指纹，不向提交附件库伪造源文件；源码以合并后的证明仓为准。
- 发布校验只将与导入器输出完全一致的 `assembly-v1` 行按归档指纹处理：核对非任务归属、来源 PR、提交、审批、审计摘要、模块角色、入口及单项源码指纹。签名在导入时验证，数据库不保存签名原件，发布时不联网重验。普通证明和待核验附件仍须检查本地文件大小及摘要；不可给缺文件的普通记录加前缀来代替修复。
- 事务成功后才从已提交记录重建控制面索引，原子发布并回读。`overlay_sha256` 是控制面增量索引摘要，不是合并基线后的公网摘要。磁盘异常、发布竞态或切槽时先确认当前写入授权，重新预检并重放同一回执以修复；不应手工删除记录。重复执行新增应为零。
- 待正式 CDN 同步后，逐项比对 `/verified-imports.json` 的完整模块名与源码哈希，使用标准参与者 CLI 预检、独立下游导入和自建 CI 核验测通。不可只凭本命令的退出码宣称已对外开放。

本地测试：`python -B -m unittest tests.submissions.test_import_assembly`。提供隔离的 `GOLDBACH_TEST_POSTGRES` 时另测 PostgreSQL；不使用线上数据库。
