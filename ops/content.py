"""Independent, read-only proof data mirror. Only the timer writes this store."""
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
import urllib.request
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parents[1] / "deploy"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))
from web.dep_overlay import build_dependency_overlay, empty_overlay
from web.graph import build_fact_graph_db

SHA = re.compile(r"[a-f0-9]{40}")
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,200}")
DOCS = {"research/gaps.json", "research/problems.json", "research/ROADMAP.md"}
UPSTREAM = "https://github.com/CGandGameEngineLearner/goldbach-proofs.git"
INDEX_URL = "https://www.goldbach.tech/verified-imports.json"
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
    with subprocess.Popen(["git", "-C", str(db), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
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
    if not 3 <= keep <= 5: raise ValueError("Retention must be 3 to 5")
    snaps=root/"snapshots"; snaps.mkdir(exist_ok=True)
    target=snaps/sha
    if not target.is_dir():
        with tempfile.TemporaryDirectory(dir=snaps) as temp:
            stage=Path(temp)/"data"; stage.mkdir()
            parsed = {}
            for name in sorted(DOCS):
                value=git(db, "show", sha+":"+name)
                if name.endswith(".json"):
                    parsed[Path(name).name] = json.loads(value)
                (stage/Path(name).name).write_bytes(value)
            validate_catalogue_files(parsed["gaps.json"], parsed["problems.json"])
            verified_map = verified_manifest(db, sha, evidence)
            verified_bytes = json.dumps(verified_map, sort_keys=True).encode("utf-8")
            (stage/"verified-imports.json").write_bytes(verified_bytes)
            (stage/"proof-base-revision").write_text(hashlib.sha256(verified_bytes).hexdigest()[:16], encoding="ascii")
            try:
                overlay = build_dependency_overlay(db, sha, parsed["gaps.json"], parsed["problems.json"])
            except Exception as exc:
                print(f"Warning: dependency overlay build failed for {sha[:12]}: {exc}", file=sys.stderr)
                overlay = empty_overlay(sha)
            (stage/"dependency-overlay.json").write_bytes(
                json.dumps(overlay, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            build_fact_graph_db(
                stage/"fact-graph.sqlite",
                parsed["gaps.json"],
                parsed["problems.json"],
                verified_map,
                overlay=overlay,
            )
            current=root/"current"
            history=json.loads((current/"history.json").read_bytes()) if (current/"history.json").exists() else []
            import datetime
            now=datetime.datetime.now(datetime.timezone.utc)
            previous=current/"openings.json"
            openings=json.loads(previous.read_bytes()) if previous.is_file() else {}
            for catalogue in [parsed["gaps.json"], *parsed["problems.json"].values()]:
                for gap in catalogue.get("gaps",[]):
                    openings.setdefault(gap["id"],int(now.timestamp()))
            (stage/"openings.json").write_text(json.dumps(openings))
            history.append(dict(sha=sha,at=now.isoformat()))
            (stage/"history.json").write_text(json.dumps(history[-keep:]))
            (stage/"revision").write_text(sha)
            stage.rename(target)
    pending=root/".current.next"
    pending.unlink(missing_ok=True); pending.symlink_to(target.relative_to(root))
    os.replace(pending,root/"current")
    target.touch()
    others=sorted((p for p in snaps.iterdir() if SHA.fullmatch(p.name) and p!=target),
                  key=lambda p:p.stat().st_mtime_ns,reverse=True)
    for expired in others[keep-1:]: shutil.rmtree(expired)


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
        current=root/"current/revision"
        if not current.exists() or current.read_text()!=sha:
            refresh_snapshot(root,db,sha,index_url,keep)
        git(db,"fetch","--quiet","--no-tags","--prune","origin","+refs/heads/*:refs/remotes/origin/*",timeout=1800)
        return sha


def fetch_verified_index(root, index_url):
    cache = root / "verified-index-http.json"
    try:
        cached = json.loads(cache.read_bytes())
    except (FileNotFoundError, ValueError):
        cached = {}
    headers = {"Accept-Encoding": "gzip", "User-Agent": "Goldbach-Web-DataSync/1"}
    if cached.get("url") == index_url and cached.get("etag") and isinstance(cached.get("index"), dict):
        headers["If-None-Match"] = cached["etag"]
    request = urllib.request.Request(index_url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=120)
    except urllib.error.HTTPError as error:
        if error.code == 304 and "If-None-Match" in headers:
            error.close()
            return cached["index"]
        raise
    limit = MAX_INDEX_BYTES
    with response:
        etag = response.headers.get("ETag")
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                raw = stream.read(limit+1)
        else:
            raw = response.read(limit+1)
    if len(raw)>limit:
        raise ValueError("Verified index too large")
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or any(not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v) for v in evidence.values()):
        raise ValueError("Invalid verified module index")
    if etag:
        with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as out:
            json.dump({"url":index_url,"etag":etag,"index":evidence}, out, separators=(",",":"))
        os.replace(out.name, cache)
    elif cache.exists():
        cache.unlink()
    return evidence


def refresh_snapshot(root,db,sha,index_url,keep):
    evidence = fetch_verified_index(root, index_url)
    activate(root,db,sha,evidence,keep)


if __name__=="__main__":
    print(sync(Path(os.environ["DATA_ROOT"]),os.getenv("DATA_REMOTE",UPSTREAM),os.getenv("DATA_BRANCH","main"),
               os.getenv("VERIFIED_INDEX_URL",INDEX_URL),int(os.getenv("DATA_KEEP","4"))))
