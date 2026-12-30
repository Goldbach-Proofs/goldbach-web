"""Goldbach web application bootstrap, state wiring, HTTP handler, and TLS server."""

from functools import lru_cache
import gzip
import hashlib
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
from types import SimpleNamespace
from typing import TYPE_CHECKING
import time
from urllib.parse import parse_qs

if __name__ == "__main__" and os.getenv("WEB_ENV") in ("production", "staging"):
    raise SystemExit("Phase one requires ops/runtime.py, direct legacy startup is disabled")

try:
    import resource as _resource

    _soft_nofile, _hard_nofile = _resource.getrlimit(_resource.RLIMIT_NOFILE)
    _target_nofile = 16384 if _hard_nofile == _resource.RLIM_INFINITY else min(16384, _hard_nofile)
    if _soft_nofile < _target_nofile:
        _resource.setrlimit(_resource.RLIMIT_NOFILE, (_target_nofile, _hard_nofile))
except Exception:
    pass

# Keep each site in one import namespace. Mixed imports duplicate dependency
# indexes, exception classes, connection pools and process-level locks.
if __package__:
    from . import desk as _desk, donations, github_identity as _identity, landau as _landau
    from . import qr as qr, reductions, sponsors
    from .presence import SitePresence
    from .zhihu_oauth import BASE as ZHIHU_PATH, ZhihuOAuth
    from .web import (
        core_postgres as _core_postgres,
        analytics as _analytics,
        atlas_cdn as _atlas_cdn,
        board as _board,
        certificate_copy as _certificate_copy,
        certificate_jobs as _certificate_jobs,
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
        rate_limit as _rate_limit,
        share as _share,
        storage as _storage,
    )
else:
    import desk as _desk
    import donations
    import github_identity as _identity
    import landau as _landau
    from presence import SitePresence
    import qr as qr
    import reductions
    import sponsors
    from zhihu_oauth import BASE as ZHIHU_PATH, ZhihuOAuth
    from web import (
        core_postgres as _core_postgres,
        analytics as _analytics,
        atlas_cdn as _atlas_cdn,
        board as _board,
        certificate_copy as _certificate_copy,
        certificate_jobs as _certificate_jobs,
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
        rate_limit as _rate_limit,
        share as _share,
        storage as _storage,
    )


@lru_cache(maxsize=16)
def _gzip_task_listing(body):
    return gzip.compress(body, compresslevel=3, mtime=0)


# Re-exported constants and pure helpers for backward compatibility.
Desk = _desk.Desk
QUEUE_BATCH = _desk.QUEUE_BATCH
WORKBENCH_WINDOW = _desk.WORKBENCH_WINDOW
canonical_handle = _desk.canonical_handle
model_catalog_payload = _desk.model_catalog_payload
GithubDeviceAuth = _identity.GithubDeviceAuth
GithubProofError = _identity.GithubProofError
BASELINE = _landau.BASELINE
exponent_record = _landau.exponent_record
ADMIN_ASSETS = _storage.ADMIN_ASSETS
ASSETS = _storage.ASSETS | ADMIN_ASSETS
TRACK_KEYS = _storage.TRACK_KEYS
TRACK_TARGET = _storage.TRACK_TARGET
TRACK_BODY_LIMIT = _storage.TRACK_BODY_LIMIT
compressed_asset = _storage.compressed_asset
Metrics = _metrics.Metrics
RateLimiter = _rate_limit.RateLimiter
BoardCache = _board.BoardCache
CORE_TEAM_FORM_URL = _community.CORE_TEAM_FORM_URL
DISCUSSION_EXPIRES = _community.DISCUSSION_EXPIRES
QQ_GROUP_URL = _community.QQ_GROUP_URL
QR_CODES = _community.QR_CODES
WECHAT_GROUP_URL = _community.WECHAT_GROUP_URL
qr_asset = _community.qr_asset
theme_toggle_button = _community.theme_toggle_button
RANKINGS_PAGE_SIZE = _share.RANKINGS_PAGE_SIZE
SHARE_SITES = _share.SHARE_SITES
share_top_lemmas = _share.share_top_lemmas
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

    if TYPE_CHECKING:
        from collections.abc import Callable

        # ops/runtime.py injects the catalogue before loading a three-DB site.
        MERGED_CATALOGUES: dict[str, dict]
        DESK_CATALOGUE: Callable[[object, str], dict[str, dict]]
        # _publish_desks replaces these together with the active desk collection.
        TASK_ROUTE: dict[str, str]
        BOARD_CACHE: _board.BoardCache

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
STATE_ROOT = Path(os.environ["STATE_DIRECTORY"])
# Only the approved runtime injects an initialized, paired workspace.
THREE_DB_DIR = globals().get("THREE_DB_DIR")
DB = THREE_DB_DIR / "goldbach.sqlite3" if THREE_DB_DIR else STATE_ROOT / "verdicts.sqlite3"
oauth_credential = CREDS / "zhihu-oauth"
github_client_id = os.environ.get("GOLDBACH_GITHUB_CLIENT_ID")
GITHUB_DEVICE = GithubDeviceAuth(
    DB if THREE_DB_DIR else DB.with_name("github-device.sqlite3"),
    github_client_id, prepared=bool(THREE_DB_DIR),
) if github_client_id else None
ZHIHU = ZhihuOAuth(
    DB if THREE_DB_DIR else DB.with_name("contributor-links.sqlite3"),
    json.loads(oauth_credential.read_bytes()) if oauth_credential.is_file() else None,
    github_device=GITHUB_DEVICE, prepared=bool(THREE_DB_DIR),
)
CATALOGUE_ROOT = globals().get("DATA_SNAPSHOT", ROOT)
RELEASE_SHA = (CATALOGUE_ROOT / "revision").read_text() if CATALOGUE_ROOT != ROOT else None

catalogue_openings = lambda: _storage.catalogue_openings(CATALOGUE_ROOT, RELEASE_SHA)
OPENINGS = catalogue_openings()
PROBLEM_FILE = CATALOGUE_ROOT / "problems.json"
if THREE_DB_DIR:
    if __package__:
        from .web.desk.three_db_lifecycle import Lifecycle
    else:
        from web.desk.three_db_lifecycle import Lifecycle
    _DESK_WORKSPACE = Lifecycle(THREE_DB_DIR)
    GOLDBACH_CATALOGUE = _APP.MERGED_CATALOGUES["goldbach"]
    PROBLEMS = {slug: doc for slug, doc in _APP.MERGED_CATALOGUES.items() if slug != "goldbach"}
else:
    GOLDBACH_CATALOGUE = json.loads((CATALOGUE_ROOT / "gaps.json").read_text(encoding="utf-8"))
    PROBLEMS = json.loads(PROBLEM_FILE.read_text(encoding="utf-8")) if PROBLEM_FILE.exists() else {}
DEPENDENCY_OVERLAY = globals().get("DEPENDENCY_OVERLAY_OVERRIDE")
if DEPENDENCY_OVERLAY is None:
    DEPENDENCY_OVERLAY = _dep_overlay.load_dependency_overlay(CATALOGUE_ROOT)
GOLDBACH_CATALOGUE, PROBLEMS = _dep_overlay.apply_dependency_overlay(
    GOLDBACH_CATALOGUE, PROBLEMS, DEPENDENCY_OVERLAY
)
GAPS = GOLDBACH_CATALOGUE["gaps"]


def _make_desk(slug, gaps, *, sync_catalogue=True):
    if THREE_DB_DIR:
        return Desk.from_three_db(_DESK_WORKSPACE, gaps, SECRET, slug=slug, openings=OPENINGS,
                                  sync_catalogue=sync_catalogue)
    path = DB if slug == "goldbach" else DB.with_name(slug + ".sqlite3")
    return Desk(path, gaps, SECRET, OPENINGS, slug=slug)


DESK = _make_desk("goldbach", GAPS)
PUBLIC_SITE = os.getenv("PUBLIC_ORIGIN", "http://localhost").rstrip("/") + "/"
problem_ids = {gap["id"] for gap in GAPS}
for slug, problem in PROBLEMS.items():
    if slug in {"goldbach", DB.stem} or not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", slug):
        raise ValueError(f"Invalid problem slug: {slug}")
    for gap in problem["gaps"]:
        if gap["id"] in problem_ids or (not THREE_DB_DIR and not gap["id"].startswith(f"L-{slug}-")):
            raise ValueError(f"Invalid or duplicate task: {gap['id']}")
        problem_ids.add(gap["id"])
DESKS = {
    "goldbach": DESK,
    **{
        slug: _make_desk(slug, problem["gaps"])
        for slug, problem in PROBLEMS.items()
    },
}
GAP_DESKS = {gap_id: slug for slug, desk in DESKS.items() for gap_id in desk.gaps}

CONTROL_PLANE = _control_plane.init_control_plane(
    STATE_ROOT,
    three_db_dir=THREE_DB_DIR,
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
PAGE_VIEWS_DB, IP_KEY_PATH, IP_KEY, LINK_CLICKS_DB = _storage.init_telemetry_stores(
    DB, activity=THREE_DB_DIR / "activity.sqlite3" if THREE_DB_DIR else None,
    key_path=STATE_ROOT / "ip-count.key",
)
record_link_click = lambda key, target=None: _storage.record_link_click(LINK_CLICKS_DB, key, target)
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
_LOGO_THREAD = _DONATIONS_THREAD = _ATLAS_PUBLISHER = None
ANALYTICS = globals().get('SHARED_ANALYTICS')
if ANALYTICS is None:
    _ANALYTICS_DSN = os.getenv('GOLDBACH_ANALYTICS_DSN')
    _ANALYTICS_ROUTE = globals().get('ANALYTICS_ROUTE')
    ANALYTICS = _analytics.Analytics(_ANALYTICS_DSN, os.getenv('WEB_ENV'), active=(
        _analytics.ActiveSocket(*_ANALYTICS_ROUTE) if _ANALYTICS_DSN and _ANALYTICS_ROUTE else None))


CERTIFICATE_JOBS = (_certificate_jobs.CertificateJobs(STATE_ROOT / 'certificate-copy.sqlite3',
                                                     _certificate_copy.generate_copy,
                                                     on_event=_logging_util.emit_event)
                    if os.getenv('MINIMAX_MPLAN_API_KEY', '').strip() else None)
_CERTIFICATE_THREAD = None
_PREWARM_THREAD = None


def discover_certificate_jobs(desk, cursor):
    candidates = []
    with desk.transaction() as conn:
        if not hasattr(conn, 'certificate_task') and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='verdicts'"
        ).fetchone():
            return None
        rows = conn.execute('''
            SELECT run_id, attempt FROM verdicts WHERE (run_id, attempt) > (?, ?)
            ORDER BY run_id, attempt LIMIT 64
        ''', cursor).fetchall()
        for run, attempt in rows:
            record = desk.certificate_record(conn, run, attempt)
            if record is not None:
                candidates.append(record)
    for record in candidates:
        if _PRESENCE_STOP.is_set():
            break
        CERTIFICATE_JOBS.enqueue(record['copy_key'])
    return tuple(rows[-1]) if len(rows) == 64 else None


def resolve_certificate_copy(copy_key):
    slug, run, attempt, _ = copy_key.split(':', 3)
    desk = DESKS.get(slug)
    if desk is None:
        return None
    with desk.transaction() as conn:
        record = desk.certificate_record(conn, int(run), int(attempt))
    if record is None or record['copy_key'] != copy_key:
        return None
    return record['copy_input']


def _run_certificate_jobs():
    scans = {}
    while not _PRESENCE_STOP.is_set():
        try:
            desks = DESKS
            scans = {slug: scans.get(slug, ((0, 0), 0)) for slug in desks}
            for slug, desk in desks.items():
                cursor, next_scan = scans[slug]
                if time.monotonic() < next_scan:
                    continue
                try:
                    following = discover_certificate_jobs(desk, cursor)
                except Exception as exc:
                    _logging_util.emit_event(
                        'certificate_discovery_error',
                        level='ERROR',
                        desk=slug,
                        error_type=type(exc).__name__,
                    )
                    scans[slug] = (cursor, time.monotonic() + 30)
                else:
                    scans[slug] = (following, 0) if following is not None else ((0, 0), time.monotonic() + 30)
            if CERTIFICATE_JOBS.run_once(resolve=resolve_certificate_copy, stop=_PRESENCE_STOP):
                continue
        except Exception as exc:
            _logging_util.emit_event(
                'certificate_worker_error',
                level='ERROR',
                error_type=type(exc).__name__,
            )
            _PRESENCE_STOP.wait(5)
            continue
        _PRESENCE_STOP.wait(2)


def start_background_threads():
    global _LOGO_THREAD, _DONATIONS_THREAD, _ATLAS_PUBLISHER, _CERTIFICATE_THREAD
    ZHIHU.start_paper_writer()
    if CERTIFICATE_JOBS is not None:
        _CERTIFICATE_THREAD = Thread(target=_run_certificate_jobs, name='certificate-copy', daemon=True)
        _CERTIFICATE_THREAD.start()
    _PRESENCE_THREAD.start()
    _LOGO_THREAD = sponsors.logo_publication.start(ZHIHU.db, sponsors.render_public_logo, _PRESENCE_STOP)
    _DONATIONS_THREAD = donations.start(ZHIHU.db, _PRESENCE_STOP)
    _ATLAS_PUBLISHER = _atlas_cdn.start(_APP, _PRESENCE_STOP)
    if not globals().get('SHARED_ANALYTICS'):
        ANALYTICS.start()


def stop_background_threads(timeout=2.0, *, close_analytics=True):
    _PRESENCE_STOP.set()
    if _PREWARM_THREAD is not None:
        _PREWARM_THREAD.join(timeout=2.0 if timeout is None else timeout)
    if _ATLAS_PUBLISHER is not None:
        _ATLAS_PUBLISHER.thread.join(timeout=2.0 if timeout is None else timeout)
    if close_analytics:
        ANALYTICS.close(timeout)
    if _LOGO_THREAD is not None:
        _LOGO_THREAD.join(timeout=timeout)
    if _DONATIONS_THREAD is not None:
        _DONATIONS_THREAD.join(timeout=timeout)
    if _PRESENCE_THREAD.is_alive():
        _PRESENCE_THREAD.join(timeout=timeout)
    if _CERTIFICATE_THREAD is not None:
        # Like Atlas, certificate discovery is read-only and must not hold up writer handover.
        _CERTIFICATE_THREAD.join(timeout=2.0 if timeout is None else timeout)
    try:
        CONTROL_PLANE.close()
    except Exception:
        pass
    finally:
        _core_postgres.close_pools()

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
def _publish_desks(desks, problems, routes):
    # Swap collections, so requests already iterating the previous view can finish.
    # A fresh cache also drops cross-desk graph edges, rankings and cached claims.
    cache = _board.BoardCache()
    tier_eval = getattr(CONTROL_PLANE.store, "desk_scoring_tier_evaluator", None)
    for slug, desk in desks.items():
        _board.bind_dependencies(cache, desks, desk)
        desk.external_pending_fn = lambda s=slug: CONTROL_PLANE.store.pending_v3_only_counts(s)
        if tier_eval is not None:
            desk.scoring_tier_evaluator = tier_eval
    globals().update(
        DESKS=desks, PROBLEMS=problems, TASK_ROUTE=routes,
        GAP_DESKS={gid: slug for slug, desk in desks.items() for gid in desk.gaps},
        BOARD_CACHE=cache, DETAIL_SLOTS=cache.detail_slots, STATUS_BUILD=cache.status_build,
        WEB_SNAPSHOTS=cache.snapshots, CLAIM_COUNTS_CACHE=cache.claim_counts,
        RANKINGS_SNAPSHOTS=cache.rankings_snapshots,
    )
    with PRESENCE.agent_lock:
        PRESENCE.desks = tuple(desks.values())
        PRESENCE.refresh_at = 0


def _seed_projection():
    """Restore hidden seed rows from the approved catalogue, including route and order."""
    docs = _APP.DESK_CATALOGUE(CONTROL_PLANE.store._conn, "goldbach")
    gold, problems = _dep_overlay.apply_dependency_overlay(docs.pop("goldbach"), docs, DEPENDENCY_OVERLAY)
    rows = {slug: {gap["id"]: gap for gap in doc["gaps"]} for slug, doc in {"goldbach": gold, **problems}.items()}
    desks = {slug: SimpleNamespace(gaps=gaps) for slug, gaps in rows.items()}
    return rows, _board.build_task_routes(desks, gold["gaps"], problems, gold)


def _validate_problem_doc(doc):
    fields = ["title", "question", "summary"]
    if doc.get("materials"):
        fields.append("background")
    if not isinstance(doc["formula"], str) or not all(
        isinstance(doc[field][lang], str) for field in fields for lang in ("zh", "en")
    ) or not all(isinstance(item[field], str) for item in doc.get("materials", [])
                 for field in ("zh", "en", "url")):
        raise ValueError("invalid problem page")


def _stage_desk_upsert(slug, doc):
    try:
        _control_plane.policy.validate_desk_slug(slug)
        if slug == DB.stem:
            raise ValueError("invalid desk slug")
        doc = dict(doc)
        if slug in DESKS:
            existing_problem = PROBLEMS.get(slug) or {}
            doc["gaps"] = list(existing_problem.get("gaps") or [])
            if existing_problem.get("roadmap"):
                doc["roadmap"] = list(existing_problem["roadmap"])
            _validate_problem_doc(doc)

            def _publish_metadata():
                # Metadata-only edits on an already mounted desk must not flush the
                # global BoardCache (including goldbach flagship snapshots/rankings).
                current = PROBLEMS.get(slug) or {}
                merged = dict(doc)
                merged["gaps"] = list(current.get("gaps") or [])
                if current.get("roadmap"):
                    merged["roadmap"] = list(current["roadmap"])
                globals()["PROBLEMS"] = {**PROBLEMS, slug: merged}

            return _publish_metadata

        doc.setdefault("gaps", [])
        doc.setdefault("roadmap", [])
        _validate_problem_doc(doc)
        staged_ids = {g["id"] for g in doc["gaps"] if isinstance(g, dict) and g.get("id")}
        if staged_ids & GAP_DESKS.keys():
            raise ValueError("duplicate public task")
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
        raise _control_plane.StoreError(
            "invalid_desk", f"unable to stage desk {slug!r}: {error}", status=409,
        ) from error

    def _publish_new_desk():
        # Run after COMMIT so Desk.from_three_db() sees the newly inserted main.desks row
        # and failed legacy transactions never leave orphan SQLite files on disk.
        desks = dict(DESKS)
        problems = dict(PROBLEMS)
        routes = dict(_APP.TASK_ROUTE)
        candidate = _make_desk(slug, doc["gaps"], sync_catalogue=False)
        if candidate.gaps.keys() & GAP_DESKS.keys():
            raise ValueError("duplicate public task")
        problems[slug] = doc
        desks[slug] = candidate
        _publish_desks(desks, problems, routes)

    return _publish_new_desk


def _stage_desk_visibility(slug, visibility, *, profile_override=None):
    desks = dict(DESKS)
    problems = dict(PROBLEMS)
    routes = dict(_APP.TASK_ROUTE)
    if visibility == "public":
        try:
            if not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", slug) or slug == DB.stem:
                raise ValueError("invalid desk slug")
            if THREE_DB_DIR:
                # Use the same pinned catalogue and overlay as cold startup. This is a
                # read-only preflight; failed promotion must not create legacy files.
                docs = _APP.DESK_CATALOGUE(CONTROL_PLANE.store._conn, slug)
                _, enriched = _dep_overlay.apply_dependency_overlay({}, {slug: docs[slug]}, DEPENDENCY_OVERLAY)
                doc = dict(enriched[slug])
                if profile_override:
                    for key in ("title", "question", "summary", "formula"):
                        if profile_override.get(key) is not None:
                            doc[key] = profile_override[key]
                    if "background" in profile_override:
                        doc["background"] = profile_override["background"]
                    else:
                        doc.pop("background", None)
                    if "materials" in profile_override:
                        doc["materials"] = profile_override["materials"]
                    else:
                        doc.pop("materials", None)
                _validate_problem_doc(doc)
                candidate = _make_desk(slug, doc["gaps"], sync_catalogue=False)
                if candidate.gaps.keys() & GAP_DESKS.keys():
                    raise ValueError("duplicate public task")
                problems[slug] = doc
                desks[slug] = candidate
                problems = {key: problems[key] for key in docs if key != "goldbach"}
                desks = {key: desks[key] for key in docs}
            else:
                if profile_override is not None:
                    doc = dict(profile_override)
                elif slug in problems:
                    doc = dict(problems[slug])
                else:
                    rec = CONTROL_PLANE.store.get_desk(slug, can_view_reserve=True, can_view_deleted=True)
                    doc = _control_plane.policy.build_problem_doc_from_desk(rec)
                doc.setdefault("gaps", [])
                doc.setdefault("roadmap", [])
                _validate_problem_doc(doc)
                if slug not in desks:
                    desks[slug] = Desk(DB.with_name(slug + ".sqlite3"), doc["gaps"], SECRET, OPENINGS, slug=slug)
                problems[slug] = doc
            approved_routes = CONTROL_PLANE.store.list_routes(desk=slug, status="approved", include_all=True)
            for lang in ("zh", "en"):
                for key, _, _, tasks, _ in _board.desk_routes(
                    slug,
                    lang,
                    desks=desks,
                    gaps=GAPS,
                    problems=problems,
                    goldbach_catalogue=GOLDBACH_CATALOGUE,
                    approved_routes=approved_routes,
                ):
                    routes.update(dict.fromkeys(tasks, key))
        except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
            raise _control_plane.StoreError(
                "catalogue_unavailable", f"desk requires a matching approved problem catalogue: {error}", status=409,
            ) from error
    else:
        if slug not in desks:
            return None
        for tid in desks.pop(slug).gaps:
            routes.pop(tid, None)
        problems.pop(slug, None)
    return lambda: _publish_desks(desks, problems, routes)


if not THREE_DB_DIR:
    for _dyn_desk in CONTROL_PLANE.store.list_dynamic_desk_profiles(visibility="public"):
        _dyn_slug = _dyn_desk["slug"]
        if _dyn_slug in DESKS or _dyn_slug == DB.stem:
            continue
        _dyn_doc = _control_plane.policy.build_problem_doc_from_desk(_dyn_desk)
        PROBLEMS[_dyn_slug] = _dyn_doc
        DESKS[_dyn_slug] = _make_desk(_dyn_slug, _dyn_doc["gaps"])

_publish_desks(DESKS, PROBLEMS, _board.build_task_routes(DESKS, GAPS, PROBLEMS, GOLDBACH_CATALOGUE))
CONTROL_PLANE.hydrate_dynamic_tasks()
CONTROL_PLANE.store.stage_desk_upsert = _stage_desk_upsert
CONTROL_PLANE.store.stage_desk_visibility = _stage_desk_visibility


attach_zhihu_profiles = lambda rows: _share.attach_zhihu_profiles(ZHIHU, rows)
rankings_snapshot = lambda desk: _share.rankings_snapshot(_APP.BOARD_CACHE, desk)
rankings_page = lambda desk, mode, offset, limit, *, cache=None: _share.rankings_page(
    _APP.BOARD_CACHE if cache is None else cache, ZHIHU, desk, mode, offset, limit
)
def _share_overview_counts(public):
    """Count public published/accepted tasks across desks in one query without building board snapshots."""
    return _share.three_db_share_overview_counts(CONTROL_PLANE.store, public)


def share_card_payload(desk, identity, lang):
    hidden = _pages.hidden_desks(_APP)
    profiles = {"goldbach": _pages.GOLDBACH_PROFILE, **PROBLEMS}
    public = [(item, profiles[slug]["title"][lang]) for slug, item in DESKS.items()
              if slug in profiles and slug not in hidden]
    return _share.share_card_payload(
        _APP.BOARD_CACHE,
        public,
        board_snapshot,
        identity,
        lang,
        overview_counts=_share_overview_counts if THREE_DB_DIR else None,
        site_rankings=(
            (lambda pub: _share.three_db_share_rankings(CONTROL_PLANE.store, pub))
            if THREE_DB_DIR
            else None
        ),
        credited_gaps=(
            (lambda accepted_desks, target_handle: _share.three_db_share_credited_gaps(
                CONTROL_PLANE.store, accepted_desks, target_handle
            ))
            if THREE_DB_DIR
            else None
        ),
        top_lemmas=(
            (lambda accepted_desks, target_handle, card_lang: _share.three_db_share_top_lemmas(
                CONTROL_PLANE.store, accepted_desks, target_handle, card_lang
            ))
            if THREE_DB_DIR
            else None
        ),
    )


research_status = lambda desk=DESK, *, compact=False, board=False, index=False, cache=None: _board.research_status(
    _APP, desk, compact=compact, board=board, index=index, cache=cache
)
invalidate_desk_cache = lambda desk, *, verdicts=False, soft=False, dependent_only=True, preserve_graph=False: _APP.BOARD_CACHE.invalidate(
    desk, verdicts=verdicts, desks=DESKS, soft=soft, dependent_only=dependent_only, preserve_graph=preserve_graph
)
invalidate_rankings_cache = lambda desk, *, soft=True: _APP.BOARD_CACHE.invalidate_rankings(desk, soft=soft)
invalidate_rejection = lambda desk: _APP.BOARD_CACHE.invalidate_rejection(desk, DESKS)
desk_claim_counts = lambda desk: _board.desk_claim_counts(_APP.BOARD_CACHE, desk)
board_snapshot_bundle = lambda desk: _board.board_snapshot_bundle(_APP, desk)
board_snapshot = lambda desk: _board.board_snapshot(_APP, desk)


def warm_boards(*, sync_budget_s=_board.PREWARM_SYNC_BUDGET_S, sync_max_desks=_board.PREWARM_SYNC_MAX_DESKS, background=True):
    global _PREWARM_THREAD
    thread = _board.warm_desks(
        _APP,
        sync_budget_s=sync_budget_s,
        sync_max_desks=sync_max_desks,
        background=background,
        stop_event=_PRESENCE_STOP,
    )
    if thread is not None:
        _PREWARM_THREAD = thread
    return thread
available_tasks_cached = lambda desk, limit, offset=0, **kw: _board.available_tasks_cached(_APP, desk, limit, offset, **kw)
task_detail_cached = lambda desk, gap_id: _board.task_detail_cached(_APP, desk, gap_id)
map_route = lambda desk, gap: _board.map_route(DESK, desk, gap)
board_overview = lambda desk, data, lang=None, known_tracks=None: _board.board_overview(
    DESK, desk, data, lang=lang, known_tracks=known_tracks, cache=_APP.BOARD_CACHE, atlas=_ATLAS_PUBLISHER
)
catalogue_status = lambda desk, data, query: _board.catalogue_status(
    desk, data, query, cache=_APP.BOARD_CACHE, for_json=True
)
board_task = lambda desk, data, gap, counts=None: _board.board_task(DESK, desk, data, gap, counts)
task_page = lambda desk, data, query: _board.task_page(DESK, desk, data, query, cache=_APP.BOARD_CACHE)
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
CN_IP_RANGES = _geo.china_ip_ranges(ROOT / "china-apnic.txt")
is_china_ip = lambda addr: _geo.is_ip_in_ranges(addr, CN_IP_RANGES)
METRICS = _metrics.Metrics()
RATE_LIMITER = globals().get("SHARED_RATE_LIMITER")
if RATE_LIMITER is None:
    RATE_LIMITER = _rate_limit.RateLimiter(
        public_origin=PUBLIC_SITE.rstrip("/"),
        secret=SECRET,
    )


class Handler(
    _handler_auth.AuthAndSponsorMixin,
    _handler_get.GetRoutesMixin,
    _handler_post.PostRoutesMixin,
    BaseHTTPRequestHandler,
):
    APP = _APP

    def handle_one_request(self):
        self._req_started = time.monotonic()
        self._headers_done = None
        self._body_read_s = 0.0
        self._req_id = _logging_util.new_request_id()
        self._body_consumed = False
        token = _logging_util.set_request_id(self._req_id)
        self._active_request = METRICS.begin_request(self._req_started)
        try:
            super().handle_one_request()
        finally:
            METRICS.end_request(self._active_request)
            _logging_util.reset_request_id(token)

    def log_request(self, code="-", size="-"):
        self._active_request.phase("response")
        started = getattr(self, "_req_started", None)
        latency_ms = round((time.monotonic() - started) * 1000.0, 2) if started is not None else None
        headers_ms = None
        body_ms = 0
        if latency_ms is not None and latency_ms > 1000 and self._headers_done is not None:
            headers_ms = min(latency_ms, (self._headers_done - started) * 1000)
            body_ms = min(latency_ms - headers_ms, self._body_read_s * 1000)
        METRICS.record(getattr(self, "command", ""), getattr(self, "path", ""), code,
                       latency_ms=latency_ms, headers_ms=headers_ms, body_ms=body_ms)
        self.log_access(code, size, latency_ms)

    def log_access(self, code, size, latency_ms):
        route = getattr(self, "path", "").partition("?")[0]
        if route.startswith(ZHIHU_PATH):
            self.log_message("Zhihu authorization request %s", code)
        elif "?" in getattr(self, "requestline", ""):
            self.log_message('"%s %s %s" %s %s', self.command or "-", route or "-", self.request_version, code, size)
        else:
            super().log_request(code, size)

    def parse_request(self):
        if not super().parse_request():
            return False
        self._headers_done = time.monotonic()
        self._active_request.parsed(self.command, self.path)
        limiter = getattr(self.APP, "RATE_LIMITER", None)
        hygiene = _rate_limit.validate_request_hygiene(self.command, self.path, self.headers)
        if hygiene is not None:
            status, code = hygiene
            if limiter is not None:
                limiter.record_hygiene_reject()
            self.reply(status, json.dumps({"error": code}, separators=(",", ":")).encode("utf-8"), close_connection=True)
            self._flush_response()
            return False
        if limiter is not None:
            decision = limiter.check_request(
                self.command,
                self.path,
                self.client_ip(),
                peer_ip=self.client_address[0],
                forwarded_header=self.headers.get("X-Goldbach-Client-IP"),
            )
            if not decision.allowed:
                self.reply_rate_limited(decision)
                self._flush_response()
                return False
        return True

    def _flush_response(self):
        try:
            self.wfile.flush()
        except OSError:
            pass

    def reply_rate_limited(self, decision):
        limiter = getattr(self.APP, "RATE_LIMITER", None)
        client_ip = self.client_ip()
        if limiter is not None and limiter.should_emit_event("rate_limited", client_ip, bucket=decision.bucket):
            _logging_util.emit_event(
                "rate_limited",
                level="WARN",
                bucket=decision.bucket,
                scope=decision.scope,
                method=getattr(self, "command", ""),
                path=getattr(self, "path", "").partition("?")[0][:200],
                ip_hash=_logging_util.hash_client_ip(self.APP.IP_KEY, client_ip),
                retry_after=decision.retry_after,
            )
        err_code = "auth_rate_limited" if decision.bucket == "auth_fail" else "rate_limited"
        payload = json.dumps(
            {
                "error": err_code,
                "bucket": decision.bucket,
                "retry_after": decision.retry_after,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        return self.reply(429, payload, retry_after=decision.retry_after, rate_limit=decision)

    def reply(self, status, body, content_type="application/json", language=None, encoding=None, static=False, cache=None, etag=None, vary=False, retry_after=None, rate_limit=None, close_connection=False, disposition=None, *, reason_phrase=None):
        renewed_cookie = None
        if status == 200 and self.command == "GET" and content_type == "text/html":
            try:
                renewed_cookie, subject = self.APP.ZHIHU.page_session(self.headers)
            except sqlite3.Error:
                subject = None
            try:
                _storage.record_page_view(
                    PAGE_VIEWS_DB, IP_KEY, self.client_ip(), subject=subject,
                    client_kind=_logging_util.classify_client(self.headers.get("User-Agent", "")),
                )
            except sqlite3.Error:
                METRICS.record_sqlite_error()
                _logging_util.emit_event("sqlite_error", level="ERROR", detail="page_view_counter_unavailable")
                self.log_error("Page view counter unavailable")
            if ANALYTICS.enabled:
                event = _analytics.page_event(self.path, self.headers, PROBLEMS, PUBLIC_SITE)
                if event is not None:
                    ANALYTICS.offer(event, self.client_ip())
        limiter = getattr(self.APP, "RATE_LIMITER", None)
        if limiter is not None:
            cmd = getattr(self, "command", "")
            raw_path = getattr(self, "path", "")
            if (status == 401 and _rate_limit.is_auth_protected_route(cmd, raw_path)) or (
                status == 403 and raw_path.partition("?")[0] == "/api/v1/admin/bootstrap"
            ):
                limiter.record_auth_failure(self.client_ip())
        close_conn = close_connection or _control_plane.should_close_unread_body(self, status)
        if close_conn:
            self.close_connection = True
        self._send_reply_status(status, reason_phrase)
        if close_conn:
            self.send_header("Connection", "close")
        if content_type == "text/html":
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
            if renewed_cookie:
                self.send_header("Set-Cookie", renewed_cookie)
        if content_type == "application/json" or content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        if isinstance(vary, str):
            self.send_header("Vary", vary)
        elif static or vary:
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        if rate_limit is not None and rate_limit.limit > 0:
            self.send_header("X-RateLimit-Limit", str(rate_limit.limit))
            self.send_header("X-RateLimit-Remaining", str(rate_limit.remaining))
            self.send_header("X-RateLimit-Reset", str(rate_limit.reset_after))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        req_id = getattr(self, "_req_id", "")
        if req_id:
            self.send_header("X-Request-Id", req_id)
        self.send_header("Cache-Control", cache or ("public, max-age=300" if static else "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if status not in (204, 304):
            self.send_header("Content-Length", str(len(body)))
        if language:
            self.send_header("Content-Language", language)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def public_conditional(self, body, content_type="application/json", encoding=None, cache="public, max-age=10", vary=False, *, etag=None):
        if etag is None:
            etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        validators = {item.strip().removeprefix("W/") for item in self.headers.get("If-None-Match", "").split(",")}
        if etag in validators or "*" in validators:
            return self.reply(304, b"", content_type, cache=cache, etag=etag, vary=vary)
        return self.reply(200, body, content_type, encoding=encoding, cache=cache, etag=etag, vary=vary)

    def public_json_body(self, body, cache="public, max-age=10", *, catalogue=False, reuse_encoding=False):
        # Keep ETag revalidation without allowing a cached public page to outlive a hide.
        if THREE_DB_DIR and self.path.partition("?")[0].rsplit("/", 1)[-1] in {
            "overview", "task", "tasks", "task-page", "task-search", "catalogue-status", "record-manifest",
            "models", "rankings",
        }:
            cache = "public, no-cache"
        compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
        if compress:
            if catalogue:
                body = catalogue_gzip(body)
            elif reuse_encoding and len(body) <= 1024 * 1024:
                body = _gzip_task_listing(body)
            else:
                body = gzip.compress(body, compresslevel=3, mtime=0)
        return self.public_conditional(body, encoding="gzip" if compress else None, cache=cache, vary=True)

    def client_ip(self):
        peer = ipaddress.ip_address(self.client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        if peer.is_loopback:
            forwarded = self.headers.get("X-Goldbach-Client-IP")
            if forwarded:
                try:
                    parsed = ipaddress.ip_address(forwarded.strip())
                    return getattr(parsed, "ipv4_mapped", None) or parsed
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
            payload = {"clicks": clicks, "targets": {"zhihu-outbound": _storage.read_link_click_targets(LINK_CLICKS_DB, "zhihu-outbound")}}
            query = parse_qs(self.path.partition("?")[2])
            if "days" in query:
                raw_days = query["days"][0]
                if not re.fullmatch(r"[1-9][0-9]?", raw_days):
                    return self.reply(400, b'{"error":"invalid days"}')
                payload["daily"] = _storage.read_daily_telemetry(
                    PAGE_VIEWS_DB, LINK_CLICKS_DB, days=int(raw_days), track_keys=TRACK_KEYS
                )
                payload["daily_targets"] = {
                    "zhihu-outbound": _storage.read_daily_link_targets(LINK_CLICKS_DB, "zhihu-outbound", days=int(raw_days))
                }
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


if not THREE_DB_DIR:
    start_background_threads()


if __name__ == "__main__":
    Server(("127.0.0.1", 8443), Handler).serve_forever()
