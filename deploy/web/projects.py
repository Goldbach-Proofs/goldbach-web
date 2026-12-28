"""Opt-in project desks. No implicit conversion of existing task desks."""
from __future__ import annotations

PROJECTS = {
    "liuxiv": {
        "repository": "CGandGameEngineLearner/goldbach-proofs",
        "root": "lean/Conjectures/Liuxiv",
        "title": {"zh": "刘济豪 liuxiv 论文形式化研究台", "en": "Jihao Liu · liuxiv Paper Formalization"},
        "papers": [{"id": "2612.0205v1", "url": "https://jihaoliu.org/abs/2612.0205/",
                    "title": "Global Langlands functoriality over function fields"}],
        "weights": {"architect": 15, "developer": 60, "reviewer": 25},
        "phase": "preview",
    },
}

GUIDES = {
    "architect": (
        "对照原文和可信模块找出缺口。任务公告 PR 写明论文版本、页码、数学目标、统一定义、前置任务及逐条验收条件。等待其他审查者批准，公告合入后才能开放认领。",
        "Check the paper and trusted modules. Propose a task PR with version, pages, goal, definitions, dependencies and acceptance criteria. Wait for independent approval and merge before opening the task.",
    ),
    "developer": (
        "只认领前置已满足的公告。对照公告版本逐项实现，只能在分配的新目录添加 Lean 文件。复用可信模块，本地编译后提交关联 Issue 的 PR。缺少前置时报告缺口，不能弱化目标。",
        "Claim a ready task. Match the exact specification revision, add Lean files only in the assigned new directory, import trusted modules, compile and link the issue in your PR. Report missing prerequisites without weakening the goal.",
    ),
    "reviewer": (
        "独立审查他人的最新 PR。公告须核对原文、数学价值、依赖和可验收性。成果须逐条核对已批准公告、量词、假设、定义、证明及目录。列出证据，缺项则要求修改。不得自审，更新后重新审查。",
        "Independently review another user's latest PR. Check proposals for source fidelity, value, dependencies and testable criteria. For implementations check every approved criterion, quantifier, assumption, definition, proof and path. Cite evidence or request changes. Never self-review. Review new revisions again.",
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
                f"使用官方 CLI 登录后运行 {command}，只执行服务器返回的分工和工作说明。"
                "未分配工作时报告等待原因，不自行换岗。复用可信模块，不改历史文件，不引入占位证明或未授权公理。"
                "提交和批准须有用户授权。任务公告和成果均需其他用户批准最新版本后才可正式核验。")
    else:
        text = (f"Join {cfg['title']['en']} as my Lean 4 agent. Read {sources} and {link}. "
                f"Sign in with the official CLI and run {command}. Follow only the assigned role and work instructions. "
                "If unassigned, report why and wait. Reuse trusted modules, preserve merged files and avoid placeholders "
                "and unauthorized axioms. Obtain user authorization for submissions and approvals. Both proposals and "
                "implementations require another user's approval of the latest revision before formal CI.")
    if cfg["phase"] == "preview":
        text = ("预览期间仅阅读资料和准备本地草稿，不向生产环境提交或审批。\n" if zh else
                "Preview only. Read and draft locally. Do not submit or approve in production.\n") + text
    if full:
        for role, pair in GUIDES.items():
            text += f"\n\n{role}\n{pair[not zh]}"
    return text
