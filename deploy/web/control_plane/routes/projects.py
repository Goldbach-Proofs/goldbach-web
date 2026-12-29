"""Only opted-in desks expose project endpoints. Participants cannot send CI or review events."""
import json
import time

from ...projects import PROJECTS, project_prompt
from ..errors import StoreError
from ..project import Project, entries, imports
from .request import Request


def config(req, slug):
    cfg = PROJECTS.get(slug)
    if not cfg or slug in req.store.hidden_desk_slugs():
        raise StoreError("unknown_project", "Unknown project", status=404)
    return cfg


def progress(store, slug, now):
    with store._read_core() as db:
        tasks = {t["id"]: t for t in entries(db, slug, "task")}
        pulls = {p["task"]: p for p in entries(db, slug, "pr") if p["state"] not in ("closed", "merged")}
        runs = {(json.loads(r["review"])["pr"], r["head"]): r["run"]
                for r in entries(db, slug, "dispatch") if r.get("run")}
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
            row.update(issue=task["issue"], state=task["state"])
            if task["state"] == "done":
                row.update(files=task["files"], imports=imports(task), pr=task["delivery"])
            elif task["state"] == "published" or (task["until"] <= now and not task.get("delivery")):
                row["state"] = "blocked" if row["waiting"] else "ready"
        if pr:
            row.update(pr=pr["number"], kind=pr["kind"], state=pr["state"])
            if pr["kind"] == "implementation" and pr["state"] in ("ci", "verified", "failed"):
                row["ci_run"] = runs.get((pr["number"], pr["sha"]))
        result.append(row)
    return result


def overview(req: Request, slug: str):
    cfg = config(req, slug)
    lang = "zh" if req.param("lang") == "zh" else "en"
    board = progress(req.store, slug, int(time.time())) if cfg["phase"] == "active" else []
    req.send_json(200, dict(project=slug, **cfg, progress=board, prompt=project_prompt(slug, lang),
                            guide=project_prompt(slug, lang, full=True)))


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
    with req.store._tx():
        project = Project(req.store._conn, slug, cfg, int(time.time()))
        if action == "join":
            project.join(uid, ident["handle"])
        elif action == "heartbeat":
            project.renew(uid)
        elif action == "claim":
            project.claim(uid, data["task"])
        result = project.work(uid)
    req.send_json(200, result)
