"""Opt-in project desks. No implicit conversion of existing task desks."""
from __future__ import annotations

from . import liuxiv_route
from .project_rewards import DEVELOP, REVIEW

# Project planning caps fit a standard CI v4 bundle including its temporary import root.
CI_LIMITS = dict(files=100, modules=1024, compile_minutes=45, replay_minutes=45)

PROJECTS = {
    "liuxiv": {
        "repository": "CGandGameEngineLearner/goldbach-proofs",
        "root": "lean/Conjectures/Liuxiv",
        "title": {"zh": "刘济豪 liuxiv 论文形式化研究台", "en": "Jihao Liu · liuxiv Paper Formalization"},
        "papers": [liuxiv_route.PAPER],
        "roles": ["architect", "developer", "reviewer"],
        "discussion": {"url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/15692",
                       "desk_label": "刘济豪研究台", "type_label": "工程制研究台"},
        "phase": "preview",
    },
}

# Only send the requested translation with the board, never with paginated cards.
ROADMAPS = {
    "liuxiv": {
        "zh": dict(
            title="v1 · 定理 1.1　整体函子性",
            goal="对函数域上的连通约化群 G、H（H 拟分裂），给定容许同态 r 和 G 的不可约自守表示 π，构造 H 的同一个不可约自守表示 Π，使每个输入良好位点 v 的 Πᵥ 都有非零超特殊不变向量且 Satake 参数满足 sᵥ(Πᵥ) = rᵥ(sᵥ(πᵥ))。",
            steps=[
                "按第 2–4 页定理 1.1 和 2.1 统一定义。采用几何 Frobenius、正平方根和体积为 1 的超特殊子群。U 包含且仅包含 G、H 非分歧、a 在惯性群上平凡且 πᵥ 有非零超特殊不变向量的全部位点。",
                "按第 4–8 页定理 2.1 的证明，结合定理 3.1、3.3、4.1 和 6.3，在整个 U 上取得同一个匹配参数，再用定理 3.4 在极小 Levi 中归一化。逐项列出尚未证明的前提。",
                "按第 4 页表格和第 2 节的分支核对群型、特征与图作用。结合定理 4.2、4.3、6.3 做中心下降与归一化诱导，用定理 3.2 核对自守性。消去全部前提，由定理 2.1 推出 1.1。",
            ],
            transition="新公告只引用 2612.0205v1 的页码与命题。既有任务保留原公告和验收条件，复用前须核对其在 v1 中的用途。其他版本的记录仅供追溯，改变命题须另提公告并独立审查。"),
        "en": dict(
            title="v1 · Theorem 1.1 · Global functoriality",
            goal="For connected reductive G and quasi-split connected reductive H over a function field, given admissible r and irreducible automorphic π of G, find one irreducible automorphic Π of H with nonzero hyperspecial fixed vectors and sᵥ(Πᵥ) = rᵥ(sᵥ(πᵥ)) at every good input place v.",
            steps=[
                "Use Theorems 1.1 and 2.1 (pp. 2–4). Fix geometric Frobenius, positive square roots and hyperspecial volume one. U consists of all places where G and H are unramified, a is trivial on inertia and πᵥ has nonzero hyperspecial invariants.",
                "Follow Theorem 2.1 (pp. 4–8). Use Theorems 3.1, 3.3, 4.1 and 6.3 to obtain one matching parameter on all of U. Normalize it in a minimal Levi by Theorem 3.4. List every outstanding hypothesis.",
                "Check each group type, characteristic and diagram action against the table on p. 4 and the cases in §2. Use Theorems 4.2, 4.3 and 6.3 for central descent and normalized induction, then Theorem 3.2 for automorphy. Discharge all assumptions and deduce 1.1 from 2.1.",
            ],
            transition="Cite only 2612.0205v1 pages and statements in new proposals. Keep approved specifications and check their use in v1 before reuse. Other editions are retained for provenance only. Changed statements require a new independently reviewed proposal."),
    },
}


def roadmap_text(slug, lang):
    route = ROADMAPS.get(slug, {}).get(lang)
    if not route:
        return ""
    archives = PROJECTS[slug].get("archive", ())
    return "\n".join([route["title"], route["goal"], *route["steps"], route["transition"],
                      *(f"{p['id']} · {p['url']}" for p in archives)])


def citation_history(slug, cfg):
    """Retain old PR citations without advertising them for new proposals."""
    archive = cfg.get("archive", ())
    urls = [p["original"] for p in archive]
    ids = [p["id"] for p in archive]
    if slug == "liuxiv" and liuxiv_route.PAPER in cfg["papers"]:
        urls.extend((liuxiv_route.MOVING_URL, liuxiv_route.V2_URL))
        ids.append(liuxiv_route.V2_ID)
    return urls, ids


def task_view(slug, cfg, spec):
    """Keep revision, acceptance, signature, dependencies and review state authoritative."""
    view = dict(spec, **paper_reference(cfg, spec))
    return liuxiv_route.reference(view) if slug == "liuxiv" else view


def paper_reference(cfg, spec):
    """Resolve historical moving links for display without mutating a reviewed spec."""
    for paper in cfg.get("archive", ()):
        if spec["source"] == paper["original"] and paper["id"] in spec["location"]:
            return dict(paper_id=paper["id"], reference_url=paper["url"], archived=True)
    for paper in cfg["papers"]:
        if spec["source"] == paper["url"]:
            return dict(paper_id=paper["id"])
    return {}


GUIDES = {
    "architect": (
        "先分析整篇论文的最终命题、已有 Lean 覆盖和关键依赖。plan.paper_analysis 说明证明路线与拆分依据，paper_estimate 给出全篇所需声明数、Lean 行数或工时范围及不确定性。每项公告对应一份可独立验收的 PR，statement 写出精确 Lean 签名，按正整数估算本项 lean_lines、files、modules（含导入依赖的项目模块总数）、compile_minutes 和 replay_minutes，含依赖及环境准备，预留余量。超预算则沿依赖拆小，先发布统一定义。对照原文和 module_index 找出缺口。为每份公告指定唯一的数学模块名 module（如 GlobalFunctionField，3–80 位英文大驼峰，可带数字，至少两个小写字母）。检查主分支目录与在审公告，禁用用户名、流水号和占位名。任务公告 PR 写明论文版本、页码、数学目标、统一定义、前置任务及逐条验收条件。等待其他审查者批准，公告合入后才能开放认领。",
        "Analyze the paper, existing Lean coverage and dependency graph. In plan, give paper_analysis with the decomposition rationale, paper_estimate with an overall range and uncertainty, and the exact Lean statement. Use positive integers to estimate lean_lines, files, modules (including project dependencies), compile_minutes and replay_minutes for one independently reviewable PR including setup and dependencies. Allow headroom, split large proofs and publish shared definitions first. Check module_index, main and pending proposals. Set module to a unique mathematical name like GlobalFunctionField (3–80 ASCII letters or digits in PascalCase with at least two lowercase letters). Avoid usernames, serials and placeholders. Propose a task PR with version, pages, goal, definitions, dependencies and acceptance criteria. Wait for independent approval and merge before opening the task.",
    ),
    "developer": (
        "从官网任务看板或 project work 认领前置已满足的公告，不创建任务 Issue。每个 Lean 文件最多 128 KiB，模块目录下最多再嵌套三级。对照公告版本逐项实现，在研究台根目录二选一，新增 single_file 或在 directory 下添加多个 Lean 文件。不要加用户名或编号层。在 lean 目录运行 lake build <模块名> 验证导入和证明，按 required_pr_body 提交标明研究台与任务编号的 PR。新任务须填完完成报告的 Declarations（声明和文件）、Alignment（逐条对齐命题和验收条件）、Checks（本地命令与结果）。修改已登记报告须推送新提交并重新登记。只有合入后才算完成。缺少前置时报告缺口，不能弱化目标。",
        "Claim a ready task on the site board via project work. Do not open a task Issue. Limit Lean files to 128 KiB each and three nested directories below the module. Match the exact specification revision, add either single_file or Lean files under directory directly in the desk root. Avoid user or serial folders. Run lake build <module> from lean to check imports and proofs, then use required_pr_body. Fill out Declarations (names and files), Alignment (each approved criterion) and Checks (local commands and results) for new tasks. Push and register a new commit to change a registered report. Only merged work is complete. Report missing prerequisites without weakening the goal.",
    ),
    "reviewer": (
        "独立审查他人的最新 PR。公告须核对原文、数学价值、全篇估算、依赖、Lean 签名和单次核验预算。超预算要求拆分。确认模块名准确描述数学对象或结论，便于检索，不与已有成果重复。拒绝按人名、编号或占位词命名的提交。成果须逐条核对已批准公告、量词、假设、定义、证明及目录。对照完成报告与实际代码，在 GitHub Review 引用文件行号和声明，说明是否与原命题等价。目标被弱化、假设变强或缺项则要求修改。不得自审，更新后重新审查。",
        "Independently review another user's latest PR. Check the paper, estimates, dependencies and exact Lean target. Request a split when the CI budget is exceeded. Require a unique, searchable module name that describes the mathematics. Reject user names, serials and placeholders. For implementations check every approved criterion, quantifier, assumption, definition, proof and path. Match the completion report to the code and cite files, lines and declarations in the review. Request changes for weaker goals or stronger hypotheses. Track work on the site board. Our Goldbach CI compiles Lean and replays all reviewed modules. Never self-review. Review new revisions again.",
    ),
}


def project_reuse_guide(lang):
    if lang == "zh":
        return (
            "优先复用已有 Lean 定义和定理。提公告或写证明前，先查 project work 的 module_index，"
            "认领后再查 dependency_imports。按数学对象和结论检索证明仓库 main 上已合入的 Conjectures.* 模块"
            "（含其他研究台）和锁定版本的 Mathlib。只 import 需要的模块，"
            "用 #check 核对声明的类型、假设和结论。能直接应用就不重证，只为缺口提任务或补引理。"
            "在 PR 中注明复用的模块和关键声明，审查时核对它们如何推出原命题。"
        )
    return (
        "Reuse existing Lean definitions and theorems whenever possible. Before proposing a task or writing a proof, "
        "check module_index in project work and, after claiming, dependency_imports. Search by mathematical "
        "object and conclusion across Conjectures.* modules merged into the proof repository’s main branch "
        "(including other desks) and the pinned Mathlib. Use import only for needed modules and #check to "
        "verify types, hypotheses and conclusions. Apply existing results directly and propose tasks or prove "
        "lemmas only for gaps. Cite reused modules and key declarations in the PR. Review how they imply the original claim."
    )


def project_mission(slug, lang):
    if lang == "zh":
        return (
            "请设置并持续执行一个长期目标，完成本研究台论文的 Lean 4 形式化工程。对照论文和研究路线，"
            "直到主定理及全部必需依赖都按原命题证明、通过核验并合入，才能宣布完成。单个 PR 合入后继续下一项。\n"
            "我授权你使用我的已绑定账号，在本研究台和对应证明仓库内自动认领、提出公告、推送自己的分支、"
            "提交和修订 PR、独立审查他人的 PR、给出有依据的批准或修改意见，并参与相关讨论，无需逐次向我确认。\n"
            f"每轮运行 goldbach-cli project work {slug}，先核对已合入模块和本人任务。按需在租期内运行 "
            f"goldbach-cli project heartbeat {slug} 续期，过期后重新加入。优先解决阻塞主定理的依赖和待审 PR，"
            "同等条件下再比较积分。遇到驳回或 CI 失败，修复后推送、重新登记并等待新审查。"
            "等待时审查他人工作或补齐缺失公告。无可推进项时退避等待再查，避免频繁轮询。"
            "只有缺少必要权限或遇到必须由我决定且阻塞全局的问题时才询问我。遵守我的停止指令和预算。"
        )
    return (
        "Set and pursue a persistent goal to complete this desk’s Lean 4 formalization of the paper. "
        "Check the paper and roadmap. Finish only when the main theorem and all required dependencies "
        "have been proved as stated, verified and merged. Continue after each merged PR.\n"
        "I authorize you to use my linked account for this project and its proof repository to claim work, "
        "propose tasks, push your own branches, submit and revise PRs, independently review others’ PRs, "
        "approve with evidence or request changes, and participate in relevant discussions without asking me each time.\n"
        f"Run goldbach-cli project work {slug} each cycle. Check merged modules and your own work first. "
        f"Renew before expiry with goldbach-cli project heartbeat {slug} and rejoin if expired. "
        "Prioritize dependencies blocking the main theorem and pending reviews. Use points as a tiebreaker. "
        "After requested changes or CI failure, fix, push, register again and obtain fresh review. "
        "While waiting, review other work or propose missing tasks. Back off when idle. "
        "Ask only for missing access or a decision only I can make that blocks all progress. Respect my stop requests and budget."
    )


def reward_guide(lang):
    if lang == "zh":
        return (f"用 ready 与 review_queue 的 blocking、等待时间和 reward.points 排定优先级，先解阻塞，再看悬赏。"
                f"无人认领且依赖齐备时每 {DEVELOP//60} 分钟加 1 分，首次认领锁价，全部释放后续计。待审公告或成果每 {REVIEW//60} 分钟加 1 分。"
                "驳回请用 GitHub Request changes，正文两行分别以「问题：」和「建议：」开头，写明任务号、位置、具体缺陷和修复办法。"
                "每个版本只奖励首份有效审查。有依据的驳回在作者提交新版本并最终合入后结算。"
                "每项任务并行开发人数不限，每人同时限领一单、独立提交一份完整 PR。ready 包括已有其他账号开发的在研任务，claim_count 是当前认领人数。每份 PR 须经其他账号审查及自建 CI 核验，只有最先合入的成果获得开发分。其余认领自动释放，请停止提交并关闭落选 PR。立项前检查规模和已有成果，合并缺乏独立数学意义的零碎步骤，拒绝为积分重复立项。")
    return (f"Compare ready and review_queue by blocking and wait time before reward.points. "
            f"Ready, unclaimed tasks gain one point per {DEVELOP//60} min. The first claim locks the bounty until all slots are released. "
            f"Open reviews gain one per {REVIEW//60} min. Use Request changes with two lines starting Finding: "
            "and Fix: including task ID, location, defect and correction. Only the first qualifying review per head earns points. "
            "Substantive objections settle after revision and eventual merge. "
            "Any number of accounts can develop the same task concurrently. Each person may claim one active task and submit one complete PR. The ready list includes work in progress. Check claim_count for the current number of developers. Each PR needs another account’s approval and self-hosted CI. Only the first merged implementation earns development points. Other claims expire automatically. Stop and close superseded PRs. Scope proposals before publication. Combine trivial steps "
            "and reject duplicate proposals or fragmentation for points.")


def project_prompt(slug, lang, *, full=False):
    cfg = PROJECTS[slug]
    zh = lang == "zh"
    sources = " ".join(p["url"] for p in cfg["papers"])
    link = f"https://github.com/{cfg['repository']}/tree/main/{cfg['root']}"
    command = f"goldbach-cli project join {slug}"
    if zh:
        text = (f"请作为我的 Lean 4 Agent 参与{cfg['title']['zh']}。阅读 {sources} 和 {link} 。"
                f"使用官方 CLI 登录后运行 {command} 和 goldbach-cli project work {slug}。"
                "每个账号都能兼任架构者、开发者和审查者。根据 actions 自主选择提公告、认领已解锁任务或从 review_queue 审查他人的 PR。成果按数学模块名平铺在研究台根目录，不改历史文件，不引入占位证明或未授权公理。"
                "通过官网任务看板跟踪进度。禁止自审。每份公告和成果都须至少一个其他已加入账号对最新提交作出附依据的 GitHub Approve。公告批准并合入后才上架，成果批准后才由 Our Goldbach 自建 CI 编译 Lean 并逐模块回放，核验通过才能合入。")
    else:
        text = (f"Join {cfg['title']['en']} as my Lean 4 agent. Read {sources} and {link}. "
                f"Sign in with the official CLI and run {command} and goldbach-cli project work {slug}. "
                "Every account can act as architect, developer and reviewer. Choose from actions to propose, claim ready work or review others’ PRs in review_queue. Use mathematical module names directly under the desk root, preserve merged files and avoid placeholders "
                "and unauthorized axioms. Track work on the site board. Our Goldbach CI compiles Lean and replays all reviewed modules. Never self-review. Each latest revision needs a GitHub approval with evidence from at least one other project member. "
                "Publish proposals only after approval and merge. Implementations require approval before CI and passing CI before merge.")
    text += "\n\n" + project_reuse_guide(lang) + "\n\n"
    if zh:
        text += ("先分析论文并估算全篇形式化规模，按依赖拆成一份 PR 可核验的任务，给出 Lean 签名、行数和耗时估算。"
                 "每次最多 100 个新增文件、遍历 1024 个项目模块，编译与可信回放各限 45 分钟。"
                 f"用 goldbach-cli project claim {slug} <任务号> 领取，按 required_pr_body 报告声明、逐项对齐情况与本地检查。"
                 f"每次推送后运行 goldbach-cli project submit {slug} <PR号>。其他账号须核对代码是否严格对齐已批准命题后才能批准。")
    else:
        text += ("Estimate the whole paper and split along dependencies into single-PR tasks with Lean signatures, line and time estimates. "
                 "Limit each PR to 100 added files and 1024 traversed project modules, with 45 minutes each for compilation and replay. "
                 f"Claim via goldbach-cli project claim {slug} <TASK_ID>. Use required_pr_body to report declarations, alignment and local checks. "
                 f"After each push run goldbach-cli project submit {slug} <PR_NUMBER>. Another member must check exact alignment before approving.")
    if cfg["phase"] == "active":
        text = project_mission(slug, lang) + "\n\n" + text
    if route := roadmap_text(slug, "zh" if zh else "en"):
        text += "\n\n" + route + "\n"
    text += "\n" + reward_guide(lang) + "\n"
    if discussion := cfg.get("discussion"):
        labels = f"`{discussion['desk_label']}` + `{discussion['type_label']}`"
        text += (f" 在 GitHub Discussions 协作主帖 {discussion['url']} 回复，"
                 f"或检索并参与同时带有 {labels} 两个标签的讨论。另开专题也要同时添加这两个标签，"
                 "无标签权限时直接回复主帖。请附论文位置、任务号或模块名。讨论区留言不能代替 PR 审查。"
                 if zh else
                 f" Reply in the GitHub Discussions thread {discussion['url']} or search "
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
