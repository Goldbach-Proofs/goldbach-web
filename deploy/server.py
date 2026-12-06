"""Goldbach web application bootstrap, state wiring, HTTP handler, and TLS server."""

from contextlib import closing
import gzip
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import sys
from threading import BoundedSemaphore, Event, Thread
import time
from urllib.parse import parse_qs

from desk import Desk, QUEUE_BATCH, WORKBENCH_WINDOW, canonical_handle, model_catalog_payload
import donations
from github_identity import GithubDeviceAuth, GithubProofError
from landau import BASELINE, exponent_record
from presence import SitePresence
import qr
import reductions
import sponsors
from zhihu_oauth import BASE as ZHIHU_PATH, ZhihuOAuth

try:
    from .web import (
        board as _board,
        community as _community,
        control_plane as _control_plane,
        dep_overlay as _dep_overlay,
        geo as _geo,
        handler_auth as _handler_auth,
        handler_get as _handler_get,
        handler_post as _handler_post,
        logging_util as _logging_util,
        metrics as _metrics,
        pages as _pages,
        share as _share,
        storage as _storage,
    )
except ImportError:
    from web import (
        board as _board,
        community as _community,
        control_plane as _control_plane,
        dep_overlay as _dep_overlay,
        geo as _geo,
        handler_auth as _handler_auth,
        handler_get as _handler_get,
        handler_post as _handler_post,
        logging_util as _logging_util,
        metrics as _metrics,
        pages as _pages,
        share as _share,
        storage as _storage,
    )

# Re-exported constants and pure helpers for backward compatibility.
ASSETS = _storage.ASSETS
TRACK_KEYS = _storage.TRACK_KEYS
TRACK_BODY_LIMIT = _storage.TRACK_BODY_LIMIT
compressed_asset = _storage.compressed_asset
Metrics = _metrics.Metrics
BoardCache = _board.BoardCache
CORE_TEAM_FORM_URL = _community.CORE_TEAM_FORM_URL
DISCUSSION_EXPIRES = _community.DISCUSSION_EXPIRES
QQ_GROUP_URL = _community.QQ_GROUP_URL
QR_CODES = _community.QR_CODES
WECHAT_GROUP_URL = _community.WECHAT_GROUP_URL
qr_asset = _community.qr_asset
theme_toggle_button = _community.theme_toggle_button
RANKINGS_PAGE_SIZE = _share.RANKINGS_PAGE_SIZE
SHARE_COPY = _share.SHARE_COPY
SHARE_SITES = _share.SHARE_SITES
share_recent_lemmas = _share.share_recent_lemmas
share_site = _share.share_site
ENDPOINT = _board.ENDPOINT
SNAPSHOT_TTL = _board.SNAPSHOT_TTL
SNAPSHOT_STALE_MAX = _board.SNAPSHOT_STALE_MAX
CLAIM_COUNTS_TTL = _board.CLAIM_COUNTS_TTL
TASK_DETAIL_FIELDS = _board.TASK_DETAIL_FIELDS
BOARD_TASK_FIELDS = _board.BOARD_TASK_FIELDS
accepts_gzip = _board.accepts_gzip
available_tasks = lambda desk, limit, offset=0, **kw: _board.available_tasks_cached(_APP, desk, limit, offset, **kw)
catalogue_gzip = _board.catalogue_gzip
catalogue_status = _board.catalogue_status
claimable = _board.claimable
program_key = _board.program_key
search_task_details = _board.search_task_details
task_detail = _board.task_detail
task_index = _board.task_index
task_state = _board.task_state
verdict_summary = _board.verdict_summary
TWIN_PRIMES_COPY = _pages.TWIN_PRIMES_COPY
TWIN_PRIMES_FORMULA = _pages.TWIN_PRIMES_FORMULA
TWIN_PRIMES_SLUG = _pages.TWIN_PRIMES_SLUG
goldbach_program_filters = _pages.goldbach_program_filters
problem_formula = _pages.problem_formula


class _ModuleView:
    """Live view over this module instance's globals, safe under dynamic spec_from_file_location reloads."""

    __slots__ = ("_ns",)

    def __init__(self, ns):
        self._ns = ns

    def __getattr__(self, name):
        try:
            return self._ns[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


_APP = _ModuleView(globals())

SPONSOR_UPLOAD_SLOT = BoundedSemaphore(1)

ROOT = Path(__file__).resolve().parent
SITE_REVISION_FILE = ROOT / ".site-revision"
SITE_REVISION = SITE_REVISION_FILE.read_text(encoding="ascii").strip() if SITE_REVISION_FILE.is_file() else None
CREDS = Path(os.environ["CREDENTIALS_DIRECTORY"])
SECRET = (CREDS / "webhook").read_bytes().strip()
DB = Path(os.environ["STATE_DIRECTORY"]) / "verdicts.sqlite3"
oauth_credential = CREDS / "zhihu-oauth"
github_client_id = os.environ.get("GOLDBACH_GITHUB_CLIENT_ID")
GITHUB_DEVICE = GithubDeviceAuth(DB.with_name("github-device.sqlite3"), github_client_id) if github_client_id else None
ZHIHU = ZhihuOAuth(
    DB.with_name("contributor-links.sqlite3"),
    json.loads(oauth_credential.read_bytes()) if oauth_credential.is_file() else None,
    github_device=GITHUB_DEVICE,
)
CATALOGUE_ROOT = globals().get("DATA_SNAPSHOT", ROOT)
RELEASE_SHA = (CATALOGUE_ROOT / "revision").read_text() if CATALOGUE_ROOT != ROOT else None

catalogue_openings = lambda: _storage.catalogue_openings(CATALOGUE_ROOT, RELEASE_SHA)
OPENINGS = catalogue_openings()
GOLDBACH_CATALOGUE = json.loads((CATALOGUE_ROOT / "gaps.json").read_text(encoding="utf-8"))
PROBLEM_FILE = CATALOGUE_ROOT / "problems.json"
PROBLEMS = json.loads(PROBLEM_FILE.read_text(encoding="utf-8")) if PROBLEM_FILE.exists() else {}
DEPENDENCY_OVERLAY = globals().get("DEPENDENCY_OVERLAY_OVERRIDE")
if DEPENDENCY_OVERLAY is None:
    DEPENDENCY_OVERLAY = _dep_overlay.load_dependency_overlay(CATALOGUE_ROOT)
GOLDBACH_CATALOGUE, PROBLEMS = _dep_overlay.apply_dependency_overlay(
    GOLDBACH_CATALOGUE, PROBLEMS, DEPENDENCY_OVERLAY
)
GAPS = GOLDBACH_CATALOGUE["gaps"]
DESK = Desk(DB, GAPS, SECRET, OPENINGS)
PUBLIC_SITE = os.getenv("PUBLIC_ORIGIN", "http://localhost").rstrip("/") + "/"
problem_ids = {gap["id"] for gap in GAPS}
for slug, problem in PROBLEMS.items():
    if slug in {"goldbach", DB.stem} or not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", slug):
        raise ValueError(f"Invalid problem slug: {slug}")
    for gap in problem["gaps"]:
        if gap["id"] in problem_ids or not gap["id"].startswith(f"L-{slug}-"):
            raise ValueError(f"Invalid or duplicate task: {gap['id']}")
        problem_ids.add(gap["id"])
DESKS = {
    "goldbach": DESK,
    **{
        slug: Desk(DB.with_name(slug + ".sqlite3"), problem["gaps"], SECRET, OPENINGS, slug=slug)
        for slug, problem in PROBLEMS.items()
    },
}
GAP_DESKS = {gap_id: slug for slug, desk in DESKS.items() for gap_id in desk.gaps}

CONTROL_PLANE = _control_plane.init_control_plane(
    DB.parent,
    desks=DESKS,
    public_origin=PUBLIC_SITE.rstrip("/"),
    catalogue_docs={"goldbach": GOLDBACH_CATALOGUE, **PROBLEMS},
    verified_imports_map=globals().get("VERIFIED_IMPORTS_MAP"),
    app_view=_APP,
)


def gap_desk(gap):
    slug = GAP_DESKS.get(gap)
    if slug is None:
        child = reductions.GENERATED_ID.fullmatch(gap)
        slug = child[1] if child else None
    return DESKS.get(slug)


PRESENCE = SitePresence(DESKS.values())
PAGE_VIEWS_DB, IP_KEY_PATH, IP_KEY, LINK_CLICKS_DB = _storage.init_telemetry_stores(DB)
record_link_click = lambda key: _storage.record_link_click(LINK_CLICKS_DB, key)
read_link_clicks = lambda: _storage.read_link_clicks(LINK_CLICKS_DB, TRACK_KEYS)
read_presence_counts = lambda visitor=None: _storage.read_presence_counts(PRESENCE, PAGE_VIEWS_DB, visitor)

# Cache the initial HTML counts so page rendering does not wait for SQLite.
PRESENCE_COUNTS = read_presence_counts()
_PRESENCE_STOP = Event()


def refresh_presence_counts():
    global PRESENCE_COUNTS
    while not _PRESENCE_STOP.wait(10):
        PRESENCE_COUNTS = read_presence_counts()


_PRESENCE_THREAD = Thread(target=refresh_presence_counts, name="presence-counts", daemon=True)
_PRESENCE_THREAD.start()
_LOGO_THREAD = sponsors.logo_publication.start(ZHIHU.db, sponsors.render_public_logo, _PRESENCE_STOP)
_DONATIONS_THREAD = donations.start(ZHIHU.db, _PRESENCE_STOP)


def stop_background_threads(timeout=2.0):
    _PRESENCE_STOP.set()
    if _LOGO_THREAD is not None:
        _LOGO_THREAD.join(timeout=timeout)
    if _DONATIONS_THREAD is not None:
        _DONATIONS_THREAD.join(timeout=timeout)
    if _PRESENCE_THREAD.is_alive():
        _PRESENCE_THREAD.join(timeout=timeout)
    try:
        CONTROL_PLANE.close()
    except Exception:
        pass

ASSET_VERSIONS = _storage.build_asset_versions(ROOT)
asset_version = lambda name: _storage.asset_version(ROOT, name)


def version_assets(page, prefix="", host=""):
    return _storage.version_assets(ASSET_VERSIONS, page, prefix, host)


def presence_widget(lang, prefix, *, variant="inline"):
    counts = {**PRESENCE_COUNTS, "visitors": PRESENCE.visitor_count()}
    return _community.render_presence_widget(lang, prefix, counts, variant=variant)


def hero_community_card(lang, prefix):
    return _community.render_hero_community_card(lang, prefix, presence_widget(lang, prefix, variant="footer"))


def site_dock(lang, prefix, *, inline=False):
    return _community.render_site_dock(lang, prefix, presence_widget(lang, prefix, variant="footer"), inline=inline)


# Encapsulated per-snapshot board cache & thin state-bound wrappers.
BOARD_CACHE = _board.BoardCache()
for _desk in DESKS.values():
    _desk.external_resolved_fn = _board.external_resolved_for(BOARD_CACHE, DESKS, _desk)
    _desk.global_graph_fn = lambda: _board.global_graph_snapshot(BOARD_CACHE, DESKS)
DETAIL_SLOTS = BOARD_CACHE.detail_slots
STATUS_BUILD = BOARD_CACHE.status_build
WEB_SNAPSHOTS = BOARD_CACHE.snapshots
CLAIM_COUNTS_CACHE = BOARD_CACHE.claim_counts
RANKINGS_SNAPSHOTS = BOARD_CACHE.rankings_snapshots
TASK_ROUTE = _board.build_task_routes(DESKS, GAPS, PROBLEMS, GOLDBACH_CATALOGUE)
CONTROL_PLANE.hydrate_dynamic_tasks()

attach_zhihu_profiles = lambda rows: _share.attach_zhihu_profiles(ZHIHU, rows)
rankings_snapshot = lambda desk: _share.rankings_snapshot(BOARD_CACHE, desk)
rankings_page = lambda desk, mode, offset, limit: _share.rankings_page(BOARD_CACHE, ZHIHU, desk, mode, offset, limit)
share_card_payload = lambda desk, identity, lang: _share.share_card_payload(BOARD_CACHE, desk, identity, lang)
research_status = lambda desk=DESK, *, compact=False, board=False, index=False: _board.research_status(
    _APP, desk, compact=compact, board=board, index=index
)
invalidate_desk_cache = lambda desk, *, verdicts=False: BOARD_CACHE.invalidate(desk, verdicts=verdicts, desks=DESKS)
desk_claim_counts = lambda desk: _board.desk_claim_counts(BOARD_CACHE, desk)
board_snapshot_bundle = lambda desk: _board.board_snapshot_bundle(_APP, desk)
board_snapshot = lambda desk: _board.board_snapshot(_APP, desk)
available_tasks_cached = lambda desk, limit, offset=0, **kw: _board.available_tasks_cached(_APP, desk, limit, offset, **kw)
task_detail_cached = lambda desk, gap_id: _board.task_detail_cached(_APP, desk, gap_id)
map_route = lambda desk, gap: _board.map_route(DESK, desk, gap)
board_overview = lambda desk, data, lang=None, known_tracks=None: _board.board_overview(
    DESK, desk, data, lang=lang, known_tracks=known_tracks
)
board_task = lambda desk, data, gap, counts=None: _board.board_task(DESK, desk, data, gap, counts)
task_page = lambda desk, data, query: _board.task_page(DESK, desk, data, query)
desk_routes = lambda slug, lang: _board.desk_routes(
    slug,
    lang,
    desks=DESKS,
    gaps=GAPS,
    problems=PROBLEMS,
    goldbach_catalogue=GOLDBACH_CATALOGUE,
    approved_routes=CONTROL_PLANE.store.list_routes(desk=slug, status="approved"),
)
queue_pending = lambda raw_body, headers: _board.queue_pending(_APP, raw_body, headers)
route_refutations = lambda slug, tasks, lang: _pages.route_refutations(_APP, slug, tasks, lang)
route_filters = lambda slug, lang: _pages.route_filters(_APP, slug, lang)
route_panels = lambda slug, lang: _pages.route_panels(_APP, slug, lang)
goldbach_roadmap_page = lambda page, lang: _pages.goldbach_roadmap_page(_APP, page, lang)
problem_page = lambda page, slug, lang: _pages.problem_page(_APP, page, slug, lang)
problem_card = lambda slug, data, lang: _pages.problem_card(_APP, slug, data, lang)
twin_primes_page = lambda lang: _pages.twin_primes_page(_APP, lang)
directory_page = lambda lang: _pages.directory_page(_APP, lang)

china_networks = lambda: _geo.china_networks(ROOT / "china-apnic.txt")
NETWORKS = tuple(china_networks())
CN_IP_RANGES = _geo.build_ip_ranges(NETWORKS)
is_china_ip = lambda addr: _geo.is_ip_in_ranges(addr, CN_IP_RANGES)
METRICS = _metrics.Metrics()


class Handler(
    _handler_auth.AuthAndSponsorMixin,
    _handler_get.GetRoutesMixin,
    _handler_post.PostRoutesMixin,
    BaseHTTPRequestHandler,
):
    APP = _APP

    def handle_one_request(self):
        self._req_started = time.monotonic()
        self._req_id = _logging_util.new_request_id()
        self._body_consumed = False
        token = _logging_util.set_request_id(self._req_id)
        try:
            super().handle_one_request()
        finally:
            _logging_util.reset_request_id(token)

    def log_request(self, code="-", size="-"):
        started = getattr(self, "_req_started", None)
        latency_ms = round((time.monotonic() - started) * 1000.0, 2) if started is not None else None
        METRICS.record(getattr(self, "command", ""), getattr(self, "path", ""), code, latency_ms=latency_ms)
        if getattr(self, "path", "").partition("?")[0].startswith(ZHIHU_PATH):
            self.log_message("Zhihu authorization request %s", code)
        else:
            super().log_request(code, size)

    def reply(self, status, body, content_type="application/json", language=None, encoding=None, static=False, cache=None, etag=None, vary=False, retry_after=None):
        if status == 200 and self.command == "GET" and content_type == "text/html":
            try:
                _storage.record_page_view(PAGE_VIEWS_DB, IP_KEY, self.client_ip())
            except sqlite3.Error:
                METRICS.record_sqlite_error()
                _logging_util.emit_event("sqlite_error", level="ERROR", detail="page_view_counter_unavailable")
                self.log_error("Page view counter unavailable")
        close_conn = _control_plane.should_close_unread_body(self, status)
        if close_conn:
            self.close_connection = True
        self.send_response(status)
        if close_conn:
            self.send_header("Connection", "close")
        if self.command == "GET" and status == 200 and content_type == "text/html":
            self.renew_zhihu_session()
        if content_type == "application/json" or content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        if isinstance(vary, str):
            self.send_header("Vary", vary)
        elif static or vary:
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        req_id = getattr(self, "_req_id", "")
        if req_id:
            self.send_header("X-Request-Id", req_id)
        self.send_header("Cache-Control", cache or ("public, max-age=300" if static else "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        if language:
            self.send_header("Content-Language", language)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def public_conditional(self, body, content_type="application/json", encoding=None, cache="public, max-age=10", vary=False):
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        validators = {item.strip().removeprefix("W/") for item in self.headers.get("If-None-Match", "").split(",")}
        if etag in validators or "*" in validators:
            return self.reply(304, b"", content_type, cache=cache, etag=etag, vary=vary)
        return self.reply(200, body, content_type, encoding=encoding, cache=cache, etag=etag, vary=vary)

    def public_json(self, payload, cache="public, max-age=10", *, catalogue=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
        if compress:
            body = catalogue_gzip(body) if catalogue else gzip.compress(body, compresslevel=3, mtime=0)
        return self.public_conditional(body, encoding="gzip" if compress else None, cache=cache, vary=True)

    def client_ip(self):
        peer = ipaddress.ip_address(self.client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        if peer.is_loopback:
            forwarded = self.headers.get("X-Goldbach-Client-IP")
            if forwarded:
                try:
                    return ipaddress.ip_address(forwarded)
                except ValueError:
                    pass
        return peer

    def language(self, url):
        lang = parse_qs(url.query).get("lang", [""])[0]
        if lang in {"zh", "en"}:
            return lang
        preferred = None
        best_quality = 0
        for choice in self.headers.get("Accept-Language", "").split(","):
            tag, _, weight = choice.partition(";")
            language = tag.strip().lower().split("-", 1)[0]
            if language not in {"zh", "en"}:
                continue
            name, _, value = weight.strip().partition("=")
            if weight and name.strip().lower() != "q":
                continue
            try:
                quality = float(value) if weight else 1.0
            except ValueError:
                continue
            if best_quality < quality <= 1:
                preferred, best_quality = language, quality
        if preferred:
            return preferred
        return "zh" if is_china_ip(self.client_ip()) else "en"

    @staticmethod
    def scope(path):
        match = re.fullmatch(r"/problems/([a-z-]+)(/.*)", path)
        if match:
            return DESKS.get(match[1]) if match[1] in PROBLEMS else None, match[2], match[1]
        return DESK, path, "goldbach"

    def reply_presence(self, visitor=None):
        counts = read_presence_counts(visitor)
        return self.reply(200, json.dumps(counts).encode())

    def reply_link_clicks(self):
        try:
            clicks = read_link_clicks()
            payload = {"clicks": clicks}
            query = parse_qs(self.path.partition("?")[2])
            if "days" in query:
                raw_days = query["days"][0]
                if not re.fullmatch(r"[1-9][0-9]?", raw_days):
                    return self.reply(400, b'{"error":"invalid days"}')
                payload["daily"] = _storage.read_daily_telemetry(
                    PAGE_VIEWS_DB, LINK_CLICKS_DB, days=int(raw_days), track_keys=TRACK_KEYS
                )
        except (sqlite3.Error, OSError):
            METRICS.record_sqlite_error()
            _logging_util.emit_event("sqlite_error", level="ERROR", detail="link_click_read_unavailable")
            self.log_error("Link click counter unavailable")
            return self.reply(503, b'{"error":"clicks unavailable"}')
        return self.reply(200, json.dumps(payload).encode())


class Server(ThreadingHTTPServer):
    request_queue_size = 512

    def __init__(self, address, handler):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(CREDS / "fullchain.pem", CREDS / "privkey.pem")
        self.slots = BoundedSemaphore(64)
        super().__init__(address, handler)

    def process_request(self, request, address):
        self.slots.acquire()
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def finish_request(self, request, address):
        request.settimeout(8)
        with self.tls.wrap_socket(request, server_side=True) as connection:
            super().finish_request(connection, address)

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ssl.SSLEOFError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


if __name__ == "__main__":
    Server(("127.0.0.1", 8443), Handler).serve_forever()
