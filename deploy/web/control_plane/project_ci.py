"""Source-only engineering jobs. The site owns review, GitHub merge and score."""
import base64
from datetime import datetime, timezone
import hashlib
import json
import re

from .ci_v4 import build_tar_gz, CiV4HttpError
from .project import require
from .project_github import snapshot


def submit(ci, api, cfg, slug, pr, p, cmd, base, attempt):
    root = cfg["root"]
    files, spec = snapshot(api, slug, root, pr, p["author"])
    require(spec is None and [f["filename"] for f in files] == p["files"], "stale_revision")
    sources = {}
    for item in files:
        sha, path = item["sha"], item["filename"]
        blob = api("git/blobs/" + sha)
        require(blob["encoding"] == "base64" and blob["sha"] == sha, "stale_blob")
        raw = base64.b64decode(blob["content"])
        require(hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == sha, "stale_blob")
        if len(raw) > 128 * 1024 or b"PEqualNP." in raw:
            return dict(error="invalid_source_size_or_namespace")
        sources[path] = raw
    entry = root + "/" + cmd["module"] + ".lean"

    def module(path):
        return path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")

    if entry not in sources:
        # A temporary import root makes every file reachable. It is never committed.
        sources[entry] = "".join("import " + module(path) + "\n" for path in sorted(sources)).encode()
    bundle, digest = build_tar_gz(sources)
    identity = json.dumps([slug, p["task"], p["spec"]["revision"], p["number"], p["sha"],
                           cmd["review"], cmd["reviewer"], base, digest, attempt], separators=(",", ":"))
    key = hashlib.sha256(identity.encode()).hexdigest()
    job_id = "project-" + key
    task_id = slug + "/" + p["task"]
    meta = dict(job_id=job_id, task_id=task_id, kind="verify_project", module=module(entry),
                entry_file=entry, bundle_sha256=digest, frozen_statement=key,
                statement_sha256=hashlib.sha256(key.encode()).hexdigest(),
                submitter="project-" + str(p["author"]), submitter_github_id=p["author"],
                submitted_at=datetime.fromtimestamp(p["registered"], timezone.utc).isoformat())
    try:
        status, reply = ci.submit_job(meta, bundle)
    except CiV4HttpError as exc:
        if exc.status == 422 and isinstance(exc.body, dict) and exc.body.get("code") == "static_guard_failed":
            details = exc.body.get("details") or []
            code = details[0].get("code") if details else None
            if code == "unknown_external_import" and attempt < 3:
                return dict(retry=True, attempt=attempt)
            return dict(error=str(code or "static_guard_failed")[:100],
                        line=details[0].get("line") if details else None)
        raise
    require(status in (200, 202) and reply.get("job_id") == job_id, "ci_submission_failed")
    return dict(pr=p["number"], head=p["sha"], review=cmd["review"], job_id=job_id,
                task_id=task_id, module=meta["module"], bundle_sha256=digest, phase="queued",
                statement_sha256=meta["statement_sha256"], attempt=attempt)


def inspect(ci, receipt):
    status, job = ci.get_job(receipt["job_id"])
    require(status == 200 and job.get("kind") == "verify_project" and all(
        job.get(key) == receipt[key] for key in ("job_id", "task_id", "bundle_sha256", "statement_sha256", "module")
    ), "wrong_ci_job")
    result = dict(receipt, phase=job.get("phase") or job["status"])
    if (job.get("status") == job.get("verdict") == "rejected"
            and job.get("error_code") == "precompiled_policy_violation"
            and (job.get("diagnostic") or "").endswith((
                ": unsupported environment extension Lean.Compiler.LCNF.specExtension",
                ": unsupported environment extension Lean.Meta.congrKindsExt"))
            and not receipt.get("compiler_retry")):
        # Only retry the pinned compiler metadata false positive, once. A
        # corrected worker must still verify the entire bundle from scratch.
        result.pop("error", None)
        return dict(result, phase="retry", retry=True, compiler_retry=True, terminal_status="rejected")
    if job["status"] == "accepted" and job.get("verdict") == "accepted" and job.get("phase") == "completed":
        base = job.get("target_main_sha") or ""
        require(job.get("worker_id") and re.fullmatch("[a-f0-9]{40}", base), "invalid_ci_result")
        result.pop("retry", None)
        result.update(base=base, phase="accepted")
    elif job.get("verdict") == "rejected":
        result.update(error=job.get("error_code") or "rejected", phase="rejected")
    elif job.get("verdict") or job["status"] in ("cancelled", "error", "rejected", "accepted"):
        result.update(retry=True, phase="retry", terminal_status=job["status"])
    return result
