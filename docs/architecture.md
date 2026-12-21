# 仓库结构与重构路线

修改 v1 接口时，从[路由表](../deploy/web/control_plane/routes/__init__.py)按 HTTP 方法和路径定位处理函数。修改任务、研究台或令牌的持久化逻辑时，从[存储模块](../deploy/web/control_plane/persistence/)定位对应方法。排查提交、回调或归档时，先认清数据库事务、文件写入和旧研究台同步各自的边界。

## 目录索引

| 改动对象 | 源码入口 | 首选验证 |
| --- | --- | --- |
| HTTP 服务、站点装配、切槽 | [ops/runtime.py](../ops/runtime.py)、[deploy/server.py](../deploy/server.py)、[ops/phase1_gate.py](../ops/phase1_gate.py) | [运行时](../tests/operations/)与[切槽测试](../tests/storage/test_three_db_release.py) |
| 原站 GET、POST 和研究台 | [deploy/web/](../deploy/web/)、[deploy/desk.py](../deploy/desk.py)、[web/desk/](../deploy/web/desk/) | [站点](../tests/site/)、[研究台](../tests/research/)、[历史兼容](../tests/legacy/) |
| v1 管理、任务、令牌、评分 | [control_plane/routes/](../deploy/web/control_plane/routes/)、[control_plane/persistence/](../deploy/web/control_plane/persistence/) | [控制平面](../tests/control_plane/) |
| 提交、CI 回调、证明归档 | [routes/submissions.py](../deploy/web/control_plane/routes/submissions.py)、[store.py](../deploy/web/control_plane/store.py)、[bridge.py](../deploy/web/control_plane/bridge.py) | [提交与归档](../tests/submissions/)、[跨数据库 HTTP 场景](../tests/storage/_http_contracts.py) |
| 三库迁移、PostgreSQL 适配 | [ops/sqlite_3db/](../ops/sqlite_3db/)、[ops/postgres_core/](../ops/postgres_core/) | [存储](../tests/storage/)和[三库运行手册](sqlite-3db.md) |
| 原站资源和参与提示词 | [deploy/src/](../deploy/src/)、[prompts.py](../deploy/web/prompts.py)、[build_assets.py](../tools/build_assets.py) | [Node 测试](../tests/frontend/)与构建一致性检查 |
| 管理控制台 | [admin/](../admin/) 维护源码，[deploy/admin/](../deploy/admin/) 保存发布产物 | `admin/` 下的 `npm run check`、`npm test`，详见[控制台手册](admin-console.md) |
| 合成数据基准 | [benchmarks/](../benchmarks/) | 记录数据规模、运行次数、机器环境和结果分布 |

公开 React 站点由 [goldbach-frontend](https://github.com/Goldbach-Proofs/goldbach-frontend) 维护，命令行工具由 [goldbach-proofs-cli](https://github.com/Goldbach-Proofs/goldbach-proofs-cli) 维护。这里保留原站页面、接口和兼容测试。[前端 API](frontend-api.md) 记录跨仓调用约定。

## 从请求到存储

```mermaid
flowchart TD
    Runtime["ops/runtime.py"] --> Site["deploy/server.py"]
    Site --> Legacy["原站 handler_get / handler_post"]
    Site --> Plane["ControlPlane.handle_request"]
    Plane --> Dispatch["routes.dispatch"]
    Dispatch --> Handler["按业务划分的处理函数"]
    Handler --> Store["PlatformStore"]
    Handler --> Bridge["bridge.py"]
    Store --> Domains["persistence 中的领域方法"]
    Store --> Data["SQLite / 三库 / PostgreSQL 适配"]
    Domains --> Vault["证明文件与 verified-imports.json"]
    Bridge --> Store
    Bridge --> Desk["Desk 与榜单缓存"]
    Legacy --> Desk
```

图中的箭头表示调用或依赖方向。存储模块中的方法都在同一个 `PlatformStore` 实例上运行。一次 HTTP 请求可同时涉及存储和研究台同步。

### 增加或修改接口

1. 在 [routes/__init__.py](../deploy/web/control_plane/routes/__init__.py) 注册方法和路径。固定路径优先匹配，动态路径使用 `fullmatch`，捕获组按顺序传给处理函数。`HEAD` 复用 `GET` 的匹配逻辑。
2. 在 `general`、`tokens`、`desks`、`tasks`、`ratings`、`exchange`、`hard_flags`、`submissions` 中选对应模块。[Request](../deploy/web/control_plane/routes/request.py) 提供查询、身份和请求体辅助方法。每条路由决定权限和读取顺序。
3. 保留 [router.py](../deploy/web/control_plane/router.py) 的协议处理。路径解码、错误映射、重试提示以及未读请求体的连接处理需要成组验证。旧客户端的 `POST .../delete` 从 JSON 获取原因，`DELETE` 还允许查询参数回退。
4. 在 [test_routes.py](../tests/control_plane/test_routes.py) 或对应业务测试中覆盖成功与失败路径。检查状态码、响应字段、所需权限、请求体消费和连接关闭行为。跨 SQLite 与 PostgreSQL 的共同行为可放进 [HTTP 测试契约](../tests/storage/_http_contracts.py)。

### 修改存储

- [store.py](../deploy/web/control_plane/store.py) 持有连接、锁、读缓存和 `_tx()`，并保留提交与队列的协调逻辑。事务成功后的缓存失效、回调与三库任务状态同步有明确顺序，修改时要核对失败恢复路径。证明接受先提交，影响力积分随后由 `_settle_impact_after_commit` 单独结算。拆分时应保留这两个事务的顺序及失败隔离。
- [persistence/](../deploy/web/control_plane/persistence/) 中的 `schema`、`tokens`、`desks`、`tasks`、`assemblies`、`vault`、`hard_flags` 分别承载对应领域。混入类共享宿主的事务上下文，不能单独实例化来另开一次写入。[组合测试](../tests/control_plane/test_store_composition.py) 会检查跨模块方法重名及公共导出身份。
- [errors.py](../deploy/web/control_plane/errors.py) 定义 `StoreError`。旧调用方仍可从 `control_plane` 或 `control_plane.store` 导入。对真实文件写入做故障注入时，替换 [vault.py](../deploy/web/control_plane/persistence/vault.py) 的原子写入函数。
- [bridge.py](../deploy/web/control_plane/bridge.py) 负责研究台与控制平面之间的状态同步。核验事件、归档回执、存量证明恢复分别有重放语义。用单条 HTTP 成功响应无法证明积分只发放一次，还需断言数据库记录和重放结果。

## 路径迁移与本地检查

Python 测试保留原文件名，按业务放入 `tests/<领域>/`。可用 `git ls-files 'tests/*/test_desk.py'` 查找移动后的模块。共享数据和临时服务位于 [tests/support/](../tests/support/)，固定样本位于 [tests/fixtures/](../tests/fixtures/)。另一个测试模块需要同一场景时，提取共享函数或夹具，避免引入整组测试。

| 旧入口 | 现在的入口 |
| --- | --- |
| `tests/test_control_plane_integration.py` | [tests/control_plane/test_control_plane_integration.py](../tests/control_plane/test_control_plane_integration.py) |
| `deploy/test_desk.py` | [tests/legacy/test_desk.py](../tests/legacy/test_desk.py) |
| `deploy/tests/*.test.cjs`、`*.test.mjs` | [tests/frontend/](../tests/frontend/) |
| `deploy/_legacy_cli_fixture.py` | [tests/legacy/_legacy_cli_fixture.py](../tests/legacy/_legacy_cli_fixture.py)，只用于历史兼容测试 |
| `tests/legacy_runtime_fixture.py` | [tests/support/legacy_runtime.py](../tests/support/legacy_runtime.py) |
| `ops/bench_<名称>.py` | `benchmarks/<名称>.py`，涵盖榜单、控制台、任务、队列、派单和 PostgreSQL 适配 |
| [ops/benchmark_sqlite_3db.py](../ops/benchmark_sqlite_3db.py) | 路径保留，供三库快照对照使用 |

在仓库根目录使用 Linux、Python 3.13、Node.js 22 和 Git。安装 `requirements.txt` 中的依赖后，按需运行以下命令。

```sh
# 快速检查本次重构涉及的公共入口
python3 -B -m unittest tests.operations.test_repository_layout \
    tests.control_plane.test_routes tests.control_plane.test_store_composition
python3 tools/build_assets.py --check
node --test tests/frontend/*.test.cjs tests/frontend/*.test.mjs

# 全量 Python、Node 和资源检查
bash ops/check.sh

# 独立管理台，在可用的浏览器环境中运行
(cd admin && npm ci --no-audit --no-fund && npm run check && npm test)

# 用小规模合成数据验证基准脚本能完成一次运行
python3 benchmarks/task_reads.py --tasks 400 --flags 20 --cuts 6 --runs 2 --no-memory
```

[ops/check.sh](../ops/check.sh) 使用 `python3 -m unittest discover -s tests -t . -p 'test_*.py'`。新建 Python 测试子目录时加入 `__init__.py`。新建原站 Node 测试时使用 `tests/frontend/*.test.cjs` 或 `*.test.mjs`。[目录测试](../tests/operations/test_repository_layout.py) 检查这些约定。原站新增 JS 或 CSS 源文件后还要更新构建清单，[模块测试](../tests/site/test_web_modules.py) 会发现遗漏的源文件。

**可选集成条件。** `GOLDBACH_TEST_POSTGRES` 指向可丢弃且允许建测试角色和 schema 的 PostgreSQL 17 实例。请勿使用线上数据库。二维码往返测试需要 `rsvg-convert` 和 `zbarimg`，Compose 配置检查使用 PyYAML。部分测试依赖 Unix 套接字和文件锁，Windows 上可用 WSL。

大题库测试需要 OpenSSL 和包含 `gaps.json`、`problems.json` 的独立目录。跨仓测试还需要匹配的旧 CI 代码。可用 [README 中的上游基线](https://github.com/CGandGameEngineLearner/goldbach-proofs/tree/5434804ef9bec40816ca6d4a1642182a5bdf5615) 复现历史快照，避免跟随上游默认分支的目录变动。只有对应 Lean 工具链、Mathlib 缓存和 `checklemma` 均已构建时才开启 `GOLDBACH_TEST_LEAN=1`。

```sh
# UPSTREAM 指向匹配的独立上游检出目录
GOLDBACH_TEST_DATA="$UPSTREAM/research" GOLDBACH_TEST_CI_TREE="$UPSTREAM" \
    python3 -B -m unittest tests.legacy.test_desk_scale tests.legacy.test_cut_refute \
    tests.legacy.test_landau tests.legacy.test_metrics tests.legacy.test_track tests.legacy.test_workbench
```

## 为什么先拆路由与存储

基线为 `dev` 的 [666a5bf](https://github.com/Goldbach-Proofs/goldbach-web/commit/666a5bf)。按第一父提交回看 100 次主线变更，`store.py`、`router.py`、`bridge.py` 分别出现在 34、29、19 次变更中。以下为本轮拆分前后的静态对照。行数按源码物理行统计，函数从定义行计到最后一条语句。

| 观察项 | 基线 | 拆分后 |
| --- | ---: | ---: |
| `store.py` 行数 | 6,603 | 2,650 |
| `router.py` 行数 | 2,351 | 1,075 |
| `ControlPlane.handle_request` 行数 | 1,292 | 29 |
| `deploy/` 中的 Python 测试文件 | 20 | 0 |
| `deploy/` 中的 Node 测试文件 | 5 | 0 |
| 引用其他测试模块的 Python 测试文件数 | 47 | 0 |

大部分代码迁入独立模块，行数变化只反映职责分布。性能比较应使用相同数据、机器和并发参数单独测量。变更频率可在仓库根目录复查。

```sh
git log --first-parent --diff-merges=first-parent --pretty=format: --name-only -100 666a5bf \
    | sed '/^$/d' | sort | uniq -c | sort -rn | head
```

## 下一轮拆分顺序

建议每一步单独评审，先补齐跨模块行为断言，再迁移实现。前三步都可保留原入口和数据库格式，便于逐步回退。

| 顺序 | 目标和切入点 | 必须保留的行为 | 验收方式 |
| --- | --- | --- | --- |
| 1 | 将 `bridge.py` 中的目录投影和回执恢复分开。先提取 `_gap_positions`、`_upsert_gap_list` 一类纯逻辑，再收拢 `sync_dynamic_tasks_to_desks` | 同一任务跨桌移动后只出现一次，原有依赖、核验结果和缓存失效仍一致。恢复锁继续由同一模块持有 | 跑动态研究台、治理和归档回执测试。重启后比较任务归属、可见性及积分 |
| 2 | 按准备、事务写入、提交后动作拆分 `store.py` 的 `create_submission` 与 `_complete_job_locked`。先提取不改状态的校验与结果构造 | 写锁范围、排队优先级、重复回调、上传失败恢复及文件清理顺序不变。每个阶段只有一个事务所有者 | 重放成功、拒绝、取消和归档场景。对比两种数据库的任务状态、队列和证明文件，并运行锁与缓存测试 |
| 3 | 拆分 `ops/runtime.py` 的 `_load_site`，分离配置读取、站点装配和后台服务启停 | 旧写请求完成后才接管，待命槽拒写，静态只读响应、预发认证和手工维护状态保留 | 运行 [phase1 交接](../tests/operations/test_phase1_handoff.py)和[真实套接字双槽测试](../tests/storage/test_three_db_release.py)，检查异常后的连接和线程释放 |
| 4 | 对 [console.py](../deploy/web/control_plane/console.py) 的 `traffic` 先拆查询，再拆展示结果 | 查询时间窗口、缺失值、角色可见范围和分页顺序保持一致 | 同时运行控制台 API、管理台浏览器测试和 `benchmarks/console_reads.py`，记录请求数量及耗时分布 |

**合入与回退。** 改同一路由或同一存储方法的开发分支，应把新增逻辑移到对应领域文件。测试改名可按文件名迁移，跨库共用的 HTTP 断言优先检查 `tests/storage/_http_contracts.py`。若拆分后接口对照或回执重放出现差异，先撤回对应代码批次，保留复现测试。涉及数据库格式的改动另行设计迁移与回退。

合入 `dev` 会触发预发，合入 `main` 会触发生产发布。按[发布运行手册](../.agents/skills/goldbach-web-release/references/release.md)核对检查状态和实际 `/health` 的 `site_revision`。本地检查只能证明检出版本的行为。
