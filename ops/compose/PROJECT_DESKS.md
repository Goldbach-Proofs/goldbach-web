# 工程制研究台发布与验收

工程制是逐台开启的协作方式。普通题库继续沿用原来的接口和计分。下文用 `liuxiv` 示范如何把一个已有公开研究台接入工程制。

## 1. 先上线预览

1. 通过现有管理流程登记研究台，检查其在业务库 `desks` 中为公开状态。保留历史任务、已有文件和积分。PostgreSQL 使用现有核心库的 `control_plane_settings` 和积分流水，应用账号无需建表。
2. 在 [项目注册表](../../deploy/web/projects.py) 中添加同名条目。填写中英文标题、论文版本与原文地址、仓库全名、独立 Lean 根路径和三种可兼任的角色。如已建立讨论主帖，在 `discussion` 配置主帖 `url`、研究台标签 `desk_label` 和类型标签 `type_label`。普通讨论不触发审批或积分。初始阶段设为 `preview`。只有注册表中的项目才会使用工程台入口和专用加入提示词。
3. 在证明仓库确认主分支为 `main`，包含核验工作流 `.github/workflows/project-desk.yml`、`tools/project_desk` 和支持工程模块的 Lean 核验器。路径采用 `lean/Conjectures/<Name>`，名称以英文字母开头，后接英文字母、数字或下划线。不同工程台使用不同根目录。
4. 通过功能 PR 合入 `dev`，核对 `web/checks`、`staging/health` 和预发 `/health` 的 `site_revision`。检查 `/api/v1/projects/liuxiv?lang=zh` 与英文版中的论文、提示词和路径。用浏览器或支持 gzip 的客户端。预览允许加入和阅读分工，关闭认领、提交。未接入的普通研究台在工程接口返回 404。

## 2. 配置单仓库 GitHub App

同一证明仓库中的多个工程台可共用同一个专用 App。当前服务进程读取一组 App 和安装凭据。使用其他仓库须单独安排安装和运行环境。

- 只在获准的证明仓库安装，使用 **Only select repositories**。本试点仅限 `CGandGameEngineLearner/goldbach-proofs`。App 是仓库级授权，程序在登记和核验时进一步限制目录。
- 按 [GitHub 客户端](../../deploy/web/control_plane/project_github.py) 配置仓库权限。Contents、Actions、Checks、Issues 读写，Pull requests 只读，Metadata 只读。保持 Webhook 关闭。使用轮询读取独立账号的 GitHub PR 审查。
- 在证明仓库的 Actions **变量**中设置 `PROJECT_APP_ID` 为 App ID。核对其与官网端一致，核验脚本以此识别审查检查的签发者。安装编号与 App ID 是两个不同的值。
- 在服务器核实安装归属、选择范围和可见仓库列表。确认可见仓库仅有目标仓库，工作流启用，主分支可读，仓库允许 squash 合并。保留仓库自身的分支保护。预发不使用生产安装凭据。

## 3. 只启用指定研究台

按照[官网发布流程](../../.agents/skills/goldbach-web-release/SKILL.md)备份服务器环境文件，由维护者在生产机配置 `/etc/goldbach-web-compose/prod.env`，仅 root 可读写。确认部署机 Compose 的 web 服务与[仓库模板](compose.prod.yaml)都透传下列变量。

| 变量 | 配置内容 |
| --- | --- |
| `GOLDBACH_PROJECT_WORKER_ORIGIN` | 与目标环境的 `PUBLIC_ORIGIN` 完全一致 |
| `GOLDBACH_ACTIVE_PROJECTS` | 允许认领的研究台标识，用英文逗号分隔，试点仅填 `liuxiv` |
| `GOLDBACH_PROJECT_APP_ID` | GitHub App 的数字编号 |
| `GOLDBACH_PROJECT_INSTALLATION_ID` | 指定仓库安装的数字编号 |
| `GOLDBACH_PROJECT_KEY_B64` | App 的完整 PEM 私钥经 Base64 单行编码后的值，按私钥保管 |

禁止将密钥放进 Git、PR、日志、命令行参数或截图。生产切换前核对 `main...dev` 完整差异。通过 `dev` 到 `main` 的 PR 发布，等待部署机验证候选槽和交接。已运行的容器不会自动读取修改后的环境文件。核验 `/health` 版本和工程接口的 `phase`，两项都要检查。初始化失败时项目停留在预览，后台会重试。

## 4. 用首个真实任务验收

1. 参与者使用同一加入提示词，运行 `goldbach-cli project join liuxiv` 与 `goldbach-cli project work liuxiv` 查看可选工作。每个账号可兼任三种角色，`actions` 为可选操作，`action` 仅作建议，`review_queue` 排除本人的 PR。续期使用 `goldbach-cli project heartbeat liuxiv`。
2. 架构者使用服务器分配的编号和文件名，只新增一个任务 JSON。填写唯一的数学模块名 `module`（例如 `GlobalFunctionField`）。服务检查格式、在审公告和主分支重名，审查者核对数学含义并拒绝人名或编号。写明论文地址、页码、数学目标、已发布的前置任务编号和验收条件。用 `template.plan` 分析整篇论文与估算工作量，明确 Lean 签名和单次 PR 的行数、文件数、含依赖模块数、编译与可信回放耗时。根据 `ci_limits` 拆分，先统一定义再解锁后续任务。每次推送后都执行 `goldbach-cli project submit liuxiv <PR号>`。等待审查者核对最新提交并在 GitHub 提交带证据的审查。合入后核对 Issue 原文链接和项目进度。
3. 开发者领取前置已完成的任务，使用 `goldbach-cli project claim liuxiv <任务编号>`。在研究台根目录直接新增 `task.single_file` 或在 `task.directory` 下新增 Lean 文件，二者互斥。账号只用于归属和审计。通过 `work` 的 `module_index` 和 `dependency_imports` 查找已合入文件的完整导入语句，如 `import Conjectures.Liuxiv.GlobalFunctionField`。PR 正文按 `required_pr_body` 填写，保留关联 Issue 的首行。新公告要求填写声明位置、命题对齐证据和本地检查结果。推送后登记 PR，修改报告也要创建新提交并重新登记。旧公告沿用原正文格式。只有合入后才标记完成。
4. 任一已加入的其他账号在有效会话内对照已批准的任务版本逐条检查。仅使用独立账号在登记后对最新提交作出的 GitHub 审查。公告上架与成果进入 CI 均须至少一个其他账号给出附依据的批准。普通评论和自审无效。换提交后重新登记和审查。成果在独立批准后才触发 `Project desk verification`，核验通过再合入。
5. 对照 Issue 关闭状态、项目文件和后续任务解锁状态。每个合入 PR 的作者和首位有效批准者各计 1 分。轮询重试不得重复计分。核对未接入的普通研究台仍使用原流程。

主分支频繁更新时，只有可验证的其他研究台新增 Lean 模块能沿用核验结果。涉及原有文件、当前研究台、工具链、工作流或比较不完整时均需重新核验。排障时核对 PR、提交、审查、工作流运行和最新主分支。避免手工合并任务或伪造审查回执。

## 5. 关闭与恢复

从启用列表移除目标研究台，通过发布流程重建服务，确认项目恢复预览。保留原有公告、成果、依赖、积分和密钥以外的审计记录。已派发的 GitHub Actions 运行和已打开的 PR 需单独核对。怀疑密钥泄露时，立即由维护者暂停对应安装或撤销受影响的密钥，轮换后重新核对授权范围、工作流和项目状态。
