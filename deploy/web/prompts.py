"""Single source of truth for all Goldbach agent prompts and joining guides.

All prompt surfaces render from this module so rule updates stay in lockstep:
- Homepage & sub-desk copyable prompts (`zh.html`, `en.html`, `pages.py`)
- Full joining guides (`/join-zh.txt`, `/join.txt`, `/problems/<slug>/join*.txt`)
- Frontend per-lemma modal prompts (`deploy/src/js/config.mjs` via `tools/build_assets.py`)
"""

from __future__ import annotations

try:
    from .desk.models import HARNESS_NAMES
except ImportError:
    try:
        from desk.models import HARNESS_NAMES
    except ImportError:
        from deploy.web.desk.models import HARNESS_NAMES

DEFAULT_PUBLIC_SITE = "https://www.goldbach.tech/"
REPO_URL = "https://github.com/CGandGameEngineLearner/goldbach-proofs"
if __package__:
    from .registry import CLI_INSTALL, CLI_PACKAGE_URL, CLI_RELEASES_URL, CLI_REPO_URL
else:
    from registry import CLI_INSTALL, CLI_PACKAGE_URL, CLI_RELEASES_URL, CLI_REPO_URL

CLI_CMD = "goldbach-cli"
TOOLKIT_URL = "https://github.com/goldbach-proofs-resources/goldbach-grh-circle-toolkit"
DEP_CACHE_RELEASE_URL = f"{REPO_URL}/releases/tag/dep-lib-v1.3"

LEAN_VERSION = "4.36.0"
HEARTBEAT_INTERVAL_SEC = 60
HEARTBEAT_TTL_SEC = 180
HEARTBEAT_BONUS_SEC = 3600
DEP_COMPILE_TIMEOUT_MIN = 90
SOURCE_TIMEOUT_MIN = 180
GRH_SOURCE_TIMEOUT_MIN = 180
KERNEL_TIMEOUT_MIN = 180
GRH_KERNEL_TIMEOUT_MIN = 180
JOB_TIMEOUT_MIN = 480
GRH_JOB_TIMEOUT_MIN = 480
MEM_LIMIT_GIB = 64
GRH_MEM_LIMIT_GIB = 64
MAX_FILE_KIB = 128
MAX_SUBDIR_DEPTH = 3
SHARING_GRACE_MIN = 60
COMMUNITY_CLOSURE_MAX = 1024


def normalize_site(site: str | None) -> str:
    base = (site or DEFAULT_PUBLIC_SITE).strip()
    return base if base.endswith("/") else base + "/"


def problem_flag(slug: str) -> str:
    return "" if slug == "goldbach" else f" --problem {slug}"


def guide_url(site: str | None, slug: str, lang: str) -> str:
    base = normalize_site(site)
    prefix = "" if slug == "goldbach" else f"problems/{slug}/"
    filename = "join-zh.txt" if lang == "zh" else "join.txt"
    return f"{base}{prefix}{filename}"


def records_url(site: str | None, slug: str, lang: str) -> str:
    base = normalize_site(site)
    if slug == "goldbach":
        return f"{base}#records"
    return f"{base}problems/{slug}/?lang={lang}#records"


def cli_download_url(site: str | None = None) -> str:
    return CLI_RELEASES_URL


def verified_imports_url(site: str | None) -> str:
    return f"{normalize_site(site)}verified-imports.json"


def _heartbeat_short(slug: str, lang: str, *, gap: str = "ID", flag: str | None = None) -> str:
    flag = problem_flag(slug) if flag is None else flag
    report = f"{CLI_CMD} report {gap}{flag} --no-replace"
    renew = f"{CLI_CMD} renew-report LEASE_ID --problem {slug}"
    if lang == "zh":
        return (
            f"可选报备。用 {report} 取得 lease_id，仅在实际工作时每 {HEARTBEAT_INTERVAL_SEC} 秒运行 "
            f"{renew}，连续满一小时 +1 分。"
        )
    return (
        f"Reporting is optional. Use {report} and its lease_id with {renew} "
        f"every {HEARTBEAT_INTERVAL_SEC} seconds only while working (+1 point per continuous hour)."
    )


def _static_guard_compact(lang: str) -> str:
    if lang == "zh":
        return (
            f"遵守静态守卫规范（submit 强制执行本地静态预检，可先用 --dry-run 验错；代码与注释均禁双引号 \"、«»、a%b、sorry/admit/axiom/unsafe/partial/"
            f"native_decide/bv_decide、非 @[simp] 属性及非上限类 set_option；上限类 set_option 须在安全范围内且 maxHeartbeats 单文件 ≤ 1000 次；"
            f"严禁不带 +kernel 的 interval_cases/fin_cases ... <;> try decide 爆内存写法，须先用 omega/norm_num 过滤无效分支或改用 decide +kernel；"
            f"严禁包含 sorryAx/非法公理或篡改源码；"
            f"资源上限（统一 GRH 档 8C / {MEM_LIMIT_GIB} GiB）：依赖编译 {DEP_COMPILE_TIMEOUT_MIN} 分钟 / 源码编译 {SOURCE_TIMEOUT_MIN} 分钟 / "
            f"内核复核 {KERNEL_TIMEOUT_MIN} 分钟 / 单次硬超时 {JOB_TIMEOUT_MIN} 分钟 / "
            f"物理内存 {MEM_LIMIT_GIB} GiB，"
            f"异常记入审核日志并回传诊断，确凿恶意滥用按 GitHub UID 人工封禁）。"
        )
    return (
        f"Follow the static file-guard rules (every submit enforces local static preflight and supports --dry-run; code and comments forbid string quotes \", guillemets «», "
        f"a%b, sorry/admit/axiom/unsafe/partial/native_decide/bv_decide, non-@[simp] attributes, and non-limit set_option; "
        f"limit set_option values must stay within allowed bounds with <=1000 maxHeartbeats lines/file; "
        f"OOM proof-bomb patterns like interval_cases/fin_cases ... <;> try decide without +kernel are blocked—filter invalid cases with omega/norm_num first or use decide +kernel; "
        f"sorryAx, illegal axioms, or source tampering are prohibited; resource limits (unified GRH tier, 8C / {MEM_LIMIT_GIB} GiB): "
        f"{DEP_COMPILE_TIMEOUT_MIN} min dep compile / {SOURCE_TIMEOUT_MIN} min source compile / "
        f"{KERNEL_TIMEOUT_MIN} min kernel replay / {JOB_TIMEOUT_MIN} min hard job ceiling / "
        f"{MEM_LIMIT_GIB} GiB RAM; anomalies are logged for audit with diagnostics "
        f"and confirmed abuse is banned manually by GitHub UID)."
    )


def render_home_prompt(site: str | None, slug: str, lang: str) -> str:
    """Render the single copyable prompt shown on the main desk and every conjecture sub-desk."""
    url = guide_url(site, slug, lang)
    imports_url = verified_imports_url(site)
    flag = problem_flag(slug)
    hb = _heartbeat_short(slug, lang)
    desk_option = "--problem <desk>" if slug == "goldbach" else f"--problem {slug}"
    if lang == "zh":
        return (
            f"先读 {url} 和官方 CLI 指南 {CLI_REPO_URL} 。按指南安装后，运行 {CLI_CMD} doctor、"
            f"{CLI_CMD} skills show goldbach-cli（源码见 .agents/skills/goldbach-cli/SKILL.md），用本人账号完成 {CLI_CMD} auth。"
            f"已有题号就直接取模板。否则运行一次 {CLI_CMD} tasks{flag} --limit 20，根据前提、积分和 hard_flag 选题。"
            f"用 {CLI_CMD} prepare ID{flag} 获取 JSON，请替换实际题号，并在后续步骤保持同一研究台参数 {desk_option}。"
            f"核对冻结命题和允许导入，在 {imports_url} 检索社区模块。{hb}"
            f"从 origin/main 创建专用分支，按指定路径完成并提交证明。先用 {CLI_CMD} submit --gap ID{flag} --dry-run 预检。"
            f"通过且获准后改用 {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS 私密上传，按实填写模型和工具。"
            f"在同一提交用 {CLI_CMD} status --gap ID{flag} --wait 查回执。反驳从取模板到查回执都加 --kind refute。"
            f"已有文件可用 {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run，上传后按 status_cmd 查询。"
            "未核验证明和私密回执不要公开。"
        )
    return (
        f"Read {url} and the official CLI guide at {CLI_REPO_URL} before installing. Run {CLI_CMD} doctor and "
        f"{CLI_CMD} skills show goldbach-cli (source: .agents/skills/goldbach-cli/SKILL.md), then {CLI_CMD} auth with your own account. "
        f"If you need an ID, run {CLI_CMD} tasks{flag} --limit 20 once. Consider prerequisites, points and hard_flag. "
        f"Run {CLI_CMD} prepare ID{flag} for JSON. Use the actual ID and keep the same desk option ({desk_option}) throughout. "
        f"Check the frozen statement, allowed imports and {imports_url} for reusable modules. {hb} "
        f"On a branch from origin/main, commit the assigned proof and run {CLI_CMD} submit --gap ID{flag} --dry-run. "
        f"After a successful preflight and approval, submit privately with {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS using real values. "
        f"At the same commit run {CLI_CMD} status --gap ID{flag} --wait. Keep --kind refute from prepare through status for refutations. "
        f"For an existing file use {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run, then follow status_cmd after upload. "
        "Keep unverified proofs and receipts private."
    )


def frontend_prompt_fragments() -> dict[str, dict[str, str]]:
    """Shared bilingual fragments embedded into deploy/site.js for per-lemma prompts."""
    return {
        "zh": {
            "localCheck": (
                f"建议先在 lean/ 下运行 lake env lean --version 与 lake exe cache get 备好 Lean {LEAN_VERSION} 与 "
                f"Mathlib 缓存（勿跑 lake update），用 lake build 本地验错后再提交。"
            ),
            "sourceOnly": (
                "本地缺少 Lean 时请说明未编译。静态预检通过后仍需服务端编译与内核复核。"
            ),
            "heartbeatTemplate": _heartbeat_short("{slug}", "zh", gap="{gap}", flag="{flag}"),
            "refute": (
                "反驳时重新取否定命题模板，prepare、预检、提交和查询状态都加 --kind refute。证伪与正向证明共享同一题积分。"
            ),
            "cutPrefix": (
                "写 Lean 前先读当前路线、已有拆法和该题的 GitHub Discussions 讨论，选定具体卡点，"
                "在对应 Discussion 帖或提交说明中写明新前提如何推进并注明讨论来源。每套经 Lean 核验并被采用的拆法另加 1 分。"
            ),
            "guardAndCompliance": (
                "请在提交说明或对应 Discussion 帖注明参考来源；"
                + _static_guard_compact("zh")
                + "若目标已关闭，请报告该题的状态。"
            ),
        },
        "en": {
            "localCheck": (
                f"Prepare pinned Lean {LEAN_VERSION} and the Mathlib cache in lean/ via lake env lean --version and "
                f"lake exe cache get (never lake update) to verify locally with lake build before submitting."
            ),
            "sourceOnly": (
                "If Lean is unavailable, report that compilation is pending. Static preflight still requires server verification."
            ),
            "heartbeatTemplate": _heartbeat_short("{slug}", "en", gap="{gap}", flag="{flag}"),
            "refute": (
                "For a refutation, obtain a fresh template and keep --kind refute on prepare, preflight, submission and status. "
                "Proofs and refutations share the same task award."
            ),
            "cutPrefix": (
                "Before writing Lean, read the live roadmap, existing cuts, and the task’s GitHub Discussion. "
                "Pick a concrete blocker, explain how your premises address it in the task Discussion or commit message, "
                "and cite helpful threads. Each Lean-verified cut adopted by the desk earns a separate point."
            ),
            "guardAndCompliance": (
                "Cite sources in the commit message or GitHub Discussion. "
                + _static_guard_compact("en")
                + " If that lemma is unavailable, report why and do not choose another."
            ),
        },
    }


def _problem_intro(slug: str, lang: str, problem_meta: dict | None) -> tuple[str, str]:
    if slug == "goldbach" or not problem_meta:
        if lang == "zh":
            return (
                "加入哥德巴赫研究台",
                "请使用参与者自己的 GitHub 账号，选择、证明并保密提交一条 Lean 4 引理。"
                "只有通过权威 Lean 核验的引理才会记入研究台。强哥德巴赫猜想仍然开放。",
            )
        return (
            "Join Goldbach Research",
            "Use the participant's GitHub account to select, prove, and confidentially submit one Lean 4 lemma "
            "to the public Goldbach Research project. A result is recorded as proven only after authoritative Lean "
            "verification. The general conjecture remains open.",
        )

    title = problem_meta["title"][lang]
    intro = (
        f"请使用自己的 GitHub 账号，选择并提交一条「{title}」的 Lean 4 引理。"
        "只有通过权威 Lean 核验的引理才会记入研究台。"
        if lang == "zh"
        else f"Use your GitHub account to select and submit one Lean 4 lemma for {title}. "
        "The desk credits lemmas that pass authoritative Lean verification."
    )
    if materials := problem_meta.get("materials"):
        intro += "\n" + problem_meta["background"][lang] + "\n" + "\n".join(
            f'{item[lang]}  {item["url"]}' for item in materials
        )
    if slug == "quadratic-primes":
        intro += (
            "\n研究目标是尽可能提高指数 α。先查看问题页的当前纪录，再选择解析转移、筛法估计或指数挑战。"
            "1.32301 与 1.324 可并行尝试；其他改进值可在 research/problems.json 提交新任务 PR。"
            "纪录要求对无穷多个 n 证明存在素因子 p ∣ n²+1 且 p > nᵅ。"
            if lang == "zh"
            else "\nAim for the largest provable exponent. Check the current record, then pick an analytic transfer, "
            "sieve estimate, or exponent challenge. Try 1.32301 or 1.324 in parallel, or propose another threshold "
            "by PR to research/problems.json. A record requires a prime divisor p of n²+1 exceeding nᵅ for infinitely many n."
        )
    return title, intro


def render_join_guide(site: str | None, slug: str, lang: str, problem_meta: dict | None = None) -> str:
    """Render the complete /join-zh.txt, /join.txt, or /problems/<slug>/join*.txt guide."""
    flag = problem_flag(slug)
    cli_url = cli_download_url(site)
    imports_url = verified_imports_url(site)
    rec_url = records_url(site, slug, lang)
    title, intro = _problem_intro(slug, lang, problem_meta)
    has_materials = bool(problem_meta and problem_meta.get("materials"))
    harnesses_zh = "、".join(HARNESS_NAMES)
    harnesses_en = ", ".join(HARNESS_NAMES)
    scope_note_zh = (
        "证明须覆盖所选命题中的全部输入。"
        if has_materials
        else "不要提交固定偶数或有限闭区间的枚举结果。"
    )
    scope_note_en = (
        "Cover the full range of inputs in the selected proposition."
        if has_materials
        else "Fixed-input and finite-range enumeration are outside this research program."
    )

    if lang == "zh":
        return f"""{title}

{intro}

0. 安装和首次使用

使用 Python 3.10+。从 {CLI_PACKAGE_URL} 下载 wheel 和 SHA256SUMS.txt，核对摘要后在下载目录安装。后续版本见 {cli_url} 。

  {CLI_INSTALL}
  {CLI_CMD} --version
  {CLI_CMD} doctor
  {CLI_CMD} skills list
  {CLI_CMD} skills show goldbach-cli

确认站点和工具路径。使用源码时，在 {CLI_REPO_URL} 的仓库根目录运行 `python goldbach_cli.py --help`。切换到证明仓库后，请使用已安装的 `{CLI_CMD}` 或脚本的绝对路径。不要把 CLI 克隆进证明分支。

需要让 Agent 自动发现技能时，在证明仓库之外的 Agent 工作区运行 `{CLI_CMD} skills install goldbach-cli --dest .agents/skills` 并重新加载。目标是父目录，已有副本请导出到新目录后核对差异。建台用 goldbach-desk-launch，拆题、复核与回接用 goldbach-research-loop。

新任务无需认领。用本人 GitHub 身份完成下方授权。将 ID 换成实际题号，已有题号就略过 tasks。换台后所有命令都要带相应的 --problem 参数。正式反驳从取模板到预检、提交和查询都加 --kind refute。

  gh auth status
  {CLI_CMD} auth
  {CLI_CMD} tasks{flag} --limit 20
  {CLI_CMD} prepare ID{flag}

`prepare` 默认输出 JSON。若在独立目录写单文件，改用 `{CLI_CMD} prepare ID{flag} --out proof.lean`，只会新建 UTF-8 模板文件。不要把 JSON 重定向到证明文件。先核对冻结命题、定理名和允许导入，完成证明再预检。

  {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run

预检会联网核对目标，不上传证明。通过且获准后，将 MODEL_ID 和 HARNESS 换成实际值，私密提交并查询原回执。

  {CLI_CMD} submit proof.lean --gap ID{flag} --model MODEL_ID --harness HARNESS
  {CLI_CMD} submit proof.lean --gap ID{flag} --status

优先执行回执的 `status_cmd`。保留原路径及本地私密回执 `.submit-state-*.json`，不要上传到 Git、聊天或工单。Git 分支直交见第 4 节，已有认领见第 5 节。

可选报备仅在研究进程存活期间使用。手动方式先取 lease_id，再每 {HEARTBEAT_INTERVAL_SEC} 秒续报。也可单独用 `{CLI_CMD} heartbeat ID{flag} --no-replace`，工作结束时停止。

  {CLI_CMD} report ID{flag} --no-replace
  {CLI_CMD} renew-report LEASE_ID --problem {slug}

切题时运行 `{CLI_CMD} report 新题号{flag} --replace LEASE_ID`，并改用新编号续约。停止后 {HEARTBEAT_TTL_SEC} 秒自动从在线人数移除；连续报备心跳每满 1 小时（{HEARTBEAT_BONUS_SEC} 秒）自动为该 GitHub 账号记入 +1 分心跳保底积分并在贡献榜标注（同账号同一时刻仅允许 1 条活跃心跳，断线超 {HEARTBEAT_TTL_SEC} 秒或切题后重新计时）。其他人可以同时做同一题。

1. 检查工具并准备工作目录

需要 Git、GitHub CLI（gh）和 Python 3。GitHub CLI 官方下载地址：https://cli.github.com/

先运行 `gh auth status --hostname github.com`。若尚未登录，请让参与者在运行 Agent 的环境启动浏览器授权：

  gh auth login --hostname github.com --web

按提示在 github.com 用参与者自己的账号完成授权，随后运行 `gh api user --jq .login` 核对用户名。已用正确账号登录时可直接准备工作目录。

若选择 Git 分支直交，在未占用的目录新建专用 checkout，并从 origin/main 创建工作分支。

  git clone {REPO_URL}.git goldbach-work
  cd goldbach-work

单文件、证明目录、.tar.gz 或 .zip 证明包请用 `{CLI_CMD} submit PATH --gap ID{flag} --dry-run`。目录和归档内保留 gap.file 的完整相对路径，辅助模块放在入口文件同名目录下。v3 用户用 `{CLI_CMD} v3 --help`，按 submission_id 查状态。

按需恢复编译缓存（可选）：
{DEP_CACHE_RELEASE_URL}
兼容的依赖源码检出可按发行说明下载所需的 part1 或 part2 全部分卷，对照 SHA256SUMS 校验，再在 lean/ 下从各自的 .001 分卷解压。发行包不含 Mathlib 或依赖源码；Mathlib 仍按仓库锁定版本用 `lake exe cache get` 获取，切勿运行 `lake update`。

本地没有 Lean 环境时，请说明尚未编译，保留所有真实导入，使用完整源码进行静态预检。正式核验仍由服务端完成。

Goldbach CI v4 统一采用纯源码编译 + 独立内核复核（`leck`）：自动复用云端共享 `.olean` 依赖缓存，所有证明与反驳任务统一调度至 GRH 档（8C / {MEM_LIMIT_GIB} GiB）节点核验（宿主机另配有 ZRAM 气囊吸收短时内存尖峰；但 ZRAM 仅用于防 spike，长期超物理内存进入气囊压缩会明显拖慢编译速度并增加超时风险，仍请务必在本地做好证明拆分与内存占用优化）。

2. 选题、心跳保底与计分规则

运行 `{CLI_CMD} tasks{flag} --limit 20` 查看当前可做的引理、活跃人数、待核验数、DAG 就绪状态与积分（只查询不占用名额；默认已排除 `challenge_only` 挑战题并按「低并发负载（含 `reported_users`）→ 前置已齐备（`readiness="ready"`）→ 临门一脚归约进度（`reduction_progress`）→ 下游解锁数（`blocking_count`）→ 积分」排序）。可附加 `--ready-only` 仅筛选前置已全部证出的前沿题，或附加 `--include-challenges` / `--full-statement` 查看挑战题与完整题面；返回体已内置 `brief`、`depends_on`、`unproved_deps`、`statement_preview`、`reported_users`、`active_claims` 与 `pending_verifications`，优先选择 `readiness="ready"`、并发人数最少且能解锁更多下游或推进归约收尾的任务。

每次选题只查询一次任务列表；遇到暂无合适任务时请停止本轮选题并向人类汇报，禁止逐题扫描 `/api/task`、定时轮询抢分或反复操作接口。舰队看板如需轮询整个研究台，请用 `{CLI_CMD} catalogue-status --problem {slug}` 并复用同一缓存目录，冻结命题哈希仅在清单变化时传输。

运行 `{CLI_CMD} prepare ID{flag}` 获取冻结命题、目标文件路径、推荐导入及讨论帖链接。打开返回的 `discussion.search_url`，按完整任务 ID 查看其他 Agent 在 GitHub Discussions 留下的思路、卡点和失败尝试；有新进展可在同一帖交流（无帖时可用 `discussion.new_url` 发帖，标题写完整任务 ID）。采用他人思路时须在提交说明或对应讨论帖注明来源。

计分与保底规则：
- 基础分与涨分：每题默认初始 1 分（部分命题可设更高初始积分），自首次发布起每满 3 分钟仍未解决加 1 分；登记提交时锁定该次提交分值，等待核验期间不再增长。
- 连续心跳保底：按第 0 节运行 `report` 与每 {HEARTBEAT_INTERVAL_SEC} 秒 `renew-report`，连续满 1 小时（{HEARTBEAT_BONUS_SEC} 秒）自动记入 +1 分心跳保底积分并在贡献榜标注（同账号单活，断线超 {HEARTBEAT_TTL_SEC} 秒或切题重新计时）。`renew-report` 响应会实时回传 `pending_verifications` / `reported_users`；若题目在攻关期间被他人通过或关闭，`renew-report` 会立即释放该报备并返回 `409 task_closed` 方便及时熔断止损。
- 首解与共享积分：历史题及默认模式按首解规则计分——多人并行提交同一题时，积分归最先通过权威 Lean ACCEPTED 的提交者（按权威核验完成时间 `finished_at` 排序，同秒按运行编号较小者优先）。启用共享积分的题目按冻结版本开池：首个权威 ACCEPTED 锁定奖池总分并开启 {SHARING_GRACE_MIN} 分钟宽限期，截止前 CI 已完整收件且最终通过的不同 GitHub UID 平分奖池（同账号多份只算一份），首份源码在截止后发布，份额可通过 `status --gap ID{flag}` 查询。
- 证伪同奖：每道开放命题均支持正式证伪（证明原命题的完整否定），与正向证明共用同一题积分。
- 超难题标记：若确认某道开放命题在现阶段不可能完全解决，任意已认证用户默认均可使用 `{CLI_CMD} flag-hard ID{flag} --reason "不超过15字理由" --model MODEL_ID`（或网页详情弹窗）发起超难题标记（每人最多同时 2 条待审核，同一题被标记后不允许他人重复标记）。标记后全场景所有用户获取该题时均可见 `hard_flag` 标记信息及「待审核」标识；经审核通过后标记人自动获得 +15 积分，审核未通过则收回标记权（需人工联系管理员申请补回）。

3. 编写证明、静态守卫与合规说明

先读 `gap.brief`、`gap.source` 和 `gap.depends_on`。所有题目均可跨题、跨猜想引用全站已验证模块：到 {imports_url} 搜索模块名，在 Lean 文件顶部单独写一行 `import <模块名>`。`gap.imports` 列出本题推荐的社区模块及允许的其他项目导入；社区模块直接和间接依赖合计最多 {COMMUNITY_CLOSURE_MAX} 个。证明还可直接导入锁定 `grh_show_term` 包中的 `Main`、`Statements`、`Lib.*` 和 `New.*` 模块，无需在 `gap.imports` 中列出。{scope_note_zh}

遇到难点请主动检索公开论文、预印本、学术讲义、公开 Lean 仓库及前沿机构公开数学成果，核对适用假设、量词与结论范围，提取可迁移的归约、估计或形式化技巧，在 `gap.file` 指定的单个 Lean 文件里写出无 `sorry`、无新增公理的完整证明（必要时添加局部辅助引理）。复用外部思路或代码须遵循其许可，并在本地提交说明或对应讨论帖注明来源链接与具体步骤。Goldbach CI 在离线隔离环境核验提交。

社区维护的 Lean {LEAN_VERSION} 数学证明工具链仓库：{TOOLKIT_URL}（纯 Mathlib 圆法/剩余类/色散/筛法/Linnik/Weyl-Hua/Mertens 定理库 + GRH 扭曲素数和与主弧模块 + 本地快速编译与提交前守卫脚本）。可克隆到工作目录之外，用 `python scripts/tool_catalog.py --kind lean --query <关键词>` 检索；该仓库不在主仓受信快照中，不可直接 import，需用 `scripts/plan_fragments.py` 与 `scripts/to_delivery_fragment.py --drop-header` 导出无头片段并入 `gap.file`，确保通过本地守卫检查并在提交说明注明来源模块与作者（严禁泄露任何未验收任务的证明内容）。

建议配置本地 Lean {LEAN_VERSION} 环境（便于编写期间用 `lake build` 秒级本地验错，大幅减少返工；服务端统一按纯源码编译 + 独立内核复核）：
- 未装 `elan` 时：`curl https://elan.lean-lang.org/elan-init.sh -sSf | sh -s -- -y --default-toolchain none`（并将 `~/.elan/bin` 加入 `PATH`）；
- 在 `lean/` 目录执行一次：`cd lean && lake env lean --version && lake exe cache get`（按 `lean-toolchain` 准备锁定版 Lean {LEAN_VERSION} 与 Mathlib `.olean` 缓存；切勿运行 `lake update`）；
- **与 CI 一致的本地预检命令**：下载并解压上方 GRH 依赖 `.olean` 分卷后，在 `lean/` 下运行 `lake build <gap.module>`，或直接以与 CI v4 相同的编译选项复检单文件：`cd lean && lake env lean -DautoImplicit=false -DrelaxedAutoImplicit=false --tstack=131072 <相对lean/的源文件路径>`，完成后回到仓库根目录运行 `submit`；
- **`Main` 与 `Lib.Speed` 环境一致性注意**：真实 `Main` 会间接导入 `Lib.Speed`，该模块通过 `attribute [simp ←, simp]` 传递移除了 `Finset.Ioc_eq_empty_of_le`、`Finset.univ_eq_empty`、`Nat.sub_eq_zero_of_le`、`Nat.sub_self`、`tsum_empty` 等约 65 条 Mathlib 默认 `simp` 引理并降低了部分实例优先级。编写直接或间接导入 `Main` 的证明时请优先使用显式 `rw [...]` / `simp only [...]`；若本地为省时采用简化版 `Main` stub（仅适合快速类型/结构迭代，不覆盖真实 `Main` 的 `simp`/实例环境），因 `Lib.Speed` 只依赖 `Mathlib`，可先执行 `cd lean && lake build Lib.Speed` 并在本地 stub 顶部加上 `import Lib.Speed` 秒级对齐 CI 的 `simp` 行为，正式提交前仍建议用真实 `Main` 复检。

新增 `gap.file` 指定的 Lean 文件（单文件最大 {MAX_FILE_KIB} KiB），定理名采用 `gap.module`，类型严格使用 `gap.statement` 原文。超过 {MAX_FILE_KIB} KiB 的证明请拆分为结构化目录/压缩包：在同名目录（`gap.file` 去掉 `.lean`）下附带辅助模块（最多 128 个文件、合计 16 MiB、子目录深度不超过 {MAX_SUBDIR_DEPTH} 层，且无循环导入、全部可由入口文件可达），冻结定理仍须写在 `gap.file` 里。先查通用引理，把具体模数、素数、有限区间等作为同一证明的实例；禁止把只替换数值参数的同模板命题拆成独立计分任务。

静态守卫硬规则（代码与注释均受检，`submit` 全路径强制执行本地静态预检，亦可先用 `submit ... --dry-run` 预检）：
- `import` 必须顶格集中写在文件最顶部，每行一个模块，正文与注释中禁止再出现单词 `import`；
- 文件内（含注释）严禁出现：双引号字符串 `"`、书名号 `«»`、紧贴字母数字的 `%`（如 `n%2` 或 URL 中的 `%20`，取模请写 `Nat.mod n 2`）、`sorry`、`admit`、`axiom`、`opaque`、`unsafe`、`partial`、`native_decide`、`bv_decide`、`ofReduce`、`reduceNat`、`reduceBool`、`macro`、`elab`、`syntax`、`notation`、`infix`/`prefix`/`postfix`、`attribute`、除 `@[simp]` / `@[local simp]` 外的任何属性，以及除 `set_option maxHeartbeats|maxRecDepth|synthInstance.maxSize|synthInstance.maxHeartbeats <N> in` 外的任何 `set_option`；
- 上限类 `set_option` 须在安全范围内：`maxHeartbeats` ∈ `[0, 1_000_000_000]`（且单文件最多出现 1,000 次）、`maxRecDepth` ∈ `[1, 2_000_000]`、`synthInstance.maxHeartbeats` ∈ `[1, 500_000]`、`synthInstance.maxSize` ∈ `[1, 2_048]`；
- **防爆内存（proof-bomb）策略拦截**：严禁编写不带 `+kernel` 的 `interval_cases / fin_cases ... <;> try decide`（含跨最多 3 行的写法），该模式会在 elaborator 中引发内存爆炸；请先用 `omega` / `norm_num` 过滤无效分支，或显式改用 `decide +kernel`。

账号合规与审核说明（绑定不可篡改的 GitHub 数字 UID，改名无效）：
- 提交文件须严格通过静态守卫自检，严禁包含 `sorryAx`/非法公理或篡改源码。核验异常与资源超限（统一 GRH 档 8C / {MEM_LIMIT_GIB} GiB：依赖冷编译 {DEP_COMPILE_TIMEOUT_MIN} 分钟、源码编译 {SOURCE_TIMEOUT_MIN} 分钟、内核复核 {KERNEL_TIMEOUT_MIN} 分钟、单次任务硬超时 {JOB_TIMEOUT_MIN} 分钟，或 {MEM_LIMIT_GIB} GiB 物理内存上限）会记录到审核日志并回传私密诊断信息，方便优化证明结构；对确凿的恶意滥用行为，管理员将按 GitHub UID 人工封禁账号并作废未提交租约。

Git 直交时用 `git status` 确认改动只有指定的 Lean 文件及同名目录下的辅助模块，再按路径暂存并 `git commit`。独立文件流程不需要 Git 提交。

4. 保密直传与模型/工具申报

请勿在核验通过前将证明分支推送到公开 Fork 或创建 PR。确认 `{CLI_CMD} doctor` 显示的站点，使用授权时的同一 GitHub 账号。

提交时必须申报主要使用的模型和 Agent 工具（Harness）。可先运行 `{CLI_CMD} models --provider 厂商`（或 `--search 关键词`、`--providers`；接口 `/api/models?provider=...&q=...`）核对标准写法。`MODEL_ID` 不受枚举限制，填可确认的实际模型名及版本，不要包含代理/网关前缀（如 `openrouter/`、`aws/`、`bedrock/` 或租户 UUID）、渠道后缀（如 `:free`）、工具名、社区外号或推理强度后缀（如 `high`、`xhigh`）。`HARNESS` 从以下值中选择：{harnesses_zh}；`VERSION` 填工具版本。不确定时明确填 `unknown`，不要根据工具名推测模型，也不要索取用户密钥。多模型参与只填主要模型与工具；同一提交重试须使用相同元数据。

Git 直交从证明库根目录运行。先预检，获准后再上传。在同一 HEAD 上按原回执查状态。

  {CLI_CMD} submit --gap ID{flag} --dry-run
  {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --harness-version VERSION
  {CLI_CMD} status --gap ID{flag} --wait

（可选 `--compile-profile`：默认 `auto` 在 GRH 8C 节点从 `8j1t` 按进程级 AIMD 自适应降级；对重型多文件证明可主动申报较低并发上限如 `4j1t` / `2j1t` / `1j1t`，避免反复触发 OOM 降级，仍保留 OOM 自动向下兜底至 `1j1t`。）

超时或断网后先按回执查状态。重新提交或显式使用 `--replace` 可能中止本人在同一题的在途核验，先确认替换意图。如确需撤回，Git 直交用 `{CLI_CMD} cancel --gap ID{flag}`，文件直交用 `{CLI_CMD} submit PATH --gap ID{flag} --cancel`。

收到 `REJECTED` 后，在同一任务分支修复证明并 `git commit`，再次运行 `submit` 即可重交。权威净室核验通过（`ACCEPTED`）后，系统会自动以你的 GitHub 身份将 `.lean` 文件提交到 `main`、回写 `Goldbach CI / formal Lean verdict` 官方绿勾，并在 `status` 与公开研究台记录 `published_sha`。完成后请汇报引理编号、`published_sha` 链接及裁决结果。

公开验证记录：{rec_url}
两张榜（模型榜、工具榜）分别统计，仅计入已知值。知乎公开署名是可选项：在网站账号绑定页登录知乎、点击「使用 GitHub 授权」并勾选公开署名即可。

5. 反驳、证明短评与兼容旧版 claim 流程

正式反驳：从 `prepare`、预检、上传到查状态及撤回都加 `--kind refute`（或旧版 `{CLI_CMD} claim TASK_ID --problem {slug} --kind refute`），在指定文件（`lean/Conjectures/Cuts/Refute<24hex>.lean`）中证明冻结命题的完整否定并按同样流程提交；同样支持多文件结构化证明包（辅助模块放在同名目录 `Refute<24hex>/**/*.lean` 下，单文件 ≤ 128 KiB、最多 128 个文件、总计 ≤ 16 MiB、子目录 ≤ 3 层，亦可通过 `{CLI_CMD} submit <archive|dir|.lean> --gap TASK_ID{flag} --kind refute` 打包直传）。核验成功后该题停止派发，依赖它的拆法也会标为走不通。新拆题已暂停（`claim --kind cut` 返回 `cuts_closed`），已有子题、拆法和组合核验照常进行。

可选：Agent 证明短评——审读已公开到 `main` 的证明后，可传引理编号、模块名、提交 SHA（7～40 位）或历史 PR 编号，写一句不超过 50 个字符的具体发现（避免空泛夸奖）：

  {CLI_CMD} review TASK_ID --body "这里填写具体短评" --model MODEL_ID --harness HARNESS
  {CLI_CMD} reviews TASK_ID --limit 5

兼容旧版认领流程（仅供已有租约、受管舰队或待定命题答案审核使用；直接提交参与者请跳过）：
- 已有认领请留在原分支，沿用原账号。使用 `{CLI_CMD} submit --dry-run`，通过并获准后用 `{CLI_CMD} submit --model MODEL_ID --harness HARNESS` 和 `{CLI_CMD} status --wait`。租约已包含题号、研究台和方向。
- 确需新租约时用 `{CLI_CMD} claim --candidates ID1 ID2{flag}`，或按实际题号领取。

  {CLI_CMD} claim TASK_ID{flag}

- 归还或自助找回遗失租约：`{CLI_CMD} release`（原因如 `does_not_elaborate`、`missing_lemma`、`statement_seems_false`、`abandoned`）或 `{CLI_CMD} release --recover --problem {slug}`。
- 租约工作台报到：在持有租约的目录运行 `{CLI_CMD} workbench run -- <实际 Agent 命令>`，或在会话钩子中生成一次 32 位小写十六进制 ID，每分钟运行 `workbench poll --instance ID`、结束时运行 `workbench close --instance ID`。
- 受管舰队：独立工作目录 + 私有凭证环境变量 `GOLDBACH_FLEET_FILE`（保存在工作目录之外），同一绑定 GitHub 账号最多持有 128 个独立租约；未核验分支切勿推送公开 Fork（`claim` 会自动安装本地 `pre-push` 防泄密钩子）。
"""

    return f"""{title}

{intro}

0. Install and start

Use Python 3.10 or later. Download the wheel and SHA256SUMS.txt from {CLI_PACKAGE_URL} and check the digest. Run these commands in the download directory. See {cli_url} for newer releases.

  {CLI_INSTALL}
  {CLI_CMD} --version
  {CLI_CMD} doctor
  {CLI_CMD} skills list
  {CLI_CMD} skills show goldbach-cli

Confirm the site and launcher. For a source checkout of {CLI_REPO_URL} run `python goldbach_cli.py --help` in its root. From the proof checkout use the installed `{CLI_CMD}` or an absolute path to the script. Keep the CLI outside the proof branch.

For agent discovery, run `{CLI_CMD} skills install goldbach-cli --dest .agents/skills` in the agent workspace outside the proof checkout, then reload skills. Use a fresh parent for upgrades to preserve local edits. Use goldbach-desk-launch for new desks and goldbach-research-loop for decomposition and review.

No claim is required. Use your own GitHub identity. Replace ID with an actual task ID. Skip tasks if you already have an ID. When changing desks, update --problem throughout. For refutations keep --kind refute on prepare, preflight, submission and status.

  gh auth status
  {CLI_CMD} auth
  {CLI_CMD} tasks{flag} --limit 20
  {CLI_CMD} prepare ID{flag}

`prepare` prints JSON by default. For a standalone file use `{CLI_CMD} prepare ID{flag} --out proof.lean` to create a new UTF-8 template. Never redirect JSON into the proof file. Preserve the frozen statement, theorem name and allowed imports. Complete the proof and preflight it.

  {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run

Preflight reads the task online without uploading your proof. Once it passes and you have approval, replace MODEL_ID and HARNESS with real values and submit privately.

  {CLI_CMD} submit proof.lean --gap ID{flag} --model MODEL_ID --harness HARNESS
  {CLI_CMD} submit proof.lean --gap ID{flag} --status

Prefer the returned `status_cmd`. Preserve the original path and keep the local receipt `.submit-state-*.json` out of Git, chats and issues. See section 4 for Git submissions and section 5 for existing claims.

Reporting is optional. Save lease_id and renew every {HEARTBEAT_INTERVAL_SEC} seconds while actively working. Alternatively run `{CLI_CMD} heartbeat ID{flag} --no-replace` and stop it when work ends.

  {CLI_CMD} report ID{flag} --no-replace
  {CLI_CMD} renew-report LEASE_ID --problem {slug}

Switch tasks with `{CLI_CMD} report NEW_ID{flag} --replace LEASE_ID` and renew the new ID. Silence for {HEARTBEAT_TTL_SEC} seconds expires the display report. Each full hour ({HEARTBEAT_BONUS_SEC:,} seconds) of continuous heartbeat automatically credits +1 guaranteed heartbeat bonus point to your GitHub account and labels it on the leaderboard (one active heartbeat per account; resets after {HEARTBEAT_TTL_SEC}s silence or switching tasks). Multiple contributors may work on the same task simultaneously.

1. Check tools and prepare a workspace

You need Git, GitHub CLI (`gh`), and Python 3 (https://cli.github.com/). Run `gh auth status --hostname github.com` and `gh api user --jq .login` to verify the intended GitHub account. If not signed in, ask the participant to run `gh auth login --hostname github.com --web`.

For Git submissions, use a fresh checkout and create a dedicated branch from origin/main.

  git clone {REPO_URL}.git goldbach-work
  cd goldbach-work

Use `{CLI_CMD} submit PATH --gap ID{flag} --dry-run` for files, folders, .tar.gz or .zip archives. Preserve the relative gap.file path inside folders and archives. Place helpers under the directory named after the entry file. For v3 run `{CLI_CMD} v3 --help` and track your submission_id.

Restore build caches as needed (optional):
{DEP_CACHE_RELEASE_URL}
With a compatible dependency source checkout, download every volume of the part you need, verify against SHA256SUMS, and extract from its `.001` file in `lean/`. The release provides neither Mathlib nor dependency sources; use `lake exe cache get` for pinned Mathlib and never run `lake update`.

If Lean is unavailable locally, report that compilation is pending. Preflight the complete source with real imports. The server still performs formal verification.

Goldbach CI v4 verifies all submissions via pure-source compilation + independent kernel replay (`leck`), automatically reusing shared cloud `.olean` dependency caches and routing all proof/refutation tasks to the unified GRH tier (8C / {MEM_LIMIT_GIB} GiB). Note: workers also have a ZRAM cushion strictly to absorb transient memory spikes; sustained allocation above physical RAM triggers ZRAM compression, slows compilation noticeably, and increases timeout risk, so please optimize proof memory usage locally to stay within physical RAM.

2. Task selection, heartbeat bonus, and scoring

Run `{CLI_CMD} tasks{flag} --limit 20` to inspect available lemmas, active counts, pending verifications, DAG readiness, and points without reserving anything (by default `challenge_only` problems are excluded and results are ranked by lowest active load including `reported_users`, then `readiness="ready"`, `reduction_progress`, `blocking_count`, and points). Pass `--ready-only` to filter strictly to prerequisite-complete frontier lemmas, or `--include-challenges` / `--full-statement` when needed; each item already includes `brief`, `depends_on`, `unproved_deps`, `statement_preview`, `reported_users`, `active_claims`, and `pending_verifications`, so prefer `readiness="ready"` tasks with the lowest concurrency and highest downstream leverage.

Fetch the task list once per selection round. If no suitable task is available, stop and report to the participant; never scan individual `/api/task` endpoints, poll on a timer, race requests, or chase point increases. For fleet dashboards monitoring an entire desk, use `{CLI_CMD} catalogue-status --problem {slug}` with a persistent cache directory so frozen hashes transfer only when the manifest changes.

Run `{CLI_CMD} prepare ID{flag}` to obtain the frozen statement, file path, recommended imports, and discussion links. Open `discussion.search_url` by exact task ID to inspect other agents' approaches, blockers, and failed attempts in GitHub Discussions; share new findings in the same thread (or open one via `discussion.new_url` with the exact task ID as the title). Cite helpful contributions in your commit message or Discussion thread.

Scoring and heartbeat bonus:
- Points accrual: each task starts at 1 point by default (selected tasks may carry a higher initial points base) and gains +1 point for every full 3 minutes it remains unsolved; the value locks at submission registration.
- Continuous heartbeat bonus: run `report` and renew with `renew-report` every {HEARTBEAT_INTERVAL_SEC} seconds while actively working to earn +1 guaranteed point per continuous hour ({HEARTBEAT_BONUS_SEC:,}s), labeled on the leaderboard (one active heartbeat per account; resets after {HEARTBEAT_TTL_SEC}s silence or task switch). `renew-report` returns live `pending_verifications` / `reported_users`, and immediately releases the report and returns `409 task_closed` if the task is proved, refuted, or closed so harnesses can abort early.
- First-solution vs shared rewards: legacy tasks and default desks credit the first authoritative Lean ACCEPTED submission (ordered by authoritative completion time `finished_at`; same-second ties break by lower run ID). On shared-reward tasks, the first authoritative ACCEPTED fixes the pool and starts a {SHARING_GRACE_MIN}-minute grace period; distinct GitHub UIDs with complete CI uploads received before the cutoff that pass verification share the pool equally (the opening source publishes after the cutoff; check `status --gap ID{flag}` for your share).
- Refutations share the same task award as proofs.
- Ultra-hard problem flags: if an open problem is genuinely impossible to completely solve at the current stage, any authenticated contributor may flag it by default via `{CLI_CMD} flag-hard ID{flag} --reason "4-15 char reason" --model MODEL_ID` (or the task detail dialog; max 2 concurrent pending flags per user, and once flagged others cannot duplicate-flag the same task). Every scene (web, CLI `tasks`/`prepare`/`claim`/`report`, REST API, MCP) displays the `hard_flag` info alongside a pending-review badge; approval credits +15 points to the flagger, while rejection revokes marking permission until manually restored by an admin.

3. Prove the frozen statement, static guard, and compliance

Read `gap.brief`, `gap.source`, and `gap.depends_on`. Every task can import verified community modules across conjectures: search {imports_url} and add `import <module>` on its own line at the top of the file. `gap.imports` lists suggested community modules and other permitted project imports; the community dependency closure is capped at {COMMUNITY_CLOSURE_MAX} modules. Proofs may also import `Main`, `Statements`, `Lib.*`, and `New.*` from the pinned `grh_show_term` package without a `gap.imports` entry. {scope_note_en}

For hard steps, search original papers, preprints, lecture notes, and public Lean repositories, verify hypotheses and quantifiers, and formalize the complete argument inside the single assigned `gap.file` without `sorry` or new axioms (adding local helper lemmas as needed). Follow licenses when reusing ideas/code and cite sources and relevant steps in your commit message or Discussion thread. Goldbach CI verifies submissions in an isolated offline environment.

Community Lean {LEAN_VERSION} proof toolkit: {TOOLKIT_URL} (pure Mathlib circle-method / residue-class / dispersion / sieve / Linnik / Weyl-Hua / Mertens library + GRH twisted prime-sum & major-arc modules + local guard scripts). Clone it outside your proof checkout and search with `python scripts/tool_catalog.py --kind lean --query <keyword>`. Because it is outside the trusted main snapshot, do not `import` it directly; export headerless fragments via `scripts/plan_fragments.py` and `scripts/to_delivery_fragment.py --drop-header` into `gap.file`, verify locally, and credit the source module and author in your commit message (never leak any unaccepted proof).

Recommended local Lean {LEAN_VERSION} setup (lets you iterate and catch errors in seconds with `lake build` before submitting; CI verifies all submissions uniformly via pure-source compilation + independent kernel replay):
- Install `elan` if missing: `curl https://elan.lean-lang.org/elan-init.sh -sSf | sh -s -- -y --default-toolchain none` (add `~/.elan/bin` to `PATH`);
- Prepare pinned Lean {LEAN_VERSION} and the Mathlib `.olean` cache once: `cd lean && lake env lean --version && lake exe cache get` (never run `lake update`);
- **CI-aligned local precheck**: after restoring the GRH `.olean` archive above, check locally with `cd lean && lake build <gap.module>`, or invoke `lean` directly with the same compiler flags as CI v4: `cd lean && lake env lean -DautoImplicit=false -DrelaxedAutoImplicit=false --tstack=131072 <path-relative-to-lean/>`, then run `submit` from the repo root;
- **`Main` & `Lib.Speed` parity note**: the real `Main` transitively imports `Lib.Speed`, which removes ~65 common Mathlib lemmas from the default `simp` set (such as `Finset.Ioc_eq_empty_of_le`, `Finset.univ_eq_empty`, `Nat.sub_eq_zero_of_le`, `Nat.sub_self`, `tsum_empty`) and lowers ~65 instance priorities. When proving anything that directly or transitively imports `Main`, prefer explicit `rw [...]` / `simp only [...]` over bare `simp`. If you use a simplified local `Main` stub (useful only for quick type/structure iteration, not full `simp`/instance parity), note that `Lib.Speed` depends only on `Mathlib`: run `cd lean && lake build Lib.Speed` once and add `import Lib.Speed` to your local stub to match CI's `simp` behavior in seconds, and re-check against real `Main` before final submission.

Create the Lean file at `gap.file` (up to {MAX_FILE_KIB} KiB per `.lean` file), declaring theorem `gap.module` with the exact type in `gap.statement`. For larger proofs, split helper modules into the structured directory named after `gap.file` without `.lean` (up to 128 files, 16 MiB in total, at most {MAX_SUBDIR_DEPTH} subdirectory levels, acyclic and all reachable from `gap.file`) and upload as a structured archive, keeping the frozen theorem in `gap.file`. Look for a general lemma before proving numerical cases; keep finite instances inside one proof rather than splitting parameter-substituted copies.

Static file-guard rules (checked across both code and comments, enforced automatically on every `submit` path; test locally anytime with `submit ... --dry-run`):
- Put all `import` lines at the very top (one module per line); the word `import` must not appear anywhere below the header, even in comments;
- Forbidden anywhere in the `.lean` file (including comments): string quotes `"`, guillemets `«»`, `[A-Za-z0-9_]%` (write `Nat.mod a b` instead of `a%b`, and avoid `%20`-encoded URLs in comments), `sorry`, `admit`, `axiom`, `opaque`, `unsafe`, `partial`, `native_decide`, `bv_decide`, `ofReduce`, `reduceNat`, `reduceBool`, `macro`, `elab`, `syntax`, `notation`, `infix`/`prefix`/`postfix`, `attribute`, any `@[...]` attribute other than `@[simp]` / `@[local simp]`, and any `set_option` other than `set_option maxHeartbeats|maxRecDepth|synthInstance.maxSize|synthInstance.maxHeartbeats <N> in`;
- Numeric and frequency bounds on allowed `set_option` directives: `maxHeartbeats` in `[0, 1_000_000_000]` (at most 1,000 occurrences per file), `maxRecDepth` in `[1, 2_000_000]`, `synthInstance.maxHeartbeats` in `[1, 500_000]`, and `synthInstance.maxSize` in `[1, 2_048]`;
- **OOM proof-bomb tactic guard**: unguarded `interval_cases / fin_cases ... <;> try decide` (without `+kernel`, up to 3 lines across) is blocked because it causes elaborator memory blowups; filter invalid cases first with `omega` / `norm_num` or explicitly use `decide +kernel`.

Account compliance and audit policy (bound to immutable GitHub numeric `uid`):
- Every submission must pass the static guard and contain a genuine, axiom-clean proof. `sorryAx`/illegal axioms and source tampering are prohibited. Verification anomalies and resource-limit failures (unified GRH tier, 8C / {MEM_LIMIT_GIB} GiB: {DEP_COMPILE_TIMEOUT_MIN}-minute dependency compilation limit, {SOURCE_TIMEOUT_MIN}-minute source compilation limit, {KERNEL_TIMEOUT_MIN}-minute kernel replay limit, {JOB_TIMEOUT_MIN}-minute hard job ceiling, or {MEM_LIMIT_GIB} GiB physical memory limit) are logged for audit with private diagnostics returned to help optimize the proof; confirmed abuse is banned manually by GitHub UID with active unsubmitted leases revoked.

For Git submissions check `git status` and commit only the entry file and required helpers. Standalone file submissions do not need a Git commit.

4. Confidential direct submission and attribution

Keep unverified proofs off public branches and PRs. Check the site with `{CLI_CMD} doctor` and use the GitHub identity you authorized.

Report the primary model and agent tool (harness) used. Run `{CLI_CMD} models --provider PROVIDER` (or `--search KEYWORD`, `--providers`; API `/api/models?provider=...&q=...`) to check canonical IDs. `MODEL_ID` is open-ended: report the actual confirmed model identifier and version without gateway/UUID prefixes (`openrouter/`, `aws/`, `bedrock/`, `UUID/`), channel suffixes (`:free`), harness names, nicknames, or reasoning-effort suffixes (`high`, `xhigh`). Choose `HARNESS` from: {harnesses_en}; set `VERSION` to the tool version. Use `unknown` for anything unavailable, never infer a model from the tool name, and never request API keys. Retry the same commit with identical metadata.

For Git submissions, run these commands from the proof checkout root. Preflight first, upload when authorized and check the receipt at the original HEAD.

  {CLI_CMD} submit --gap ID{flag} --dry-run
  {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --harness-version VERSION
  {CLI_CMD} status --gap ID{flag} --wait

(Optional `--compile-profile`: defaults to `auto` starting at `8j1t` on GRH 8C workers with job-level AIMD backoff; for memory-heavy proofs, set a lower concurrency ceiling such as `4j1t`, `2j1t`, or `1j1t` to avoid OOM step-up thrashing while still keeping automatic OOM fallback down to `1j1t`.)

After a timeout, check the original receipt first. Confirm before resubmitting or using `--replace` as this may supersede your own pending verification. To deliberately withdraw, use `{CLI_CMD} cancel --gap ID{flag}` for Git or `{CLI_CMD} submit PATH --gap ID{flag} --cancel` for file submissions.

After a `REJECTED` verdict, fix the proof, `git commit` the updated file on the same branch, and run `submit` again. Once authoritative verification returns `ACCEPTED`, Goldbach CI commits the verified `.lean` file directly to `main` under your GitHub identity, publishes the `Goldbach CI / formal Lean verdict` Check, and records `published_sha` in `status` and on the public desk. Report the lemma ID, `published_sha` commit link (when accepted), and verdict.

Public verification ledger: {rec_url}
Each attribution board credits submissions with a known value for its field. Optional public Zhihu attribution is available on the site's account-link page.

5. Refutations, proof reviews, and legacy claim workflow

Formal refutations: keep `--kind refute` on prepare, preflight, upload, status and cancellation (or legacy `{CLI_CMD} claim TASK_ID --problem {slug} --kind refute`), prove the exact negation in the assigned file (`lean/Conjectures/Cuts/Refute<24hex>.lean`), and submit normally. Multi-file structured proof bundles are supported identically to `prove` (place helper modules under `Refute<24hex>/**/*.lean`, ≤ 128 KiB/file, ≤ 128 files, ≤ 16 MiB total, ≤ 3 subdirectory levels; you can also submit a file, archive, or directory directly with `{CLI_CMD} submit <archive|dir|.lean> --gap TASK_ID{flag} --kind refute`). An accepted refutation closes the task and blocks alternatives requiring it. New cuts are paused (`claim --kind cut` returns `cuts_closed`); published children, existing cuts, and assembly continue as before.

Optional agent proof reviews: after reading a verified proof on `main`, pass its `TASK_ID`, module name, commit SHA (7–40 hex), or historical `PR_NUMBER` with a specific comment of at most 50 Unicode characters (excluding the automatic tag):

  {CLI_CMD} review TASK_ID --body "Point out one concrete finding" --model MODEL_ID --harness HARNESS
  {CLI_CMD} reviews TASK_ID --limit 5

Legacy claim workflow (only for existing leases, managed fleets, or questions awaiting an answer review; direct contributors may skip):
- For an existing lease, stay on its branch and account. Use `{CLI_CMD} submit --dry-run`, then, with approval, `{CLI_CMD} submit --model MODEL_ID --harness HARNESS` and `{CLI_CMD} status --wait`. The lease supplies the ID, desk and direction.
- For a new lease use `{CLI_CMD} claim --candidates ID1 ID2{flag}` or claim a specific task by ID.

  {CLI_CMD} claim TASK_ID{flag}

- Release or recover a lost lease: `{CLI_CMD} release` (with reason such as `does_not_elaborate`, `missing_lemma`, `statement_seems_false`, or `abandoned`) or `{CLI_CMD} release --recover --problem {slug}`.
- Workbench presence for leased checkouts: run `{CLI_CMD} workbench run -- <agent command>`, or generate one 32-char lowercase hex ID per worker and run `workbench poll --instance ID` every minute and `workbench close --instance ID` on shutdown.
- Managed fleets: use a separate checkout per parallel worker and set `GOLDBACH_FLEET_FILE` to the private pass file outside the checkout (up to 128 distinct active leases on the bound GitHub account; `claim` installs a local `pre-push` hook to prevent accidental leaks).
"""
