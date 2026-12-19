---
name: goldbach-web-release
description: Release and troubleshoot the Goldbach website through GitHub Actions in goldbach-frontend and goldbach-web. Verify staging, CDN delivery, production entry, backend health and rollback independently.
---

# 官网发布

官网前后端均使用 GitHub Actions 的 GitHub 托管运行器。goldbach-ci 承担数学证明核验，不负责网站构建或发布。合入 dev 自动预发，dev 合入 main 自动触发生产发布。GitHub 检查通过后，部署机还需完成资源发布或服务切换。

先用 git remote -v 核对仓库，用 gh pr view 核对 head、base 和 SHA。两个仓库都走功能分支 → PR 到 dev → 验收预发 → 对比 main...dev → 生产 PR。合并前重新确认发布范围。不要手动改服务器上的 release 目录或拉代码。

## 前端 goldbach-frontend

1. 在 .github/workflows/frontend.yml 查看 frontend/checks。GitHub 托管运行器执行测试和 Vite 构建。预发由 staging/publish 发布到 staging-dist，预发机下载、校验并切换。核对 https://staging.goldbach.tech/__staging/frontend.json 的 frontend_revision 和 staging/health。
2. dev → main 的合格非草稿 PR 可提前准备 CDN 资源。合入 main 后检查 push 工作流。production/plan 生成清单，生产机下载构建产物并上传 CDN，production/cdn-readback 回读校验，production/entry 发布入口清单，生产机切换入口。
3. 等 production/live 成功，核对 https://www.goldbach.tech/ 的 frontend-revision 和实际页面。预发与生产分别参考前端仓库 deploy/staging/README.md 和 deploy/production/README.md。

## 后端 goldbach-web

1. 在 .github/workflows/web-checks.yml 查看 web/checks。预发合入 dev 后核对 staging.goldbach.tech/health 的 site_revision 和 staging/health。
2. 两项检查通过后合入 main，等待 main 的 web/checks。边缘机 goldbach-prod-release.timer 自动核对 CI，下载该提交并准备备用槽。候选槽通过资源、健康和交接校验后才切换流量。核对 www.goldbach.tech/health 的 status、site_revision 和新 API。catalogue_revision 属于证明目录。
3. 若候选槽失败且旧槽仍在线，先查发布服务及候选容器日志，定位最早的失败步骤。保留检查和现有流量。失败 SHA 可能被标记为 failed_sha，修复后通过新提交重新走 CI。不要将此现象误报成前端回滚。

跨仓库变更先上线兼容 API，再合并依赖它的前端。两个仓库分别记录合并 SHA、Actions 结果和线上验收证据。

## 服务器凭据（只在服务器环境，绝不进仓库）

- Compose（正式）：值写 `/etc/goldbach-web-compose/prod.env`（root 600），并且要在 `ops/compose/compose.prod.yaml` 的 `environment:` 里显式透传，否则容器收不到。改完下一次发布重建容器才生效。单独校验可用 `SLOT_PATH=/tmp/x docker compose -f ... --env-file ... config`（`SLOT_PATH` 平时由发布脚本注入）。
- systemd（`ops/systemd/` 里的样例）：值写 `/etc/goldbach-web/<instance>.env`。
- 爱发电捐赠：`AFDIAN_USER_ID` / `AFDIAN_TOKEN`（后台线程每 5 分钟对账，`GOLDBACH_AFDIAN_SYNC_SECONDS` 可调，最小 60），`GOLDBACH_DONATIONS=0` 隐藏整块。手动排查 `python ops/afdian.py status|sync`。Webhook `POST /api/sponsors/afdian` 验签后入库，无签名的后台测试请求回 `{"ec":200,"em":"unsigned"}` 且不入库。

凭据轮换后要同时改服务器 env 并让进程重建（Compose 发布一次或重启对应 unit），否则线上仍用旧值。

## goldbach-web 保留页面的资源与打包

- `deploy/site.css` 被 `deploy/web/published-images.json` 回执固定：改它必须先用 OSS 凭据 `python tools/publish_image_assets.py --upload`（或 `bash deploy/upload-assets.sh`）上传新 bundle 并提交回执，否则 `tests/site/test_image_cdn.py` 会失败。只加一个区块样式时，避开共享 bundle 的内联方式见 `deploy/donations.css`（由 `donations.py` 读入注入 `<head>`）。
- 改 `deploy/src/js/**`、`deploy/src/css/**`、`deploy/web/prompts.py` 后必须运行 `python tools/build_assets.py` 更新 `deploy/site.js`、`deploy/latex-boot.js`、`deploy/site.css` 和参与提示词产物。`--check` 必须通过。Windows 工作区若是 CRLF，`--check` 会误报，先归一化或改用 LF worktree。
- 新增静态文件要同时登记 `deploy/web/storage.py` 的 `ASSETS`/`VERSIONED_ASSETS`（需要 CDN 时再登记 `deploy/web/static_release.py` 的 `EXTRA_FILES`）。

## 验证清单

- goldbach-frontend 本地运行 npm ci 和 npm run check。
- goldbach-web 本地运行 `bash ops/check.sh`；局部至少跑改动相关的 `python -B -m unittest tests.legacy.test_desk`、`node --test tests/frontend/*`、`python tools/build_assets.py --check`。
- 线上核对前端和后端各自的 SHA、目标区块是否渲染、相关 JSON 接口是否返回预期数据、合计数字与数据源一致。
- 汇报时给出合并 SHA、实际改动、线上核对结果和回滚手段；不要贴 token。

更细的命令与已知坑见 [发布运行手册](references/release.md)。
