"""Public, structured data for the independent React application.

These projections must never serialize full catalogue documents, moderation
records, session rows or internal task lists. Identity has its own no-store route.
"""

import json
import re
import sqlite3
import time
from urllib.parse import parse_qs

if __package__ and __package__.startswith("deploy."):
    from .. import donations, sponsors
else:
    import donations
    import sponsors

from . import community, community_showcase, community_submissions, image_cdn, library, my_proofs, pages
from .prompts import render_home_prompt
from .projects import PROJECTS


def _groups(lang):
    groups = []
    for kind, path, copy in (
        ("wechat", "/discussion-wechat-qr.svg", community.wechat_discussion_copy(lang)),
        ("qq", "/discussion-qr.svg", community.qq_discussion_copy(lang)),
        ("core", "/core-team-signup.svg", community.core_team_copy(lang)),
    ):
        if copy:
            groups.append({"kind": kind, "qr_url": image_cdn.asset_url(path[1:]) or path, **copy})
    return groups


def site(app, lang, host):
    """Shared display data. Do not consult account cookies here."""
    try:
        logos, credits = sponsors.site_assets(app.ZHIHU)
    except sqlite3.Error:
        logos, credits = None, sponsors.public_credits(None, "/")
    walls = []
    if logos is not None:
        for kind, meta in sponsors.KINDS.items():
            walls.append({
                "kind": kind, "id": meta["wall"], "heading": meta["heading"][lang != "zh"],
                "link": meta["link"][lang != "zh"], "url": sponsors.ORIGIN + sponsors.desk_link(kind, lang),
                "items": [item for item in logos if item["kind"] == kind],
            })
    disclosure = None
    if donations.enabled():
        labels = donations.TEXT[lang]
        disclosure = {key: labels[key] for key in (
            "title", "sub", "source", "cta", "usage_title", "usage", "tabs_label", "tabs", "sync",
            "search_placeholder", "search_label", "hidden_amount",
        )}
        disclosure["url"] = donations.AFDIAN_URL
        disclosure["note"] = re.sub(r"</?(?:b|code)>", "", labels["note"])
    domain = host.partition(":")[0].lower().rstrip(".")
    return {
        "lang": lang, "groups": _groups(lang), "walls": walls, "donations": disclosure,
        "credits": credits,
        "filing": "蜀ICP备2026010437号-3" if domain in {"goldbach.tech", "www.goldbach.tech"} else None,
        "proofmesh_url": community.PROOFMESH_JOIN_URL,
    }


def _card(app, slug, data, lang):
    return {"slug": slug, "title": data["title"][lang], "formula": data["formula"],
            "question": pages.problem_question(app, slug, data, lang), "preview": False}


def _twin_preview(lang):
    title, question, status, _, history, examples, chen, zhang, route, proposal = pages.TWIN_PRIMES_COPY[lang]
    return {"slug": pages.TWIN_PRIMES_SLUG, "title": title, "question": question, "preview": True,
            "formula": pages.TWIN_PRIMES_FORMULA, "status": status, "history": history, "examples": examples,
            "chen": chen, "zhang": zhang, "route": route, "proposal": proposal}


def problems(app, lang):
    # Keep directory loads independent of the (potentially large) board snapshots.
    hidden = pages.hidden_desks(app)
    items = [_card(app, key, data, lang)
             for key, data in {"goldbach": pages.GOLDBACH_PROFILE, **app.PROBLEMS}.items()
             if key not in hidden]
    if pages.twin_primes_demo(app) and pages.TWIN_PRIMES_SLUG not in hidden:
        preview = _twin_preview(lang)
        items.append({key: preview[key] for key in ("slug", "title", "formula", "question", "preview")})
    for item in items:
        if item["slug"] in PROJECTS:
            item["project"] = True
    return {"items": items}


def desk(app, slug, lang):
    if slug in pages.hidden_desks(app):
        return None
    if slug == pages.TWIN_PRIMES_SLUG and pages.twin_primes_demo(app):
        return _twin_preview(lang)
    data = pages.GOLDBACH_PROFILE if slug == "goldbach" else app.PROBLEMS.get(slug)
    if data is None or slug not in app.DESKS:
        return None
    result = _card(app, slug, data, lang)
    result.update(
        summary=data.get("summary", {}).get(lang, ""),
        background=data.get("background", {}).get(lang, ""),
        materials=[{"label": item[lang], "url": item["url"]} for item in data.get("materials", ())
                   if community_showcase.public_url(item.get("url"))],
        prompt=render_home_prompt(app.PUBLIC_SITE, slug, lang),
        routes=[],
    )
    if slug in PROJECTS:
        result["project"] = PROJECTS[slug]
    # The main desk already receives its track graph from /api/overview.
    if slug != "goldbach":
        for key, title, description, tasks, feeds in app.desk_routes(slug, lang):
            result["routes"].append({
                "id": key, "title": title, "description": description, "total": len(tasks),
                "refutations": pages.route_refutation_notes(app, slug, tasks, lang),
                "feeds": [{"id": target, "title": label} for target, label in feeds],
            })
    if slug == "quadratic-primes":
        result["baseline"] = {"exponent": pages.BASELINE["exponent"], "url": pages.BASELINE["source_url"]}
    return result


def showcase(app, lang, before):
    works, cursor = community_submissions.public_page(app.ZHIHU.db, before)
    return {
        "items": [{key: work[key] for key in ("title", "description", "purpose", "url", "author")}
                  for work in works if community_showcase.public_url(work["url"])],
        "next_cursor": cursor,
        "submit_url": app.PUBLIC_SITE + "auth/zhihu/community?lang=" + lang,
    }


def respond(handler, url):
    """Dispatch GET/HEAD only. Public JSON uses the normal ETag and gzip path."""
    app = handler.APP
    name = url.path.removeprefix("/api/frontend/")
    if name == "donations":
        return handler._get_api_donations(url, structured=True)
    params = parse_qs(url.query, keep_blank_values=True)
    allowed = {"lang"} | {"research-changes": {"end"}, "community": {"before"},
                           "my-proofs": {"handle", "page", "limit", "grade", "desk", "sort", "q"}}.get(name, set())
    lang = params.get("lang", ["zh"])[0]
    end = params.get("end", [None])[0]
    before = params.get("before", [None])[0]
    if (not set(params) <= allowed or any(len(values) != 1 for values in params.values())
            or lang not in {"zh", "en"} or (end is not None and not re.fullmatch(r"[0-9]{1,10}", end))
            or (before is not None and (not re.fullmatch(r"[1-9][0-9]{0,18}", before) or int(before) >= 2**63))):
        return handler.reply(400, b'{"error":"invalid_frontend_query"}')
    my_query: dict[str, object] = {}
    if name == "my-proofs":
        page_text = params.get("page", ["1"])[0]
        limit_text = params.get("limit", [str(my_proofs.DEFAULT_PAGE_SIZE)])[0]
        grade_filter = params.get("grade", ["all"])[0]
        desk_filter = params.get("desk", ["all"])[0]
        sort_filter = params.get("sort", ["recent"])[0]
        term = params.get("q", [""])[0]
        if (not re.fullmatch(r"[1-9][0-9]{0,5}", page_text)
                or not re.fullmatch(r"[1-9][0-9]{0,3}", limit_text)
                or int(limit_text) > my_proofs.MAX_PAGE_SIZE
                or grade_filter not in my_proofs.VALID_GRADES
                or not (desk_filter == "all" or (len(desk_filter) <= 60 and re.fullmatch(r"[a-z]+(?:-[a-z]+)*", desk_filter)))
                or sort_filter not in my_proofs.VALID_SORTS or len(term) > 200):
            return handler.reply(400, b'{"error":"invalid_frontend_query"}')
        my_query = {"page": int(page_text), "limit": int(limit_text), "grade": grade_filter,
                    "desk": desk_filter, "sort": sort_filter, "query": term}
    try:
        if name == "account":
            account = app.ZHIHU.account_data(handler.headers, lang)
            return handler.reply(200, json.dumps(account, ensure_ascii=False).encode(), cache="private, no-store", vary="Cookie")
        if name == "my-proofs":
            requested = params.get("handle", [""])[0].strip()
            if requested:
                if not my_proofs.HANDLE_RE.fullmatch(requested):
                    return handler.reply(400, b'{"error":"invalid_handle"}')
                payload = my_proofs.build(app, handle=requested, state="public", lang=lang, **my_query)
            else:
                state, handle = my_proofs.identity(getattr(app, "ZHIHU", None), handler.headers)
                payload = (my_proofs.build(app, handle=handle, state=state, lang=lang, **my_query) if handle
                           else my_proofs.empty_payload(
                               state, page=int(my_query["page"]), limit=int(my_query["limit"]),
                           ))
            return handler.reply(200, json.dumps(payload, ensure_ascii=False).encode(), cache="private, no-store", vary="Cookie")
        if name == "site":
            payload = site(app, lang, handler.headers.get("Host", ""))
        elif name == "problems":
            payload = problems(app, lang)
        elif match := re.fullmatch(r"desks/([a-z]+(?:-[a-z]+)*)", name):
            payload = desk(app, match[1], lang)
        elif name == "research-changes":
            payload = pages.research_changes(app, end)
        elif name == "papers":
            payload = library.public(app.ZHIHU.db)
        elif name == "community":
            payload = showcase(app, lang, int(before) if before else None)
        else:
            payload = None
    except (sqlite3.Error, OSError, ValueError):
        return handler.reply(503, b'{"error":"frontend_data_unavailable"}', cache="no-store")
    if payload is None:
        return handler.reply(404, b'{"error":"not_found"}', cache="no-store")
    return handler.public_json(payload, cache="public, no-cache", reuse_encoding=name == "site")
