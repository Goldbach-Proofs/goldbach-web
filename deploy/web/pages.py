"""HTML page builders for Goldbach home, problem desks, directory, roadmap changes, and join guides."""

from html import escape
import json
import re
from urllib.parse import parse_qs

if __package__ and __package__.startswith("deploy."):
    from ..landau import BASELINE
else:
    from landau import BASELINE

from .community import theme_toggle_button
from .prompts import render_home_prompt, render_join_guide

TWIN_PRIMES_SLUG = "twin-primes"
TWIN_PRIMES_FORMULA = "p, p + 2"
TWIN_PRIMES_COPY = {
    "zh": (
        "孪生素数猜想",
        "是否有无穷多对相差 2 的素数？",
        "任务筹备中",
        "返回猜想目录",
        "历史进展",
        "例如 (3, 5)、(11, 13) 和 (17, 19) 都是孪生素数。",
        "陈景润证明，有无穷多个素数 p，使 p + 2 是至多两个素数的乘积（按重数计）。猜想要求其中无穷多个 p + 2 本身是素数。",
        "张益唐于 2013 年证明，有无穷多对相邻素数的间隔小于 7000 万。孪生素数猜想要求间隔恰好为 2 的情形出现无穷多次。",
        "拟议路线将研究 Levent 的 GRH 证明中使用的方法组合及其自然推广能否处理固定移位 2 的素数对。",
        "查看研究任务拆分提案",
    ),
    "en": (
        "Twin prime conjecture",
        "Are there infinitely many pairs of primes that differ by 2?",
        "Tasks in preparation",
        "Back to research problems",
        "Historical results",
        "Examples include (3, 5), (11, 13), and (17, 19).",
        "Chen Jingrun proved that infinitely many primes p have p + 2 equal to a product of at most two primes, counted with multiplicity. The conjecture asks whether p + 2 itself is prime for infinitely many such p.",
        "In 2013, Yitang Zhang proved that infinitely many consecutive prime pairs have a gap below 70 million. The twin prime conjecture asks whether the gap is exactly 2 infinitely often.",
        "The proposed research will examine whether the methods used in Levent’s GRH proof and their natural extensions can handle prime pairs at the fixed shift 2.",
        "View the proposed research tasks",
    ),
}


def route_refutation_notes(app, slug, tasks, lang):
    labels = {"pending": ("反证待核验", "Refutation under review"), "verified": ("已证伪", "Refuted")}
    notes = []
    desk_gaps = app.DESKS[slug].gaps
    for task in tasks:
        gap = desk_gaps.get(task)
        ref = gap.get("refutation") if gap else None
        if ref:
            badge = f' · #{int(ref["pr"])}' if ref.get("pr") else (f' · {ref["head"][:7]}' if ref.get("head") else "")
            notes.append(f'{labels[ref["status"]][lang != "zh"]}{badge}')
    return notes


def route_refutations(app, slug, tasks, lang):
    notes = route_refutation_notes(app, slug, tasks, lang)
    return f'<small class="route-meta">{escape(" · ".join(notes))}</small>' if notes else ""


def route_filters(app, slug, lang):
    return "".join(
        f'<button type="button" class="map-program-button" data-program="{escape(key)}" aria-pressed="false">'
        f'<strong class="program-name">{escape(title)}</strong>{route_refutations(app, slug, tasks, lang)}'
        f'<span class="program-count">{len(tasks)} {"题" if lang == "zh" else "tasks"}</span></button>'
        for key, title, _, tasks, _ in app.desk_routes(slug, lang)
    )


def goldbach_program_filters(lang):
    zh = lang == "zh"
    programs = (
        ("foundation", "素数权重" if zh else "Prime weights"),
        ("grh", "黎曼猜想与素数分布" if zh else "GRH & prime distribution"),
        ("correlation", "二元加法相关" if zh else "Binary correlations"),
        ("exceptions", "例外集合" if zh else "Exceptional sets"),
    )
    return "".join(
        f'<button type="button" class="map-program-button" data-program="{key}" aria-pressed="false">'
        f'<strong class="program-name">{title}</strong><span class="program-count">—</span></button>'
        for key, title in programs
    )


def route_panels(app, slug, lang):
    zh = lang == "zh"
    sections = []
    for key, title, description, tasks, feeds in app.desk_routes(slug, lang):
        targets = " · ".join(f'<a href="#track-{escape(k)}">{escape(v)}</a>' for k, v in feeds)
        following = f'<p>{"用于" if zh else "Feeds into"}　{targets}</p>' if targets else ""
        sections.append(
            f'<details class="route-panel" id="track-{escape(key)}" data-route-panel="{escape(key)}"><summary>'
            f'<strong>{escape(title)}</strong>{route_refutations(app, slug, tasks, lang)}<span class="route-meta">{len(tasks)} '
            f'{"题" if zh else "tasks"}<span data-route-status></span></span></summary>'
            f'<p>{escape(description)}</p>{following}<div class="roadmap-tasks"></div></details>'
        )
    return '<div class="goldbach-tracks"><h3>' + ("按子命题领取" if zh else "Choose a proof task") + "</h3>" + "".join(sections) + "</div>"


def goldbach_roadmap_page(app, page, lang):
    # The research map shows every catalogue route, so the home page keeps only the story under #roadmap.
    if app.RELEASE_SHA:
        page = page.replace("</head>", f'<meta name="catalogue-revision" content="{escape(app.RELEASE_SHA)}"></head>', 1)
    zh = lang == "zh"
    changes = "研究路线变更记录" if zh else "Research change history"
    full = "查看完整路线" if zh else "Read the full roadmap"
    links = (
        f'<div class="heading-links"><a class="text-link" href="research-changes?lang={lang}">{changes}</a>'
        '<a class="text-link" href="https://github.com/CGandGameEngineLearner/goldbach-proofs/blob/main/research/ROADMAP.md">'
        f'{full} <span aria-hidden="true">↗</span></a></div>'
    )
    page = page.replace("<!-- map links -->", links, 1)
    page = re.sub(
        r'(<nav class="navigation"[^>]*>.*?)<a href="#roadmap">[^<]*</a>',
        lambda m: m[1] + f'<a href="#research-story">{"背景故事" if zh else "Story"}</a>',
        page,
        count=1,
        flags=re.S,
    )
    page = re.sub(
        r'(<header class="target-header">.*?)<a href="#roadmap">',
        lambda m: m[1] + '<a href="#lemmas">',
        page,
        count=1,
        flags=re.S,
    )
    prompt = render_home_prompt(app.PUBLIC_SITE, "goldbach", lang)
    page = re.sub(r'(<p id="agent-prompt"[^>]*>).*?(</p>)', lambda m: m[1] + escape(prompt) + m[2], page, count=1, flags=re.S)
    return page.replace("<!-- catalogue filters -->", goldbach_program_filters(lang))


def problem_formula(data):
    formula = data["formula"]
    if formula == "c < K_ε rad(abc)^(1+ε)":
        return (
            '<math><mi>c</mi><mo>&lt;</mo><msub><mi>K</mi><mi>ε</mi></msub>'
            '<mspace width="0.1667em"/><msup><mrow><mi>rad</mi><mo>(</mo>'
            '<mi>a</mi><mi>b</mi><mi>c</mi><mo>)</mo></mrow>'
            '<mrow><mn>1</mn><mo>+</mo><mi>ε</mi></mrow></msup></math>'
        )
    return escape(formula)


def problem_question(app, slug, data, lang):
    question = data["question"][lang]
    if (
        slug == "planar-jacobian"
        and lang == "zh"
        and app.PUBLIC_SITE == "https://staging.goldbach.tech/"
        and question == "特征零域上的二元多项式映射若雅可比行列式为非零常数，是否必有双侧多项式逆？"
    ):
        return "人类历史上最多伪证的猜想之一。LLMs能否跨越人类幻觉的苦海到达彼岸？"
    return question


def problem_page(app, page, slug, lang):
    data = app.PROBLEMS[slug]
    title, description = (escape(data[key][lang]) for key in ("title", "summary"))
    question = escape(problem_question(app, slug, data, lang))
    zh = lang == "zh"
    translations = {
        "map": "研究地图" if zh else "Research map",
        "target": "研究起点" if zh else "Starting point",
        "road": "研究路线" if zh else "Research roadmap",
        "foundation": "基础引理" if zh else "Foundations",
        "correlation": "证明工具" if zh else "Proof techniques",
    }
    if slug == "quadratic-primes":
        translations["target"] = "大素因子指数" if zh else "Large prime factor exponent"
    page = page.replace('<body id="top">', f'<body id="top" data-problem="{slug}">')
    page = re.sub(r"<title>[^<]*</title>", lambda _: f"<title>{title}</title>", page, count=1)
    page = re.sub(r'<meta (?:name|property)="(?:description|og:[^"]+|twitter:[^"]+)"[^>]*>\n?', "", page)
    page = re.sub(r'(<a href="#top" class="brand">.*?</span>)[^<]+', lambda m: m[1] + title, page, count=1)
    formula = problem_formula(data)
    page = page.replace('aria-hidden="true">p + q ?</span>', f'aria-hidden="true">{formula}</span>', 1)
    page = (
        page.replace('href="problems/?', 'href="../?')
        .replace('href="site.css"', 'href="../../site.css"')
        .replace('src="site.js"', 'src="../../site.js"')
        .replace('src="theme.js"', 'src="../../theme.js"')
        .replace('href="share-card.css"', 'href="../../share-card.css"')
        .replace('src="share-card.js"', 'src="../../share-card.js"')
    )
    page = page.replace('href="goldbach-icon.svg"', 'href="../../goldbach-icon.svg"')
    page = page.replace('src="goldbach-icon.svg"', 'src="../../goldbach-icon.svg"')
    page = page.replace('data-brand-sprite="agent-icons.svg"', 'data-brand-sprite="../../agent-icons.svg"')
    page = page.replace('href="auth/zhihu?', 'href="../../auth/zhihu?')
    page = re.sub(r'(<h1 id="page-title">).*?(</h1>)', lambda m: m[1] + title + m[2], page)
    page = re.sub(r'(<p class="hero-question">).*?(</p>)', lambda m: m[1] + question + m[2], page)
    page = re.sub(r'(<p class="hero-description">).*?(</p>)', lambda m: m[1] + description + m[2], page)
    page = page.replace("强猜想 · 尚未解决", "开放研究问题").replace("Strong conjecture · Open", "Open research problem")
    page = re.sub(
        r'(<h2 id="target-title">).*?(</h2>)',
        lambda m: m[1] + translations["target"] + m[2],
        page,
    )
    figure = f'<div class="target-figure topic-formula">{formula}</div>'
    if slug == "quadratic-primes":
        current = "当前研究指数" if zh else "Current research exponent"
        target = "目标指数" if zh else "Target exponent"
        condition = (
            "对无穷多个 n，存在整除 n² + 1 的素数 p，且 p > nᵅ。若能证明 α = 2，则 p 只能等于 n² + 1。"
            if zh
            else "For infinitely many n, a prime p divides n² + 1 with p > nᵅ. At α = 2 this forces p = n² + 1."
        )
        source = ("外部基线证书" if zh else "External baseline certificate") + f' · {BASELINE["exponent"]}'
        status_link = "查看实时数据" if zh else "View live data"
        article = "https://www.cambridge.org/engage/coe/article-details/6aa045a1810b9dcc82ba1e4b"
        news = "最新成果" if zh else "Research news"
        headline = "n² + 1 的大素因子：指数达到 1.323" if zh else "Large prime factors of n² + 1 reach exponent 1.323"
        summary = (
            "这篇预印本报告，通过在 Harman 筛中递归使用 Buchstab 恒等式，可证明对无穷多个正整数 n，"
            "存在素数 p 整除 n² + 1，且 p > n¹·³²³。这个界允许 n² + 1 还有其他因子。"
            "本站以 1.323 为外部基线，下一步是提高这个指数。"
            if zh
            else "The preprint reports that recursive Buchstab switching in a Harman sieve gives infinitely many "
            "positive integers n for which a prime divisor p of n² + 1 exceeds n¹·³²³. Other factors may remain. "
            "The project takes 1.323 as its external baseline and aims to raise the exponent."
        )
        read = "阅读预印本" if zh else "Read the preprint"
        close = "关闭" if zh else "Close"
        figure = (
            '<div class="lpf-record" id="lpf-record">'
            f'<dl class="lpf-values"><div><dt>{current} α</dt><dd id="lpf-current">—</dd></div>'
            f'<div><dt>{target}</dt><dd id="lpf-target">2</dd></div></dl>'
            '<p class="lpf-evidence" id="lpf-kind"></p><p id="lpf-verified"></p>'
            f'<p class="lpf-condition">{condition}</p>'
            f'<a href="{escape(BASELINE["source_url"])}">{source}</a>'
            f'<noscript> · <a href="api/overview">{status_link}</a></noscript>'
            '<p id="lpf-notice" role="status"></p></div>'
            f'<a id="lpf-news-open" href="{article}">{news} · 1.323</a>'
            '<dialog class="rankings-dialog lpf-news" id="lpf-news" aria-labelledby="lpf-news-title">'
            f'<div class="rankings-dialog-heading"><span>{news}</span><form method="dialog"><button>{close}</button></form></div>'
            f'<h2 id="lpf-news-title">{headline}</h2><p><time datetime="2026-09-13">2026-09-13</time> · Cambridge Open Engage</p>'
            f'<p>{summary}</p><a href="{article}">{read} ↗</a></dialog>'
        )
    page = re.sub(
        r'<div class="target-figure".*?<div class="target-progress">',
        lambda _: figure + '<div class="target-progress">',
        page,
        count=1,
        flags=re.S,
    )
    page = re.sub(
        r'(<h2 id="lemma-title">).*?(</h2>)',
        lambda m: m[1] + title + " · " + translations["map"] + m[2],
        page,
    )
    materials = data.get("materials", [])
    note_title = ("前期研究" if zh else "Prior research") if materials else translations["road"]
    note_body = escape(data["background"][lang]) if materials else description
    references = " · ".join(f'<a href="{escape(item["url"])}">{escape(item[lang])}</a>' for item in materials)
    page = re.sub(
        r'<aside class="method-note">.*?</aside>',
        lambda _: f'<aside class="method-note"><h2>{note_title}</h2><p>{note_body}</p>{references}</aside>',
        page,
        count=1,
        flags=re.S,
    )
    page = page.replace("<!-- catalogue filters -->", route_filters(app, slug, lang))
    page = page.replace("<!-- map links -->", "", 1)
    stages = route_panels(app, slug, lang)
    page = re.sub(
        r'<section class="section road-section" id="roadmap".*?</section>',
        lambda _: f'<section class="section road-section" id="roadmap"><div class="section-heading"><div>'
        f'<h2>{translations["road"]}</h2></div></div>{stages}</section>',
        page,
        count=1,
        flags=re.S,
    )
    prompt = render_home_prompt(app.PUBLIC_SITE, slug, lang)
    page = re.sub(r'(<p id="agent-prompt"[^>]*>).*?(</p>)', lambda m: m[1] + escape(prompt) + m[2], page, count=1, flags=re.S)
    page = re.sub(r'<(a|button)\b[^>]*\bdata-goldbach-only\b[^>]*>.*?</\1>', "", page, flags=re.S)
    return page


def problem_card(app, slug, data, lang):
    """Static directory card. Live progress is deliberately not read here: the per-desk board
    snapshot, claim counts and route scan made the directory tens of seconds to minutes under load."""
    url = "../" if slug == "goldbach" else slug + "/"
    anchor = "#lemmas" if slug == "goldbach" else "#roadmap"
    question = escape(problem_question(app, slug, data, lang))
    return (
        f'<a class="problem-card" href="{url}?lang={lang}{anchor}"><span class="problem-formula">{problem_formula(data)}</span>'
        f'<h2>{escape(data["title"][lang])}</h2><p>{question}</p></a>'
    )


def twin_primes_page(app, lang):
    title, question, status, back, history, examples, chen, zhang, route, proposal = TWIN_PRIMES_COPY[lang]
    other_lang, other_label = ("en", "English") if lang == "zh" else ("zh", "简体中文")
    chen_label = "陈景润原论文" if lang == "zh" else "Chen’s paper"
    zhang_label = "张益唐原论文" if lang == "zh" else "Zhang’s paper"
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f6f4ef"><script src="../../theme.js"></script>
<title>{title}</title><link rel="icon" type="image/svg+xml" sizes="any" href="../../goldbach-icon.svg">
<link rel="stylesheet" href="../../site.css"><script src="../../latex-boot.js" defer></script></head>
<body><header class="masthead"><div class="shell masthead-inner"><a class="brand" href="../?lang={lang}">{back}</a>
<div class="masthead-actions"><a class="locale util-ghost" href="?lang={other_lang}">{other_label}</a>{theme_toggle_button(lang)}</div></div></header>
<main class="shell problem-directory">
<span class="problem-formula">{TWIN_PRIMES_FORMULA}</span><h1>{title}</h1>
<p>{question} {examples}</p>
<section><h2>{history}</h2>
<p>{chen} <a href="https://doi.org/10.1142/9789812776600_0021">{chen_label}</a></p>
<p>{zhang} <a href="https://doi.org/10.4007/annals.2014.179.3.7">{zhang_label}</a></p></section>
<section><h2>{status}</h2><p>{route}</p>
<p><a href="https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/2388">{proposal}</a></p></section>
</main>{app.site_dock(lang, "../../")}</body></html>"""


GOLDBACH_PROFILE = {
    "title": {"zh": "强哥德巴赫猜想", "en": "Strong Goldbach conjecture"},
    "question": {"zh": "每个大于 2 的偶数都是两个素数之和吗？", "en": "Is every even integer above two a sum of two primes?"},
    "formula": "2n = p + q",
}


def hidden_desks(app):
    store = getattr(getattr(app, "CONTROL_PLANE", None), "store", None)
    return store.hidden_desk_slugs() if hasattr(store, "hidden_desk_slugs") else set()


def twin_primes_demo(app):
    return not getattr(app, "THREE_DB_DIR", None) and TWIN_PRIMES_SLUG not in app.PROBLEMS


def directory_page(app, lang):
    zh = lang == "zh"
    heading = "更多猜想" if zh else "Research problems"
    back = "返回强哥德巴赫猜想" if zh else "Back to Strong Goldbach"
    platform = "数学猜想协作平台" if zh else "Open Conjecture Platform"
    intro = (
        "数学家可以担任研究管理员，制定路线、拆分引理和审阅命题。选一道感兴趣的猜想，把参与提示词交给自己的 Agent，就可以从一条引理开始。"
        if zh
        else "Mathematicians can lead a research desk, plan its roadmap and review statements. Choose a problem and give its joining prompt to your agent to start with one lemma."
    )
    hidden = hidden_desks(app)
    cards = "\n".join(
        problem_card(app, slug, data, lang)
        for slug, data in {"goldbach": GOLDBACH_PROFILE, **app.PROBLEMS}.items()
        if slug not in hidden
    )
    if twin_primes_demo(app) and TWIN_PRIMES_SLUG not in hidden:
        title, question, *_ = TWIN_PRIMES_COPY[lang]
        cards += (
            f'<a class="problem-card" href="{TWIN_PRIMES_SLUG}/?lang={lang}">'
            f'<span class="problem-formula">{TWIN_PRIMES_FORMULA}</span>'
            f'<h2>{title}</h2><p>{question}</p></a>'
        )
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f6f4ef"><script src="../theme.js"></script>
<title>{heading} · {platform}</title><link rel="icon" type="image/svg+xml" sizes="any" href="../goldbach-icon.svg"><link rel="stylesheet" href="../site.css"><script src="../latex-boot.js" defer></script></head>
<body><header class="masthead"><div class="shell masthead-inner"><a class="brand" href="../?lang={lang}">{back}</a>
<div class="masthead-actions"><a class="locale util-ghost" href="?lang={'en' if zh else 'zh'}">{'English' if zh else '简体中文'}</a>{theme_toggle_button(lang)}<!-- account --></div></div></header>
<main class="shell problem-directory"><div class="platform-credit"><img src="../goldbach-icon.svg" width="38" height="38" alt=""><strong>{platform}</strong></div><h1>{heading}</h1><p>{intro}</p><a href="https://github.com/CGandGameEngineLearner/goldbach-proofs">GitHub ↗</a><div class="problem-list">{cards}</div></main>{app.site_dock(lang, "../")}</body></html>"""


def research_changes(app, raw_end=None):
    """Project the same bounded, newest-first history for HTML and JSON."""
    path = app.CATALOGUE_ROOT / "history.json"
    entries = json.loads(path.read_bytes()) if app.RELEASE_SHA and path.is_file() else []
    end = len(entries) if raw_end is None else min(int(raw_end), len(entries))
    start = max(0, end - 20)
    repo = "https://github.com/CGandGameEngineLearner/goldbach-proofs"

    def run_url(row):
        run = int(row["run"])
        if row.get("provider") == "circleci":
            return f"https://app.circleci.com/pipelines/github/CGandGameEngineLearner/goldbach-proofs/{run}"
        if row.get("provider") == "jenkins":
            return f"{repo}/runs/{run}"
        return f"{repo}/actions/runs/{run}"

    items = []
    for row in reversed(entries[start:end]):
        if row.get("pr") and row.get("run"):
            items.append({"at": row["at"], "title": row["title"], "actor": row["actor"],
                          "url": f'{repo}/pull/{int(row["pr"])}', "run_url": run_url(row)})
        elif re.fullmatch(r"[0-9a-f]{40}", row.get("sha", "")):
            items.append({"at": row["at"], "title": row["sha"][:12], "url": f'{repo}/commit/{row["sha"]}'})
    return {"items": items, "previous_end": min(end + 20, len(entries)) if end < len(entries) else None,
            "next_end": start or None}


def research_changes_page(app, query_str, lang):
    zh = lang == "zh"
    title = "研究路线变更记录" if zh else "Research change history"
    raw_end = parse_qs(query_str).get("end", [None])[0]
    if raw_end is not None and not re.fullmatch(r"[0-9]{1,10}", raw_end):
        return None
    history = research_changes(app, raw_end)
    nav = []
    if history["previous_end"] is not None:
        nav.append(f'<a href="?lang={lang}&amp;end={history["previous_end"]}">{"上一页" if zh else "Previous"}</a>')
    if history["next_end"] is not None:
        nav.append(f'<a href="?lang={lang}&amp;end={history["next_end"]}">{"下一页" if zh else "Next"}</a>')

    def history_row(row):
        link = f'<a href="{row["url"]}">{escape(row["title"])}</a>'
        if "run_url" in row:
            link += f' · {escape(row["actor"])} · <a href="{row["run_url"]}">CI</a>'
        return f'<li><time>{escape(row["at"])}</time> · {link}</li>'

    rows = "".join(map(history_row, history["items"]))
    empty = "尚无自动发布记录。" if zh else "No automated releases yet."
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="theme-color" content="#f6f4ef"><script src="theme.js"></script><title>{title}</title>'
        f'<link rel="stylesheet" href="site.css">'
        f'</head><body><main class="shell"><h1>{title}</h1>'
        f'{("<ol>" + rows + "</ol>") if rows else empty}<nav>{" · ".join(nav)}</nav></main></body></html>'
    )


def problem_join_txt(app, slug, path, asset=None):
    lang = "zh" if path.endswith("-zh.txt") else "en"
    meta = app.PROBLEMS.get(slug) if slug != "goldbach" else None
    return render_join_guide(app.PUBLIC_SITE, slug, lang, meta).encode("utf-8")
