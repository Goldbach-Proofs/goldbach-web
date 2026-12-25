"""Public, script-free views of the published research catalogue."""
import json
import re
from html import escape
from urllib.parse import urlsplit

SITE = "https://www.goldbach.tech"
ROUTE = re.compile(r"/(?:robots\.txt|sitemap\.xml|llms(?:-full)?\.txt|research/index\.json|(?:en/)?papers(?:/[a-f0-9]{2,2048}(?:\.(?:json|md|bib))?)?)")


def safe(url):
    try:
        parts = urlsplit(url or "")
        return bool(parts.scheme == "https" and parts.hostname and not parts.username)
    except ValueError:
        return False


def record(row):
    ident = row["id"].encode().hex()
    links = [row.get("url"), row.get("pdf"), *(row.get("related") or []),
             *(url for _, url in row.get("resources") or [])]
    return dict(id=ident, title=row["title"], authors=row.get("authors") or [],
                abstract=row.get("abstract") or "", date=row.get("published_at") or "",
                version=row.get("version") or "", source=row.get("source") or "",
                links=list(dict.fromkeys(url for url in links if safe(url))),
                catalogue="Goldbach Proofs", permalink=SITE + "/papers/" + ident)


def markdown(p):
    return "\n\n".join(["## " + p["title"], ", ".join(p["authors"]), p["date"] + " " + p["version"],
                        p["abstract"], "Goldbach Proofs · " + p["permalink"], *p["links"]])


def bib(p):
    fields = {"title": p["title"], "author": " and ".join(p["authors"]),
              "year": p["date"][:4], "url": next(iter(p["links"]), p["permalink"]),
              "note": "Goldbach Proofs catalogue: " + p["permalink"]}
    def clean(value):
        return re.sub(r"[{}\\]", "", value).replace("&", r"\&").replace("%", r"\%")
    return "@misc{gb" + p["id"] + ",\n" + ",\n".join(
        "  " + k + " = {" + clean(v) + "}" for k, v in fields.items() if v) + "\n}\n"


def page(rows, item, en):
    def tr(zh, english):
        return english if en else zh
    lang = tr("zh", "en")
    base = SITE + tr("", "/en") + "/papers"
    suffix = "/" + item["id"] if item else ""
    url = base + suffix
    heading = tr("数学研究成果", "Mathematical research")
    intro = tr("Goldbach Proofs 社区研究成果目录，收录哥德巴赫猜想、数论及形式化证明相关工作。作者、版本与结论请以原文为准。",
               "Research collected by Goldbach Proofs on the Goldbach conjecture, number theory and formal proofs. See the original works for attribution, versions and claims.")
    title = item["title"] if item else heading
    description = (item and item["abstract"] or intro)[:220]
    schema = {"@context": "https://schema.org", "@type": "CollectionPage", "url": url,
              "name": title, "publisher": {"@type": "Organization", "name": "Goldbach Proofs", "url": SITE}}
    meta = ""
    body = ""
    if item:
        schema = {"@context": "https://schema.org", "@type": "CreativeWork" if item["source"] == "github" else "ScholarlyArticle",
                  "headline": title, "url": url, "abstract": item["abstract"],
                  "author": [{"@type": "Thing", "name": a} for a in item["authors"]],
                  "isPartOf": {"@type": "CollectionPage", "name": "Goldbach Proofs", "url": base}}
        if item["date"]:
            schema["datePublished"] = item["date"]
        if item["links"]:
            schema["sameAs"] = item["links"][0]
        if item["source"] != "github":
            for key, value in [("title", title), ("publication_date", item["date"]),
                               *(("author", a) for a in item["authors"])]:
                if value:
                    meta += f'<meta name="citation_{key}" content="{escape(value)}">'
    else:
        schema["hasPart"] = [{"@type": "CreativeWork", "name": p["title"], "url": base + "/" + p["id"]} for p in rows]
    for p in [item] if item else rows:
        href = base + "/" + p["id"]
        body += "<article>"
        if not item:
            body += f'<h2><a href="{href}">{escape(p["title"])}</a></h2>'
        body += '<p class="by">' + escape(" · ".join(filter(None, [", ".join(p["authors"]), p["date"], p["version"]]))) + "</p>"
        if item:
            body += "<h2>" + tr("摘要与项目说明", "Abstract and description") + "</h2>"
        body += '<p dir="auto">' + escape(p["abstract"]) + "</p>"
        if item:
            body += "<h2>" + tr("原文与相关资源", "Original work and resources") + "</h2>"
            body += "".join(f'<p><a href="{escape(u)}">{escape(u)}</a></p>' for u in p["links"])
            body += "<h2>" + tr("引用与导出", "Cite and export") + "</h2>"
            body += f'<p>Goldbach Proofs · <a href="{url}">{url}</a></p>'
            body += " · ".join(f'<a href="{href}.{ext}">{label}</a>' for ext, label in
                               [("bib", "BibTeX"), ("md", "Markdown"), ("json", "JSON")])
        body += "</article>"
    structured = json.dumps(schema, ensure_ascii=False).replace("<", r"\u003c")
    return f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)} · Goldbach Proofs</title>{meta}
<meta name="description" content="{escape(description)}">
<meta property="og:title" content="{escape(title)} · Goldbach Proofs">
<meta property="og:description" content="{escape(description)}"><meta property="og:url" content="{url}">
<link rel="canonical" href="{url}">
<link rel="alternate" hreflang="zh" href="{SITE}/papers{suffix}">
<link rel="alternate" hreflang="en" href="{SITE}/en/papers{suffix}">
<script type="application/ld+json">{structured}</script>
<style>
:root{{--paper:#f6f4ed;--ink:#17231e;--body:#424943;--line:#dad9cc;--accent:#a73e24;--link:#204136}}
@media(prefers-color-scheme:dark){{:root{{--paper:#121b16;--ink:#f4efdf;--body:#ced5c9;--line:#40524a;--accent:#e3c580;--link:#b4d7c6}}}}
body{{margin:0 auto;padding:0 6%;max-width:54rem;color:var(--body);background:var(--paper);font:17px/1.8 system-ui;overflow-wrap:anywhere}}
nav,article{{border-bottom:1px solid var(--line);padding:1.5rem 0}}nav,footer{{display:flex;align-items:center;gap:1rem;font-size:.94rem}}
nav a:first-child{{margin-right:auto;font: bold 1.25rem Georgia,serif}}nav a,h2 a{{text-decoration:none}}
main{{margin:clamp(2rem,6vw,5rem) 0}}h1,h2{{font:500 clamp(1.45rem,3vw,1.9rem)/1.28 Georgia,"Songti SC",SimSun,serif;letter-spacing:-.02em;color:var(--ink)}}
h1{{font-size:clamp(2rem,5vw,3.55rem);margin:.6rem 0 1.3rem}}h2{{margin:1rem 0 .4rem}}
a{{color:var(--link);text-underline-offset:4px}}a:hover{{text-decoration:underline;color:var(--accent)}}.by,small{{color:var(--accent);font-size:.9rem}}
article p{{white-space:pre-wrap}}footer{{padding-bottom:3rem}}small{{letter-spacing:.14em}}
</style></head>
<body><nav><a href="/?lang={lang}">Goldbach Proofs</a>　<a href="{base}">{heading}</a>　
<a href="{SITE}{tr('/en','')}/papers{suffix}">{tr('English','中文')}</a></nav>
<main><small>GOLDBACH PROOFS　/　RESEARCH</small><h1>{escape(title)}</h1><p>{intro}</p>{body}</main>
<footer><a href="/research/index.json">JSON</a> · <a href="/llms-full.txt">Markdown</a></footer></body></html>"""


def respond(handler, path):
    from . import library

    def send(data, mime="text/plain"):
        return handler.reply(200, data.encode(), mime, cache="no-store")

    if path == "/robots.txt":
        return send(f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n")
    rows = [record(r) for r in library.public(handler.APP.ZHIHU.db)["papers"]]
    if path == "/sitemap.xml":
        urls = [SITE + "/"] + [SITE + prefix + "/papers" + suffix for prefix in ("", "/en")
                               for suffix in [""] + ["/" + p["id"] for p in rows]]
        return send('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                    "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>", "application/xml")
    if path.startswith("/llms"):
        return send(f"# Goldbach Proofs\n\nResearch catalogue: {SITE}/en/papers\nCredit the listed authors and cite original works alongside catalogue links.\n\n" +
                    "\n\n".join(markdown(p) if "-full" in path else f'- [{p["title"]}]({p["permalink"]}.md)' for p in rows))
    if path == "/research/index.json":
        return send(json.dumps(rows, ensure_ascii=False), "application/json")
    ident, _, ext = path.split("/")[-1].partition(".")
    item = next((p for p in rows if p["id"] == ident), None)
    if ident != "papers" and not item:
        return handler.reply(404, b"Not found", "text/plain")
    if ext == "json":
        return send(json.dumps(item, ensure_ascii=False), "application/json")
    if ext == "md":
        return send(markdown(item), "text/markdown")
    if ext == "bib":
        return send(bib(item))
    return send(page(rows, item, path.startswith("/en/")), "text/html")
