"""Repository-scoped GitHub App transport. No participant URLs or tokens."""
import base64
from collections import OrderedDict
import http.client
import io
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request

from ..projects import CI_LIMITS
from .project import require, valid_module


PERMISSIONS = {"contents": "write", "pull_requests": "read"}
GITHUB_API_HOST = "api.github.com"
_GITHUB_POOL_SIZE = 4
_GITHUB_POOL_IDLE_S = 45.0
_TREE_CACHE_MAX = 256
_IMMUTABLE_TREE_RE = re.compile(r"git/trees/[0-9a-f]{40}")
_RETRYABLE_KEEPALIVE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _KeepAlivePool:
    """Small thread-safe HTTP/1.1 keep-alive pool for idempotent GitHub GET calls."""

    def __init__(self, host: str = GITHUB_API_HOST, *, max_size: int = _GITHUB_POOL_SIZE,
                 max_idle_s: float = _GITHUB_POOL_IDLE_S, timeout: float = 15.0):
        self.host = host
        self.max_size = max_size
        self.max_idle_s = max_idle_s
        self.timeout = timeout
        self._lock = threading.Lock()
        self._idle: list[tuple[http.client.HTTPSConnection, float]] = []
        self._ctx = ssl.create_default_context()

    def _new_conn(self) -> http.client.HTTPSConnection:
        return http.client.HTTPSConnection(self.host, 443, timeout=self.timeout, context=self._ctx)

    def acquire(self, *, allow_reuse: bool) -> tuple[http.client.HTTPSConnection, bool]:
        if allow_reuse:
            now = time.monotonic()
            stale: list[http.client.HTTPSConnection] = []
            chosen: http.client.HTTPSConnection | None = None
            with self._lock:
                while self._idle:
                    conn, ts = self._idle.pop()
                    if now - ts < self.max_idle_s:
                        chosen = conn
                        break
                    stale.append(conn)
            for conn in stale:
                try:
                    conn.close()
                except Exception:
                    pass
            if chosen is not None:
                return chosen, True
        return self._new_conn(), False

    def release(self, conn: http.client.HTTPSConnection) -> None:
        drop = False
        with self._lock:
            if len(self._idle) < self.max_size:
                self._idle.append((conn, time.monotonic()))
            else:
                drop = True
        if drop:
            try:
                conn.close()
            except Exception:
                pass


_POOL = _KeepAlivePool()


def request(path, token, method="GET", data=None):
    url = "https://" + GITHUB_API_HOST + "/" + path
    req_path = "/" + path.lstrip("/")
    body = None if data is None else json.dumps(data).encode("utf-8")
    is_get = method.upper() == "GET"
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2026-03-10",
        "Authorization": "Bearer " + token,
        "User-Agent": "goldbach-project-worker",
        "Connection": "keep-alive" if is_get else "close",
    }
    for attempt in range(2):
        conn, reused = _POOL.acquire(allow_reuse=is_get and attempt == 0)
        try:
            conn.request(method, req_path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status, reason, resp_headers = resp.status, resp.reason, resp.headers
            keep = is_get and not resp.will_close and (resp_headers.get("Connection") or "").lower() != "close"
        except _RETRYABLE_KEEPALIVE_ERRORS:
            try:
                conn.close()
            except Exception:
                pass
            if reused and is_get and attempt == 0:
                continue
            raise
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        if keep:
            _POOL.release(conn)
        else:
            try:
                conn.close()
            except Exception:
                pass
        if status < 200 or status >= 300:
            raise urllib.error.HTTPError(url, status, reason, resp_headers, io.BytesIO(raw))
        return json.loads(raw.decode("utf-8"))
    raise RuntimeError("unreachable")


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
        self._tree_cache_lock = threading.Lock()
        self._tree_cache: OrderedDict[str, dict] = OrderedDict()

    def check_installation(self):
        main_revision(self)

    def __call__(self, path, method="GET", data=None):
        cacheable_tree = method == "GET" and data is None and bool(_IMMUTABLE_TREE_RE.fullmatch(path))
        if cacheable_tree:
            with self._tree_cache_lock:
                cached = self._tree_cache.get(path)
                if cached is not None:
                    self._tree_cache.move_to_end(path)
                    return {"truncated": False, "tree": [dict(entry) for entry in cached["tree"]]}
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
            token = self.token
        reply = request(f"repos/{self.repo}/{path}", token, method, data)
        if cacheable_tree and isinstance(reply, dict) and not reply.get("truncated") and isinstance(reply.get("tree"), list):
            snapshot_copy = {"truncated": False, "tree": [dict(entry) for entry in reply["tree"]]}
            with self._tree_cache_lock:
                self._tree_cache[path] = snapshot_copy
                self._tree_cache.move_to_end(path)
                while len(self._tree_cache) > _TREE_CACHE_MAX:
                    self._tree_cache.popitem(last=False)
        return reply


def main_revision(read):
    main = read("git/ref/heads/main")
    require(main.get("ref") == "refs/heads/main" and main["object"]["type"] == "commit", "missing_main")
    return main["object"]["sha"]


def compatible_base(read, original, current, root, module):
    """Match the project gate and reconciler. Allow only disjoint module and notice additions."""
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
        if re.fullmatch(r"research/projects/[a-z0-9-]+/tasks/T[0-9]{6,12}\.json", path):
            continue
        if not re.fullmatch(r"lean/Conjectures/[A-Za-z][A-Za-z0-9_]*/(?:[A-Za-z][A-Za-z0-9_]*/)*[A-Za-z][A-Za-z0-9_]*\.lean", path):
            return False
        # An added sibling cannot change the compiled import closure. Protect
        # both Foo.lean and Foo/... even on case-insensitive filesystems.
        if path.casefold().startswith(root.casefold() + "/"):
            top = path[len(root)+1:].split("/", 1)[0].casefold()
            if not path.startswith(root + "/") or top in (module.casefold(), module.casefold()+".lean"):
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
