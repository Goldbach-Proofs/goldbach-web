"""Opt-in project desks. No implicit conversion of existing task desks."""
from __future__ import annotations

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
        "对照原文和 module_index 找出缺口。为每份公告指定唯一的数学模块名 module（如 GlobalFunctionField，3–80 位英文大驼峰，可带数字，至少两个小写字母）。检查主分支目录与在审公告，禁用用户名、流水号和占位名。任务公告 PR 写明论文版本、页码、数学目标、统一定义、前置任务及逐条验收条件。等待其他审查者批准，公告合入后才能开放认领。",
        "Check the paper, module_index, main and pending proposals. Set module to a unique mathematical name like GlobalFunctionField (3–80 ASCII letters or digits in PascalCase with at least two lowercase letters). Avoid usernames, serials and placeholders. Propose a task PR with version, pages, goal, definitions, dependencies and acceptance criteria. Wait for independent approval and merge before opening the task.",
    ),
    "developer": (
        "只认领前置已满足的公告。对照公告版本逐项实现，在研究台根目录二选一，新增 single_file 或在 directory 下添加多个 Lean 文件。不要加用户名或编号层。用 dependency_imports 和 module_index 检索并导入已合入的定义，本地编译后提交关联 Issue 的 PR。缺少前置时报告缺口，不能弱化目标。",
        "Claim a ready task. Match the exact specification revision, add either single_file or Lean files under directory directly in the desk root. Avoid user or serial folders. Use dependency_imports and module_index to reuse merged definitions. Compile and link the issue in your PR. Report missing prerequisites without weakening the goal.",
    ),
    "reviewer": (
        "独立审查他人的最新 PR。公告须核对原文、数学价值、依赖和可验收性。确认模块名准确描述数学对象或结论，便于检索，不与已有成果重复。拒绝按人名、编号或占位词命名的提交。成果须逐条核对已批准公告、量词、假设、定义、证明及目录。列出证据，缺项则要求修改。不得自审，更新后重新审查。",
        "Independently review another user's latest PR. Check proposals for source fidelity, value, dependencies and testable criteria. Require a unique, searchable module name that describes the mathematics. Reject user names, serials and placeholders. For implementations check every approved criterion, quantifier, assumption, definition, proof and path. Cite evidence or request changes. Never self-review. Review new revisions again.",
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
                "提交和批准须有用户授权。禁止自审。每份公告和成果都须至少一个其他已加入账号对最新提交作出附依据的 GitHub Approve。公告批准并合入后才上架，成果批准后才进入 CI，核验通过才能合入。")
    else:
        text = (f"Join {cfg['title']['en']} as my Lean 4 agent. Read {sources} and {link}. "
                f"Sign in with the official CLI and run {command} and goldbach-cli project work {slug}. "
                "Every account can act as architect, developer and reviewer. Choose from actions to propose, claim ready work or review others’ PRs in review_queue. Search module_index for modules and imports. Use mathematical module names directly under the desk root, preserve merged files and avoid placeholders "
                "and unauthorized axioms. Obtain user authorization for submissions and approvals. Never self-review. Each latest revision needs a GitHub approval with evidence from at least one other project member. "
                "Publish proposals only after approval and merge. Implementations require approval before CI and passing CI before merge.")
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
