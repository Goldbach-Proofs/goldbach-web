# goldbach-web 协作说明

- **发布规则：合并到 `dev` 分支就是预发环境，合并到 `main` 分支就是真实生产上线。** 不得把合并到 `dev` 当成仅保存代码或普通开发分支操作。官网前后端均使用 GitHub Actions 的 GitHub 托管运行器。goldbach-ci 承担数学证明核验，不负责网站构建或发布。GitHub 检查通过后，部署机还需完成资源发布或服务切换。
- 本仓库走 PR → dev → PR 到 main，检查 web/checks 和 staging/health。生产机自动验证并切槽。不要手动修改服务器上的 release 目录、槽位或运行时代码。
- www.goldbach.tech 的公开 React 页面在 Goldbach-Proofs/goldbach-frontend，发布后查 production/live 和 HTML 的 frontend-revision。下文的资源构建命令仅适用于本仓库保留的页面和脚本。
- 发布、回滚、服务器凭据与已知坑见 [.agents/skills/goldbach-web-release/SKILL.md](.agents/skills/goldbach-web-release/SKILL.md)。
- 凭据只放服务器环境（Compose 的 `prod.env` / systemd 的 `EnvironmentFile`），仓库与 PR 里不出现 token；新增环境变量要同步 `ops/compose/compose.prod.yaml` 的 `environment:` 透传。
- 改 `deploy/src/js/**`、`deploy/src/css/**`、`deploy/web/prompts.py` 后运行 `python tools/build_assets.py`，并让 `--check` 通过；改 `deploy/site.css` 前先确认 CDN 回执（`deploy/web/published-images.json`）。
- 本地检查用 `bash ops/check.sh`；页面或接口改动要在预发或线上用 `/health` 的 `site_revision` 核对后再汇报。
