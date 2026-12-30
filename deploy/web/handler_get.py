"""GET and HEAD route dispatcher mixin, factored by endpoint group."""

import gzip
import hashlib
import ipaddress
import json
import re
import sqlite3
import struct
import time
import traceback
from threading import Lock
from urllib.parse import parse_qs, urlencode, urlsplit

if __package__ and __package__.startswith("deploy."):
    from ..desk import WORKBENCH_WINDOW, model_catalog_payload
    from .. import donations, sponsors
    from ..zhihu_oauth import BASE as ZHIHU_PATH
else:
    from desk import WORKBENCH_WINDOW, model_catalog_payload
    import donations
    import sponsors
    from zhihu_oauth import BASE as ZHIHU_PATH

from . import community_showcase, core_postgres, frontend, pages, static_release
from .three_db_guard import connect_service
from .board import _matching_meta, accepts_gzip, desk_has_task, public_verdicts, verdict_summary
from .certificate import serve_certificate
from .community import QR_CODES, qr_asset
from .desk.workbench import online_counts
from .logging_util import emit_event
from .pages import (
    TWIN_PRIMES_SLUG,
    problem_join_txt,
    research_changes_page,
)
from .share import RANKINGS_PAGE_SIZE, SiteRankings

TASK_SUMMARY_FIELDS = frozenset({
    "id", "track", "role", "challenge_only", "takes_cuts", "cut_reason",
    "points", "reported_users", "active_claims", "pending_verifications",
    "readiness", "blocking_count", "statement_chars", "statement_preview",
    "hard_flag", "battle_rating",
})
TASK_CLI_UPGRADE = (
    "Install the latest wheel from https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest, run goldbach-cli doctor, then use goldbach-cli tasks --compact "
    "for smaller listings."
)
LEGACY_TASK_PAGE_MAX_BYTES = 256 * 1024
CLI_UPGRADE_URL = "https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest"
# Older urllib clients print only HTTPError, discarding the JSON and headers.
# Use a constant ASCII phrase. Other clients should read the structured body.
LEGACY_TASKS_STATUS = f"Gone - Upgrade goldbach-proofs-cli to the latest version at {CLI_UPGRADE_URL}"
LEGACY_API_TASKS_RETIRED_BODY = json.dumps(
    {
        "error": "endpoint_retired",
        "reason": "legacy_api_tasks_retired",
        "replacement": "/api/v1/tasks",
        "upgrade_url": CLI_UPGRADE_URL,
        "hint_zh": "旧选题接口已停用。请升级到最新版 goldbach-proofs-cli，运行 goldbach-cli auth 后重试。自写脚本请迁移到 /api/v1/tasks。",
        "hint": (
            "Legacy /api/tasks has been retired. Please upgrade goldbach-proofs-cli "
            f"({CLI_UPGRADE_URL}). Run goldbach-cli auth, then goldbach-cli tasks --compact, or use authenticated "
            "GET /api/v1/tasks?summary=1 (with Accept-Encoding: gzip and either "
            "Authorization: Bearer <token> or X-Goldbach-Auth contributor pass); "
            "fetch individual task details via GET /api/v1/tasks/{task_id}."
        ),
    },
    ensure_ascii=False,
    separators=(",", ":"),
).encode("utf-8")
_FAVICON_CACHE: dict[tuple[str, int], bytes] = {}
_HTML_TEMPLATE_CACHE: dict[tuple[str, int, int], str] = {}
_HTML_TEMPLATE_LOCK = Lock()
_HTML_TEMPLATE_MAX = 16


def _read_html_template(path):
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _HTML_TEMPLATE_LOCK:
        cached = _HTML_TEMPLATE_CACHE.get(key)
    if cached is not None:
        return cached
    text = path.read_text(encoding="utf-8")
    with _HTML_TEMPLATE_LOCK:
        if len(_HTML_TEMPLATE_CACHE) >= _HTML_TEMPLATE_MAX:
            _HTML_TEMPLATE_CACHE.clear()
        _HTML_TEMPLATE_CACHE[key] = text
    return text


def _build_png_ico(png_bytes: bytes) -> bytes:
    """Wrap a PNG image in a standard single-entry ICO container (RFC/Windows Vista+ PNG-in-ICO)."""
    w = h = 0
    if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        pw, ph = struct.unpack(">II", png_bytes[16:24])
        w = 0 if pw >= 256 else pw
        h = 0 if ph >= 256 else ph
    # ICONDIR (6 bytes) + ICONDIRENTRY (16 bytes) + PNG payload
    header = struct.pack("<HHHBBBBHHII", 0, 1, 1, w, h, 0, 0, 1, 32, len(png_bytes), 22)
    return header + png_bytes


def json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _encoded_board(meta, path, lang, payload, compress):
    """One encoding per public snapshot and response shape. Never key on caller-supplied hashes."""
    if path == "/api/overview":
        shape = (path, lang, "tracks" in payload, compress)
        # Time-limited claims and the atlas can change without replacing the board.
        version = (payload["available"], payload.get("atlas"), payload.get("atlas_origin"), payload.get("atlas_delta"))
        level = 3
    else:
        shape = (path, "manifest" in payload, compress)
        # The live generated flags are checked by catalogue_status before this lookup.
        version = payload["manifest_sha256"]
        level = 9
    slots = meta.setdefault("response_encodings", {})
    slot = slots.setdefault(shape, {})
    entry = slot.get("entry")
    if entry is None or entry[0] != version:
        with slot.setdefault("lock", Lock()):
            entry = slot.get("entry")
            if entry is None or entry[0] != version:
                body = json_bytes(payload)
                if compress:
                    body = gzip.compress(body, compresslevel=level, mtime=0)
                etag = '"' + hashlib.sha256(body).hexdigest() + '"'
                entry = slot["entry"] = (version, (body, etag))
    return entry[1]


def disclosure(app, lang, prefix=""):
    """Community donation disclosure: one shared section under every desk's public leaderboard."""
    return donations.board(app.ZHIHU.db, lang, prefix=prefix)


def render_homepage(app, slug, lang, headers):
    page = _read_html_template(app.ROOT / f"{lang}.html")
    if slug != "goldbach":
        page = app.problem_page(page, slug, lang)
    else:
        page = app.goldbach_roadmap_page(page, lang)
    prefix = "" if slug == "goldbach" else "../../"
    if prefix:
        page = page.replace('href="community/?', f'href="{prefix}community/?', 1)
    page = page.replace("<!-- account -->", app.ZHIHU.account_link(headers, lang), 1)
    page = page.replace("<!-- presence strip -->", app.presence_widget(lang, prefix, variant="inline"), 1)
    page = page.replace("<!-- hero community -->", app.hero_community_card(lang, prefix), 1)
    colophon, footer, supporting = sponsors.public_page_sections(
        app.ZHIHU.db, lang, prefix, goldbach=(slug == "goldbach"),
    )
    page = page.replace("<!-- hero colophon -->", colophon, 1)
    page = page.replace(
        "<!-- hero origin -->",
        sponsors.hero_origin_note(lang, goldbach=(slug == "goldbach")),
        1,
    )
    page = page.replace("<!-- footer credit -->", footer, 1)
    host = headers.get("Host", "").partition(":")[0].lower().rstrip(".")
    icp_filing = (
        '<div class="footer-filing"><a href="https://beian.miit.gov.cn/">'
        "蜀ICP备2026010437号-3</a></div>"
        if host in {"goldbach.tech", "www.goldbach.tech"}
        else ""
    )
    page = page.replace("<!-- icp filing -->", icp_filing, 1)
    if "<!-- site dock -->" in page:
        page = page.replace("<!-- site dock -->", app.site_dock(lang, prefix, inline=True), 1)
    else:
        page = page.replace("</main>", "</main>" + app.site_dock(lang, prefix), 1)
    if "<!-- sponsor wall -->" in page:
        page = page.replace("<!-- sponsor wall -->", supporting, 1)
    else:
        page = page.replace("</main>", supporting + "</main>", 1)
    try:
        disclosed = disclosure(app, lang, prefix)
    except sqlite3.Error:
        disclosed = ""
    if disclosed and donations.STYLE:
        page = page.replace("</head>", f"<style>{donations.STYLE}</style></head>", 1)
    page = page.replace("<!-- community donations -->", disclosed, 1)
    page = app.version_assets(page, prefix, host)
    return page


class GetRoutesMixin:
    APP = None

    def _is_frontend_gate_request(self):
        """Return True for trusted loopback Nginx auth_request checks that discard the HTML body."""
        if (self.headers.get("X-Goldbach-Frontend-Gate") or "").strip() != "1":
            return False
        client = getattr(self, "client_address", None)
        if not client:
            return False
        try:
            peer = ipaddress.ip_address(client[0])
        except (TypeError, ValueError):
            return False
        peer = getattr(peer, "ipv4_mapped", None) or peer
        return peer.is_loopback

    def _send_reply_status(self, status, reason_phrase=None):
        if reason_phrase is None:
            return self.send_response(status)
        if not reason_phrase.isascii() or not reason_phrase.isprintable():
            raise ValueError("Expected a printable ASCII HTTP reason phrase")
        return self.send_response(status, reason_phrase)

    def public_json(self, payload, cache="public, max-age=10", *, catalogue=False, reuse_encoding=False):
        """Serialize once for live traffic, read-only previews and handoff captures."""
        return self.public_json_body(json_bytes(payload), cache=cache,
                                     catalogue=catalogue, reuse_encoding=reuse_encoding)

    def _get_admin_page(self):
        app = self.APP
        asset = app.ROOT / "admin" / "index.html"
        if not asset.is_file():
            return self.reply(404, b"{}")
        page = asset.read_text(encoding="utf-8")
        for path in app.ADMIN_ASSETS:
            version = app.ASSET_VERSIONS.get(path[1:])
            if version:
                page = page.replace(f'"{path}"', f'"{path}?v={version}"')
        return self.reply(200, page.encode(), "text/html", cache="no-store")

    def _get_workbench_online(self):
        app = self.APP
        try:
            if not app.ZHIHU.is_site_admin(self.headers):
                return self.reply(403, b'{"error":"admin_required"}')
            now = int(time.time())
            instances, handles = online_counts(app.DESKS, now)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"workbench_unavailable"}')
        return self.reply(
            200,
            json.dumps({
                "observed_at": now,
                "window_seconds": WORKBENCH_WINDOW,
                "online_instances": instances,
                "online_handles": handles,
            }).encode(),
        )

    def _get_sponsor_logo(self, logo_id, revision=None):
        app = self.APP
        try:
            record = sponsors.public_logo_record(app.ZHIHU.db, logo_id, revision)
        except sqlite3.Error:
            return self.reply(503, b"{}")
        if not record:
            return self.reply(404, b"{}")
        image, name = record
        wants_webp = "image/webp" in self.headers.get("Accept", "").lower()
        body, mime = sponsors.render_public_logo(image, webp=wants_webp, hd=(name == "知乎科学"))
        return self.public_conditional(body, mime, cache="public, max-age=604800", vary="Accept")

    def _get_problems_directory(self, url):
        app = self.APP
        lang = self.language(url)
        if self._is_frontend_gate_request():
            return self.reply(200, b"", "text/html", lang)
        try:
            wall_html = sponsors.wall(app.ZHIHU.db, lang, "../")
        except sqlite3.Error:
            wall_html = ""
        try:
            directory = app.directory_page(lang).replace("</main>", "</main>" + wall_html, 1)
        except sqlite3.Error:
            # Never return a directory without the visibility filter.
            return self.reply(503, b"{}", cache="no-store")
        directory = directory.replace("<!-- account -->", app.ZHIHU.account_link(self.headers, lang), 1)
        directory = app.version_assets(directory, "../")
        return self.reply(200, directory.encode(), "text/html", lang)

    def _get_desk_task_module(self, desk, slug, url):
        app = self.APP
        module = parse_qs(url.query).get("module", [""])[0]
        if not re.fullmatch(r"Conjectures\.Cuts\.(?:Cut|Refute|Task)[0-9a-f]{24}", module):
            return self.reply(400, b"{}")
        for scope in (app.DESKS.values() if slug == "goldbach" else (desk,)):
            receipt = scope.resolve_module(module)
            if receipt:
                return self.reply(200, json.dumps(receipt).encode())
        return self.reply(404, b"{}")

    def _get_research_changes(self, url):
        app = self.APP
        lang = "zh" if self.language(url) == "zh" else "en"
        if self._is_frontend_gate_request():
            raw_end = parse_qs(url.query).get("end", [None])[0]
            if raw_end is not None and not re.fullmatch(r"[0-9]{1,10}", raw_end):
                return self.reply(400, b'{"error":"invalid page"}')
            return self.reply(200, b"", "text/html")
        page = research_changes_page(app, url.query, lang)
        if page is None:
            return self.reply(400, b'{"error":"invalid page"}')
        return self.reply(200, app.version_assets(page).encode(), "text/html")

    def _get_api_tasks(self, desk, url):
        return self.reply(
            410, LEGACY_API_TASKS_RETIRED_BODY, cache="public, max-age=3600",
            reason_phrase=LEGACY_TASKS_STATUS,
        )

    def _get_api_task(self, desk, slug, url):
        app = self.APP
        query = parse_qs(url.query, keep_blank_values=True)
        key = query.get("lemma", [])
        if set(query) != {"lemma"} or len(key) != 1 or not re.fullmatch(r"L-[A-Za-z0-9_.-]{1,160}", key[0]):
            return self.reply(400, b'{"error":"invalid lemma"}')
        cache = app.BOARD_CACHE
        detail_slots = cache.detail_slots
        try:
            if not desk_has_task(cache, desk, key[0]):
                return self.reply(404, b'{"error":"task not found"}')
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", desk=slug, detail=f"task_exists: {error}")
            return self.reply(503, b'{"error":"task unavailable"}')
        if not detail_slots.acquire(blocking=False):
            return self.reply(429, b'{"error":"detail_busy"}', retry_after=5)
        try:
            detail = app.task_detail_cached(desk, key[0])
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", desk=slug, detail=f"task_detail: {error}")
            return self.reply(503, b'{"error":"task unavailable"}')
        finally:
            detail_slots.release()
        if detail is None:
            return self.reply(404, b'{"error":"task not found"}')
        return self.public_json(detail)

    def _get_api_task_search(self, desk, url):
        app = self.APP
        query = parse_qs(url.query, keep_blank_values=True)
        term, lang, scope = (query.get(key, []) for key in ("q", "lang", "scope"))
        if (
            set(query) != {"q", "lang", "scope"}
            or len(term) != 1
            or not 1 <= len(term[0].strip()) <= 500
            or len(lang) != 1
            or lang[0] not in {"zh", "en"}
            or len(scope) != 1
            or scope[0] not in {"all", "brief"}
        ):
            return self.reply(400, b'{"error":"invalid search"}')
        try:
            matches = app.search_task_details(desk, term[0].strip().lower(), lang[0], scope[0])
        except sqlite3.Error:
            return self.reply(503, b'{"error":"search unavailable"}')
        return self.public_json(matches)

    def _get_api_record_manifest(self, desk, url):
        query = parse_qs(url.query, keep_blank_values=True)
        run, attempt = (query.get(key, []) for key in ("run", "attempt"))
        if (
            set(query) != {"run", "attempt"}
            or len(run) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,17}", run[0])
            or len(attempt) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,8}", attempt[0])
        ):
            return self.reply(400, b'{"error":"invalid record"}')
        try:
            with desk.transaction() as conn:
                key = int(run[0]), int(attempt[0])
                if hasattr(conn, "public_verdict_manifest"):
                    row = conn.public_verdict_manifest(*key)
                else:
                    row = conn.execute(
                        "SELECT json_extract(CAST(body AS TEXT), '$.manifest') FROM verdicts WHERE run_id=? AND attempt=?",
                        key,
                    ).fetchone()
        except sqlite3.Error:
            return self.reply(503, b'{"error":"record unavailable"}')
        if row is None or row[0] is None:
            return self.reply(404, b'{"error":"manifest not found"}')
        return self.public_json({"manifest": json.loads(row[0])}, cache="public, max-age=300")

    def _certificate_request(self, desk, slug, url):
        cache = "private, no-store"
        try:
            query = parse_qs(url.query, keep_blank_values=True, max_num_fields=4)
        except ValueError:
            return self.reply(400, b'{"error":"invalid certificate query"}', cache=cache)
        run, attempt = (query.get(key, []) for key in ("run", "attempt"))
        if (
            not set(query) <= {"run", "attempt", "lang", "download"}
            or len(run) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", run[0])
            or len(attempt) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", attempt[0])
            or query.get("lang", ["en"]) not in (["en"], ["zh"])
            or query.get("download", ["1"]) not in (["1"], ["pdf"])
        ):
            return self.reply(400, b'{"error":"invalid certificate query"}', cache=cache)
        try:
            with desk.transaction() as conn:
                record = desk.certificate_record(conn, int(run[0]), int(attempt[0]))
        except sqlite3.Error:
            return self.reply(503, b'{"error":"certificate unavailable"}', cache=cache)
        if record is None:
            return self.reply(404, b'{"error":"certificate not found"}', cache=cache)
        jobs = getattr(self.APP, 'CERTIFICATE_JOBS', None)
        if jobs is None:
            record['copy_status'] = 'unconfigured'
        else:
            try:
                record['copy_status'], record['draft'] = jobs.lookup(record['copy_key'])
            except sqlite3.Error:
                return self.reply(503, b'{"error":"certificate unavailable"}', cache=cache)
        return serve_certificate(self, desk, slug, url, record)

    def _get_api_records(self, desk, url):
        query = parse_qs(url.query, keep_blank_values=True)
        view = query.pop("view", None)
        if view is not None and view != ["summary"]:
            return self.reply(400, b'{"error":"invalid records view"}')
        projection = verdict_summary(manifest=True) if view else "body"
        before = query.get("before", [])
        page_param = query.get("page", [])
        limit_param = query.get("limit", [])
        if query:
            keys = set(query)
            if keys == {"before"}:
                if len(before) != 1 or not re.fullmatch(r"[0-9]{1,18}-[0-9]{1,18}", before[0]):
                    return self.reply(400, b'{"error":"invalid cursor"}')
            elif keys <= {"page", "limit"}:
                if (
                    (page_param and (len(page_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", page_param[0])))
                    or (limit_param and (len(limit_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])))
                ):
                    return self.reply(400, b'{"error":"invalid page"}')
            else:
                return self.reply(400, b'{"error":"invalid cursor"}')
        use_page = bool(page_param or limit_param)
        limit = int(limit_param[0]) if limit_param else 12
        if use_page and not 1 <= limit <= 24:
            return self.reply(400, b'{"error":"invalid page"}')
        page_num = int(page_param[0]) if page_param else 1
        cursor = tuple(map(int, before[0].split("-"))) if before else ()
        try:
            app = getattr(self, "APP", None)
            cache = getattr(app, "BOARD_CACHE", None) if app is not None else None
            with desk.transaction() as conn:
                rows = []
                total = 0
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verdicts'").fetchone():
                    hidden = conn.hidden_task_ids() if hasattr(conn, "hidden_task_ids") else ()
                    source, params = public_verdicts(conn, hidden=hidden)
                    total_cached = None
                    cache_key = None
                    if cache is not None and isinstance(getattr(cache, "verdict_gen", None), dict):
                        vgen = cache.verdict_gen.get(desk, 0)
                        cache_key = (desk, vgen, hidden)
                        totals_map = getattr(cache, "_records_total_cache", None)
                        if isinstance(totals_map, dict):
                            entry = totals_map.get(cache_key)
                            if entry is not None and entry[0] > time.monotonic():
                                total_cached = entry[1]
                    if total_cached is not None:
                        total = total_cached
                    else:
                        total = conn.execute(f"SELECT COUNT(*) FROM {source}", params).fetchone()[0]
                        if cache_key is not None:
                            refresh_lock = getattr(cache, "refresh_lock", None)
                            if refresh_lock is not None:
                                with refresh_lock:
                                    totals_map = getattr(cache, "_records_total_cache", None)
                                    if not isinstance(totals_map, dict):
                                        totals_map = {}
                                        cache._records_total_cache = totals_map
                                    elif len(totals_map) >= 128:
                                        totals_map.clear()
                                    totals_map[cache_key] = (time.monotonic() + 15.0, total)
                    if use_page:
                        total_pages = max(1, (total + limit - 1) // limit)
                        page_num = min(page_num, total_pages)
                        offset = (page_num - 1) * limit
                        rows = conn.execute(
                            f"SELECT run_id, attempt, {projection} FROM {source} "
                            "ORDER BY run_id DESC, attempt DESC LIMIT ? OFFSET ?",
                            (*params, limit + 1, offset),
                        ).fetchall()
                    else:
                        where = "WHERE (run_id, attempt) < (?, ?)" if cursor else ""
                        rows = conn.execute(
                            f"SELECT run_id, attempt, {projection} FROM {source} {where} "
                            "ORDER BY run_id DESC, attempt DESC LIMIT 13",
                            (*params, *cursor),
                        ).fetchall()
                results = [json.loads(row[2]) for row in rows[:limit]]
                desk.annotate_verdicts(results, conn)
                if hasattr(desk, "certificate_eligible_keys"):
                    eligible = desk.certificate_eligible_keys(
                        conn,
                        [(row[0], row[1], result) for result, row in zip(results, rows)],
                    )
                    for result, (run, attempt, _) in zip(results, rows):
                        result["certificate"] = (run, attempt) in eligible
                else:
                    for result, (run, attempt, _) in zip(results, rows):
                        result["certificate"] = (
                            result.get("verdict") == "ACCEPTED"
                            and result.get("kind", "prove") == "prove"
                            and desk.certificate_record(conn, run, attempt) is not None
                        )
            following = f"{rows[limit - 1][0]}-{rows[limit - 1][1]}" if len(rows) > limit else None
            payload = {"results": results, "next": following, "total": total}
            if use_page:
                total_pages = max(1, (total + limit - 1) // limit)
                payload.update({"page": min(page_num, total_pages), "limit": limit, "pages": total_pages})
            if hasattr(self, "public_json"):
                return self.public_json(payload, cache="public, max-age=10")
            body = json.dumps(payload, ensure_ascii=False).encode()
            if accepts_gzip(self.headers.get("Accept-Encoding", "")):
                return self.reply(200, gzip.compress(body, compresslevel=3), encoding="gzip")
            return self.reply(200, body)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"records unavailable"}')

    def _get_api_models(self, desk, url):
        app = self.APP
        query = parse_qs(url.query, keep_blank_values=True)
        if not set(query) <= {"q", "provider", "offset", "limit"}:
            return self.reply(400, b'{"error":"invalid models query"}')
        q_param = query.get("q", [""])
        provider_param = query.get("provider", [""])
        offset_param = query.get("offset", ["0"])
        limit_param = query.get("limit", ["30"])
        if (
            len(q_param) != 1
            or len(q_param[0]) > 96
            or len(provider_param) != 1
            or len(provider_param[0]) > 64
            or len(offset_param) != 1
            or not re.fullmatch(r"[0-9]{1,5}", offset_param[0])
            or len(limit_param) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])
        ):
            return self.reply(400, b'{"error":"invalid models query"}')
        limit = int(limit_param[0])
        if not 1 <= limit <= 100:
            return self.reply(400, b'{"error":"invalid models query"}')
        try:
            _, agent_rankings = app.rankings_snapshot(desk)
            observed = agent_rankings.get("models", [])
        except sqlite3.Error:
            observed = ()
        payload = model_catalog_payload(
            observed,
            query=q_param[0],
            provider=provider_param[0],
            offset=int(offset_param[0]),
            limit=limit,
        )
        return self.public_json(payload, cache="public, max-age=60")

    def _get_api_rankings(self, desk, url):
        app = self.APP
        query = parse_qs(url.query, keep_blank_values=True)
        scope = query.get("scope", ["desk"])
        if scope not in (["desk"], ["site"]) or not set(query) <= {"mode", "offset", "limit", "scope"}:
            return self.reply(400, b'{"error":"invalid rankings query"}')
        mode_param = query.get("mode", ["all_time"])
        offset_param = query.get("offset", ["0"])
        limit_param = query.get("limit", [str(RANKINGS_PAGE_SIZE)])
        if (
            len(mode_param) != 1
            or mode_param[0] not in {"all_time", "hour", "providers", "models", "harnesses"}
            or len(offset_param) != 1
            or not re.fullmatch(r"[0-9]{1,5}", offset_param[0])
            or len(limit_param) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])
        ):
            return self.reply(400, b'{"error":"invalid rankings query"}')
        limit = int(limit_param[0])
        if not 1 <= limit <= 50:
            return self.reply(400, b'{"error":"invalid rankings query"}')
        try:
            cache = app.BOARD_CACHE
            if scope == ["site"]:
                if desk.three_db_lifecycle is None:
                    return self.reply(503, b'{"error":"site rankings unavailable"}')
                with cache.refresh_lock:
                    if not hasattr(cache, "site_rankings"):
                        cache.site_rankings = SiteRankings(desk)
                    desk = cache.site_rankings
            try:
                payload = app.rankings_page(desk, mode_param[0], int(offset_param[0]), limit, cache=cache)
            except TypeError:
                payload = app.rankings_page(desk, mode_param[0], int(offset_param[0]), limit)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"rankings unavailable"}')
        return self.public_json(payload, cache="public, max-age=10")

    def _get_api_donations(self, url, *, structured=False):
        """One page of the donation board, so the home page never ships the full ledger."""
        app = self.APP
        params = parse_qs(url.query, keep_blank_values=True)
        if not set(params) <= {"tab", "page", "q", "lang"} or any(len(values) != 1 for values in params.values()):
            return self.reply(400, b'{"error":"invalid donations query"}')
        tab = params.get("tab", ["today"])[0]
        lang = params.get("lang", ["zh"])[0]
        page = params.get("page", ["1"])[0]
        query = params.get("q", [""])[0]
        if (tab not in donations.TEXT["zh"]["tabs"] or lang not in {"zh", "en"}
                or not re.fullmatch(r"[1-9][0-9]{0,2}", page) or len(query) > 40):
            return self.reply(400, b'{"error":"invalid donations query"}')
        if not donations.enabled():
            return self.reply(404, b'{"error":"donations disabled"}')
        try:
            payload = donations.panel(app.ZHIHU.db, lang, tab, int(page), query, structured=structured)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"donations unavailable"}')
        return self.public_json(payload, cache="public, max-age=20")

    def _get_api_share_card(self, desk, url):
        app = self.APP
        params = parse_qs(url.query, keep_blank_values=True)
        if not set(params) <= {"lang"} or any(len(values) != 1 or values[0] not in {"zh", "en"} for values in params.values()):
            return self.reply(400, b'{"error":"invalid share query"}')
        lang = params.get("lang", ["zh"])[0]
        try:
            state, identity = app.ZHIHU.share_identity(self.headers)
            if state != "ready":
                status = {"login": 401, "link": 403, "canonical": 403, "unavailable": 503}[state]
                return self.reply(
                    status,
                    json.dumps({"state": state, "next": f"{ZHIHU_PATH}?lang={lang}&next=card"}).encode(),
                )
            payload = app.share_card_payload(desk, identity, lang)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"share unavailable"}')
        return self.reply(200, json.dumps(payload, ensure_ascii=False).encode())

    def _get_atlas(self, url):
        match = re.fullmatch(r"sha256=([0-9a-f]{64})", url.query)
        if not match:
            return self.reply(400, b'{"error":"invalid atlas query"}', cache="no-store")
        publisher = getattr(self.APP, "_ATLAS_PUBLISHER", None)
        digest = match[1]
        body = publisher.file(digest, delta=url.path == "/api/atlas-delta") if publisher is not None else None
        if body is None:
            return self.reply(404, b'{}', cache="no-store")
        # Validate current visibility even on an ETag hit. The file is gzip data,
        # not a content-encoded response; the browser checks the compressed bytes.
        return self.public_conditional(body, "application/octet-stream", etag='"' + digest + '"',
                                       cache="public, no-cache, no-transform")

    def _get_api_board(self, desk, path, url):
        app = self.APP
        params = parse_qs(url.query, keep_blank_values=True)
        allowed = {"route", "panel", "program", "state", "rarity", "q", "lang", "page", "limit", "focus"} if path == "/api/task-page" else set()
        if path == "/api/catalogue-status":
            allowed = {"view", "known_manifest"}
        if path == "/api/overview":
            allowed = {"lang", "known_tracks"}
        if not set(params) <= allowed or any(len(v) != 1 or len(v[0]) > 500 for v in params.values()):
            return self.reply(400, b'{"error":"invalid board query"}')
        query = {key: values[0] for key, values in params.items()}
        if path == "/api/catalogue-status" and query and (
            query.get("view") != "compact"
            or ("known_manifest" in query and not re.fullmatch(r"[0-9a-f]{64}", query["known_manifest"]))
        ):
            return self.reply(400, b'{"error":"invalid catalogue query"}')
        if (
            query.get("lang", "en") not in {"en", "zh"}
            or query.get("state", "all") not in {"all", "open", "target", "proved", "progress", "available", "chain"}
            or query.get("rarity", "all").lower() not in {"all", "ur", "ssr", "sr", "r", "n"}
            or not re.fullmatch(r"[1-9][0-9]{0,5}", query.get("page", "1"))
            or not re.fullmatch(r"[1-9][0-9]?", query.get("limit", "24"))
            or int(query.get("limit", "24")) > 48
        ):
            return self.reply(400, b'{"error":"invalid board query"}')
        try:
            data = app.board_snapshot(desk)
            if path == "/api/overview":
                payload = app.board_overview(desk, data, query.get("lang"), query.get("known_tracks"))
            elif path == "/api/task-page":
                payload = app.task_page(desk, data, query)
            else:
                payload = app.catalogue_status(desk, data, query)
        except sqlite3.Error:
            return self.reply(503, b'{"error":"board unavailable"}')
        except Exception as error:
            # Never let the logging path mask the original failure: the 500 must always be sent.
            try:
                emit_event(
                    "board_internal_error",
                    level="ERROR",
                    desk=getattr(desk, "slug", None),
                    path=path,
                    detail=repr(error),
                    traceback=traceback.format_exc(),
                )
                self.log_error("Board snapshot failed for %s: %r", path, error)
            except Exception:
                pass
            return self.reply(500, b'{"error":"board_internal_error"}')
        # Keep response writes outside the snapshot error handling. A peer
        # disconnect must not trigger a second response or a board alert.
        if (desk is getattr(app, "DESK", None)
                and (path == "/api/overview" or path == "/api/catalogue-status" and query.get("view") == "compact")):
            meta = _matching_meta(getattr(app, "BOARD_CACHE", None), desk, data)
            if meta:
                compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
                body, etag = _encoded_board(meta, path, query.get("lang"), payload, compress)
                return self.public_conditional(body, encoding="gzip" if compress else None,
                                               cache="public, no-cache", etag=etag, vary=True)
        if path == "/api/catalogue-status":
            return self.public_json(payload, catalogue=True)
        return self.public_json(payload)

    def render_asset(self, body, content_type):
        """Apply site-specific changes before compression and ETag validation."""
        return body

    def _get_asset(self, slug, path, url):
        app = self.APP
        if path in QR_CODES:
            content = qr_asset(path)
        elif path in {"/join.txt", "/join-zh.txt"}:
            content = problem_join_txt(app, slug, path)
        else:
            asset = app.ROOT / path[1:]
            if not asset.is_file():
                return self.reply(404, b"{}")
            content = asset.read_bytes()
        mime = app.ASSETS[path]
        content = self.render_asset(content, mime)
        static = mime != "text/plain"
        compressible = static and mime in {"text/css", "text/javascript", "image/svg+xml"}
        encoding = None
        if compressible and accepts_gzip(self.headers.get("Accept-Encoding", "")):
            content, encoding = app.compressed_asset(content), "gzip"
        version = app.ASSET_VERSIONS.get(path[1:], "")
        query_v = parse_qs(url.query).get("v", [""])[0]
        if static and version and query_v == version:
            cache = "public, max-age=604800"
        elif static:
            cache = "public, max-age=300"
        else:
            cache = "public, max-age=60"
        return self.public_conditional(content, mime, encoding=encoding, cache=cache, vary=compressible)

    def _get_home_or_problem_page(self, slug, url):
        lang = self.language(url)
        if self._is_frontend_gate_request():
            return self.reply(200, b"", "text/html", lang)
        page = render_homepage(self.APP, slug, lang, self.headers)
        self.reply(200, page.encode(), "text/html", lang)

    def proofmesh_credit_status_get(self):
        """Read-back of posted ProofMesh distribution batches (polling revocation channel)."""
        from contextlib import closing

        if __package__ and __package__.startswith("deploy."):
            from .. import proofmesh_receiver as receiver
        else:
            import proofmesh_receiver as receiver

        app = self.APP
        rate_limiter = getattr(app, "RATE_LIMITER", None)
        if rate_limiter is not None:
            decision = rate_limiter.check_bucket("proofmesh_internal", self.client_ip())
            if not decision.allowed:
                return self.reply_rate_limited(decision)

        query = parse_qs(urlsplit(self.path).query)
        desk = (query.get("desk") or [""])[0]
        submission_id = (query.get("submission_id") or [""])[0]
        if not desk or not submission_id:
            return self.reply(400, b'{"error":"params incomplete"}')
        try:
            signer_uid = int(self.headers.get("X-PM-Uid", ""))
        except ValueError:
            return self.reply(401, b'{"error":"bad_signer"}')
        if signer_uid <= 0:
            return self.reply(401, b'{"error":"bad_signer"}')
        unix_time = self.headers.get("X-PM-Time", "")
        signature = self.headers.get("X-PM-Signature", "")
        if not receiver.signature_headers_valid(unix_time, signature):
            return self.reply(401, b'{"error":"bad_signature"}')
        db_path = getattr(self.APP, "ADMIN_DB_PATH", None) or getattr(self.APP, "DB", None)
        if db_path is None:
            return self.reply(503, b'{"error":"storage_unavailable"}')
        with closing(connect_service(db_path, timeout=30, read_only=True, pooled_read=True)) as db:
            db.row_factory = sqlite3.Row
            return self._proofmesh_credit_status(db, receiver, desk, submission_id, signer_uid, unix_time, signature)

    def _proofmesh_credit_status(self, db, receiver, desk, submission_id, signer_uid, unix_time, signature):
        try:
            secret = receiver.lookup_signing_secret(db, signer_uid)
            # Bind the requested selectors to the signature: the signed target
            # includes the canonical query so a signature for one batch cannot
            # read another (review X5).
            signed_target = "/api/internal/proofmesh/credit-status?" + urlencode(
                [("desk", desk), ("submission_id", submission_id)]
            )
            if secret is None or not receiver.verify_signature(
                secret, "GET", signed_target, unix_time, b"", signature
            ):
                return self.reply(401, b'{"error":"bad_signature"}')
            try:
                status = receiver.credit_status(
                    db,
                    {"desk": desk, "submission_id": submission_id},
                    signer_uid=signer_uid,
                )
            except receiver.BatchForbidden:
                return self.reply(403, b'{"error":"forbidden"}')
            return self.reply(200, json.dumps(status).encode("utf-8"))
        finally:
            pass

    def do_GET(self):
        app = self.APP
        url = urlsplit(self.path)
        if url.path == "/media-license":
            self.send_response(301)
            self.send_header("Location", "/media-license/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path.startswith("/media-license/"):
            name = url.path.removeprefix("/media-license/") or "index.html"
            mime = {
                "index.html": "text/html; charset=utf-8",
                "images/Goldbach-Research-home-en-2026-12.png": "image/png",
                "images/Goldbach-Research-home-zh-2026-12.png": "image/png",
                "images/Goldbach-Research-map-en-2026-12.png": "image/png",
                "images/Goldbach-Research-map-zh-2026-12.png": "image/png",
                "images/Goldbach-Research-pelican-2026-11.svg": "image/svg+xml",
                "images/OurGoldbachProofs-logo-2026-12.svg": "image/svg+xml",
            }.get(name)
            if not mime:
                return self.reply(404, b"{}")
            data = (app.ROOT / "media-license" / name).read_bytes()
            return self.public_conditional(data, mime, cache="public, max-age=300")
        from . import research_index
        if research_index.ROUTE.fullmatch(url.path):
            return research_index.respond(self, url.path)
        if url.path in {"/admin", "/admin/"}:
            return self._get_admin_page()
        if url.path.startswith("/admin/"):
            if url.path in app.ADMIN_ASSETS:
                return self._get_asset(None, url.path, url)
            return self.reply(404, b"{}")
        if url.path.startswith("/api/v1/") or url.path in ("/downloads/gb.py", "/downloads/goldbach-cli/gb.py"):
            return app.CONTROL_PLANE.handle_request(self, "GET")
        if url.path.startswith("/api/frontend/"):
            return frontend.respond(self, url)
        if url.path in ("/api/atlas", "/api/atlas-delta"):
            return self._get_atlas(url)
        if url.path == "/internal/workbench/online":
            return self._get_workbench_online()
        if url.path == "/api/internal/proofmesh/credit-status":
            return self.proofmesh_credit_status_get()
        if url.path == "/api/metrics":
            snapshot = app.METRICS.snapshot(cache_stats=app.BOARD_CACHE.cache_stats())
            gateway_stats = getattr(getattr(self, "server", None), "gateway_stats", None)
            if gateway_stats is not None:
                snapshot["gateway"] = gateway_stats()
            pool = core_postgres.pool_stats()
            if pool is not None:
                snapshot["db"]["postgres_pool"] = pool
            snapshot['analytics_v2'] = app.ANALYTICS.status()
            rate_limiter = getattr(app, "RATE_LIMITER", None)
            if rate_limiter is not None:
                snapshot["rate_limit"] = rate_limiter.snapshot()
            return self.reply(200, json.dumps(snapshot).encode())
        if url.path == "/api/presence":
            return self.reply_presence()
        if url.path == "/api/track":
            return self.reply_link_clicks()
        logo = re.fullmatch(r"/sponsors/logo/([1-9][0-9]{0,15})(?:-([0-9]{1,16}))?\.png", url.path)
        if logo:
            return self._get_sponsor_logo(logo[1], logo[2])
        if url.path == ZHIHU_PATH or url.path.startswith(ZHIHU_PATH + "/"):
            return self.zhihu_request(url.path, url.query)
        twin_primes_path = f"/problems/{TWIN_PRIMES_SLUG}"
        demo = pages.twin_primes_demo(app)
        if (url.path in {"/community", "/problems", "/ratings"} or (demo and url.path == twin_primes_path)
                or url.path.removeprefix("/problems/") in app.PROBLEMS):
            self.send_response(308)
            suffix = "?" + url.query if url.query else ""
            self.send_header("Location", url.path.rsplit("/", 1)[-1] + "/" + suffix)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path == "/community/":
            lang = self.language(url)
            if self._is_frontend_gate_request():
                return self.reply(200, b"", "text/html", lang)
            page = community_showcase.render(app, lang, self.headers.get("Host", ""))
            return self.reply(200, page.encode(), "text/html", lang)
        if url.path == "/ratings/":
            lang = self.language(url)
            if self._is_frontend_gate_request():
                return self.reply(200, b"", "text/html", lang)
            title = "题目评价看板 · 哥德巴赫研究台" if lang == "zh" else "Task Ratings Board · Goldbach"
            hint = (
                "点击下方链接打开独立前端题目评价看板，或直接调用 /api/v1/task-ratings/board。"
                if lang == "zh"
                else "Open the Task Ratings Board below or query /api/v1/task-ratings/board."
            )
            cta = "打开题目评价看板" if lang == "zh" else "Open Task Ratings Board"
            page = (
                f'<!doctype html><html lang="{"zh-CN" if lang == "zh" else "en"}"><head>'
                f'<meta charset="utf-8"><title>{title}</title></head>'
                f'<body><main><h1>{title}</h1><p>{hint}</p>'
                f'<p><a href="/?view=ratings&lang={lang}">{cta}</a> · '
                f'<a href="/?lang={lang}">{"返回首页" if lang == "zh" else "Home"}</a></p>'
                f"</main></body></html>"
            )
            return self.reply(200, page.encode(), "text/html", lang)
        if url.path == "/problems/":
            return self._get_problems_directory(url)
        if demo and url.path == twin_primes_path + "/":
            lang = self.language(url)
            if self._is_frontend_gate_request():
                return self.reply(200, b"", "text/html", lang)
            return self.reply(200, app.version_assets(app.twin_primes_page(lang), "../../").encode(), "text/html", lang)
        desk, path, slug = self.scope(url.path)
        if desk is None:
            return self.reply(404, b"{}")
        if path == "/api/desk/task":
            return self._get_desk_task_module(desk, slug, url)
        if path == "/health":
            status, frontend_health = static_release.health(app.SITE_REVISION)
            cp = getattr(app, "CONTROL_PLANE", None)
            extra_ci = (
                {
                    "ci_dispatch_mode": cp.dispatch_mode(),
                    "ci_v4_configured": cp.ci_v4_configured(),
                }
                if cp is not None and hasattr(cp, "dispatch_mode")
                else {}
            )
            return self.reply(
                status,
                json.dumps({
                    **frontend_health,
                    **extra_ci,
                    "catalogue_revision": app.RELEASE_SHA,
                    "site_revision": app.SITE_REVISION,
                }).encode(),
            )
        if path == "/research-changes":
            return self._get_research_changes(url)
        if path == "/api/tasks":
            return self._get_api_tasks(desk, url)
        if path == "/api/task":
            return self._get_api_task(desk, slug, url)
        if path == "/api/task-search":
            return self._get_api_task_search(desk, url)
        if path == "/certificate":
            return self._certificate_request(desk, slug, url)
        if path == "/api/record-manifest":
            return self._get_api_record_manifest(desk, url)
        if path == "/api/records":
            return self._get_api_records(desk, url)
        if path == "/api/models":
            return self._get_api_models(desk, url)
        if path == "/api/rankings":
            return self._get_api_rankings(desk, url)
        if path == "/api/share-card":
            return self._get_api_share_card(desk, url)
        if path == "/api/donations":
            return self._get_api_donations(url)
        if path == "/api/status":
            return self.reply(
                410,
                b'{"error":"Status export retired","overview":"api/overview","tasks":"api/task-page","task":"api/task?lemma=ID","catalogue":"api/catalogue-status"}',
                cache="public, max-age=300",
            )
        if path in {"/api/overview", "/api/task-page", "/api/catalogue-status"}:
            return self._get_api_board(desk, path, url)
        if path == "/favicon.ico":
            ico_path = app.ROOT / "favicon.ico"
            if ico_path.is_file():
                key = (str(ico_path), ico_path.stat().st_mtime_ns)
                ico = _FAVICON_CACHE.get(key)
                if ico is None:
                    ico = ico_path.read_bytes()
                    _FAVICON_CACHE.clear()
                    _FAVICON_CACHE[key] = ico
                return self.public_conditional(ico, "image/x-icon", cache="public, max-age=86400")
            png_path = app.ROOT / "goldbach-icon.png"
            if png_path.is_file():
                key = (str(png_path), png_path.stat().st_mtime_ns)
                ico = _FAVICON_CACHE.get(key)
                if ico is None:
                    ico = _build_png_ico(png_path.read_bytes())
                    _FAVICON_CACHE.clear()
                    _FAVICON_CACHE[key] = ico
                return self.public_conditional(ico, "image/x-icon", cache="public, max-age=86400")
            if "/goldbach-icon.svg" in app.ASSETS:
                return self._get_asset(slug, "/goldbach-icon.svg", url)
            return self.reply(204, b"", cache="public, max-age=86400")
        if path == "/platform-logo.svg":
            path = "/goldbach-icon.svg"
        if path in app.ASSETS:
            return self._get_asset(slug, path, url)
        if path != "/":
            return self.reply(404, b"{}")
        return self._get_home_or_problem_page(slug, url)

    do_HEAD = do_GET
