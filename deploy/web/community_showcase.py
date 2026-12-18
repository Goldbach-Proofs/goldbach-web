import sqlite3
from html import escape
from urllib.parse import urlsplit

from .community import theme_toggle_button
from .storage import COMMUNITY_TEMPLATES


_ORG = "goldbach-proofs-resources"
_PRESET_WORKS = (
    (
        "ProofMesh",
        ("ProofMesh 的 Lean 协作证明与任务协同基础设施。",
         "面向社区成员提供协作证明入口与贡献归因。"),
        ("ProofMesh infrastructure for collaborative Lean proving and task coordination.",
         "Provides a community entry point for collaborative proofs and contribution attribution."),
        "https://github.com/zhu-chen/ProofMesh",
        "ProofMesh",
    ),
    (
        "0.94",
        ("0.94 项目的工作台。", "访问项目网站的工作台页面。"),
        ("The 0.94 project desk.", "Open the desk on the project website."),
        "https://hello094.site/#desk",
        "0.94",
    ),
    (
        "goldbach-grh-circle-toolkit",
        ("基于纯 Mathlib 的 Lean 4.36.0 库，涵盖 Farey、Sobolev 和 GreedyHittingSet。",
         "供 GRH 相关证明增量开发与核验使用。"),
        ("A Mathlib-only Lean 4.36.0 library covering Farey, Sobolev, and GreedyHittingSet.",
         "Supports incremental development and checking of GRH-related proofs."),
        "https://github.com/goldbach-proofs-resources/goldbach-grh-circle-toolkit",
        _ORG,
    ),
    (
        "goldbach-review-bots",
        ("自动化机器人、R1 PR 审核、Discord 工作流与维护者 CLI。",
         "辅助维护者处理 PR 审核与社区协作。"),
        ("Automation bots, R1 PR review, Discord workflows, and a maintainer CLI.",
         "Helps maintainers coordinate PR review and community workflows."),
        "https://github.com/goldbach-proofs-resources/goldbach-review-bots",
        _ORG,
    ),
    (
        "goldbach-desk-index",
        ("研究台的离线目录、快照和差异对比。",
         "按声明哈希关联记录，追踪已证状态和导入白名单的变化。"),
        ("An offline research-desk catalogue with snapshots and diffs.",
         "Matches records by declaration hash and tracks proof status and import allowlist changes."),
        "https://github.com/goldbach-proofs-resources/goldbach-desk-index",
        _ORG,
    ),
    (
        "goldbach-swarm-kit",
        ("哥德巴赫研究台多 Agent 自动攻题蜂群调度套件与零依赖实时可视化分析仪表盘。",
         "支持多路 Codex + Lean 4 并行攻题、防 OOM 编译限流、周额度燃烧预测与 429 安全退避提交。"),
        ("Multi-agent proof swarm scheduler and zero-dependency real-time analytics dashboard for goldbach.tech.",
         "Runs parallel Codex + Lean 4 proving with OOM-safe compile slots, quota tracking, and 429-safe submission."),
        "https://github.com/top-ace/goldbach-swarm-kit",
        "top-ace",
    ),
    (
        "goldbach-tech-community-analytics",
        ("面向 goldbach-proofs 社区 Issues 与 Discussions 的按日统计与离线 HTML 社区日报工具。",
         "零第三方依赖生成近 7 日活跃趋势、声明任务关联分析与可离线阅读的单文件日报。"),
        ("Daily analytics and self-contained offline HTML community reports for goldbach-proofs Issues and Discussions.",
         "Generates 7-day activity trends, declared task-link buckets, and read-only daily digests with Python stdlib only."),
        "https://github.com/goldbach-proofs-resources/goldbach-tech-community-analytics",
        _ORG,
    ),
    (
        "Relic · Goldbach Campaign",
        ("基于 Relic 的多模型数学攻关团队模板，支持 Claude / Codex / Gemini 分工推导、独立审查与 Lean 4 核验。",
         "提供带版本溯源、反驳联动重审、预算上限控制与零额度离线纠错演练的智能体攻关工作流。"),
        ("A Relic multi-model math campaign template coordinating Claude, Codex, and Gemini across proving, review, and Lean 4 checks.",
         "Provides versioned artifacts, refutation-triggered re-review, budget caps, and an offline verification demo."),
        "https://github.com/Hongyi-Du/Relic-Plugins/tree/main/plugins/relic/templates/goldbach-campaign",
        "Hongyi-Du",
    ),
    (
        "LoomMode-Math",
        ("基于 Codex 的本地多角色 AI 数学研究协作工作流。",
         "用于组织数学问题探索、推导与独立复核，并保留研究过程记录。"),
        ("A local, multi-role AI workflow for mathematics research built on Codex.",
         "Coordinates mathematical exploration, derivation, and independent review while preserving research records."),
        "https://github.com/zluer7/LoomMode-Math",
        "zluer7",
    ),
    (
        "哥德巴赫猜想 · 生命游戏",
        ("用 205,987 个康威生命游戏（B3/S23）活细胞构建的哥德巴赫猜想验证机：若存在反例，局面最终会进入周期循环，并附有 Lean 4 形式化等价性证明。",
         "支持原版运行、假设停机快照观察与自由实验画布，用于直观演示哥德巴赫猜想与生命游戏的可计算性等价。"),
        ("A Conway's Game of Life (B3/S23) verifier built from 205,987 live cells: the pattern enters a periodic cycle iff a counterexample to Goldbach's conjecture exists, backed by a Lean 4 formal equivalence proof.",
         "Interactive visualization with live simulation, hypothetical halting snapshots, and a free-play editor."),
        "https://timtim00214.github.io/goldbach-in-life/",
        "Tim",
    ),
    (
        "点实验｜无三点共线的 133 种最优摆法",
        ("展示五组限定候选集中的 133 种无三点共线最优格点构型，支持共线检测、候选点添加、构型切换与最短换点路径演示（未经正式 Lean 核验）。",
         "用于离散数学教学、有限格点计算实验、构型验证及最优解之间的交换关系研究。"),
        ("Interactive explorer of 133 optimal no-three-in-line lattice configurations across five candidate sets, with collinearity checks, configuration switching, and shortest swap paths (without formal Lean verification).",
         "Supports discrete mathematics teaching, finite-grid experiments, configuration checks, and swap-graph exploration."),
        "https://yizhiqingfeng.github.io/grid-check/",
        "一只青蜂",
    ),
    (
        "两个哥德巴赫筛窗的七类证书（Lean 4）",
        ("针对 N=32768 与 N=32772 的中央筛窗给出七类实际素数行的 Lean 4.36.0 证书（11 个模块、53 条公开定理通过公理审计），证明对应能量精确最小值均严格大于 2。",
         "供李–刘路线的窗口筛讨论复用与独立复跑，附带 Lean 源码、依赖锁定、公理与 SHA-256 清单及 Python 复算脚本。"),
        ("Lean 4.36.0 seven-class window sieve certificates for N=32768 and N=32772 (11 modules, 53 public theorems audited), proving exact minimal energies strictly above 2.",
         "Provides reproducible Lean sources, pinned dependencies, axiom/SHA-256 manifests, and Python cross-checks for Li–Liu window sieve discussions."),
        "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/7453#discussioncomment-20294355",
        "OrcLeeChem",
    ),
    (
        "fragment-tools",
        ("零第三方依赖的 Python 工具集，可将 goldbach-grh-circle-toolkit 模块自动计算依赖闭包并组装为仅 import Mathlib 的单文件无头片段。",
         "面向按平台规则复用 toolkit 代码的贡献者，避免手工提取中的注释边界、遗漏依赖与编码 BOM 等编译坑。"),
        ("Zero-dependency Python scripts that compute declaration closures and assemble Mathlib-only single-file fragments from goldbach-grh-circle-toolkit.",
         "Helps contributors reuse toolkit declarations in single-file submissions while avoiding manual extraction and encoding pitfalls."),
        "https://github.com/SZULIN02/fragment-tools",
        "星辰大海",
    ),
    (
        "0.94 · 邦友の酒",
        ("当哥德巴赫研究中的 AI 会话触及 0.94 时，自动在 Windows 触发音效、桌面 Agent 图标动效与本地连击台账记录的趣味工具。",
         "给埋头推证明的社区成员加个桌面彩蛋：只要 AI 敢报这个数，就敬邦友一杯。"),
        ("A playful Windows desktop companion that plays a celebratory chime, animates the tray agent icon, and logs streaks whenever an AI proving session hits 0.94.",
         "A lighthearted community desktop easter egg for contributors grinding through Goldbach proofs."),
        "https://github.com/Lucifer-St/goldbach-bangyou",
        "Matthew liu",
    ),
    (
        "AI4SCI Community",
        ("面向科研社区的自托管协作框架，支持专家定义研究问题与验收规则，并协调成员、受限 Agent、机器验证与 Git 合并全流程。",
         "供科研团队按专题自主部署开放或受控的人类 + AI Agent 协同攻关与成果审阅平台。"),
        ("A self-hosted research collaboration framework for experts, contributors, and AI agents covering problem contracts, machine checks, expert review, and Git merges.",
         "Enables research groups to run topic-scoped human + AI collaborative proving and review workflows."),
        "https://github.com/Li2O0577/AI4SCI-Community",
        "未定式",
    ),
)


def _prime_pairs(lang):
    pairs = (3, 11, 17, 29, 41, 47)
    arcs = []
    for index, prime in enumerate(pairs):
        start, end = 12 + (prime - 3) * 2, 12 + (97 - prime) * 2
        height = (end - start) // 2
        color = "#e6bd68" if index == 0 else "#91aa9b"
        arcs.append(f'<path d="M{start} 112 Q106 {112 - height * 2} {end} 112" stroke="{color}"/>')
        arcs.append(f'<circle cx="{start}" cy="112" r="2" fill="{color}"/>'
                    f'<circle cx="{end}" cy="112" r="2" fill="{color}"/>')
    title = "偶数的两端" if lang == "zh" else "Two Ends of an Even Number"
    caption = "一个偶数，六组素数对" if lang == "zh" else "One even number, six prime pairs"
    label = "100 的素数对：" if lang == "zh" else "Prime pairs of 100: "
    label += ', '.join(f'{p} + {100 - p}' for p in pairs)
    return (
        '<figure class="showcase-pairs">'
        '<div class="showcase-pairs-plate"><div class="showcase-pairs-copy">'
        '<span class="showcase-pairs-number" aria-hidden="true">100</span>'
        f'<b>3 + 97 = 100</b><span>{caption}</span></div>'
        f'<svg viewBox="0 0 212 132" role="img" aria-label="{label}">'
        '<path d="M8 112 H204 M106 21 V112" stroke="#91aa9b" stroke-opacity=".5" stroke-dasharray="2 3"/>'
        f'<g fill="none">{"".join(arcs)}</g>'
        '<g fill="#e6bd68" text-anchor="middle" font-size="8">'
        '<text x="12" y="126">3</text><text x="106" y="126">50</text><text x="200" y="126">97</text>'
        f'</g></svg></div><figcaption>{title}</figcaption></figure>'
    )


def _card(work, lang, *, featured=False, github=False):
    zh = lang == "zh"
    title, description, purpose, url, author = (
        escape(work[key]) for key in ("title", "description", "purpose", "url", "author")
    )
    label = ("GitHub 仓库" if zh else "GitHub repository") if github else ("访问作品" if zh else "Visit project")
    purpose_label = "用途：" if zh else "Use: "
    variant = " showcase-card-featured" if featured else ""
    return (
        f'<article class="showcase-card{variant}">'
        f'<p class="showcase-byline">{author}</p><h3>{title}</h3>'
        f'<p>{description}</p><p><strong>{purpose_label}</strong>{purpose}</p>'
        f'<a class="showcase-link" href="{url}" rel="noreferrer">{label} <span aria-hidden="true">↗</span></a>'
        '</article>'
    )


def public_url(url):
    if not url or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"https", "http"} and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def render(app, lang, host):
    from . import community_submissions

    zh = lang == "zh"
    featured = []
    for index, (name, zh_copy, en_copy, url, author) in enumerate(_PRESET_WORKS):
        description, purpose = zh_copy if zh else en_copy
        work = dict(title=name, description=description, purpose=purpose, url=url, author=author)
        featured.append(_card(work, lang, featured=(index == 0), github=(urlsplit(url).hostname == "github.com")))

    try:
        works = community_submissions.public_works(app.ZHIHU.db)
    except sqlite3.Error:
        message = "社区投稿暂时无法加载。" if zh else "Community submissions are temporarily unavailable."
        submissions = f'<p class="showcase-notice">{message}</p>'
    else:
        cards = "".join(_card(work, lang) for work in works if public_url(work["url"]))
        submissions = ""
        if cards:
            heading = "社区投稿" if zh else "Community submissions"
            submissions = (
                f'<section aria-labelledby="showcase-submissions"><h2 id="showcase-submissions">{heading}</h2>'
                f'<div class="showcase-grid showcase-grid-submissions">{cards}</div></section>'
            )

    host = host.lower().rstrip(".")
    canonical = urlsplit(app.PUBLIC_SITE).netloc.lower().rstrip(".")
    base = "../" if host == canonical else app.PUBLIC_SITE
    page = (app.ROOT / COMMUNITY_TEMPLATES[lang]).read_text(encoding="utf-8")
    page = app.version_assets(page, "../", host.partition(":")[0])
    style = (app.ROOT / "community-showcase.css").read_text(encoding="utf-8")
    page = page.replace("<!-- showcase style -->", f'<style id="community-showcase-style">\n{style}</style>', 1)
    page = page.replace("<!-- theme toggle -->", theme_toggle_button(lang), 1)
    page = page.replace("<!-- submit url -->", escape(f"{base}auth/zhihu/community?lang={lang}"), 1)
    page = page.replace("<!-- prime pairs -->", _prime_pairs(lang), 1)
    page = page.replace("<!-- featured works -->", "".join(featured), 1)
    return page.replace("<!-- public submissions -->", submissions, 1)
