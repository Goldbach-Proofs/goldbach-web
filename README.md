# Goldbach Web

Goldbach's web runtime is released from this repository. The proof catalogue and Lean sources are read from the upstream proof repository. Runtime claims, verdicts and points stay in the environment's databases.

## 开发导航

[仓库结构与重构路线](docs/architecture.md) 按业务列出源码、测试和基准入口，包含控制平面调用图、旧路径迁移表和后续拆分顺序。维护接口时可直接查[路由表](deploy/web/control_plane/routes/__init__.py)和[存储模块](deploy/web/control_plane/persistence/)。

## 管理控制台

数学组和技术组可在 `/admin/` 使用控制平面令牌登录。权限、功能、统计口径和本地演示见[管理控制台手册](docs/admin-console.md)。前端源码放在 `admin/`，发布文件放在 `deploy/admin/`，后端继续使用 Python 控制平面。

## Data

The independent data timer fetches branch refs into a bare Git store. It publishes the catalogue, roadmap and verified import index under an atomic `current` link and retains four snapshots by default. Historical Lean files stay in Git. The index is generated upstream by CI and is absent from the upstream Git tree. The synchronizer checks its SHA-256 entries against merged Lean blobs before publishing them. An incomplete sync leaves the previous snapshot active.

`/versions` compares two branches or full commit IDs. Its API exposes paginated file and line statistics, per-file Lean patches and versioned catalogue or source content. Claims, verdicts, points and presence belong to the database and are excluded from snapshots.

## 官网发布

官网前后端均使用 GitHub Actions 的 GitHub 托管运行器。goldbach-ci 承担数学证明核验，不负责网站构建或发布。合入 dev 自动预发，dev 合入 main 自动触发生产发布。GitHub 检查通过后，部署机还需完成资源发布或服务切换。

[前端工作流](https://github.com/Goldbach-Proofs/goldbach-frontend/actions/workflows/frontend.yml) 构建公开站，部署机下载产物并上传 CDN。用 production/live 和首页 frontend-revision 验收。[后端工作流](.github/workflows/web-checks.yml) 检查本仓库，生产机获取通过检查的提交并自动切槽。用 /health 的 site_revision 和 API 验收。详见[发布运行手册](.agents/skills/goldbach-web-release/references/release.md)。

## 独立前端

[goldbach-frontend](https://github.com/Goldbach-Proofs/goldbach-frontend) 使用 Vite 和 React。目录、研究台资料、账号入口、捐赠、社区和变更记录的只读接口见 [前端 API](docs/frontend-api.md)。原站页面与原有 API 继续可用。

## Polling task lists

Use `GET /api/v1/tasks?summary=1&limit=100` for polling. The envelope, filters, permissions and order are the same as the full list. Each task contains `id`, `desk`, `status`, `statement_sha256`, `updated_at`, `points`, `readiness` and `challenge_only`. Fetch `GET /api/v1/tasks/{id}` for the statement, metadata and flags. Omitting `summary` preserves the full list response.

With `exclude_challenges=1`, the response also reports `excluded_challenge_count`, the number of challenges that match the same permissions, desk, status, search and readiness filters before pagination. `total` counts only ordinary tasks. If `total` is zero and `excluded_challenge_count` is positive, omit `exclude_challenges` to see those challenges. The MCP tool `goldbach_list_tasks` exposes the same field when `exclude_challenges` is true.

`GET /api/catalogue-status` reports `proved`, `resolved`, `refuted` and `claims_closed` for each gap. A proof of the contrary statement can resolve a gap with `proved: false`. Only a verified refutation sets `refuted`. A task can be closed to claims while still unresolved.

With `?view=compact`, each flag lists the zero-based positions where it is true in `manifest`. Pass `known_manifest=<manifest_sha256>` to omit an unchanged manifest. Read all four lists on every response, since verdicts can change while the manifest stays the same.

## Community donations

The home page discloses community donations collected through [Afdian](https://ifdian.net/a/lifesize): all-time, monthly and daily totals, today's and this month's records, and the full supporter list with nickname search. Totals are public; individual amounts and order notes stay private unless the donor writes `公开金额` or `公开留言` in the order note, and `匿名` hides the nickname.

Orders live in `contributor-links.sqlite3` (`afdian_orders`, `afdian_sponsors`, `afdian_sync`). The Afdian API is the only trusted source: `deploy/donations.py` reconciles `query-order` and `query-sponsor` every five minutes when `AFDIAN_USER_ID` and `AFDIAN_TOKEN` are set, and confirms webhook rows. Set `GOLDBACH_DONATIONS=0` to hide the section. `POST /api/sponsors/afdian` verifies Afdian's RSA signature, stores the order as unconfirmed and answers `{"ec":200,"em":""}`; unsigned dashboard test pings are acknowledged without storage.

Keep the token in the server environment only: the web service reconciles in a background thread when both variables are present. `python ops/afdian.py status` prints the stored totals. The Compose deployment passes `AFDIAN_USER_ID` and `AFDIAN_TOKEN` through from its env file (`/etc/goldbach-web-compose/prod.env`), so a Compose site only needs those two lines added there before the next release recreates the container; host `systemd` sites add them to `/etc/goldbach-web/<instance>.env`. `GOLDBACH_AFDIAN_SYNC_SECONDS` changes the interval (default 300, minimum 60).

## 开发与更新记录

每周由维护者在此追加一条记录；涉及数据库迁移、接口不兼容或生产事故时，随变更补记。每条按「日期、组件、变更、状态（开发中／预发／生产）、PR 或版本、已知问题」记录。标记为生产前，核对实际部署版本；没有上线的改动不要写成已发布。

- **2026-12-12｜现状基线。** 官网生产版本为 `bea46d5`，判题由 CI v4 执行。现有 CI 已记录核验阶段耗时和峰值内存；逐作业 CPU、提交解析耗时留存，以及用户侧推理强度、Token 用量和解题耗时仍待补齐。

后端部署版本可查 [官网健康接口](https://www.goldbach.tech/health)，证明核验服务可查 [CI 状态接口](https://monitor.goldbach.tech/api/public/v1/status)；历史实现可查 [Web 提交记录](https://github.com/Goldbach-Proofs/goldbach-web/commits/main/) 和 [CI 发行说明](https://github.com/Goldbach-Proofs/goldbach-ci/releases)。

- **2026-12-12｜CI 入口计时｜开发中。** 首次成功入队时保存元数据解析耗时 `parse_ms`、入口检查累计耗时 `guard_ms`，单位均为毫秒。`parse_ms` 不含 HTTP 表单解析；`guard_ms` 包含 `parse_ms`，不含入库，不应与 `parse_ms` 相加。旧作业无观测值时返回 `null`，重提或租约重试不覆盖首次记录。

- **2026-12-12｜CI 作业资源｜开发中。** 作业详情保留已有的编译耗时和峰值内存；本次增加 `observed_sandbox_cpu_usec`，按执行尝试保存沙箱 CPU 用时的采样下界，单位为微秒。无有效样本记 `null`；不包含整机开销，也不等同于完整 CPU 用时。

整机 CPU 和内存使用率由 [Beszel 主机监控](https://beszel.goldbach.tech/) 查看。整机采样与 CI 按作业保存的指标口径不同，不能用来推算单次提交的资源开销。

### 证明提交元数据（开发中）

新版 CLI 正式提交时自动带上 `usage_version=1`，要求同时提供 `token_usage` 和 `task_time_ms`，推理强度仍可选。Desk 提交放在 `agent` 对象内；`POST /api/v1/submissions` 的 JSON 提交放在顶层，gzip 提交使用查询参数。协议版本只用于校验，不入库。

| 字段 | 含义 |
| --- | --- |
| `reasoning_effort` | 模型的推理强度：`none`、`minimal`、`low`、`medium`、`high`、`xhigh` 或 `max`。`none` 表示没有启用推理，不表示未知。 |
| `token_usage` | 完成该任务所用的总 Token 数，为非负整数。 |
| `task_time_ms` | 提交方完成该任务的实际经过时间，单位为毫秒，为非负整数。不是服务器接收、排队或核验耗时。 |

整数上限为 `9223372036854775807`。

无法取得的项在 CLI 和 gzip 查询参数中填 `unknown`，JSON 用 `null`，不要以 `0` 代替；`0` 是有效观测值。旧客户端不带版本时仍可省略这些字段。自报数据不参与核验或计分，也不在公开结果中展示。

安装[独立 CLI](https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest)后，先运行 `goldbach-cli doctor`。`submit`、兼容别名 `submit-gap` 与 `v3 submit` 都可上报。例如：

```sh
goldbach-cli submit ./proof.tar.gz --gap "$GAP_ID" --model "$MODEL_ID" --harness "$HARNESS" --reasoning-effort high --token-usage 24500 --task-time-ms 180000
```

## Development and release

Install Python 3.13, Git, Node.js 22 and the packages in `requirements.txt`. Run `bash ops/check.sh` from the repository root. In `admin/`, run `npm ci --no-audit --no-fund`, `npm run check` and `npm test` for the console. The large-catalogue integration suite uses `GOLDBACH_TEST_DATA` pointing to a data snapshot. Cross-project proof tests additionally require `GOLDBACH_TEST_CI_TREE` pointing to a separate upstream checkout.

Configure the data service with `DATA_ROOT` and run `ops/content.py` before starting a site. Each site needs its own database, credentials and publisher directories. The credentials directory contains a random webhook secret and, for staging, a `staging-basic` file with a unique username and password separated by a colon. Use restrictive permissions. The gateway listens on loopback. A remote deployment needs its own TLS endpoint in front.

`ops/release.py` checks the environment's branch with `git ls-remote` every 60 seconds. Staging follows `dev`; production follows `main`. A separate listener tests the candidate's health and exact release SHA before switching new requests. Active requests drain through the old process. Failure keeps the last healthy release serving and records the rejected SHA in the status and event journal. Each environment retains four release directories. Data synchronization and application release use separate stores and locks.

Send changes to `dev`, verify staging, and merge a reviewed `dev` → `main` PR. Example Linux units and settings are under `ops/`. The web service user needs read-only access to data and write access only to its own state. For a remote installation give each environment a separate host, account, secrets and database.

Upstream runtime baseline: `5434804ef9bec40816ca6d4a1642182a5bdf5615` in CGandGameEngineLearner/goldbach-proofs.

### Public images and frontend releases

The CDN is `https://static.goldbach.tech` and the private OSS bucket is `goldbach-web` in Beijing. Users submit logos through their signed-in session. SQLite retains the normalized PNG and its revision. Public pages select the currently approved revision.

Enable `GOLDBACH_UPLOADS_CDN=1` in production to manage logo objects. A background worker uploads the public PNG to `uploads/sponsors/<id>-<revision>.png`, verifies its bytes through the CDN, then makes the CDN URL available to the page. Until then the origin serves the public image. Editing, moving or withdrawing a revision retires the old object. The worker deletes it from OSS and submits a file-level CDN purge. SQLite records progress across restarts. Blue and green serialize their cloud writes without locking the moderation database during network calls. The worker reconciles each migrated revision against records present in the moderation database, including records restored later. New submissions reserve IDs already present in the public migration receipt. A database from `goldbach-proofs` can resume its `goldbach-web` Beijing publication ledger, including a CDN purge that was pending after an OSS deletion. Purges propagate asynchronously and browser copies expire according to their cache headers.

`GOLDBACH_IMAGE_CDN` defaults to `1` in production and staging, and to `0` locally. On staging, mirrored public logos use the CDN when their revision has a publication record. Logos submitted to the staging database use the staging origin. The reader can still serve previously published images when the worker is disabled. For a display rollback, leave the worker running to clean up withdrawals and set both `GOLDBACH_IMAGE_CDN=0` and `GOLDBACH_STATIC_CDN=0`. Staging and local website processes use read-only image delivery. In production, turning uploads off stops new publications while tracked withdrawals and outstanding purges finish. To explicitly remove all managed public logo copies, keep the original media credentials, set `GOLDBACH_UPLOADS_CDN=0`, `GOLDBACH_IMAGE_CDN=0` and `GOLDBACH_DRAIN_UPLOADS=1`. After `SELECT count(*) FROM logo_publications` returns zero, reset the drain flag to `0`. Approved originals remain in the moderation database.

**Local build and upload.** Run `bash deploy/upload-assets.sh --dry-run` to inspect the object list, then `bash deploy/upload-assets.sh` to build and publish. The equivalent Python command is `python tools/build_assets.py --upload`. Set `GOLDBACH_PUBLISH_ASSETS=1` to publish on normal builds in an already configured local publisher environment. Copy [deploy/.env.example](deploy/.env.example) to the Git-ignored `deploy/.env`. Enter `OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET` alongside the bucket, endpoint, CDN and preview settings. Restrict the file to the publishing user. `GOLDBACH_CDN_CONFIG` can select another settings file. Existing installs can use `deploy/.env.publisher` if the common settings contain no credential fields, or select a credential file with `GOLDBACH_PUBLISHER_CONFIG`. `--check` and `--dry-run` run offline.

Each release includes public JS, CSS, images and invitation QR codes under `assets/site/<content-hash>/`. The publisher verifies MIME type and exact bytes over HTTPS before recording success. A repeated release checks the public copies and repairs missing objects. A local upload also writes `index.html` and `index-<content-hash>.html` in `.local/preview/`. Override this location with `--preview-dir` or `GOLDBACH_PREVIEW_DIR`. Previews use the signed-out homepage renderer and temporary state. Set `GOLDBACH_PREVIEW_BASE_URL` for site navigation and `GOLDBACH_PREVIEW_DATA` for an optional catalogue containing `gaps.json` and `problems.json`. Account forms, private previews and API calls stay on the website origin. The original `python tools/publish_image_assets.py` command still verifies the migrated image bundle. Its `--upload` option updates that bundle and its tracked receipt.

**Staging.** For a frontend change going to `dev`, run `bash deploy/upload-assets.sh --staging` with the local settings above. After CDN verification, commit the updated `deploy/web/staging-frontend.sha256` with the matching frontend. The offline slot checks that digest before rendering full-release CDN URLs. See the [staging release and verification steps](ops/compose/README.md#verify-cdn-delivery-on-staging).

**Production.** Rebuild the runtime image with the updated `requirements.txt` and install the reviewed Compose file. Set `GOLDBACH_PUBLISH_ASSETS=1` for frontend publication and `GOLDBACH_UPLOADS_CDN=1` for moderated logos. Both cloud writers default to off. Compose runs the static publisher before the candidate web service starts and keeps its manifest in the slot's writable `.static-cdn/` directory. The asset job records the verified stylesheet URL against the candidate Git SHA. For a build already published elsewhere, set `GOLDBACH_STATIC_CDN=1` and `GOLDBACH_PUBLISH_ASSETS=0` to verify all public files with read-only CDN requests. To preupload while serving origin URLs, use the opposite settings.

The Compose runner checks both the main and mirror Host headers over the candidate socket before exposing it. The branch watcher performs the same checks over loopback. With full CDN delivery enabled, `/health` reports the actual `static_stylesheet_url` and returns HTTP 503 if it differs from the commit receipt. A failed candidate leaves the serving slot available. Each release renders its three community QR codes from [its invite file](deploy/web/qr-invites.json), so rotating an invitation changes the frontend bundle.

In production Compose, put `OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET` next to the CDN settings in `/etc/goldbach-web-compose/prod.env`. The asset job and moderated-logo worker both read this pair. The same file accepts `OSS_SESSION_TOKEN` for STS or `GOLDBACH_OSS_ECS_ROLE` for an attached ECS role. Restrict access to this file to the deployment operator. To use separate identities, existing installations can still mount `oss-publisher.json` in the asset job's credentials directory and `oss-media.json` in the website's credentials directory. A mounted file takes precedence for that process. The host branch watcher also accepts these variables in its service environment or a publisher credential file in its credentials directory.

Grant the static identity `oss:PutObject` on `goldbach-web/assets/site/*`. The media identity needs `oss:PutObject` and `oss:DeleteObject` on `goldbach-web/uploads/sponsors/*`, plus `cdn:RefreshObjectCaches` on `acs:cdn:*:<account-id>:domain/static.goldbach.tech`. Verification reads through the public CDN URL. [Alibaba Cloud file refresh permissions](https://help.aliyun.com/zh/cdn/developer-reference/api-cdn-2018-05-10-refreshobjectcaches)

Staging runs the unit and static checks before activating a new commit. Set `PUBLISH_GITHUB_STATUS=1` to publish `web/checks` using an authorized GitHub CLI on the release host. The [Web checks workflow](.github/workflows/web-checks.yml) runs on pull requests and pushes to `dev` and `main`.

For protected promotion, run `ops/staging_status.py` with the staging release directory and a GitHub identity allowed to post commit statuses. Require both `web/checks` and `staging/health` on main. A failed health check posts a failing status even when unit tests passed.
