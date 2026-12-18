"""Metadata only. Never follow redirects or request a caller-supplied URL."""
import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit, quote, unquote
from pathlib import Path
from urllib.request import build_opener, HTTPRedirectHandler, Request


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url):
    with build_opener(NoRedirect).open(Request(url, headers={
        "User-Agent": "GoldbachPapers/1.0 (+https://www.goldbach.tech/)"}), timeout=8) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("oversize")
    return raw.decode("utf-8")


def identify(url):
    u = urlsplit(url.strip())
    host = u.netloc.lower().removeprefix("www.")
    if u.scheme != "https":
        raise ValueError("https")
    path = u.path.rstrip("/")
    if host in ("arxiv.org", "hexagonmath.org"):
        m = re.fullmatch(r"/(?:(?:abs|pdf|html)/)?([0-9]{4}\.[0-9]{4,5})(v[1-9][0-9]*)?(?:\.pdf)?", path)
        if m:
            return host.split(".")[0].replace("hexagonmath", "hexagon"), m[1], m[2] or ""
    if host in ("zenodo.org", "doi.org"):
        m = re.fullmatch(r"/(?:records?/|10\.5281/zenodo\.)([1-9][0-9]{0,17})(?:/files/[^/]+)?", path)
        if m:
            return "zenodo", m[1], ""
    if host == "github.com":
        m = re.fullmatch(r"/([a-zA-Z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100})(?:/(?:tree|blob|releases)/.+)?", path)
        if m and m[1].split("/")[1] not in (".", ".."):
            key = m[1].removesuffix(".git").lower()
            # One repository may publish several independent manuscripts.
            folder = re.fullmatch(r"/[^/]+/[^/]+/(?:tree|blob)/main/(.+)", path)
            if folder:
                name = unquote(folder[1]).removesuffix("/paper.pdf")
                candidate = key + "/tree/main/" + quote(name).lower()
                if candidate in reviewed_projects():
                    key = candidate
            return "github", key, ""
    raise ValueError("unsupported")


class Meta(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.fields = {}
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            self.fields.setdefault(a.get("name") or a.get("property"), []).append(a.get("content", ""))


def plain(text):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def reviewed_projects():
    return {item["external_id"]: item for item in
            json.loads(Path(__file__).with_name("paper_seed.json").read_bytes())
            if item["source"] == "github"}


def github(key, read):
    # Repository-level metadata cannot identify individual papers in a collection.
    if "/tree/" in key:
        return {k: v for k, v in reviewed_projects()[key].items() if not k.startswith("initial_")}
    repo = json.loads(read("https://api.github.com/repos/" + key))
    title, summary = repo["name"], repo.get("description") or ""
    authors, date, version = [], "", ""
    base = "https://raw.githubusercontent.com/" + key + "/HEAD/"
    try:
        citation = read(base + "CITATION.cff")
    except OSError:
        citation = ""
    def field(name, data, default=""):
        match = re.search(r"(?m)^\s*" + name + r":[ \t]*(.+)$", data)
        return match[1].strip().strip("'\"") if match else default
    title = field("title", citation, title)
    date = field("date-released", citation)
    version = field("version", citation)
    block = re.search(r"(?ms)^authors:\s*\n(.*?)(?=^\S|\Z)", citation)
    if block:
        for part in re.split(r"(?m)^[ \t]*- ", block[1]):
            name = field("name", part) or (field("given-names", part) + " " + field("family-names", part)).strip()
            if name:
                authors.append(name)
    if not citation or not summary:
        try:
            md = read(base + "README.md")
            if title == repo["name"]:
                title = next((s[2:] for s in md.splitlines() if s.startswith("# ")), title)
            summary = summary or next((s for s in md.split("\n\n") if len(s) > 60 and s[0].isalnum()), "")
        except OSError:
            pass
    return dict(title=title, authors=authors, abstract=summary, published_at=date, version=version,
                url="https://github.com/" + key)


def parse(url, read=fetch):
    source, key, version = identify(url)
    ident = key + version
    if source == "arxiv":
        page = read("https://arxiv.org/abs/" + ident)
        meta = Meta(page).fields
        author_block = re.search(r'<div class="authors">(.*?)</div>', page, re.S)
        authors = [plain(s) for s in re.findall(r"<a [^>]*>(.*?)</a>", author_block[1], re.S)] if author_block else []
        d = dict(title=meta["citation_title"][0], authors=authors or meta["citation_author"],
                 abstract=meta["citation_abstract"][0], published_at=meta["citation_date"][0].replace("/", "-"),
                 version=meta["og:url"][0].split(key)[-1], url="https://arxiv.org/abs/" + ident,
                 pdf="https://arxiv.org/pdf/" + ident)
    elif source == "hexagon":
        w = json.loads(read("https://hexagonmath.org/api/v1/works/" + ident))["work"]
        d = dict(title=w["title"], authors=[a["name"] for a in w["authors"]], abstract=w["abstract"],
                 published_at=(w.get("publishedAt") or w["createdAt"])[:10], version="v"+str(w["versionNumber"]),
                 url="https://hexagonmath.org/" + ident, pdf="https://hexagonmath.org/pdf/" + ident,
                 source_status=w.get("status"), doi=w.get("doi"))
    elif source == "zenodo":
        j = json.loads(read("https://zenodo.org/api/records/" + key))
        m = j["metadata"]
        link = "https://zenodo.org/records/" + key
        pdf = next((f["key"] for f in j.get("files", []) if f["key"].lower().endswith(".pdf")), "")
        d = dict(title=m["title"], authors=[a["name"] for a in m["creators"]],
                 abstract=plain(m.get("description") or ""), published_at=m["publication_date"],
                 version=m.get("version", ""), doi=m.get("doi"), url=link,
                 pdf=link + "/files/" + quote(pdf, safe="") if pdf else "")
    else:
        d = github(key, read)
    if not d["title"] or len(json.dumps(d, ensure_ascii=False)) > 60000:
        raise ValueError("invalid metadata")
    return dict(d, source=source, external_id=key)
