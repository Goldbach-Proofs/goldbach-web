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
    if set(data) != ({"task"} if action == "claim" else set()):
        raise StoreError("invalid_fields", "Unexpected project fields")
    if action == "claim" and cfg["phase"] != "active":
        raise StoreError("preview", "Claiming is disabled in preview", status=409)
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
