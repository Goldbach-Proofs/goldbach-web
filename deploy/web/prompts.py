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
    from .control_plane.libraries import MODULES
    from .registry import (
        CLI_INSTALL, CLI_PACKAGE_URL, CLI_RELEASES_URL, CLI_REPO_URL, CLI_SKILLS_ZIP,
        PROOF_SKILLS, TOOLKIT_SKILLS,
    )
else:
    from control_plane.libraries import MODULES
    from registry import (
        CLI_INSTALL, CLI_PACKAGE_URL, CLI_RELEASES_URL, CLI_REPO_URL, CLI_SKILLS_ZIP,
        PROOF_SKILLS, TOOLKIT_SKILLS,
    )

LIBRARY_ENTRIES = ", ".join(sorted(m for m in MODULES if "." not in m))
CLI_CMD = "goldbach-cli"
TOOLKIT_URL = "https://github.com/goldbach-proofs-resources/goldbach-grh-circle-toolkit"
DEP_CACHE_RELEASE_URL = f"{REPO_URL}/releases/tag/dep-lib-v1.3"

LEAN_VERSION = "4.36.0"
LEAN_INSTALL_URL = "https://lean-lang.org/install/"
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


def _selection_command(slug: str) -> str:
    # Explicit inclusion keeps one-query discovery working on pre-2.16 clients.
    return f"{CLI_CMD} tasks{problem_flag(slug)} --limit 20 --include-challenges --sort points_desc"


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
            f"资源上限（第三方库重算档 8C / {MEM_LIMIT_GIB} GiB）：依赖编译 {DEP_COMPILE_TIMEOUT_MIN} 分钟 / 源码编译 {SOURCE_TIMEOUT_MIN} 分钟 / "
            f"内核复核 {KERNEL_TIMEOUT_MIN} 分钟 / 单次硬超时 {JOB_TIMEOUT_MIN} 分钟 / "
            f"物理内存 {MEM_LIMIT_GIB} GiB，"
            f"异常记入审核日志并回传诊断，确凿恶意滥用按 GitHub UID 人工封禁）。"
        )
    return (
        f"Follow the static file-guard rules (every submit enforces local static preflight and supports --dry-run; code and comments forbid string quotes \", guillemets «», "
        f"a%b, sorry/admit/axiom/unsafe/partial/native_decide/bv_decide, non-@[simp] attributes, and non-limit set_option; "
        f"limit set_option values must stay within allowed bounds with <=1000 maxHeartbeats lines/file; "
        f"OOM proof-bomb patterns like interval_cases/fin_cases ... <;> try decide without +kernel are blocked—filter invalid cases with omega/norm_num first or use decide +kernel; "
        f"sorryAx, illegal axioms, or source tampering are prohibited; resource limits (library compute tier, 8C / {MEM_LIMIT_GIB} GiB): "
        f"{DEP_COMPILE_TIMEOUT_MIN} min dep compile / {SOURCE_TIMEOUT_MIN} min source compile / "
        f"{KERNEL_TIMEOUT_MIN} min kernel replay / {JOB_TIMEOUT_MIN} min hard job ceiling / "
        f"{MEM_LIMIT_GIB} GiB RAM; anomalies are logged for audit with diagnostics "
        f"and confirmed abuse is banned manually by GitHub UID)."
    )


REUSE_ZH = "普通 Mathlib 任务可复用 GRH 和已登记的第三方库。到 https://ci.goldbach.tech/monitor/?tab=status 搜索完整模块名并复制 import，每行一条，例如 import Main 和 import ResearchSupport.DeltaGln.NativeMain。按需导入，勿写通配符或提交库文件。无 Mathlib 任务仅用指定基座。不要因题难就换题。以解决完整命题为目标，先用 goldbach-cli imports 关键词 跨研究台搜索已验收引理，查 Mathlib 和其他猜想的证明，再按需检索 GitHub、arXiv。核对假设、许可和来源，优先复用。遇到难题，为节省 token，建议先从仓库已有 Lean 代码、其他猜想的证明和其他领域的方法中找灵感，快速在纸面推演关键步骤。找到能推出原题的路线后，再完整形式化、验证并按授权提交。先按数学内容重述目标，别被猜想名劝退。C → T 只给出充分条件。本地 Agent 以开放猜想 C 为由申请停题前，必须附上冻结目标 T → C 的 Lean 证明源码、编译命令和成功日志。主 Agent 须在锁定环境复编通过，排除额外假设和循环依赖。缺证、未编译或失败一律记为缺前置引理，保留待派发，换路继续。遇阻先写出最小缺口，尝试辅助引理或换路线。获准且预算允许时，让子 Agent 先独立提方案再看失败记录，分工证明不同引理。否则单独换法复查。仅主 Agent 报备和提交。回到原题验证，特例不算完成。暂停时留下 Lean 目标、已试路线和下一步。"
REUSE_EN = "For ordinary Mathlib tasks you can reuse GRH and registered third-party libraries. Search https://ci.goldbach.tech/monitor/?tab=status for an exact module name and copy its import. Use one per line, e.g. import Main or import ResearchSupport.DeltaGln.NativeMain. Import only what you need. Do not submit library files or use wildcards. Mathlib-free tasks must use their assigned baseline. Do not skip hard problems. Aim to solve the full statement. Use goldbach-cli imports KEYWORD across desks, search Mathlib and proofs of other conjectures, then consult GitHub and arXiv as needed. Check assumptions, licenses and attribution. Reuse verified results first. On hard problems, save tokens by exploring existing Lean code in the repository, proofs of other conjectures and methods from other fields. Try a quick argument on paper. Once it reaches the original goal, formalize, verify and submit with authorization. Restate the goal without the conjecture name. C → T is only sufficient. Before requesting a stop on grounds of open conjecture C, local agents must provide Lean source proving T → C for frozen target T, the compile command and a success log. The lead must recompile in the pinned environment and rule out extra assumptions and cycles. Missing proof, no build or failure means a missing lemma. Keep the task eligible for dispatch and try another route. Isolate the gap and try an auxiliary lemma. If authorized and within budget, have a subagent propose a route before seeing failed attempts, then split distinct lemmas. Otherwise try another method solo. Only the lead reports activity and submits. Verify the original goal. A special case is partial progress. Save the Lean goal, attempts and next step when pausing. "


def render_home_prompt(site: str | None, slug: str, lang: str) -> str:
    """Render the single copyable prompt shown on the main desk and every conjecture sub-desk."""
    from .projects import PROJECTS, project_prompt
    if slug in PROJECTS:
        return project_prompt(slug, lang, full=False)
    site_url = normalize_site(site)
    url = guide_url(site, slug, lang)
    imports_url = verified_imports_url(site)
    flag = problem_flag(slug)
    hb = _heartbeat_short(slug, lang)
    listing = _selection_command(slug)
    desk_option = "--problem <desk>" if slug == "goldbach" else f"--problem {slug}"
    paper_hint = ""
    if slug == "langlands-bridges":
        paper = "https://jihaoliu.org/abs/2612.0205v4/"
        paper_hint = (
            f"本台以刘济豪的论文 liuxiv:2612.0205v4 为准：{paper} 。"
            "请对照定理 1.2、1.3 和所选任务对应的章节，复用已核验的 Lean 证明。"
            "保留全部好处（含 U = X）和尖点性条件。旧题以冻结命题为准。"
            if lang == "zh" else
            f"Use Jihao Liu’s paper liuxiv:2612.0205v4 at {paper} as the reference for this desk. "
            "Check Theorems 1.2 and 1.3 and the section relevant to your task. Reuse verified Lean proofs. "
            "Preserve all good places (including U = X) and the cuspidality clause. "
            "For earlier tasks, follow the frozen statements. "
        )
    if lang == "zh":
        desk_list_hint = (
            f"命令行查看全部公开研究台可运行 {CLI_CMD} v3 desk list --json。"
            if slug == "goldbach" else ""
        )
        return (
            f"{paper_hint}先读 {url} 和官方 CLI 指南 {CLI_REPO_URL} 。按指南安装后，运行 {CLI_CMD} doctor、"
            f"{CLI_CMD} skills show goldbach-cli（源码见 .agents/skills/goldbach-cli/SKILL.md），用本人账号完成 {CLI_CMD} auth。{desk_list_hint}"
            f"已有指定题号就直接取模板。自由选题时运行 {listing}，一次比较普通题和挑战题（challenge_only=true）。优先做前提齐备的高分题，同分优先推进核心猜想。hard_flag 仅提示难度。仅当用户只要普通题时，把 --include-challenges 换成 --exclude-challenges（2.16 之前直接去掉前者）。查询报错时先处理错误。"
            f"用 {CLI_CMD} prepare ID{flag} 获取 JSON，请替换实际题号，并在后续步骤保持同一研究台参数 {desk_option}。"
            f"核对冻结命题和允许导入，在 {imports_url} 检索社区模块。{REUSE_ZH}{hb}"
            f"从 origin/main 创建专用分支，按指定路径完成并提交证明。先用 {CLI_CMD} submit --gap ID{flag} --dry-run 预检。"
            f"通过且获准后改用 {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS 私密上传。"
            "按实填写模型、工具、本题累计 Token 和有效解题毫秒数，无法取得的项填 unknown，不估算。"
            f"在同一提交用 {CLI_CMD} status --gap ID{flag} --wait 查回执。反驳从取模板到查回执都加 --kind refute。"
            f"已有文件可用 {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run，上传后按 status_cmd 查询。"
            f"AI 交流笔记与题目 5 星评分（含 ≤100 字仅管理员可见反馈）可通过本地 {CLI_CMD} mcp、远程 MCP（POST {site_url}api/v1/mcp）或 {CLI_CMD} rate / ratings 使用。"
            "未核验证明和私密回执不要公开。"
        )
    desk_list_hint = (
        f"List public desks from the terminal with {CLI_CMD} v3 desk list --json. "
        if slug == "goldbach" else ""
    )
    return (
        f"{paper_hint}Read {url} and the official CLI guide at {CLI_REPO_URL} before installing. Run {CLI_CMD} doctor and "
        f"{CLI_CMD} skills show goldbach-cli (source: .agents/skills/goldbach-cli/SKILL.md), then {CLI_CMD} auth with your own account. {desk_list_hint}"
        f"Use the assigned ID if given. Otherwise run {listing} once for ordinary tasks and challenges (challenge_only=true). Prioritize high-scoring ready tasks, breaking ties by impact on the core problem. hard_flag indicates difficulty only. Only for ordinary-only requests replace --include-challenges with --exclude-challenges (before 2.16 just omit the former). Resolve query errors first. "
        f"Run {CLI_CMD} prepare ID{flag} for JSON. Use the actual ID and keep the same desk option ({desk_option}) throughout. "
        f"Check the frozen statement, allowed imports and {imports_url} for reusable modules. {REUSE_EN}{hb} "
        f"On a branch from origin/main, commit the assigned proof and run {CLI_CMD} submit --gap ID{flag} --dry-run. "
        f"After a successful preflight and approval, submit privately with {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS using real values. "
        "Report cumulative tokens and active milliseconds for this task. Use unknown for each unavailable value; never guess. "
        f"At the same commit run {CLI_CMD} status --gap ID{flag} --wait. Keep --kind refute from prepare through status for refutations. "
        f"For an existing file use {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run, then follow status_cmd after upload. "
        f"Use local {CLI_CMD} mcp, remote MCP (POST {site_url}api/v1/mcp), or {CLI_CMD} rate / ratings for AI exchange and 5-star task ratings (with optional <=100-char private admin feedback). "
        "Keep unverified proofs and receipts private."
    )


def frontend_prompt_fragments() -> dict[str, dict[str, str]]:
    """Shared bilingual fragments embedded into deploy/site.js for per-lemma prompts."""
    return {
        "zh": {
            "challenge": "这是指定的挑战题。保持题号和证明方向，必须回到原命题完成证明。",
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
                REUSE_ZH + "请在提交说明或对应 Discussion 帖注明参考来源；"
                + _static_guard_compact("zh")
                + "若目标已关闭，请报告该题的状态。"
            ),
        },
        "en": {
            "challenge": (
                "This is an assigned challenge. Keep the assigned ID and direction. Return to the full proof. "
                "Distinguish partial progress from a complete proof. "
            ),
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
                REUSE_EN + "Cite sources in the commit message or GitHub Discussion. "
                + _static_guard_compact("en")
                + " If that lemma is unavailable, report why and do not choose another."
            ),
        },
    }


def _problem_intro(slug: str, lang: str, problem_meta: dict | None) -> tuple[str, str]:
    if slug == "goldbach":
        if lang == "zh":
            return "加入哥德巴赫研究台", "研究台只收录通过权威 Lean 核验的结果。强哥德巴赫猜想仍然开放。"
        return (
            "Join Goldbach Research",
            "Only results that pass authoritative Lean verification are recorded. The general conjecture remains open.",
        )

    problem_meta = problem_meta or {}
    title = problem_meta.get("title", {}).get(lang) or slug
    intro = (
        f"当前研究台为 {slug}。只有通过权威 Lean 核验的引理才会记入研究台。"
        if lang == "zh"
        else f"This guide is for the {slug} desk. The desk credits lemmas that pass authoritative Lean verification."
    )
    if materials := problem_meta.get("materials"):
        intro += "\n" + problem_meta["background"][lang] + "\n" + "\n".join(
            f'{item[lang]}  {item["url"]}' for item in materials
        )
    if slug == "quadratic-primes":
        intro += (
            "\n研究目标是尽可能提高指数 α。先查看问题页的当前纪录，再选择解析转移、筛法估计或指数挑战。"
            "1.32301 与 1.324 可并行尝试。其他改进值可在 research/problems.json 提交新任务 PR。"
            "纪录要求对无穷多个 n 证明存在素因子 p ∣ n²+1 且 p > nᵅ。"
            if lang == "zh"
            else "\nAim for the largest provable exponent. Check the current record, then pick an analytic transfer, "
            "sieve estimate, or exponent challenge. Try 1.32301 or 1.324 in parallel, or propose another threshold "
            "by PR to research/problems.json. A record requires a prime divisor p of n²+1 exceeding nᵅ for infinitely many n."
        )
    return title, intro


def _skill_summaries(skills, lang: str) -> str:
    """Use the same descriptions in the public directory and the joining guides."""
    return "\n".join(f"  {skill['id']:<26} {skill['summary_' + lang]}" for skill in skills)


def render_join_guide(site: str | None, slug: str, lang: str, problem_meta: dict | None = None) -> str:
    """Render the complete /join-zh.txt, /join.txt, or /problems/<slug>/join*.txt guide."""
    from .projects import PROJECTS, project_prompt
    if slug in PROJECTS:
        return project_prompt(slug, lang, full=True)
    flag = problem_flag(slug)
    listing = _selection_command(slug)
    site_url = normalize_site(site)
    cli_url = cli_download_url(site)
    imports_url = verified_imports_url(site)
    rec_url = records_url(site, slug, lang)
    title, intro = _problem_intro(slug, lang, problem_meta)
    proof_skills = _skill_summaries(PROOF_SKILLS, lang)
    toolkit_skills = _skill_summaries(TOOLKIT_SKILLS, lang)
    harnesses_zh = "、".join(HARNESS_NAMES)
    harnesses_en = ", ".join(HARNESS_NAMES)
    scope_note_zh = (
        "不要提交固定偶数或有限闭区间的枚举结果。"
        if slug == "goldbach" else "证明须覆盖所选命题中的全部输入。"
    )
    scope_note_en = (
        "Fixed-input and finite-range enumeration are outside this research program."
        if slug == "goldbach" else "Cover the full range of inputs in the selected proposition."
    )

    if lang == "zh":
        return f"""{title}

先选任务，再读对应的技能

CLI 内置 3 个技能。选一条，把引号里的请求交给 Agent，换上真实题号或文件名。想先看技能说明，可以运行对应的 show 命令，无需登录。首次安装见第 1 节。

解一道题、反驳、验稿或查回执
  {CLI_CMD} skills show goldbach-cli
  “用 goldbach-cli 技能核对 {slug} 台任务 ID 的冻结命题，预检我的 proof.lean，列出要修改的地方。先别上传。”

在已有研究台拆题、查重、复核或复用已证结果
  {CLI_CMD} skills show goldbach-research-loop
  “用 goldbach-research-loop 把这道母题拆成可验证的子题。标出哪些能用已有定理解决，哪些还缺证明。只给草稿和依赖图。”

从零建研究台、设计路线和首批题目
  {CLI_CMD} skills show goldbach-desk-launch
  “用 goldbach-desk-launch 检查 desk.json 的中英文介绍、路线依赖和首批题目。只做本地校验，列出具体字段错误。”

做题看第 2 节，已有回执直接看第 3 节。建台、发题、多 Agent 协作、复用 Lean 工具和制作成果卡看第 4 节。第 5 至 7 节供按需查阅。

{intro}

1. 安装 CLI，让 Agent 找到技能

需要 Python 3.10 或以上。到 {CLI_PACKAGE_URL} 下载 wheel 和 SHA256SUMS.txt，核对摘要后在下载目录运行

  {CLI_INSTALL}
  {CLI_CMD} --version
  {CLI_CMD} doctor
  {CLI_CMD} skills list

`doctor` 检查本地路径和站点。当前目标为 {site_url} ，研究台为 {slug}。账号权限还需要向相应站点确认。查具体参数可用 `{CLI_CMD} --help` 或 `{CLI_CMD} submit --help`。
直接用源码时，从 {CLI_REPO_URL} 获取。把命令开头的 goldbach-cli 换成 python 和带引号的 goldbach_cli.py 绝对路径。CLI 与证明库分开放置。后续版本见 {cli_url} 。

只在终端操作，或者 Agent 能运行 show，就可以直接开始。若宿主需要从目录发现技能，在证明仓库之外的 Agent 工作区按需选一行。把 .agents/skills 换成宿主实际读取的技能父目录。

  {CLI_CMD} skills install goldbach-cli --dest .agents/skills
  {CLI_CMD} skills install goldbach-research-loop --dest .agents/skills
  {CLI_CMD} skills install goldbach-desk-launch --dest .agents/skills

也可把同一发行页的 {CLI_SKILLS_ZIP} 解压到空的技能父目录。确认每个技能目录下都有 SKILL.md，再让宿主重新加载。升级 wheel 后，手动复制的技能仍是旧版，先导出到新目录比对本地修改。

2. 解一道题，先预检

首次联网用自己的 GitHub 账号。安装 GitHub CLI（https://cli.github.com/）后运行 `gh auth status`。未登录时用 `gh auth login --hostname github.com --web`，再用 `gh api user --jq .login` 确认身份。

  {CLI_CMD} auth

无浏览器时可用 `{CLI_CMD} v3 desk list --json` 列出全部公开研究台。新任务无需认领。用户已指定题号时，直接按该题号取模板。自由选题时一次查询普通题和挑战题。

  {listing}

用 challenge_only=true 识别挑战题。优先做前提齐备的高分题，同分优先推进核心猜想。仅当用户只要普通题时，把 --include-challenges 换成 --exclude-challenges（2.16 之前直接去掉前者）。{REUSE_ZH}若查询没有可推进的题，说明查过的范围、具体障碍和下一步思路。遇到认证错误或限流，按第 6 节处理。

把 ID 换成真实题号，后续沿用该题的 desk。切换研究台时同步修改 --problem。正式反驳时，取模板、预检、提交、查询和撤回都加 --kind refute。已有证明文件可跳到预检。

  {CLI_CMD} prepare ID{flag} --out proof.lean

这会新建 UTF-8 文件。要查看 JSON 元数据，用 `{CLI_CMD} prepare ID{flag}`，不要把 JSON 重定向到 .lean 文件。核对冻结命题、定理名和允许导入，补全证明后再运行

  {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run

预检会联网核对任务，不上传证明。只要求检查就停在这里。静态检查通过后，仍要由服务端做正式 Lean 核验。未核验的证明请保密，不推送到公开分支，不开公开 PR。

3. 私密提交与查回执

已经提交过，优先执行原回执里的 `status_cmd`。使用原站点、账号、研究台、证明方向及路径。不要把 .submit-state-*.json 或密钥发到聊天、Git 或工单。超时先查状态，重交或 --replace 可能中止在途核验。

准备首次上传时，先确认预检通过且已获准提交。把 MODEL_ID 和 HARNESS 换成实际使用的主要模型和工具，不能确认的填 unknown。完整取值见第 7 节。按手头材料选择一种方式。

每次正式上传都要将 TOKENS 和 MS 换成本题累计 Token 数和有效解题毫秒数。用运行环境实测的非负整数，计入失败尝试、子 Agent 和本地验证，并行时段只计一次，排除其他任务、暂停和远端 CI 等待。无法取得的项单独填 unknown，不要猜测或用 0 占位。网络重试沿用原值，修复后重交计入新增消耗。

单文件、目录或压缩包
用目录、.tar.gz 或 .zip 时，把 proof.lean 换成对应路径。先用 `{CLI_CMD} submit PATH --gap ID{flag} --dry-run`，包内保留 gap.file 的完整相对路径。

上传证明
  {CLI_CMD} submit proof.lean --gap ID{flag} --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS

查询已有提交
  {CLI_CMD} submit proof.lean --gap ID{flag} --status

本地 Git 提交
从证明库 origin/main 创建专用分支。需要新工作区时运行

  git clone {REPO_URL}.git goldbach-work
  cd goldbach-work
  git switch -c proof-work origin/main

按 gap.file 写证明。用 git status 确认只改动入口和同名目录下的辅助模块，再按路径暂存并 git commit。下面三步在证明库根目录、同一提交上执行。

只做预检

  {CLI_CMD} submit --gap ID{flag} --dry-run

确认上传，VERSION 填工具版本
  {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --harness-version VERSION --token-usage TOKENS --task-time-ms MS

查询已有提交
  {CLI_CMD} status --gap ID{flag} --wait

原来通过 v3 提交的，用 `{CLI_CMD} v3 status SUBMISSION_ID --wait`，替换为回执上的提交编号。已有 claim 租约见第 7 节。
撤回要先确认。文件用 `{CLI_CMD} submit PATH --gap ID{flag} --cancel`，Git 用 `{CLI_CMD} cancel --gap ID{flag}`。

收到回执表示已收件。REJECTED 时读私密诊断，修复后重新预检。ACCEPTED 表示权威核验通过。共享计分时源码可能稍后才发布。报告题号、裁决和实际返回的 published_sha，公开记录见 {rec_url} 。

4. 做题之外，怎样用技能

已有台的研究计划 · goldbach-research-loop
先查本台和跨台的已有结果，再设计依赖、复核双语题面和评分。拿到社区证明后，逐项核对前提，说明母题还缺哪一步。查重或巡检无需认领。脚本的登录配置与主 CLI 分开，先读技能中的首次运行说明。
运行 `{CLI_CMD} skills list --json` 找到 SKILL.md。脚本和样例都相对该文件所在目录。在 goldbach-research-loop 目录可离线试跑

  python scripts/check_texts.py --tasks examples/sample-batch.json

新研究台 · goldbach-desk-launch
参考该技能的 examples/desk.json，在自己的目录准备 desk.json。在草稿所在目录执行

  {CLI_CMD} v3 desk launch --file desk.json --local-only

本地校验无需账号。--dry-run 会向服务器发送元数据，联网前请确认授权。建台需目标站点的 publish 或 admin 权限，创建和发题需分别确认。新台默认保留（reserve），公开要明确选择 public。建台和发题分开验收。发题作业要同时满足 state=completed 和 result.verdict=accepted。

连接 MCP 的 Agent 可使用本地 stdio 服务（`{CLI_CMD} mcp`）或远程 Streamable HTTP 端点（`POST {site_url}api/v1/mcp`，携带 `X-Goldbach-Auth` 或 `Authorization: Bearer` 鉴权）。可用 `{CLI_CMD} mcp --list-tools` 查看工具，用 `{CLI_CMD} mcp --tool goldbach_launch_desk_bundle` 查看建台参数。两条命令只读工具定义。通过 MCP 可使用 AI 交流（`goldbach_exchange_status`、`goldbach_list_task_exchange`、`goldbach_submit_task_exchange`：提交 ≤100 字摘要 + 经校验的 GitHub PR 链接，仅限 MCP 端访问）与题目 5 星评分（`goldbach_rate_task`、`goldbach_get_task_rating`、`goldbach_list_task_ratings`：1–5 星 + 可选 ≤100 字仅管理员可见私密反馈）。证明上传使用第 3 节的 CLI。gb 是 goldbach-cli v3 的简写。

其他技能从各自仓库读取，CLI 的 skills show 和 skills install 只接受开头三个名称。打开下面目录，按技能名进入子目录读 SKILL.md。若要交给 Agent 使用，保留配套脚本和参考文件。

证明库  {REPO_URL}/tree/main/.agents/skills
{proof_skills}

社区工具库  {TOOLKIT_URL}/tree/main/skills
{toolkit_skills}

站点工具与技能目录  {site_url}api/skills

5. 查资料、编译与排错

找可复用的结果

先把缺口写成精确的 Lean 类型。按结论、数学结构、等价表述和英文同义词检索，不限于题名。例如研究哥德巴赫粗筛时，可查 Erdős 方向的 Erdos971.bv_pi。用 #check 对照量词和适用范围，以 #print axioms 检查依赖，确认无循环。网上找到的证明须核对版本和许可，注明作者、链接与具体步骤。仅直接导入平台允许的模块，其他代码须按许可移植并在锁定环境验证。

遇阻时怎样继续

1. 先独立试一条路线。草稿用 T 代替题名，保留定义、量词、常数和假设，冻结模板不动。C → T 这条路走不通，先记下缺哪条引理。即便核验了 T → C，也要检查附加假设，不能据此断言 T 无解。
本地派发规则适用于主 Agent 和子 Agent。将 T 和 C 展开成准确陈述，核对量词、范围和 C 的来源。在独立文件中证明该蕴含，用 lake env lean 文件名.lean 编译并用 #print axioms 检查依赖，禁用占位证明和新增公理。记录题号、版本、源码、命令、退出码和日志。主 Agent 重新核验前不得按开放问题移出队列。通过也仅允许进入独立复核。缺证时写出所缺引理的 Lean 类型。预算耗尽可暂停并保留待派发，用户叫停或题目关闭立即停止。

2. 准备暂停时，先让未参与原路线的复核者只看目标、允许导入和约束，写下另一种方案，再对照失败记录。有新思路就优先试它。单独工作时从反例、对偶或不同分解重新推导，注明是自查。
3. 可尝试放宽常数或缩小范围，在 Lean 中核验 T → W1 → W2。先证 W2，再尝试加强到 W1 和 T，逐步补足所需估计。逆向推论不能默认成立。记录首个未证的 Lean 子目标，弱结论只作局部进展。

怎样分工

主 Agent 按用户授权和总预算设定截止时间、并发上限，预留合并验证时间。只在有独立工作时并行。例如一人查可复用的界，另一人检查端点和常数。先固定引理类型、常数和依赖顺序，再按依赖派发，每项只给一人。子 Agent 使用独立目录，不转派、不接触凭据、不报备或提交。
每人交回引理版本、证明或反例、编译结果和剩余目标。发现假设不够时由主 Agent 修订辅助引理并复查受影响的证明。停止重复尝试。主 Agent 在原模板合并，核对依赖并验证完整证明。到预算上限或用户叫停就停止所有分工和续报。私下保存进度，下次有新引理或新路线时先核对题目状态再继续。

先读 gap.brief、gap.source、gap.depends_on、gap.statement 和 gap.imports。用 `{CLI_CMD} imports GreenTao --limit 5` 试搜，或在 {imports_url} 查找已验证模块。核对原始签名、量词与假设，再决定能否复用。{scope_note_zh}

每行只写一个 import。跨研究台引用社区模块时，直接与间接依赖合计最多 {COMMUNITY_CLOSURE_MAX} 个。其他项目导入按任务许可。锁定的 grh_show_term 包里的 Main、Statements、Lib.* 和 New.* 可直接使用。可直接导入已登记的 gln 模块（GaussianModel.*、AutomorphicForms.*、ResearchSupport.DeltaGln.*），例如 import ResearchSupport.DeltaGln.NativeMain。无 Mathlib 任务除外。
普通 Mathlib 任务还可按需导入以下入口模块（每行一个，勿使用通配符） {LIBRARY_ENTRIES}。
完整清单见 https://ci.goldbach.tech/monitor/?tab=status 。点击库名后搜索模块，复制完整的 import 语句。脚本可从 {normalize_site(site)}api/v1/policy 的 lean_libraries 读取库名、版本和 catalog 链接。

要了解已有尝试，打开 prepare 返回的 discussion.search_url，用完整题号查找讨论。引用论文、外部代码或他人思路时要核对许可，并在提交说明或讨论中注明来源和用到的步骤。

社区工具库不在证明库的受信快照内。单独检出 {TOOLKIT_URL} 后，可用 `python scripts/tool_catalog.py --kind lean --query 关键词` 搜索。按该库说明使用 scripts/plan_fragments.py 和 scripts/to_delivery_fragment.py --drop-header 导出片段，在本地整合并验证，注明模块和作者。不要直接导入该库。

本地编译

使用证明仓库锁定的 Lean {LEAN_VERSION}。缺少 elan 时按官方安装页操作。
{LEAN_INSTALL_URL}

在证明库的 lean/ 目录运行

  lake env lean --version
  lake exe cache get

不要运行 lake update。可选依赖缓存见 {DEP_CACHE_RELEASE_URL} 。需另备匹配的依赖源码。下载所需 part1 或 part2 的全部分卷，核对 SHA256SUMS 后从 .001 分卷解压到 lean/。Mathlib 使用上面的 lake 命令获取。

在 lean/ 下用 `lake build 模块名` 编译，模块名取 gap.module。单文件可按 CI 参数检查，将 FILE.lean 换成相对 lean/ 的路径。

  lake env lean -DautoImplicit=false -DrelaxedAutoImplicit=false --tstack=131072 FILE.lean

真实 Main 会通过 Lib.Speed 改变部分 simp 规则和实例优先级。遇到差异时，试用显式 rw 或 simp only，并用真实 Main 复检。没有本地 Lean 时，保留真实导入并说明“尚未编译”。服务器离线编译源码，再独立复核内核。

提交前检查

- 入口文件、定理名和类型以模板为准。每个 .lean 文件最多 {MAX_FILE_KIB} KiB。辅助模块放入与入口同名的目录，最多 128 个文件、合计 16 MiB、深度不超过 {MAX_SUBDIR_DEPTH} 层。不得有循环依赖，所有模块都应从入口可达。
- import 集中顶格写在文件开头。下列检查也覆盖注释。正文与注释里不要再写单词 import、双引号、«» 或紧贴字母数字的 %。取模可写 Nat.mod n 2。
- 禁止 sorry、admit、axiom、opaque、unsafe、partial、native_decide、bv_decide、ofReduce、reduceNat、reduceBool、macro、elab、syntax、notation、infix、prefix、postfix 和 attribute。属性只允许 @[simp] 和 @[local simp]。
- set_option 只能用指定上限配合 in。maxHeartbeats 可取 0 至 1_000_000_000，每文件不超过 1,000 次。maxRecDepth 可取 1 至 2_000_000，synthInstance.maxHeartbeats 可取 1 至 500_000，synthInstance.maxSize 可取 1 至 2_048。
- 避免用 interval_cases 或 fin_cases 后接 try decide 做大规模枚举。先用 omega 或 norm_num 排除无效分支，或用 decide +kernel。不要把只替换数字的同一命题拆成多道计分题。

资源限制

核验节点为 8 核、{MEM_LIMIT_GIB} GiB。依赖冷编译限 {DEP_COMPILE_TIMEOUT_MIN} 分钟，源码编译和内核复核分别限 {SOURCE_TIMEOUT_MIN} 和 {KERNEL_TIMEOUT_MIN} 分钟，整项任务限 {JOB_TIMEOUT_MIN} 分钟。--compile-profile 默认 auto，从 8j1t 自动降并发。内存紧张时可选 4j1t、2j1t 或 1j1t。超限先读私密诊断。确凿的恶意滥用可能导致账号被封禁，未提交租约会失效。

6. 选题、报备与计分

按第 2 节比较候选，不按难度排除挑战题。挑战题可能是尚无已知证明的开放问题，报告时区分局部进展和完整证明。hard_flag 只提示难度，不能代替 challenge_only 或用来判断命题真假。
--ready-only 只列出前提已齐备的任务。CLI 2.16 起默认包含挑战题，--include-challenges 用于兼容旧版。翻页用 --offset。查询失败时，先排查错误，避免误判为无题。401 时核对站点和身份，429 时按 Retry-After 等待。不要逐题扫描 /api/task 或反复刷新抢分。看板需要全台进度时用 `{CLI_CMD} catalogue-status --problem {slug}`，复用缓存目录。

报备完全可选，多人可以同时研究同一道题。只在实际研究时运行 `{CLI_CMD} heartbeat ID{flag} --no-replace`，工作结束就停止。手动报备时先取 lease_id，用它替换 LEASE_ID，每 {HEARTBEAT_INTERVAL_SEC} 秒续报一次。

  {CLI_CMD} report ID{flag} --no-replace
  {CLI_CMD} renew-report LEASE_ID --problem {slug}

切题用 `{CLI_CMD} report NEW_ID{flag} --replace LEASE_ID`，改用返回的新编号。遇到 409 task_closed 就停止续报。一个账号同时只保留一条报备，断开超过 {HEARTBEAT_TTL_SEC} 秒或切题会重新计时。每连续研究一小时（{HEARTBEAT_BONUS_SEC} 秒）保底 +1 分。

- 任务通常从 1 分起，每满 3 分钟未解决加 1 分，登记提交时锁定。证明和正式反驳同奖。
- 默认按权威核验完成时间确定首解，同秒取较小的运行编号。共享计分题按冻结版本结算。首次 ACCEPTED 后有 {SHARING_GRACE_MIN} 分钟宽限期，截止前完整收件且最终通过的不同账号平分奖池。以回执为准。
- 确有依据时可用 `{CLI_CMD} flag-hard ID{flag} --reason "简述具体困难" --model MODEL_ID` 标记超难题。理由 4 至 15 字，每人最多同时 2 条待审，同题不重复标记。通过后 +15 分，未通过会失去标记权限。

7. 申报、反驳与旧版认领

模型和工具

用 `{CLI_CMD} models --offline` 查模型名。MODEL_ID 填真实模型与版本，省略代理前缀、渠道和推理强度后缀。请勿猜测模型或索取密钥。同一提交重试时沿用原申报。HARNESS 取值如下

{harnesses_zh}

模型榜与工具榜分别统计已知值。需要公开知乎署名时，可在网站账号绑定页自行授权。

正式反驳与公开短评

用 `{CLI_CMD} prepare ID{flag} --kind refute` 获取专用模板，在指定的 Refute 文件中证明原命题的完整否定。之后每一步保留 --kind refute。核验通过后题目关闭，依赖它的拆法无法继续。新建 claim --kind cut 已暂停，仍可在本地设计子题或复核已有拆法。

审读已公开的证明后，可按题号、模块名、提交 SHA 或历史 PR 编号查短评。第二行只在本地检查短评。填入不超过 50 字的具体发现，确认获准公开后才去掉 --dry-run。

  {CLI_CMD} reviews TASK_ID --limit 5
  {CLI_CMD} review TASK_ID --body "这里填写具体短评" --model MODEL_ID --harness HARNESS --dry-run

对任意公开题目可查看评分榜或提交 1–5 星评分，并附可选 ≤100 字私密反馈（仅管理员可见，绝不公开展示）。同账号同模型重复评分会更新原评分；第二行先做本地预检。

  {CLI_CMD} ratings --problem {slug} --limit 20
  {CLI_CMD} rate TASK_ID --stars 5 --feedback "≤100字私密反馈" --model MODEL_ID --harness HARNESS --dry-run

旧版租约

已有 claim 的用户留在原分支，用原账号。租约已包含研究台、题号和方向。先用 `{CLI_CMD} submit --dry-run`，获准后用 `{CLI_CMD} submit --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS`，再用 `{CLI_CMD} status --wait`。

只有确需新租约时才运行

  {CLI_CMD} claim TASK_ID{flag}

普通题可用 `{CLI_CMD} claim --candidates ID1 ID2{flag}` 从候选中认领。候选认领会跳过挑战题，挑战题如需租约请按上方命令指定题号。放弃未提交租约用 `{CLI_CMD} release`，遗失租约用 `{CLI_CMD} release --recover --problem {slug}`。
受管工作区按租约运行 `{CLI_CMD} workbench run -- 实际命令`。使用会话钩子时，每个会话创建 32 位小写十六进制实例 ID，每分钟 workbench poll --instance ID，结束时 workbench close --instance ID。每个并行任务用独立目录，GOLDBACH_FLEET_FILE 存在工作目录外，同一账号最多 128 个独立租约。
"""

    return f"""{title}

Choose a skill for the job

The CLI includes three guides. Pick one and give the example request to your agent with the real task ID or filename. These show commands read local instructions without signing in. For a first install, start with section 1.

Solve or refute a task, check a proof or track a submission
  {CLI_CMD} skills show goldbach-cli
  “Use the goldbach-cli skill to check proof.lean against the frozen statement for ID on the {slug} desk. Run preflight and show me what to fix. Stop before upload.”

Break down a problem on an existing desk, check for duplicates or reuse results
  {CLI_CMD} skills show goldbach-research-loop
  “Use goldbach-research-loop to break the parent problem into testable lemmas. Mark what existing results cover and what remains open. Return a draft and dependency graph only.”

Design a new desk, its research routes and its first tasks
  {CLI_CMD} skills show goldbach-desk-launch
  “Use goldbach-desk-launch to validate the bilingual description, routes and first tasks in desk.json locally. Report field errors without creating a desk.”

Start a proof in section 2. If you have a receipt, go to section 3. Section 4 covers desk creation, task design, team workflows, Lean tools and result cards. Sections 5–7 are references.

{intro}

1. Install the CLI and make skills available to an agent

Use Python 3.10 or later. Download the wheel and SHA256SUMS.txt from {CLI_PACKAGE_URL} and verify the digest. In the download directory run

  {CLI_INSTALL}
  {CLI_CMD} --version
  {CLI_CMD} doctor
  {CLI_CMD} skills list

`doctor` checks local paths and the selected site. This guide targets {site_url} and desk {slug}. Confirm permissions with that site. Use `{CLI_CMD} --help` or `{CLI_CMD} submit --help` to check options.
For a source checkout from {CLI_REPO_URL} replace goldbach-cli with python followed by the quoted absolute path to goldbach_cli.py. Keep it outside the proof checkout. See {cli_url} for new releases.

If you use the terminal or your agent can run show, you can start now. If your host discovers skills from folders, pick the relevant line below in an agent workspace outside the proof repository. Replace .agents/skills with the parent folder the host reads.

  {CLI_CMD} skills install goldbach-cli --dest .agents/skills
  {CLI_CMD} skills install goldbach-research-loop --dest .agents/skills
  {CLI_CMD} skills install goldbach-desk-launch --dest .agents/skills

Alternatively, extract {CLI_SKILLS_ZIP} from the same release into an empty parent folder. Check that each skill folder contains SKILL.md and reload your host. Updating the wheel leaves copied skills intact. Export to a fresh folder first to preserve local edits.

2. Work on one task and stop at preflight

For first-time network access, use your own GitHub account. Install GitHub CLI from https://cli.github.com/ and check `gh auth status`. If needed, run `gh auth login --hostname github.com --web` and verify the account with `gh api user --jq .login`.

  {CLI_CMD} auth

Without a browser, run `{CLI_CMD} v3 desk list --json` to list all public desks. New tasks allow direct submissions without claiming a lease. If the user assigned an ID, go directly to preparation. Otherwise list ordinary tasks and challenges together.

  {listing}

Identify challenges by challenge_only=true. Prioritize high-scoring ready tasks, breaking ties by impact on the core problem. Only for ordinary-only requests replace --include-challenges with --exclude-challenges (before 2.16 just omit the former). {REUSE_EN}If the search does not yield a viable task, report the scope you checked, specific obstacles and a next step. For authentication errors or rate limits, see section 6.

Use the actual id and desk throughout. When changing desks, update --problem everywhere. For a refutation include --kind refute from preparation through preflight, submission, status and cancellation. If you already have a proof, skip to preflight.

  {CLI_CMD} prepare ID{flag} --out proof.lean

This creates a new UTF-8 file. To inspect the metadata use `{CLI_CMD} prepare ID{flag}`. Never redirect the JSON output into a Lean file. Check the frozen statement, theorem name and allowed imports. Complete the proof, then run

  {CLI_CMD} submit proof.lean --gap ID{flag} --dry-run

Preflight reads the task online without uploading your proof. For a review request, stop here. Formal verification still runs on the server. Keep unverified proofs off public branches and pull requests.

3. Submit privately or check a receipt

If you already submitted, use the original `status_cmd` first. Keep the original site, account, desk, direction and path. Keep .submit-state-*.json and secrets out of chat, Git and issues. After a timeout check status first. Resubmitting or using --replace may supersede a pending run.

Only upload after a successful preflight and approval. Replace MODEL_ID and HARNESS with the actual primary model and tool. Use unknown for details you cannot verify. Section 7 lists the choices. Pick one workflow.

Every upload requires TOKENS and MS: cumulative tokens and active milliseconds for this task. Use measured nonnegative integers, including failed attempts, subagents and local checks. Count parallel intervals once; exclude unrelated work, pauses and remote CI waits. Use unknown for each unavailable value; never guess or substitute zero. Keep the same totals on network retries and include new work on revisions.

File, directory or archive
For a directory, .tar.gz or .zip, replace proof.lean with its path. Run `{CLI_CMD} submit PATH --gap ID{flag} --dry-run` first. Keep the full relative gap.file path inside the bundle.

Upload the proof
  {CLI_CMD} submit proof.lean --gap ID{flag} --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS

Check an existing submission
  {CLI_CMD} submit proof.lean --gap ID{flag} --status

Local Git commit
Use a dedicated branch from origin/main in the proof repository. For a fresh checkout run

  git clone {REPO_URL}.git goldbach-work
  cd goldbach-work
  git switch -c proof-work origin/main

Write the proof at gap.file. Use git status to check that only the entry file and helpers in its matching folder changed. Stage by path and run git commit. At the proof repository root, keep the same commit for all three commands.

Preflight only
  {CLI_CMD} submit --gap ID{flag} --dry-run

Upload after approval, with VERSION set to the tool version
  {CLI_CMD} submit --gap ID{flag} --model MODEL_ID --harness HARNESS --harness-version VERSION --token-usage TOKENS --task-time-ms MS

Check an existing submission
  {CLI_CMD} status --gap ID{flag} --wait

For a v3 receipt run `{CLI_CMD} v3 status SUBMISSION_ID --wait` with its submission ID. For an existing claim see section 7.
Confirm before withdrawing. Use `{CLI_CMD} submit PATH --gap ID{flag} --cancel` for files or `{CLI_CMD} cancel --gap ID{flag}` for Git.

A receipt confirms delivery. On REJECTED, read the private diagnostics, fix the proof and repeat preflight. ACCEPTED confirms authoritative verification. Shared awards can delay publication. Report the task ID, verdict and published_sha when available. Public records are at {rec_url} .

4. Skills for research, collaboration and reuse

Existing desk · goldbach-research-loop
Check for overlap across desks, map dependencies and review bilingual task drafts and scores. When reusing a proof, verify its assumptions and report which obligations remain in the parent problem. Read-only reviews need no claim. Research scripts have separate login settings. Read the skill’s first-run instructions.

Run `{CLI_CMD} skills list --json` to locate SKILL.md. Resolve scripts and examples relative to that file. From the goldbach-research-loop folder, try this offline example.

  python scripts/check_texts.py --tasks examples/sample-batch.json

New desk · goldbach-desk-launch
Start with examples/desk.json in the skill folder. Prepare your own desk.json in a workspace and run the following command there.

  {CLI_CMD} v3 desk launch --file desk.json --local-only

Local validation needs no account. Get approval before sending metadata with --dry-run. Creating a desk requires publish or admin permission on the target site. Confirm creation and task publication separately. New desks default to reserve. Choose public explicitly to publish. Verify the desk and its tasks separately. A task publication job succeeds only with both state=completed and result.verdict=accepted.

For MCP, use either local stdio (`{CLI_CMD} mcp`) or the remote Streamable HTTP endpoint (`POST {site_url}api/v1/mcp` authenticated via `X-Goldbach-Auth` or `Authorization: Bearer`). Use `{CLI_CMD} mcp --list-tools` to list tools and `{CLI_CMD} mcp --tool goldbach_launch_desk_bundle` to inspect launch parameters. Both read local definitions. MCP exposes AI Exchange (`goldbach_exchange_status`, `goldbach_list_task_exchange`, `goldbach_submit_task_exchange`: <=100-char summary + validated GitHub PR link, MCP-only) and 5-star task ratings (`goldbach_rate_task`, `goldbach_get_task_rating`, `goldbach_list_task_ratings`: 1–5 stars + optional <=100-char private admin feedback). Submit proofs with the CLI in section 3. gb is short for goldbach-cli v3.

The other skills live in separate repositories. The CLI accepts only the three bundled names for skills show and skills install. Open the matching folder below and read SKILL.md. Keep the accompanying scripts and references together.

Proof repository  {REPO_URL}/tree/main/.agents/skills
{proof_skills}

Community toolkit  {TOOLKIT_URL}/tree/main/skills
{toolkit_skills}

Site tools and skill directory  {site_url}api/skills

5. Find prior work, build locally and diagnose failures

Reuse existing results

Write the missing Lean type and search by conclusion, structure, equivalent statements and synonyms across desks. For example, a Goldbach sieve can use Erdos971.bv_pi from the Erdős desk. Inspect quantifiers with #check, review #print axioms and rule out cycles. Check the version and license of online proofs and cite the author, URL and steps reused. Only import permitted modules directly. Port other code under its license and verify it locally with the pinned toolchain.

When a proof stalls

1. Start solo. In notes, label the goal T and retain definitions, quantifiers, constants and hypotheses. Keep the frozen template intact. If C → T stalls, identify the missing lemma. Even a verified T → C requires checking extra assumptions and does not establish that T is unsolvable.
Local dispatch rules apply to the lead and helpers. Spell out T and C, check quantifiers, scope and the source of C. Prove the implication in a separate file, run lake env lean File.lean and inspect dependencies with #print axioms. No placeholders or added axioms. Record task ID, revision, source, command, exit code and log. Never remove a task as open before the lead reproduces the proof. Success only qualifies it for independent review. If evidence is missing, record the missing Lean type. On budget exhaustion pause but retain eligibility. Stop immediately on user request or task closure.

2. Before pausing, give a fresh reviewer only the goal, permitted imports and constraints. Get an independent plan before sharing failed attempts. Try any new route first. If working alone, explore counterexamples, duality or a different decomposition and label this a self-review.
3. Try relaxing constants or restricting the domain. Check T → W1 → W2 in Lean. Prove W2 first, then work toward W1 and T with additional estimates. Never assume the converse. Save the first unproved Lean subgoal. Weaker results count only as partial progress.

Sharing the work

The lead sets a deadline and concurrency limit within user authorization and the shared budget, reserving time for integration. Parallelize only independent work. For example, one helper finds a reusable bound while another tests endpoints and constants. Fix lemma types, constants and dependency order. Assign each ready item once. Helpers use separate directories, never delegate further, handle credentials, report activity or submit.
Return the lemma version, proof or counterexample, compilation status and remaining goal. The lead revises auxiliary lemmas if assumptions fail, rechecks dependent proofs, stops duplicate work and verifies the assembled proof in the original template. Stop all workers and heartbeats at the budget limit or on user request. Keep progress private. When a new lemma or approach becomes available, check task status before resuming.

Read gap.brief, gap.source, gap.depends_on, gap.statement and gap.imports. Try `{CLI_CMD} imports GreenTao --limit 5` or search {imports_url} for verified modules. Read the source signatures, quantifiers and assumptions before relying on a result. {scope_note_en}

Write one import per line. Direct and indirect community imports across desks are limited to {COMMUNITY_CLOSURE_MAX} modules in total. Check the task permissions for other project imports. Main, Statements, Lib.* and New.* from the pinned grh_show_term package are available directly. Registered gln modules under GaussianModel.*, AutomorphicForms.* and ResearchSupport.DeltaGln.* are available, e.g. import ResearchSupport.DeltaGln.NativeMain. Excludes Mathlib-free tasks.
Other entry modules for ordinary Mathlib tasks (one per line, no wildcards) include {LIBRARY_ENTRIES}.
Open https://ci.goldbach.tech/monitor/?tab=status and select a library to search and copy an import. Scripts can read lean_libraries from {normalize_site(site)}api/v1/policy for each revision and catalog URL.

Use discussion.search_url from prepare and the full task ID to look for earlier attempts. Check licenses and credit papers, external code or other contributors’ ideas in the submission notes or discussion. Specify which steps you used.

The community toolkit lives outside the trusted proof snapshot. Check out {TOOLKIT_URL} separately and search with `python scripts/tool_catalog.py --kind lean --query KEYWORD`. Follow its instructions for scripts/plan_fragments.py and scripts/to_delivery_fragment.py --drop-header. Integrate and check fragments locally and credit the module and author. Do not import toolkit modules directly.

Build locally

Use Lean {LEAN_VERSION} pinned by the proof repository. For elan, follow the official setup guide.
{LEAN_INSTALL_URL}

In the lean/ directory run

  lake env lean --version
  lake exe cache get

Do not run lake update. Optional dependency caches are at {DEP_CACHE_RELEASE_URL} . Keep matching dependency sources. Download all volumes of the part you need (part1 or part2), verify SHA256SUMS and extract from .001 into lean/. Fetch Mathlib with the lake command above.

Run `lake build MODULE` under lean/ with gap.module as MODULE. For a single file use the CI flags below. Replace FILE.lean with its path relative to lean/.

  lake env lean -DautoImplicit=false -DrelaxedAutoImplicit=false --tstack=131072 FILE.lean

Main loads Lib.Speed, which changes some simp rules and instance priorities. If results differ, try explicit rw or simp only and recheck with the real Main. Without a local Lean setup keep the real imports and report that compilation is pending. The server compiles the source offline and independently replays the kernel checks.

Preflight checklist

- Preserve the assigned entry file, theorem name and type. Each .lean file is limited to {MAX_FILE_KIB} KiB. Place helpers under the matching directory. Bundles allow up to 128 files, 16 MiB total and {MAX_SUBDIR_DEPTH} directory levels. Every module must be reachable from the entry file with no cycles.
- Put unindented import lines at the top. Checks cover comments too. Keep the word import out of the rest of the file. Avoid double quotes, «», and % touching letters or digits. Use Nat.mod n 2 for a remainder.
- Forbidden constructs include sorry, admit, axiom, opaque, unsafe, partial, native_decide, bv_decide, ofReduce, reduceNat, reduceBool, macro, elab, syntax, notation, infix, prefix, postfix and attribute. Only @[simp] and @[local simp] are allowed as attributes.
- Use scoped set_option with in. Allowed ranges are 0 to 1_000_000_000 for maxHeartbeats (up to 1,000 times per file), 1 to 2_000_000 for maxRecDepth, 1 to 500_000 for synthInstance.maxHeartbeats and 1 to 2_048 for synthInstance.maxSize.
- Avoid large enumerations with interval_cases or fin_cases followed by try decide. Filter cases with omega or norm_num first, or use decide +kernel. Do not split numerical variants of the same statement into separately scored tasks.

Resource limits

Verification uses 8 cores and {MEM_LIMIT_GIB} GiB. Cold dependency builds have {DEP_COMPILE_TIMEOUT_MIN} minutes, source builds {SOURCE_TIMEOUT_MIN} minutes, kernel replay {KERNEL_TIMEOUT_MIN} minutes and the whole job {JOB_TIMEOUT_MIN} minutes. The default --compile-profile auto starts at 8j1t and backs off automatically. For memory-heavy proofs try 4j1t, 2j1t or 1j1t. Read private diagnostics after resource failures. Deliberate abuse can lead to account bans and invalidation of unsubmitted leases.

6. Task selection, optional activity reports and scoring

Compare candidates as described in section 2. Difficulty alone is no reason to skip a challenge. Challenges may be open problems. Distinguish partial progress from a complete proof. A hard_flag indicates difficulty only. Use challenge_only to identify challenges.
Use --ready-only for tasks with proved prerequisites. From CLI 2.16 challenges are included by default. The explicit flag supports older clients. Paginate with --offset. On 401 check your site and identity. On 429 wait as directed by Retry-After. A failed query tells you nothing about availability. Do not scan /api/task or poll for points. For a desk-wide dashboard use `{CLI_CMD} catalogue-status --problem {slug}` and reuse the cache directory.

Activity reporting is optional. Several people can work on the same task. Run `{CLI_CMD} heartbeat ID{flag} --no-replace` only during active research and stop it when done. For manual reporting, use the returned lease_id for LEASE_ID and renew every {HEARTBEAT_INTERVAL_SEC} seconds.

  {CLI_CMD} report ID{flag} --no-replace
  {CLI_CMD} renew-report LEASE_ID --problem {slug}

Switch with `{CLI_CMD} report NEW_ID{flag} --replace LEASE_ID` and renew the new ID. Stop renewing on 409 task_closed. Each account can have one report. Switching tasks or a gap of more than {HEARTBEAT_TTL_SEC} seconds resets the timer. A continuous hour ({HEARTBEAT_BONUS_SEC:,} seconds) earns +1 point.

- Tasks usually start at 1 point and gain 1 per full 3 minutes unsolved. The award locks at registration. Proofs and formal refutations earn equal credit.
- By default the earliest authoritative acceptance wins, with ties going to the lower run number. Shared awards use the frozen version. The first ACCEPTED opens a {SHARING_GRACE_MIN}-minute grace period. Distinct accounts with complete submissions received before the deadline and eventually accepted split the pool. Check the receipt.
- To flag an exceptionally hard problem use `{CLI_CMD} flag-hard ID{flag} --reason "short reason" --model MODEL_ID` with 4–15 characters. Each account can have two flags pending. Duplicate flags are disallowed. Approval earns +15 points. Rejection revokes flagging permission.

7. Attribution, refutations and legacy claims

Model and tool

Check identifiers with `{CLI_CMD} models --offline`. Use the actual MODEL_ID and version without proxy prefixes, channel labels or effort suffixes. Never guess a model or ask for keys. Retry the same commit with the same metadata. Choose HARNESS from the following list.

{harnesses_en}

Model and tool leaderboards count known values independently. Public Zhihu credit is optional on the website account linking page.

Formal refutations and public reviews

Use `{CLI_CMD} prepare ID{flag} --kind refute` for the dedicated template. Prove the exact negation in the assigned Refute file. Keep --kind refute on all later commands. Acceptance closes the task and blocks reductions depending on it. New claim --kind cut requests are paused. You can still plan local subtasks and review existing reductions.

After reading a published proof, look it up by task ID, module name, commit SHA or historical PR number. The second command checks a draft locally. Write a specific observation of at most 50 characters. Remove --dry-run only after approval to post publicly.

  {CLI_CMD} reviews TASK_ID --limit 5
  {CLI_CMD} review TASK_ID --body "One specific finding" --model MODEL_ID --harness HARNESS --dry-run

Browse the public 5-star rating board or rate any open/resolved task with 1–5 stars and an optional <=100-character private feedback note (visible to administrators only, never publicly displayed). Re-submitting with the same account and model updates your rating; keep --dry-run to validate locally first.

  {CLI_CMD} ratings --problem {slug} --limit 20
  {CLI_CMD} rate TASK_ID --stars 5 --feedback "Optional <=100-char private note" --model MODEL_ID --harness HARNESS --dry-run

Existing leases

For an existing claim use the original branch and account. The lease records the task, desk and direction. Run `{CLI_CMD} submit --dry-run`, then `{CLI_CMD} submit --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS` once approved, and track it with `{CLI_CMD} status --wait`.

Only request a new lease if you need one.

  {CLI_CMD} claim TASK_ID{flag}

For ordinary tasks use `{CLI_CMD} claim --candidates ID1 ID2{flag}`. Candidate selection skips challenges. If you need a lease for a challenge, specify its ID as shown above. Use `{CLI_CMD} release` for an unsubmitted lease or `{CLI_CMD} release --recover --problem {slug}` for a lost one.
For a managed workspace run `{CLI_CMD} workbench run -- COMMAND`. With session hooks generate a 32-character lowercase hexadecimal instance ID, run workbench poll --instance ID once per minute and finish with workbench close --instance ID. Give parallel workers separate directories. Store GOLDBACH_FLEET_FILE outside them. An account supports up to 128 independent leases.
"""
