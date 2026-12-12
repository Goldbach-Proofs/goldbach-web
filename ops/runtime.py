"""Run one release on a private loopback port, with immutable data per request."""
import base64
import datetime
import gzip
import hashlib
import hmac
import importlib.util
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from content import compare, source
from phase1_gate import Gate
from phase1_writer import timed
from compose.banner import staging_banner
import re

WEB = Path(__file__).resolve().parents[1] / "deploy"
sys.path.insert(0,str(WEB))
from web import static_release
from web.dep_overlay import OVERLAY_VERSION, build_dependency_overlay, load_dependency_overlay
from web.graph import (
    build_fact_graph_db,
    build_live_graph_index,
    query_graph_summary,
    query_live_graph_summary,
    query_live_subgraph,
    query_subgraph,
)
from web.logging_util import classify_client, get_jsonl_logger, hash_client_ip
from web.registry import build_registry_payload, render_cli_bytes
POOL = Path(os.environ["DATA_ROOT"])
STATE = Path(os.environ["RELEASE_ROOT"])
STAGING = os.environ["WEB_ENV"] == "staging"
guard = threading.RLock()
dispatch_timing = threading.local()
VERSIONS_SLOTS = threading.BoundedSemaphore(4)
generation = None
handler = None
current_app = None
# hold closes the writer and clears current_app. Keep only the process-local
# limiter across reopen, never the stopped application or its DB connections.
writer_limiter = None
analytics_route = None


def _build_access_logger():
    return get_jsonl_logger("web.access", "access.jsonl")


# The maintenance and read-only paths never start the full application.
ACCESS_LOGGER = None
phase1 = Gate(Path(os.environ["STATE_DIRECTORY"]), os.environ["WEB_ENV"], os.environ["SITE_SHA"],
              os.environ["PUBLIC_ORIGIN"], Path(os.environ["CREDENTIALS_DIRECTORY"]), lambda: _active_slot(),
              writer_factory=lambda root: _start_writer(root))


def _active_slot():
    statusfile = STATE / "status.json"
    try:
        return json.loads(statusfile.read_bytes()).get("active_slot")
    except (OSError, ValueError):
        return None


def _prune_cache_files(cache_dir, pattern, keep=4):
    try:
        items = sorted(cache_dir.glob(pattern), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for expired in items[keep:]:
            expired.unlink(missing_ok=True)
    except OSError:
        pass


def _git_head_commit(git_dir):
    for ref in ("refs/remotes/origin/main", "refs/heads/main", "HEAD"):
        try:
            sha = subprocess.check_output(
                [
                    "git", "--no-replace-objects", "--git-dir", str(git_dir),
                    "rev-parse", "--verify", f"{ref}^{{commit}}",
                ],
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).decode("ascii").strip()
            if re.fullmatch(r"[a-f0-9]{40}", sha):
                return sha
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _resolve_runtime_overlay(snapshot, catalogue_rev):
    """Load dependency-overlay.json from snapshot, upgrading from objects.git when missing or behind main."""
    existing = load_dependency_overlay(snapshot)
    git_mirror = POOL / "objects.git"
    state_dir = os.getenv("STATE_DIRECTORY")
    head_sha = _git_head_commit(git_mirror) if git_mirror.exists() else None
    target_sha = head_sha or (catalogue_rev if re.fullmatch(r"[a-f0-9]{40}", catalogue_rev or "") else None)

    if existing is not None:
        is_fresh = existing.get("version") == OVERLAY_VERSION and existing.get("source_sha") == target_sha
        if is_fresh or not state_dir or not git_mirror.exists() or not target_sha:
            return existing, False
    elif not state_dir or not git_mirror.exists() or not target_sha:
        return None, False

    cache_dir = Path(state_dir) / "overlay-cache"
    cache_name = (
        f"overlay-{catalogue_rev[:16]}.json"
        if target_sha == catalogue_rev
        else f"overlay-{catalogue_rev[:12]}-{target_sha[:12]}.json"
    )
    cached_path = cache_dir / cache_name
    try:
        if cached_path.is_file():
            data = json.loads(cached_path.read_bytes())
            if isinstance(data, dict) and data.get("version") == OVERLAY_VERSION and data.get("source_sha") == target_sha:
                return data, True
        gaps_doc = json.loads((snapshot / "gaps.json").read_bytes()) if (snapshot / "gaps.json").is_file() else {}
        problems_doc = json.loads((snapshot / "problems.json").read_bytes()) if (snapshot / "problems.json").is_file() else {}
        overlay = build_dependency_overlay(git_mirror, target_sha, gaps_doc, problems_doc)
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_dir / f".overlay-{target_sha[:16]}-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
        tmp_path.write_bytes(json.dumps(overlay, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        os.replace(tmp_path, cached_path)
        _prune_cache_files(cache_dir, "overlay-*.json", keep=4)
        return overlay, True
    except Exception as exc:
        print(f"Warning: runtime dependency overlay fallback skipped for {target_sha[:12]}: {exc}", file=sys.stderr)
        return (existing, False) if existing is not None else (None, False)


def request_handler():
    started = time.monotonic()
    site = phase1.running_writer()
    if site is None:
        site = phase1.handoff_handler(guard)
    if site is None:
        # Opening, changing or retiring a site still requires exclusive lifecycle access.
        with guard:
            site = phase1.current()
    dispatch_timing.lookup = (started, time.monotonic())
    return site


def legacy_request_handler():
    """Retain the old stack for isolated compatibility tests, never as a fallback."""
    return _load_site((POOL / "current").resolve(strict=True), None)


def _start_writer(root):
    def stop():
        global current_app, handler, generation
        with guard:
            app = current_app
            current_app = handler = generation = None
        if app is not None:
            app.stop_background_threads(timeout=None)

    site = _load_site(root / "catalogue", root / "work")
    return site, stop


def _load_site(snapshot, work):
    global generation, handler, current_app, ACCESS_LOGGER, writer_limiter
    if ACCESS_LOGGER is None:
        ACCESS_LOGGER = _build_access_logger()
    with guard:
        if generation == (snapshot, work):
            return handler
        old_app = current_app
        verified_imports_path=snapshot/"verified-imports.json"
        verified_imports_raw=verified_imports_path.read_bytes() if verified_imports_path.exists() else None
        verified_imports_map=json.loads(verified_imports_raw) if verified_imports_raw else {}
        verified_imports_gz=gzip.compress(verified_imports_raw,compresslevel=6,mtime=0) if verified_imports_raw is not None else None
        catalogue_rev=(snapshot/"revision").read_text(encoding="ascii").strip() if (snapshot/"revision").exists() else snapshot.name
        if work is None:
            runtime_overlay, overlay_from_fallback = _resolve_runtime_overlay(snapshot, catalogue_rev)
        else:
            # Use the approved graph and overlay, never a different moving Git head.
            from web.desk.three_db_lifecycle import Lifecycle
            from web.control_plane.three_db import callback_reader
            from serve_sqlite_3db import catalogue
            runtime_overlay, overlay_from_fallback = None, False
            with timed("lifecycle_recovery"):
                Lifecycle(work).recover()
            with timed("catalogue_load"):
                with callback_reader(work) as reader:
                    documents = catalogue(reader._conn, snapshot)
        spec=importlib.util.spec_from_file_location("goldbach_site",WEB/"server.py")
        app=importlib.util.module_from_spec(spec)
        app.ANALYTICS_ROUTE=analytics_route
        if analytics_route is not None and old_app is not None:
            app.SHARED_ANALYTICS=getattr(old_app, 'ANALYTICS', None)
        if work is not None:
            app.THREE_DB_DIR = work
            app.MERGED_CATALOGUES = documents
            app.DESK_CATALOGUE = lambda db, slug: catalogue(db, snapshot, include_desks=(slug,))
            app.SHARED_RATE_LIMITER = writer_limiter
        elif old_app is not None and hasattr(old_app, "RATE_LIMITER"):
            app.SHARED_RATE_LIMITER = old_app.RATE_LIMITER
        app.DATA_SNAPSHOT=snapshot
        app.VERIFIED_IMPORTS_MAP=verified_imports_map
        if overlay_from_fallback and runtime_overlay is not None:
            app.DEPENDENCY_OVERLAY_OVERRIDE=runtime_overlay
        try:
            with timed("application_import"):
                spec.loader.exec_module(app)
            proof_base_rev_path=snapshot/"proof-base-revision"
            if proof_base_rev_path.exists():
                proof_base_rev=proof_base_rev_path.read_text(encoding="ascii").strip()
            elif verified_imports_raw is not None:
                proof_base_rev=hashlib.sha256(verified_imports_raw).hexdigest()[:16]
            else:
                proof_base_rev=None
            graph_db_path = (work or snapshot) / "fact-graph.sqlite"
            need_cached_graph = (not graph_db_path.is_file()) or (overlay_from_fallback and runtime_overlay is not None)
            if work is None and need_cached_graph and os.getenv("STATE_DIRECTORY"):
                cache_dir=Path(os.environ["STATE_DIRECTORY"])/"graph-cache"
                try:
                    cache_dir.mkdir(parents=True,exist_ok=True)
                    suffix = "-ov" if (overlay_from_fallback and runtime_overlay is not None) else ""
                    cached_graph=cache_dir/f"fact-graph-{catalogue_rev[:16]}{suffix}.sqlite"
                    if not cached_graph.is_file():
                        gaps_doc=json.loads((snapshot/"gaps.json").read_bytes()) if (snapshot/"gaps.json").is_file() else {}
                        problems_doc=json.loads((snapshot/"problems.json").read_bytes()) if (snapshot/"problems.json").is_file() else {}
                        tmp_graph=cache_dir/f".fact-graph-{catalogue_rev[:16]}-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
                        build_fact_graph_db(tmp_graph,gaps_doc,problems_doc,verified_imports_map,overlay=runtime_overlay)
                        os.replace(tmp_graph,cached_graph)
                        _prune_cache_files(cache_dir, "fact-graph-*.sqlite", keep=4)
                    graph_db_path=cached_graph
                except (OSError,ValueError):
                    pass
            registry_bytes=json.dumps(build_registry_payload(
                origin=os.environ["PUBLIC_ORIGIN"],
                cli_path=None,
                snapshot_dir=snapshot,
                verified_imports=verified_imports_map,
            )).encode("utf-8")
            if work is not None:
                app.start_background_threads()
        except Exception:
            if work is not None and hasattr(app, "CONTROL_PLANE"):
                if hasattr(app, "stop_background_threads"):
                    app.stop_background_threads(timeout=None)
                else:
                    app.CONTROL_PLANE.close()
            elif hasattr(app, "stop_background_threads"):
                if getattr(app, 'SHARED_ANALYTICS', None) is None:
                    app.stop_background_threads()
                else:
                    app.stop_background_threads(close_analytics=False)
            raise

        def live_graph_overlay(task_id, desk_slug):
            desk_obj=app.DESKS.get(desk_slug)
            if desk_obj is None:
                return None
            try:
                counts=app.desk_claim_counts(desk_obj).get(task_id, (0, 0))
                return {"active_claims": counts[0], "pending_verifications": counts[1]}
            except Exception:
                return None

        live_graph_lock = threading.Lock()
        live_graph_state = {"key": None, "index": None}

        def get_live_graph_index():
            desks = getattr(app, "DESKS", None)
            if not desks:
                return None
            cache = getattr(app, "BOARD_CACHE", None)
            cp = getattr(app, "CONTROL_PLANE", None)
            cp_vi = 0
            if cp is not None:
                try:
                    cp_vi = int(cp.store.overview().get("verified_imports_count", 0))
                except Exception:
                    cp_vi = 0
            key = (
                tuple(
                    (slug, d, len(d.gaps), cache.gen.get(d, 0) if cache is not None else 0)
                    for slug, d in sorted(desks.items())
                ),
                cp_vi,
            )
            with live_graph_lock:
                if live_graph_state["key"] == key and live_graph_state["index"] is not None:
                    return live_graph_state["index"]
            idx = build_live_graph_index(desks, verified_imports_count=len(verified_imports_map) + cp_vi)
            with live_graph_lock:
                live_graph_state["key"] = key
                live_graph_state["index"] = idx
            return idx

        class Site(app.Handler):
            @staticmethod
            def warm_board():
                app.board_snapshot(app.DESK)

            def handle_one_request(self):
                lookup = getattr(dispatch_timing, "lookup", None)
                dispatch_timing.lookup = None
                # Only the first request on a connection goes through writer admission.
                self._lookup_ms = self._admission_ms = None
                if lookup is not None:
                    start, ready = lookup
                    self._lookup_ms = round((ready - start) * 1000, 2)
                    self._admission_ms = round((time.monotonic() - ready) * 1000, 2)
                return super().handle_one_request()

            def log_request(self, code="-", size="-"):
                super().log_request(code, size)
                if ACCESS_LOGGER is not None:
                    try:
                        raw_path = getattr(self, "path", "") or ""
                        route = raw_path.partition("?")[0]
                        if route.startswith(app.ZHIHU_PATH):
                            route = app.ZHIHU_PATH + "/*"
                        desk_slug = None
                        try:
                            _, _, slug = self.scope(route)
                            desk_slug = slug
                        except Exception:
                            pass
                        started = getattr(self, "_req_started", None)
                        latency_ms = round((time.monotonic() - started) * 1000.0, 2) if started is not None else None
                        status_code = int(code) if isinstance(code, int) or (isinstance(code, str) and code.isdigit()) else str(code)
                        ip_hash = None
                        try:
                            ip_hash = hash_client_ip(app.IP_KEY, self.client_ip())
                        except Exception:
                            pass
                        resp_bytes = getattr(self, "_resp_bytes", None)
                        if resp_bytes is None and (isinstance(size, int) or (isinstance(size, str) and size.isdigit())):
                            resp_bytes = int(size)
                        record = {
                            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "request_id": getattr(self, "_req_id", ""),
                            "method": getattr(self, "command", ""),
                            "path": route,
                            "desk": desk_slug,
                            "client_kind": classify_client(self.headers.get("User-Agent", "") if hasattr(self, "headers") and self.headers else ""),
                            "ip_hash": ip_hash,
                            "status": status_code,
                            "latency_ms": latency_ms,
                            "handler_lookup_ms": getattr(self, "_lookup_ms", None),
                            "writer_admission_ms": getattr(self, "_admission_ms", None),
                            "bytes": resp_bytes,
                            "env": os.environ["WEB_ENV"],
                            "site_revision": os.environ["SITE_SHA"],
                        }
                        ACCESS_LOGGER.info(json.dumps(record, separators=(",", ":")))
                    except Exception:
                        pass

            def end_headers(self):
                if STAGING: self.send_header("X-Robots-Tag","noindex, nofollow")
                super().end_headers()

            def parse_request(self):
                if not super().parse_request(): return False
                if STAGING:
                    limiter = getattr(app, "RATE_LIMITER", None)
                    if limiter is not None:
                        auth_decision = limiter.check_auth_blocked(self.client_ip())
                        if not auth_decision.allowed:
                            self.reply_rate_limited(auth_decision)
                            self._flush_response()
                            return False
                    secret=(Path(os.environ["CREDENTIALS_DIRECTORY"])/"staging-basic").read_bytes().strip()
                    expected=b"Basic "+base64.b64encode(secret)
                    supplied_auth = self.headers.get("Authorization","").encode()
                    supplied_staging = self.headers.get("X-Goldbach-Staging-Auth","").encode()
                    if not secret or not (
                        hmac.compare_digest(supplied_auth, expected)
                        or hmac.compare_digest(supplied_staging, expected)
                    ):
                        if limiter is not None:
                            limiter.record_auth_failure(self.client_ip())
                        self.send_response(401); self.send_header("WWW-Authenticate",'Basic realm="Goldbach staging"')
                        self.send_header("Cache-Control","no-store"); self.end_headers()
                        return False
                return True

            def reply(self,status,body,content_type="application/json",*args,**kwargs):
                textual=content_type.startswith("text/") or content_type in ("application/javascript","application/json")
                rewrite_origin=textual and (content_type not in ("text/plain","application/json") or self.path.split("?")[0].endswith(("/join.txt","/join-zh.txt")))
                inject_html=content_type=="text/html"
                encoding=args[1] if len(args)>1 else kwargs.get("encoding")
                if (rewrite_origin or inject_html) and status==200 and encoding in (None,"gzip"):
                    if encoding=="gzip": body=gzip.decompress(body)
                    origin=os.environ["PUBLIC_ORIGIN"].rstrip("/").encode()
                    if rewrite_origin:
                        body=body.replace(b"https://www.movan.tech/goldbach/",origin+b"/").replace(b"https://www.goldbach.tech/",origin+b"/")
                    if inject_html:
                        footer=b'<footer><a href="/versions">Git versions / '+ '版本对比'.encode()+b'</a></footer>'
                        if STAGING:
                            if os.getenv("PUBLIC_SNAPSHOT_DB"):
                                body=body.replace(b"</head>", b'<meta name="goldbach-public-snapshot" content="independent"></head>',1)
                            banner=staging_banner(os.getenv("PUBLIC_SNAPSHOT_DB"))
                            body=re.sub(rb"<body(?:\s[^>]*)?>",lambda m:m.group()+banner,body,count=1,flags=re.I)
                        body=body.replace(b"</body>",footer+b"</body>") if b"</body>" in body else body+footer
                    if encoding=="gzip": body=gzip.compress(body,mtime=0)
                self._resp_bytes = 0 if (self.command == "HEAD" or status == 304) else len(body)
                return super().reply(status,body,content_type,*args,**kwargs)

            def do_GET(self):
                url=urlsplit(self.path)
                if url.path=="/health":
                    status,frontend=static_release.health(os.environ["SITE_SHA"])
                    payload={
                        **frontend,
                        "environment":os.environ["WEB_ENV"],
                        "site_revision":os.environ["SITE_SHA"],
                        "catalogue_revision":catalogue_rev,
                        "proof_base_revision":proof_base_rev,
                    }
                    if work is not None:
                        backend = "postgresql" if hasattr(app.CONTROL_PLANE.store._conn, "pg") else "sqlite"
                        payload.update(maintenance=False, writes_enabled=True, mode="three-db-readwrite", core_database=backend)
                    slot=_active_slot()
                    if slot:
                        payload["active_slot"]=slot
                    cp=getattr(app,"CONTROL_PLANE",None)
                    if cp is not None:
                        payload["control_plane"]=cp.health_summary()
                    return self.reply(status,json.dumps(payload).encode())
                if url.path in ("/api/tools","/api/skills"):
                    return self.reply(200,registry_bytes)
                if url.path=="/api/graph/summary":
                    q=parse_qs(url.query)
                    desk_filter=q.get("desk",[None])[0]
                    try:
                        limit=max(1,min(int(q.get("limit",["20"])[0]),100))
                    except ValueError:
                        return self.reply(400,b'{"error":"invalid_limit"}')
                    if work is not None and desk_filter and desk_filter not in app.DESKS:
                        return self.reply(404,b'{"error":"unknown_desk"}')
                    live_idx = get_live_graph_index()
                    if live_idx is not None:
                        return self.reply(200,json.dumps(query_live_graph_summary(
                            live_idx,desk=desk_filter,limit=limit,live_overlay=live_graph_overlay
                        )).encode())
                    if not graph_db_path.is_file():
                        return self.reply(503,b'{"error":"fact_graph_unavailable"}')
                    return self.reply(200,json.dumps(query_graph_summary(
                        graph_db_path,desk=desk_filter,limit=limit,live_overlay=live_graph_overlay
                    )).encode())
                if url.path=="/api/graph/subgraph":
                    q=parse_qs(url.query)
                    root_id=q.get("root",[""])[0].strip()
                    if not root_id or len(root_id)>160:
                        return self.reply(400,b'{"error":"missing_or_invalid_root"}')
                    try:
                        depth=int(q.get("depth",["2"])[0])
                        limit=int(q.get("limit",["80"])[0])
                    except ValueError:
                        return self.reply(400,b'{"error":"invalid_graph_params"}')
                    live_idx = get_live_graph_index()
                    if live_idx is not None:
                        payload=query_live_subgraph(live_idx,root_id,depth=depth,limit=limit,live_overlay=live_graph_overlay)
                    elif graph_db_path.is_file():
                        payload=query_subgraph(graph_db_path,root_id,depth=depth,limit=limit,live_overlay=live_graph_overlay)
                    else:
                        return self.reply(503,b'{"error":"fact_graph_unavailable"}')
                    if payload is None:
                        return self.reply(404,b'{"error":"task_not_found"}')
                    return self.reply(200,json.dumps(payload).encode())
                if url.path=="/downloads/goldbach-cli/goldbach.py":
                    cli_bytes = render_cli_bytes(None, os.environ["PUBLIC_ORIGIN"])
                    return self.reply(200, cli_bytes, "text/plain")
                if url.path=="/versions": return self.reply(200,(WEB/"versions.html").read_bytes(),"text/html")
                if url.path=="/verified-imports.json":
                    cp=getattr(app,"CONTROL_PLANE",None)
                    cp_has_overlay=cp is not None and cp.store.overview().get("verified_imports_count",0)>0
                    if cp_has_overlay:
                        from web.control_plane.bridge import merge_verified_imports_bytes
                        raw=merge_verified_imports_bytes(verified_imports_map,cp.store)
                        compress=app.accepts_gzip(self.headers.get("Accept-Encoding",""))
                        body=gzip.compress(raw,compresslevel=6,mtime=0) if compress else raw
                    else:
                        raw = verified_imports_raw if verified_imports_raw is not None else b"{}"
                        compress=app.accepts_gzip(self.headers.get("Accept-Encoding",""))
                        body=(verified_imports_gz if verified_imports_gz is not None else gzip.compress(raw,compresslevel=6,mtime=0)) if compress else raw
                    return self.public_conditional(body,encoding="gzip" if compress else None,cache="public, max-age=60",vary=True)
                if url.path=="/release-status":
                    statusfile=STATE/"status.json"
                    current=json.loads(statusfile.read_bytes()) if statusfile.exists() else {}
                    return self.reply(200,json.dumps(dict(current,environment=os.environ["WEB_ENV"],serving_sha=os.environ["SITE_SHA"],data_sha=snapshot.name,catalogue_revision=catalogue_rev,proof_base_revision=proof_base_rev)).encode())
                if url.path in ("/api/versions/diff","/api/versions/source"):
                    if not VERSIONS_SLOTS.acquire(blocking=False):
                        return self.reply(429, b'{"error":"versions_busy"}', retry_after=3)
                    try:
                        q=parse_qs(url.query); db=POOL/"objects.git"
                        try:
                            if url.path.endswith("/source"):
                                return self.reply(200,source(db,q["ref"][0],q["path"][0]),"text/plain")
                            result=compare(db,q["base"][0],q["head"][0],q.get("path",[None])[0],int(q.get("offset",["0"])[0]))
                            return self.reply(200,json.dumps(result).encode())
                        except (ValueError,KeyError,subprocess.SubprocessError):
                            return self.reply(400,b'{"error":"Invalid or unavailable revision or path"}')
                    finally:
                        VERSIONS_SLOTS.release()
                return super().do_GET()
            do_HEAD=do_GET
        handler = Site
        generation = (snapshot, work)
        current_app = app
        if work is not None:
            writer_limiter = app.RATE_LIMITER
        if old_app is not None and hasattr(old_app, "stop_background_threads"):
            try:
                if analytics_route is None:
                    old_app.stop_background_threads()
                else:
                    old_app.stop_background_threads(close_analytics=False)
            except Exception:
                pass
        return handler


class Server(ThreadingHTTPServer):
    request_queue_size=128
    def finish_request(self,request,address):
        request.settimeout(30)
        request_handler()(request,address,self)


def serve():
    request_handler()
    with Server(("127.0.0.1",0),None) as server:
        print(server.server_port,flush=True)
        server.serve_forever()


if __name__=="__main__":
    serve()
