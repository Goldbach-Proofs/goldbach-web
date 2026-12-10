"""Independent, read-only proof data mirror. Only the timer writes this store."""
import argparse
import datetime
import fcntl
import gzip
import urllib.error
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zlib
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

DEPLOY_DIR = Path(__file__).resolve().parents[1] / "deploy"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))
from web.dep_overlay import build_dependency_overlay, empty_overlay
from web.graph import build_fact_graph_db

SHA = re.compile(r"[a-f0-9]{40}")
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,200}")
DOCS = {"research/gaps.json", "research/problems.json", "research/ROADMAP.md"}
UPSTREAM = "https://github.com/CGandGameEngineLearner/goldbach-proofs.git"
INDEX_URL = "https://jenkins-hook.goldbach.tech/verified-imports.json"
PUBLIC_INDEX_HOSTS = {"www.goldbach.tech", "goldbach.tech", "staging.goldbach.tech", "movan.tech", "www.movan.tech"}
SNAPSHOT_NAME = re.compile(r"([a-f0-9]{40})(?:-[a-f0-9]{32})?")
INDEX_CACHE = "verified-index-upstream.json"
MAX_SOURCE_BYTES = int(os.getenv("GOLDBACH_MAX_SOURCE_BYTES", str(32 * 1024**2)))
MAX_INDEX_BYTES = int(os.getenv("GOLDBACH_MAX_INDEX_BYTES", str(32 * 1024**2)))


def git(db, *args, timeout=30):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", str(db), *args],
                                   stderr=subprocess.DEVNULL, timeout=timeout)


def resolve(db, ref):
    if SHA.fullmatch(ref):
        target = ref
    elif BRANCH.fullmatch(ref) and ".." not in ref and "//" not in ref:
        target = "refs/remotes/origin/" + ref
    else:
        raise ValueError("Invalid revision")
    sha=git(db, "rev-parse", "--verify", target + "^{commit}").decode().strip()
    if SHA.fullmatch(ref) and not git(db,"for-each-ref","--count=1","--contains="+sha,
                                     "--format=%(refname)","refs/remotes/origin/").strip():
        raise ValueError("Revision is outside the proof data branches")
    return sha


def source(db, rev, path):
    if path not in DOCS and not (path.startswith("lean/") and path.endswith(".lean")):
        raise ValueError("Unsupported source path")
    if any(p in ("", ".", "..") for p in path.split("/")) or any(ord(c) < 32 for c in path):
        raise ValueError("Invalid path")
    obj = resolve(db, rev) + ":" + path
    if int(git(db, "cat-file", "-s", obj)) > MAX_SOURCE_BYTES:
        raise ValueError(f"Source exceeds {MAX_SOURCE_BYTES} bytes")
    return git(db, "cat-file", "blob", obj)


def compare(db, left, right, path=None, offset=0):
    a, b = resolve(db, left), resolve(db, right)
    if path is not None:
        if not path.startswith("lean/") or not path.endswith(".lean") or any(x in ("", ".", "..") for x in path.split("/")):
            raise ValueError("Select a Lean file")
        if any(c in path for c in "*?[]") or len(path)>4096:
            raise ValueError("Invalid Lean file")
        diff = git(db, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", a, b, "--", path)
        if len(diff) > MAX_SOURCE_BYTES:
            raise ValueError(f"Diff exceeds {MAX_SOURCE_BYTES} bytes")
        return dict(base=a, head=b, path=path, patch=diff.decode("utf-8", "replace"))
    rows = []
    for item in git(db, "diff", "--no-renames", "--numstat", "-z", a, b, "--").split(b"\0"):
        if item:
            add, delete, name = item.split(b"\t", 2)
            rows.append(dict(path=os.fsdecode(name), added=None if add==b"-" else int(add),
                             deleted=None if delete==b"-" else int(delete)))
    if offset < 0:
        raise ValueError("Invalid offset")
    return dict(base=a, head=b, files=rows[offset:offset+500], total=len(rows), offset=offset,
                added=sum(x["added"] or 0 for x in rows), deleted=sum(x["deleted"] or 0 for x in rows))


def verified_manifest(db, sha, evidence):
    tree = {}
    for entry in git(db, "ls-tree", "-r", "-z", sha, "--", "lean/Conjectures").split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            if header.startswith(b"100") and name.endswith(b".lean"):
                tree[os.fsdecode(name)[5:-5].replace("/", ".")] = header.split()[2]
    modules = sorted(set(tree) & set(evidence))
    verified = {}
    with subprocess.Popen(["git", "--no-replace-objects", "-C", str(db), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            for name in modules:
                proc.stdin.write(tree[name]+b"\n"); proc.stdin.flush()
                _, kind, size = proc.stdout.readline().split()
                if kind!=b"blob": raise ValueError("Unexpected Git object")
                value=proc.stdout.read(int(size))
                if proc.stdout.read(1)!=b"\n": raise ValueError("Incomplete Git object")
                if hashlib.sha256(value).hexdigest()==evidence[name]:
                    verified[name]=evidence[name]
        finally:
            proc.stdin.close()
    return verified


def _validate_gap_list(gaps, label):
    if not isinstance(gaps, list):
        raise ValueError(f"{label}: gaps must be a list")
    seen = set()
    for idx, gap in enumerate(gaps):
        if not isinstance(gap, dict):
            raise ValueError(f"{label}: gap[{idx}] must be an object")
        gid = gap.get("id")
        if not isinstance(gid, str) or not gid.strip():
            raise ValueError(f"{label}: gap[{idx}] missing valid string id")
        if gid in seen:
            raise ValueError(f"{label}: duplicate task id {gid!r}")
        seen.add(gid)
        deps = gap.get("depends_on")
        if deps is not None:
            if not isinstance(deps, list) or any(not isinstance(d, str) or not d.strip() for d in deps):
                raise ValueError(f"{label}: gap {gid!r} has invalid depends_on")


def validate_catalogue_files(gaps_doc, problems_doc):
    if not isinstance(gaps_doc, dict):
        raise ValueError("gaps.json must be a JSON object")
    if "gaps" in gaps_doc:
        _validate_gap_list(gaps_doc["gaps"], "gaps.json")
    if not isinstance(problems_doc, dict):
        raise ValueError("problems.json must be a JSON object")
    for slug, desk in problems_doc.items():
        if not isinstance(slug, str) or not slug.strip() or not isinstance(desk, dict):
            raise ValueError(f"problems.json: invalid desk entry {slug!r}")
        if "gaps" in desk:
            _validate_gap_list(desk["gaps"], f"problems.json[{slug}]")


def activate(root, db, sha, evidence, keep=4):
    verified_map = verified_manifest(db, sha, evidence) if evidence is not None else None
    activate_verified(root, db, sha, verified_map, keep)


def activate_verified(root, db, sha, verified_map, keep):
    if not 3 <= keep <= 5: raise ValueError("Retention must be 3 to 5")
    snaps=root/"snapshots"; snaps.mkdir(exist_ok=True)
    current = root / "current"
    previous = current.resolve() if current.is_dir() else None
    revision = current / "revision"
    same_sha = revision.is_file() and revision.read_text() == sha
    current_index = current / "verified-imports.json"
    if same_sha and verified_map == read_snapshot_index(current_index):
        return
    target = snaps / sha
    if target.exists() or same_sha:
        target = snaps / f"{sha}-{uuid.uuid4().hex}"
    with tempfile.TemporaryDirectory(dir=snaps) as temp:
        stage = Path(temp) / "data"
        stage.mkdir()
        parsed = {}
        for name in sorted(DOCS):
            path = Path(name).name
            value = (current / path).read_bytes() if same_sha else git(db, "show", sha+":"+name)
            if name.endswith(".json"):
                parsed[path] = json.loads(value)
            (stage / path).write_bytes(value)
        validate_catalogue_files(parsed["gaps.json"], parsed["problems.json"])
        if verified_map is not None:
            verified_bytes = json.dumps(verified_map, sort_keys=True).encode("utf-8")
            (stage/"verified-imports.json").write_bytes(verified_bytes)
            (stage/"proof-base-revision").write_text(hashlib.sha256(verified_bytes).hexdigest()[:16], encoding="ascii")
        previous_overlay = current / "dependency-overlay.json"
        if same_sha and previous_overlay.is_file():
            overlay = json.loads(previous_overlay.read_bytes())
            shutil.copyfile(previous_overlay, stage / previous_overlay.name)
        else:
            try:
                overlay = build_dependency_overlay(db, sha, parsed["gaps.json"], parsed["problems.json"])
            except Exception as exc:
                print(f"Warning: dependency overlay build failed for {sha[:12]}: {exc}", file=sys.stderr)
                overlay = empty_overlay(sha)
            (stage/"dependency-overlay.json").write_bytes(
                json.dumps(overlay, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        build_fact_graph_db(stage/"fact-graph.sqlite", parsed["gaps.json"], parsed["problems.json"],
                            verified_map, overlay=overlay)
        now = datetime.datetime.now(datetime.timezone.utc)
        history_file = current / "history.json"
        openings_file = current / "openings.json"
        if same_sha and history_file.is_file():
            shutil.copyfile(history_file, stage / history_file.name)
        else:
            history = json.loads(history_file.read_bytes()) if history_file.is_file() else []
            history.append(dict(sha=sha, at=now.isoformat()))
            (stage/"history.json").write_text(json.dumps(history[-keep:]))
        if same_sha and openings_file.is_file():
            shutil.copyfile(openings_file, stage / openings_file.name)
        else:
            if openings_file.is_file():
                openings = json.loads(openings_file.read_bytes())
            elif history_file.is_file():
                from web.storage import catalogue_openings
                openings = catalogue_openings(current.resolve(), sha)
            else:
                openings = {}
            for catalogue in [parsed["gaps.json"], *parsed["problems.json"].values()]:
                for gap in catalogue.get("gaps", []):
                    openings.setdefault(gap["id"], int(now.timestamp()))
            (stage/"openings.json").write_text(json.dumps(openings))
        (stage/"revision").write_text(sha)
        stage.rename(target)
    pending = root / ".current.next"
    try:
        pending.unlink(missing_ok=True)
        pending.symlink_to(target.relative_to(root))
        os.replace(pending, current)
    except OSError:
        pending.unlink(missing_ok=True)
        shutil.rmtree(target)
        raise
    others = sorted((p for p in snaps.iterdir() if SNAPSHOT_NAME.fullmatch(p.name) and p != target),
                    key=lambda p: p.stat().st_mtime_ns, reverse=True)
    retained = {sha}
    for old in others:
        revision = SNAPSHOT_NAME.fullmatch(old.name)[1]
        if revision not in retained and len(retained) < keep:
            retained.add(revision)
        elif not (old == previous and same_sha):
            shutil.rmtree(old)


def sync(root, url, branch, index_url, keep):
    root.mkdir(parents=True,exist_ok=True)
    with (root/"sync.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        db=root/"objects.git"
        if not db.exists():
            subprocess.run(["git","init","--bare","-q",db],check=True)
        remotes=git(db,"remote").decode().splitlines()
        if "origin" not in remotes: git(db,"remote","add","origin",url)
        if git(db,"remote","get-url","origin").decode().strip()!=url: raise ValueError("Unexpected data remote")
        # Update the serving branch first, independently of other branches' object volume.
        if not BRANCH.fullmatch(branch) or ".." in branch: raise ValueError("Invalid branch")
        git(db,"fetch","--quiet","--no-tags","origin","+refs/heads/"+branch+":refs/remotes/origin/"+branch,timeout=1200)
        sha=resolve(db,branch)
        refresh_snapshot(root,db,sha,index_url,keep)
        git(db,"fetch","--quiet","--no-tags","--prune","origin","+refs/heads/*:refs/remotes/origin/*",timeout=1800)
        return sha


def upstream_index_url(url):
    parsed = urlsplit(url)
    public_host = urlsplit(os.environ.get("PUBLIC_ORIGIN", "")).hostname
    if parsed.hostname and parsed.hostname.rstrip(".") in PUBLIC_INDEX_HOSTS | {public_host}:
        return INDEX_URL
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Invalid verified index URL")
    return url


def valid_index(value):
    return isinstance(value, dict) and all(isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v)
                                           for v in value.values())


def cached_index(root, url):
    try:
        cached = json.loads((root / INDEX_CACHE).read_bytes())
    except (FileNotFoundError, ValueError):
        return {}
    if isinstance(cached, dict) and cached.get("url") == url and valid_index(cached.get("index")):
        return cached
    return {}


class NoIndexRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_verified_index(root, index_url):
    index_url = upstream_index_url(index_url)
    cached = cached_index(root, index_url)
    headers = {"Accept-Encoding": "gzip", "User-Agent": "Goldbach-Web-DataSync/1"}
    if isinstance(cached.get("etag"), str) and cached["etag"]:
        headers["If-None-Match"] = cached["etag"]
    request = urllib.request.Request(index_url, headers=headers)
    try:
        response = urllib.request.build_opener(NoIndexRedirect()).open(request, timeout=120)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 304 and "If-None-Match" in headers:
            return cached, False
        raise
    limit = MAX_INDEX_BYTES
    with response:
        if response.status != 200:
            raise ValueError(f"Unexpected verified index HTTP status: {response.status}")
        etag = response.headers.get("ETag")
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                raw = stream.read(limit+1)
        else:
            raw = response.read(limit+1)
    if len(raw) > limit:
        raise ValueError("Verified index too large")
    evidence = json.loads(raw)
    if not valid_index(evidence):
        raise ValueError("Invalid verified module index")
    return {"url": index_url, "etag": etag, "index": evidence}, True


def read_snapshot_index(path):
    try:
        index = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    return index if valid_index(index) else None


def refresh_snapshot(root, db, sha, index_url, keep):
    current = root / "current"
    published = read_snapshot_index(current / "verified-imports.json")
    retained = verified_manifest(db, sha, published) if published else {}
    revision = current / "revision"
    if not revision.is_file() or revision.read_text() != sha:
        activate_verified(root, db, sha, retained or None, keep)
    try:
        candidate, new_response = fetch_verified_index(root, index_url)
    except (OSError, ValueError, RecursionError, EOFError, HTTPException, zlib.error) as exc:
        print(f"Warning: verified index upstream unavailable ({type(exc).__name__}); keeping snapshot evidence", file=sys.stderr)
        return
    evidence = candidate["index"]
    if any(evidence.get(name) != digest for name, digest in retained.items()):
        print("Warning: verified index upstream regressed; keeping snapshot evidence", file=sys.stderr)
        return
    activate_verified(root, db, sha, verified_manifest(db, sha, evidence), keep)
    if new_response:
        with tempfile.TemporaryDirectory(dir=root) as temp:
            pending = Path(temp) / INDEX_CACHE
            pending.write_text(json.dumps(candidate, separators=(",", ":")))
            os.replace(pending, root / INDEX_CACHE)


if __name__=="__main__":
    print(sync(Path(os.environ["DATA_ROOT"]),os.getenv("DATA_REMOTE",UPSTREAM),os.getenv("DATA_BRANCH","main"),
               os.getenv("VERIFIED_INDEX_URL",INDEX_URL),int(os.getenv("DATA_KEEP","4"))))
