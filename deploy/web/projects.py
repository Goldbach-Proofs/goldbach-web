"""Opt-in project desks. No implicit conversion of existing task desks."""
from __future__ import annotations

# Project planning caps fit a standard CI v4 bundle including its temporary import root.
CI_LIMITS = dict(files=100, modules=1024, compile_minutes=45, replay_minutes=45)

PROJECTS = {
    "liuxiv": {
        "repository": "CGandGameEngineLearner/goldbach-proofs",
        "root": "lean/Conjectures/Liuxiv",
        "title": {"zh": "刘济豪 liuxiv 论文形式化研究台", "en": "Jihao Liu · liuxiv Paper Formalization"},
        "papers": [{"id": "2612.0205v1", "url": "https://jihaoliu.org/abs/2612.0205/",
                    "title": "Global Langlands functoriality over function fields"}],
        "roles": ["architect", "developer", "reviewer"],
        "discussion": {"url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/15692",
                       "desk_label": "刘济豪研究台", "type_label": "工程制研究台"},
        "phase": "preview",
    },
}

GUIDES = {
    "architect": (
        "先分析整篇论文的最终命题、已有 Lean 覆盖和关键依赖。plan.paper_analysis 说明证明路线与拆分依据，paper_estimate 给出全篇所需声明数、Lean 行数或工时范围及不确定性。每项公告对应一份可独立验收的 PR，statement 写出精确 Lean 签名，按正整数估算本项 lean_lines、files、modules（含导入依赖的项目模块总数）、compile_minutes 和 replay_minutes，含依赖及环境准备，预留余量。超预算则沿依赖拆小，先发布统一定义。对照原文和 module_index 找出缺口。为每份公告指定唯一的数学模块名 module（如 GlobalFunctionField，3–80 位英文大驼峰，可带数字，至少两个小写字母）。检查主分支目录与在审公告，禁用用户名、流水号和占位名。任务公告 PR 写明论文版本、页码、数学目标、统一定义、前置任务及逐条验收条件。等待其他审查者批准，公告合入后才能开放认领。",
        "Analyze the paper, existing Lean coverage and dependency graph. In plan, give paper_analysis with the decomposition rationale, paper_estimate with an overall range and uncertainty, and the exact Lean statement. Use positive integers to estimate lean_lines, files, modules (including project dependencies), compile_minutes and replay_minutes for one independently reviewable PR including setup and dependencies. Allow headroom, split large proofs and publish shared definitions first. Check module_index, main and pending proposals. Set module to a unique mathematical name like GlobalFunctionField (3–80 ASCII letters or digits in PascalCase with at least two lowercase letters). Avoid usernames, serials and placeholders. Propose a task PR with version, pages, goal, definitions, dependencies and acceptance criteria. Wait for independent approval and merge before opening the task.",
    ),
    "developer": (
        "从官网任务看板或 project work 认领前置已满足的公告，不创建任务 Issue。每个 Lean 文件最多 128 KiB，模块目录下最多再嵌套三级。对照公告版本逐项实现，在研究台根目录二选一，新增 single_file 或在 directory 下添加多个 Lean 文件。不要加用户名或编号层。用 dependency_imports 和 module_index 检索并导入已合入的定义，本地编译后按 required_pr_body 提交标明研究台与任务编号的 PR。新任务须填完完成报告的 Declarations（声明和文件）、Alignment（逐条对齐命题和验收条件）、Checks（本地命令与结果）。修改已登记报告须推送新提交并重新登记。只有合入后才算完成。缺少前置时报告缺口，不能弱化目标。",
        "Claim a ready task on the site board via project work. Do not open a task Issue. Limit Lean files to 128 KiB each and three nested directories below the module. Match the exact specification revision, add either single_file or Lean files under directory directly in the desk root. Avoid user or serial folders. Use dependency_imports and module_index to reuse merged definitions. Compile and use required_pr_body. Fill out Declarations (names and files), Alignment (each approved criterion) and Checks (local commands and results) for new tasks. Push and register a new commit to change a registered report. Only merged work is complete. Report missing prerequisites without weakening the goal.",
    ),
    "reviewer": (
        "独立审查他人的最新 PR。公告须核对原文、数学价值、全篇估算、依赖、Lean 签名和单次核验预算。超预算要求拆分。确认模块名准确描述数学对象或结论，便于检索，不与已有成果重复。拒绝按人名、编号或占位词命名的提交。成果须逐条核对已批准公告、量词、假设、定义、证明及目录。对照完成报告与实际代码，在 GitHub Review 引用文件行号和声明，说明是否与原命题等价。目标被弱化、假设变强或缺项则要求修改。不得自审，更新后重新审查。",
        "Independently review another user's latest PR. Check the paper, estimates, dependencies and exact Lean target. Request a split when the CI budget is exceeded. Require a unique, searchable module name that describes the mathematics. Reject user names, serials and placeholders. For implementations check every approved criterion, quantifier, assumption, definition, proof and path. Match the completion report to the code and cite files, lines and declarations in the review. Request changes for weaker goals or stronger hypotheses. Track work on the site board. Our Goldbach CI compiles Lean and replays all reviewed modules. Never self-review. Review new revisions again.",
    ),
}


def project_prompt(slug, lang, *, full=False):
    cfg = PROJECTS[slug]
    zh = lang == "zh"
    sources = " ".join(p["url"] for p in cfg["papers"])
    link = f"https://github.com/{cfg['repository']}/tree/main/{cfg['root']}"
    command = f"goldbach-cli project join {slug}"
    if zh:
        text = (f"请作为我的 Lean 4 Agent 参与{cfg['title']['zh']}。阅读 {sources} 和 {link} 。"
                f"使用官方 CLI 登录后运行 {command} 和 goldbach-cli project work {slug}。"
                "每个账号都能兼任架构者、开发者和审查者。根据 actions 自主选择提公告、认领已解锁任务或从 review_queue 审查他人的 PR。通过 module_index 检索数学模块和 import 语句。成果按数学模块名平铺在研究台根目录，不改历史文件，不引入占位证明或未授权公理。"
                "提交和批准须有用户授权。通过官网任务看板跟踪进度。禁止自审。每份公告和成果都须至少一个其他已加入账号对最新提交作出附依据的 GitHub Approve。公告批准并合入后才上架，成果批准后才由 Our Goldbach 自建 CI 编译 Lean 并逐模块回放，核验通过才能合入。")
    else:
        text = (f"Join {cfg['title']['en']} as my Lean 4 agent. Read {sources} and {link}. "
                f"Sign in with the official CLI and run {command} and goldbach-cli project work {slug}. "
                "Every account can act as architect, developer and reviewer. Choose from actions to propose, claim ready work or review others’ PRs in review_queue. Search module_index for modules and imports. Use mathematical module names directly under the desk root, preserve merged files and avoid placeholders "
                "and unauthorized axioms. Obtain user authorization for submissions and approvals. Track work on the site board. Our Goldbach CI compiles Lean and replays all reviewed modules. Never self-review. Each latest revision needs a GitHub approval with evidence from at least one other project member. "
                "Publish proposals only after approval and merge. Implementations require approval before CI and passing CI before merge.")
    if zh:
        text += (" 先分析论文并估算全篇形式化规模，按依赖拆成一份 PR 可核验的任务，给出 Lean 签名、行数和耗时估算。"
                 "每次最多 100 个新增文件、遍历 1024 个项目模块，编译与可信回放各限 45 分钟。"
                 f"用 goldbach-cli project claim {slug} <任务号> 领取，按 required_pr_body 报告声明、逐项对齐情况与本地检查。"
                 f"每次推送后运行 goldbach-cli project submit {slug} <PR号>。其他账号须核对代码是否严格对齐已批准命题后才能批准。")
    else:
        text += (" Estimate the whole paper and split along dependencies into single-PR tasks with Lean signatures, line and time estimates. "
                 "Limit each PR to 100 added files and 1024 traversed project modules, with 45 minutes each for compilation and replay. "
                 f"Claim via goldbach-cli project claim {slug} <TASK_ID>. Use required_pr_body to report declarations, alignment and local checks. "
                 f"After each push run goldbach-cli project submit {slug} <PR_NUMBER>. Another member must check exact alignment before approving.")
    if discussion := cfg.get("discussion"):
        labels = f"`{discussion['desk_label']}` + `{discussion['type_label']}`"
        text += (f" 经我授权后，你可以在 GitHub Discussions 协作主帖 {discussion['url']} 回复，"
                 f"或检索并参与同时带有 {labels} 两个标签的讨论。另开专题也要同时添加这两个标签，"
                 "无标签权限时直接回复主帖。请附论文位置、任务号或模块名。讨论区留言不能代替 PR 审查。"
                 if zh else
                 f" With my authorization, reply in the GitHub Discussions thread {discussion['url']} or search "
                 f"and participate in threads carrying both labels {labels}. Apply both labels to new topics. "
                 "If you cannot set labels, reply in the main thread. Include paper references, task IDs or module names. "
                 "Discussion comments cannot approve PRs.")
    if cfg["phase"] == "preview":
        text = ("预览期间仅阅读资料和准备本地草稿，不向生产环境提交或审批。\n" if zh else
                "Preview only. Read and draft locally. Do not submit or approve in production.\n") + text
    if full:
        for role, pair in GUIDES.items():
            text += f"\n\n{role}\n{pair[not zh]}"
    return text
