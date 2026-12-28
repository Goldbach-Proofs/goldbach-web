"""Only opted-in desks expose project endpoints. Participants cannot send CI or review events."""
import time

from ...projects import PROJECTS, project_prompt
from ..errors import StoreError
from ..project import Project
from .request import Request


def config(req, slug):
    cfg = PROJECTS.get(slug)
    if not cfg or slug in req.store.hidden_desk_slugs():
        raise StoreError("unknown_project", "Unknown project", status=404)
    return cfg


def overview(req: Request, slug: str):
    cfg = config(req, slug)
    lang = "zh" if req.param("lang") == "zh" else "en"
    req.send_json(200, dict(project=slug, **cfg, prompt=project_prompt(slug, lang),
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
