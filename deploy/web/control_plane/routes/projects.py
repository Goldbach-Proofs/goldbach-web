"""Only opted-in desks expose project endpoints. Participants cannot send CI or review events."""
from collections import OrderedDict
import hashlib
import json
import threading
import time

from ...projects import PROJECTS, ROADMAPS, project_prompt, task_view
from ..errors import StoreError
from ..project_board import page
from ... import project_claims as claims
from ...project_rewards import enrich, review, DEVELOP, REVIEW
from ..project import Project, entries, imports
from .request import Request

PROJECT_OVERVIEW_CACHE_TTL_S = 15.0
PROJECT_OVERVIEW_CACHE_MAX = 64
_PROJECT_CACHE_INIT_LOCK = threading.Lock()


def _project_cache_state(store):
    lock = getattr(store, "_project_overview_lock", None)
    if lock is not None:
        return lock, store._project_overview_cache, store._project_overview_inflight
    with _PROJECT_CACHE_INIT_LOCK:
        lock = getattr(store, "_project_overview_lock", None)
        if lock is None:
            lock = threading.Lock()
            store._project_overview_lock = lock
            store._project_overview_cache = OrderedDict()
            store._project_overview_inflight = {}
        return lock, store._project_overview_cache, store._project_overview_inflight


def _cached_project_overview_json(store, key, builder):
    ttl = float(getattr(store, "_project_overview_cache_ttl_s", PROJECT_OVERVIEW_CACHE_TTL_S) or 0.0)
    pg_enabled = callable(getattr(store, "_pg_task_read_cache_enabled", None)) and store._pg_task_read_cache_enabled()
    if ttl <= 0.0 or not pg_enabled:
        raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return raw, '"' + hashlib.sha256(raw).hexdigest() + '"'

    lock, cache, inflight = _project_cache_state(store)
    now = time.monotonic()
    with lock:
        epoch = getattr(store, "_project_epoch", getattr(store, "_catalogue_epoch", 0))
        entry = cache.get(key)
        if entry is not None and entry[0] == epoch and now < entry[1]:
            cache.move_to_end(key)
            return entry[2], entry[3]
        flight = inflight.get(key)
        if flight is None:
            key_lock = threading.Lock()
            inflight[key] = (key_lock, 1)
        else:
            key_lock = flight[0]
            inflight[key] = (key_lock, flight[1] + 1)
    try:
        with key_lock:
            now = time.monotonic()
            with lock:
                epoch = getattr(store, "_project_epoch", getattr(store, "_catalogue_epoch", 0))
                entry = cache.get(key)
                if entry is not None and entry[0] == epoch and now < entry[1]:
                    cache.move_to_end(key)
                    return entry[2], entry[3]
                start_epoch = epoch
            raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
            done = time.monotonic()
            with lock:
                if getattr(store, "_project_epoch", getattr(store, "_catalogue_epoch", 0)) == start_epoch:
                    cache[key] = (start_epoch, done + ttl, raw, etag)
                    cache.move_to_end(key)
                    while len(cache) > PROJECT_OVERVIEW_CACHE_MAX:
                        cache.popitem(last=False)
            return raw, etag
    finally:
        with lock:
            flight = inflight.get(key)
            if flight is not None:
                if flight[1] <= 1:
                    inflight.pop(key, None)
                else:
                    inflight[key] = (flight[0], flight[1] - 1)


def config(req, slug):
    cfg = PROJECTS.get(slug)
    if not cfg or slug in req.store.hidden_desk_slugs():
        raise StoreError("unknown_project", "Unknown project", status=404)
    return cfg


def progress(store, slug, now):
    with store._read_core() as db:
        tasks = {t["id"]: t for t in entries(db, slug, "task")}
        all_prs = {p["number"]: p for p in entries(db, slug, "pr")}
        pulls = claims.featured(all_prs.values())
        handles = {m["uid"]: m["handle"] for m in entries(db, slug, "member")}
        jobs = {(r["pr"], r["head"]): r for r in entries(db, slug, "dispatch") if r.get("job_id")}
    result = []
    for key in sorted(set(tasks) | set(pulls)):
        task, pr = tasks.get(key), pulls.get(key)
        spec = task or pr["spec"]
        row = {k: spec[k] for k in ("id", "goal", "module", "location", "source", "dependencies", "acceptance")}
        if spec.get("plan"):
            row["plan"] = spec["plan"]
        if task and task.get("report"):
            row["report"] = task["report"]
        if pr and pr["kind"] == "implementation" and pr["spec"].get("report"):
            row["report"] = pr["spec"]["report"]
        row["waiting"] = [d for d in row["dependencies"] if tasks[d]["state"] != "done"]
        if task:
            row.update(issue=task.get("issue"), state=task["state"], proposal=task.get("proposal"),
                       revision=task["revision"])
            if task["state"] == "done":
                row.update(files=task["files"], imports=imports(task), pr=task["delivery"])
            else:
                row.update(claims.summary(task, now))
                row["claimable"] = not row["waiting"]
                row["developers"] = []
                for slot in claims.active(task, now):
                    delivery = all_prs.get(slot.get("delivery"))
                    candidate = dict(handle=handles.get(slot["owner"]), state="claimed")
                    if delivery:
                        candidate.update(pr=delivery["number"], state=delivery["state"])
                        if delivery["state"] == "review":
                            candidate["reward"] = review(delivery, now)
                    row["developers"].append(candidate)
                if not row["developers"]:
                    row["state"] = "blocked" if row["waiting"] else "ready"
        if pr:
            row.update(pr=pr["number"], kind=pr["kind"], state=pr["state"])
            if pr.get("reason"):
                row["reason"] = pr["reason"]
                if pr.get("source_line"):
                    row["source_line"] = pr["source_line"]
        proposal = all_prs.get(row.get("proposal")) or (pr if not task else None)
        if proposal:
            row["architect"] = handles.get(proposal["author"])
        if task and row["state"] not in ("ready", "blocked"):
            if pr:
                row["claimant"] = handles.get(pr["author"])
            elif row.get("developers"):
                row["claimant"] = row["developers"][0]["handle"]
            else:
                row["claimant"] = handles.get(task.get("owner"))
        current = pr or all_prs.get(row.get("pr"))
        if current:
            row["reviewers"] = [handles[int(uid)] for uid, review in current["reviews"].items()
                                if int(uid) in handles and review["decision"] == "approve"]
            receipt = jobs.get((current["number"], current["sha"]))
            if receipt and current["state"] in ("ci", "verified", "merged", "failed"):
                row.update(ci_job=receipt["job_id"], ci_phase=receipt.get("phase"))
        result.append(task_view(slug, PROJECTS[slug], row) if slug in PROJECTS else row)
    return enrich(result, tasks, pulls, now)


def _build_overview_payload(store, slug: str, cfg: dict, *, lang: str, view: str,
                            query: str, stage: str, number: int, task: str, order: str) -> dict:
    board = progress(store, slug, int(time.time())) if cfg["phase"] == "active" else []
    payload = page(board, view, query=query, stage=stage,
                   number=number, task=task, order=order) if view else {"progress": board}
    if view and view != "board":
        return payload
    payload["intervals"] = dict(development=DEVELOP, review=REVIEW)
    if route := ROADMAPS.get(slug, {}).get(lang):
        payload["roadmap"] = route
    return dict(project=slug, **cfg, **payload, prompt=project_prompt(slug, lang),
                guide=project_prompt(slug, lang, full=True))


def overview(req: Request, slug: str):
    cfg = config(req, slug)
    lang = "zh" if req.param("lang") == "zh" else "en"
    view = req.param("view")
    query = req.param("q")
    stage = req.param("lane")
    number = req.int_param("page", 1)
    task = req.param("id")
    order = req.param("sort") or "default"
    builder = lambda: _build_overview_payload(
        req.store, slug, cfg, lang=lang, view=view,
        query=query, stage=stage, number=number, task=task, order=order,
    )
    if callable(getattr(type(req.plane), "_send_conditional_raw_json", None)):
        key = (slug, cfg["phase"], lang, view, query, stage, number, task, order)
        raw, etag = _cached_project_overview_json(req.store, key, builder)
        req.plane._send_conditional_raw_json(req.handler, raw, etag)
        return
    req.send_json(200, builder())


def participant(req: Request, slug: str, action: str):
    cfg = config(req, slug)
    ident = req.plane._authenticate_hard_flag_user(req.handler, require_csrf=True)
    uid = ident.get("github_uid")
    if not uid:
        raise StoreError("github_required", "Sign in with your linked GitHub account", status=403)
    data = req.read_json()
    if not isinstance(data, dict) or set(data) != {"claim": {"task"}, "submit": {"pr"}}.get(action, set()):
        raise StoreError("invalid_fields", "Unexpected project fields")
    if action in ("claim", "submit") and cfg["phase"] != "active":
        raise StoreError("preview", "Claiming is disabled in preview", status=409)
    if action in ("claim", "submit") and slug not in req.plane.project_workers:
        raise StoreError("offline", "Project integration offline", status=503)
    if action == "submit":
        try:
            result = req.plane.project_workers[slug].submit(uid, data["pr"])
        except (ValueError, OSError, KeyError) as exc:
            raise StoreError("github_error", "Unable to validate GitHub PR", status=422) from exc
        return req.send_json(200, result)
    if action == "work":
        # Serve read-only work polls off PlatformStore._lock whenever the member
        # already has a revision or reserved draft, falling back to a non-catalogue
        # write transaction only when reserving a fresh proposal draft ID.
        with req.store._read_core() as db:
            project = Project(db, slug, cfg, int(time.time()), read_only=True)
            result = project.work(uid, allow_create_draft=False)
        if result is not None:
            return req.send_json(200, result)
    with req.store._tx(catalogue=False, project=True):
        project = Project(req.store._conn, slug, cfg, int(time.time()))
        if action == "join":
            project.join(uid, ident["handle"])
        elif action == "heartbeat":
            project.renew(uid)
        elif action == "claim":
            project.claim(uid, data["task"])
        result = project.work(uid)
    req.send_json(200, result)
