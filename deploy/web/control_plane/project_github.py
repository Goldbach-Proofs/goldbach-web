"""Repository-scoped GitHub App transport. No participant URLs or tokens."""
import base64
import json
import os
import re
import threading
import time
import urllib.request

from ..projects import CI_LIMITS
from .project import require, valid_module


PERMISSIONS = {"contents": "write", "pull_requests": "read", "checks": "write",
               "actions": "write", "issues": "write"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(path, token, method="GET", data=None):
    req = urllib.request.Request("https://api.github.com/" + path,
        data=None if data is None else json.dumps(data).encode(), method=method,
        headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json",
                 "X-GitHub-Api-Version": "2026-03-10", "Authorization": "Bearer " + token})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
        return json.load(response)


def jwt(app_id, key, now):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    def encode(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    claims = dict(iss=str(app_id), iat=now-60, exp=now+480)
    msg = encode(b'{"alg":"RS256","typ":"JWT"}') + b"." + encode(json.dumps(claims).encode())
    signer = serialization.load_pem_private_key(base64.b64decode(key, validate=True), password=None)
    return (msg + b"." + encode(signer.sign(msg, padding.PKCS1v15(), hashes.SHA256()))).decode()


class GitHub:
    def __init__(self, repo):
        self.repo = repo
        self.app_id = int(os.environ["GOLDBACH_PROJECT_APP_ID"])
        self.installation = int(os.environ["GOLDBACH_PROJECT_INSTALLATION_ID"])
        self.lock = threading.Lock()
        self.refresh = 0
        self.bot_id = None

    def issue_bot_id(self):
        # Issues can omit performed_via_github_app. Resolve the bot once via
        # the signed app identity, never from a contributor-supplied login.
        with self.lock:
            if self.bot_id is None:
                auth = jwt(self.app_id, os.environ["GOLDBACH_PROJECT_KEY_B64"], int(time.time()))
                app = request("app", auth)
                require(app["id"] == self.app_id and re.fullmatch(r"[a-zA-Z0-9-]+", app["slug"]), "wrong_app")
                bot = request("users/" + app["slug"] + "%5Bbot%5D", self.token)
                require(bot["type"] == "Bot" and bot["login"] == app["slug"] + "[bot]"
                        and type(bot["id"]) is int and bot["id"] > 0, "wrong_bot")
                self.bot_id = bot["id"]
            return self.bot_id

    def check_installation(self):
        workflow = self("actions/workflows/project-desk.yml")
        require(workflow["path"] == ".github/workflows/project-desk.yml"
                and workflow["state"] == "active", "inactive_verifier")
        main_revision(self)

    def __call__(self, path, method="GET", data=None):
        with self.lock:
            now = int(time.time())
            if now >= self.refresh:
                auth = jwt(self.app_id, os.environ["GOLDBACH_PROJECT_KEY_B64"], now)
                reply = request(f"app/installations/{self.installation}/access_tokens", auth,
                                "POST", {"repositories": [self.repo.split("/")[1]], "permissions": PERMISSIONS})
                require([r["full_name"] for r in reply["repositories"]] == [self.repo], "wrong_repository")
                require(all(reply["permissions"].get(k) == v for k, v in PERMISSIONS.items()), "missing_permissions")
                self.token = reply["token"]
                self.refresh = now + 3000
        return request(f"repos/{self.repo}/{path}", self.token, method, data)


def main_revision(read):
    main = read("git/ref/heads/main")
    require(main.get("ref") == "refs/heads/main" and main["object"]["type"] == "commit", "missing_main")
    return main["object"]["sha"]


def compatible_base(read, original, current, root):
    """Match the project gate and reconciler. Allow unrelated Lean additions and new task notices."""
    if original == current:
        return True
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (original, current)):
        return False
    diff = read(f"compare/{original}...{current}")
    files, commits = diff.get("files") or [], diff.get("commits") or []
    # A compare response may omit files beyond 300 or commits beyond 250.
    if not (diff.get("status") == "ahead" and 0 < len(files) < 300 and
            diff.get("total_commits") == len(commits) < 250 and commits and
            diff["base_commit"]["sha"] == diff["merge_base_commit"]["sha"] == original and
            commits[-1]["sha"] == current):
        return False
    for change in files:
        path = change.get("filename", "")
        if change.get("status") != "added" or change.get("previous_filename"):
            return False
        if re.fullmatch(r"research/projects/[a-z0-9-]+/tasks/T[0-9]{6}\.json", path):
            continue
        if (not re.fullmatch(r"lean/Conjectures/[A-Za-z][A-Za-z0-9_]*/(?:[A-Za-z][A-Za-z0-9_]*/)*[A-Za-z][A-Za-z0-9_]*\.lean", path)
                or path.casefold().startswith(root.casefold() + "/")):
            return False
    return True


def check_available(api, base, root, module):
    """Check existing modules including historic files outside the project registry."""
    require(valid_module(module), "invalid_module")
    tree = base
    for part in [*root.split("/"), None]:
        listing = api("git/trees/" + tree)
        require(not listing["truncated"], "incomplete_tree")
        if part is None:
            names = {entry["path"].casefold() for entry in listing["tree"]}
            require(names.isdisjoint({module.casefold(), module.casefold()+".lean"}), "module_taken")
            return
        entry = next((e for e in listing["tree"] if e["path"] == part), None)
        if not entry:
            return
        require(entry["mode"] == "040000", "invalid_root")
        tree = entry["sha"]


def snapshot(api, slug, root, pr, uid):
    """Read only regular additions from the exact PR tree, including modes absent from /files."""
    n, head = pr["number"], pr["head"]["sha"]
    require(pr["user"]["id"] == uid and pr["base"]["ref"] == "main" and
            pr["state"] == "open" and not pr["draft"], "wrong_author_or_base")
    require(0 < pr["changed_files"] <= CI_LIMITS["files"] and re.fullmatch("[0-9a-f]{40}", head), "invalid_size_or_head")
    files = api(f"pulls/{n}/files?per_page=100")
    require(len(files) == pr["changed_files"] and all(i["status"] == "added" for i in files), "not_append_only")
    proposal = len(files) == 1 and re.fullmatch(
        rf"research/projects/{re.escape(slug)}/tasks/T[0-9]{{6,12}}\.json", files[0]["filename"])
    trees = {}
    for item in files:
        path = item["filename"]
        require(proposal or (path.startswith(root+"/") and path.endswith(".lean")), "invalid_path")
        tree = head
        for part in path.split("/"):
            if tree not in trees:
                require(len(trees) < 40, "too_many_directories")
                result = api("git/trees/" + tree)
                require(not result["truncated"], "incomplete_tree")
                trees[tree] = {i["path"]: i for i in result["tree"]}
            entry = trees[tree].get(part)
            require(entry, "stale_revision")
            tree = entry["sha"]
        require(tree == item["sha"] and entry["mode"] == "100644", "not_regular_file")
        item["mode"] = entry["mode"]
    spec = None
    if proposal:
        require(entry["size"] <= 24000, "spec_too_large")
        blob = api("git/blobs/" + tree)
        require(blob["encoding"] == "base64" and blob["sha"] == tree)
        spec = json.loads(base64.b64decode(blob["content"]))
        require(isinstance(spec, dict) and spec.get("kind") == "proposal", "invalid_spec")
    module = spec.get("module") if proposal else files[0]["filename"][len(root)+1:].split("/")[0].removesuffix(".lean")
    check_available(api, main_revision(api), root, module)
    require(api(f"pulls/{n}")["head"]["sha"] == head, "stale_revision")
    return files, spec
