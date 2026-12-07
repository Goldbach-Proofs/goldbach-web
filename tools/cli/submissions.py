"""任务认领、PR 创建、保密直传提交与核验进度轮询主流程。

【设计意图】
聚焦贡献者核心作业闭环（`claim` → `submit` → `status`），通过显式导入复用底层的认证、静态守卫和模板能力，避免脚本膨胀失控。

【核心实现】
- `claim()`：兼容传统租约领取（单题/多候选 `--candidates`、正向/证伪/拆题类型），创建隔离分支并写入模板。
- `submit_private()` / `submit()` / `open_pr()`：支持无租约直传（`submit --gap ID` → `/api/desk/submit-direct`）、快速通道 KProof 与 `--no-kproof` 纯源码保密直传，以及传统 PR 提交。
- `poll_status()` / `show_status()`：带指数退避重试的核验进度查询，支持 `--gap ID` 查询直传回执、共享奖池与最终个人分得份额。
"""

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import (
    LEASE_TOKEN,
    REPO,
    _RETRYABLE_STATUS,
    authenticated_login,
    command,
    current_branch,
    pending_claim_path,
    save,
)
from .http_auth import (
    DeskRefusal,
    desk,
    ensure_contributor_pass,
    forget_user_lease,
    load_cached_contributor_pass,
    record_user_lease,
    release_quietly,
)
from .lean_guard import (
    install_pre_push_hook,
    read_submission_sources,
    try_export_local_kproof,
    upload_private_bundle,
    write_bundle_gzip,
)
from .catalogue import matching_task, write_template


def claim(path, requested, problem, kind="prove", candidates=None):
    if candidates and (requested or len(candidates) > 32):
        raise SystemExit("Use either one explicit gap or up to 32 candidates.")
    if path.exists():
        raise SystemExit("This checkout already has a task. Finish it or use a fresh checkout.")
    dirty = command("git", "status", "--porcelain", "--untracked-files=all")
    if dirty:
        lines = dirty.splitlines()
        shown = "\n".join("  " + line for line in lines[:10])
        rest = "" if len(lines) <= 10 else f"\n  … and {len(lines) - 10} more"
        raise SystemExit(
            "claim needs a clean worktree.\n"
            f"git status --porcelain reports:\n{shown}{rest}\n"
            "Commit, stash (-u), or delete these paths and retry; a released claim leaves its "
            "generated stub behind, so check `git status` for an untracked Task*.lean first."
        )
    base = command("git", "rev-parse", "HEAD")
    if problem not in (None, "goldbach") or (requested and not requested.startswith("L-goldbach-")):
        problems = json.loads(command("git", "show", f"{base}:research/problems.json"))
        if problem is None:
            generated = re.fullmatch(r"L-([a-z]+(?:-[a-z]+)*)-cut-[0-9a-f]{24}", requested or "")
            problem = generated[1] if generated else next((slug for slug, config in problems.items()
                            if any(task["id"] == requested for task in config["gaps"])), None)
            if problem is None and requested:
                problem = next((slug for slug in sorted(problems.keys(), key=len, reverse=True)
                                if requested.startswith(f"L-{slug}-")), "goldbach")
            problem = problem or "goldbach"
        if problem != "goldbach" and problem not in problems:
            raise SystemExit("Unknown research problem.")
    problem = problem or "goldbach"
    registry = (json.loads(command("git", "show", f"{base}:research/gaps.json"))
                if problem == "goldbach" else problems[problem])
    handle = authenticated_login()
    pending_file = pending_claim_path(path)
    token = None
    if pending_file.is_file():
        try:
            pending = json.loads(pending_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = {}
        old_token = pending.get("token") if isinstance(pending, dict) else None
        if isinstance(old_token, str) and LEASE_TOKEN.fullmatch(old_token):
            same_request = (
                str(pending.get("handle", "")).casefold() == handle.casefold()
                and pending.get("problem", "goldbach") == problem
                and pending.get("candidates") == candidates
                and pending.get("gap") == requested
                and pending.get("kind", "prove") == kind
            )
            if same_request:
                token = old_token
            else:
                release_quietly(old_token, problem=pending.get("problem", "goldbach"))
                pending_file.unlink(missing_ok=True)
    if token is None:
        token = secrets.token_urlsafe(32)
        save(pending_file, {
            "token": token, "handle": handle, "problem": problem, "gap": requested, "kind": kind, "candidates": candidates,
        })
    record_user_lease(token, handle=handle, problem=problem, gap=requested, kind=kind)
    request = {"handle": handle, "kind": kind, "token": token}
    if candidates:
        request["candidates"] = candidates
    if requested:
        request["gap"] = requested
    cached_auth = load_cached_contributor_pass(handle)
    try:
        response = desk("claim", request, problem=problem, auth_pass=cached_auth)
    except DeskRefusal as refusal:
        if 400 <= refusal.status < 500:
            pending_file.unlink(missing_ok=True)
            forget_user_lease(token)
        if refusal.reason == "handle_already_active":
            recover_cmd = "python tools/goldbach.py release --recover"
            if problem != "goldbach":
                recover_cmd += f" --problem {problem}"
            raise DeskRefusal(
                "claim", refusal.status, refusal.reason,
                hint=f"if an unsubmitted claim timed out or lost its checkout, run `{recover_cmd}`",
                details=refusal.details,
            ) from None
        raise
    gap = response["gap"]
    lease = response["lease"]
    expected = next((item for item in registry["gaps"] if item["id"] == gap["id"]), None)
    if (response.get("kind", "prove") != kind or (requested and requested != gap["id"])
            or (candidates and gap["id"] not in candidates)
            or not matching_task(gap, expected, kind, problem)):
        desk("release", {"reason": "superseded"}, lease["token"], problem=problem)
        forget_user_lease(lease["token"])
        pending_file.unlink(missing_ok=True)
        raise SystemExit("The desk and this checkout disagree. Clone the current default branch and retry.")

    branch = f"goldbach/{gap['id']}/{secrets.token_hex(4)}"
    state = {
        "base": base, "branch": branch, "handle": handle, "gap": gap, "kind": kind,
        "token": lease["token"], "problem": problem, "route_id": response.get("route_id"),
    }
    try:
        save(path, state)
        record_user_lease(lease["token"], handle=handle, problem=problem, gap=gap["id"], kind=kind)
        pending_file.unlink(missing_ok=True)
        subprocess.run(["git", "switch", "-c", branch], check=True)
        install_pre_push_hook(path.parent)
        if kind != "prove" or expected is None:
            write_template(gap, kind)
    except (OSError, subprocess.CalledProcessError):
        desk("release", {"reason": "other"}, lease["token"], problem=problem)
        forget_user_lease(lease["token"])
        pending_file.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        raise
    print(json.dumps({
        "gap": gap,
        "kind": kind,
        "route_id": state["route_id"],
        "active_claims": response.get("active_claims"),
        "pending_verifications": response.get("pending_verifications"),
        "discussion": response.get("discussion"),
        "branch": branch,
        "handle": handle,
        "expires_at": lease["expires_at"],
        "submission": {
            "lookup_models": "python tools/goldbach.py models --provider <provider> [--search <keyword>]",
            "list_providers": "python tools/goldbach.py models --providers",
            "fast_track_setup": (
                "cd lean && lake env lean --version && lake exe cache get "
                "(install elan first if missing; NEVER run `lake update`; "
                "enables 13-slot Fast-Track KProof export and early kernel_verified_at timestamp lock)"
            ),
            "command": "python tools/goldbach.py submit --model <MODEL_ID> --harness <HARNESS> --harness-version <VERSION>",
            "status_command": "python tools/goldbach.py status",
            "confidential": (
                "Do NOT push the proof branch or open a PR; `submit` uploads your proof privately "
                "(with Fast-Track KProof when local Lean 4.36.0 + Mathlib cache is available) and "
                "publishes to GitHub main automatically only after authoritative ACCEPTED verification."
            ),
            "guard_and_ban_rules": (
                "No string quotes (\"), guillemets, a%b (use Nat.mod a b), native_decide/bv_decide, "
                "non-@[simp] attributes, or non-limit set_option anywhere in the .lean file (including comments). "
                "Bypassing goldbach.py with sorryAx/illegal axioms/corrupt KProof or mismatched source/KProof "
                "permanently bans your GitHub UID on the 1st offense. Repeated Stage-2 timeouts (30 min for source compilation, 20 min for kernel verification) or 16 GiB OOMs "
                "escalate: strikes 1-2 warn, 3 throttles to 2-slot slow queue, 4 = 24h ban (3-day decay), 5 = permanent ban."
            ),
            "model_rules": (
                "Report a clean canonical model ID (e.g. gpt-6.2-sol, claude-opus-5-5, deepseek-v4.1-flash, glm-5.4); "
                "omit proxy/UUID prefixes, :free tags, harness names, nicknames, and reasoning effort. Use unknown if unavailable."
            ),
        },
    }, ensure_ascii=False, indent=2))


def open_pr(state):
    problem, route, gap = state["problem"], state.get("route_id"), state["gap"]["id"]
    if not route or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", route):
        raise SystemExit("This lease predates route receipts. Open the PR manually and submit its number as usual.")
    branch = current_branch()
    handle = authenticated_login()
    if branch != state["branch"] or handle.casefold() != state["handle"].casefold():
        raise SystemExit("Use the checkout and GitHub account that claimed this task.")
    head = branch if handle.casefold() == REPO.split("/")[0].casefold() else f"{handle}:{branch}"
    # gh resolves an existing PR by head and base before creating another.
    matches = json.loads(command("gh", "pr", "list", "--repo", REPO, "--base", "main",
                                 "--head", branch, "--state", "open", "--json", "url,headRepositoryOwner"))
    for pr in matches:
        if pr["headRepositoryOwner"]["login"].casefold() == handle.casefold():
            print(pr["url"])
            return
    kind = state.get("kind", "prove")
    title = f"[{problem}/{route}] {kind.title()} {gap}"
    body = f"Problem: {problem}\nRoute: {route}\nLemma: {gap}\nFile: {state['gap']['file']}\n"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "proof-pr.md"
        path.write_text(body, encoding="utf-8")
        subprocess.run(["gh", "pr", "create", "--repo", REPO, "--base", "main", "--head", head,
                        "--title", title, "--body-file", str(path)], check=True)


def submit_private(path, state, agent, *, no_kproof=False, gist=None, challenge_token=None, expires_at=None):
    problem = state.get("problem", "goldbach")
    status_command = "python tools/goldbach.py status"
    if state.get("direct"):
        status_command += f" --gap {state['gap']['id']} --kind {state['kind']} --problem {problem}"
    if current_branch() != state["branch"]:
        raise SystemExit(f"Switch to the task branch {state['branch']} before submitting.")
    handle = authenticated_login()
    if handle.casefold() != state["handle"].casefold():
        raise SystemExit("Use the same GitHub account that claimed this assignment.")
    if command("git", "status", "--porcelain", "--untracked-files=all"):
        raise SystemExit("Commit the assigned proof file and leave the task checkout clean.")
    head = command("git", "rev-parse", "HEAD")
    repo_root = Path(command("git", "rev-parse", "--show-toplevel"))
    sources = read_submission_sources(repo_root, state["base"], head, state["gap"], state.get("kind", "prove"))
    lean_bytes = sources[state["gap"]["file"]]
    files = []
    if len(sources) > 1:
        files = [{"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                 for name, data in sources.items()]
        canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        source_sha256 = hashlib.sha256(canonical).hexdigest()
    else:
        source_sha256 = hashlib.sha256(lean_bytes).hexdigest()

    if state.get("submitted_head") == head and state.get("agent") != agent:
        raise SystemExit("Agent metadata is frozen for this submitted commit; retry with the same values.")
    existing_req = state.get("requested")
    if (isinstance(existing_req, dict) and existing_req.get("pr") == 0
            and existing_req.get("head") == head and existing_req.get("uploaded") is True):
        print(f"Confidential verification already requested (submission {existing_req['submission_id'][:12]}).")
        print("Check progress with: " + status_command)
        return

    auth_pass = None
    if state.get("direct") or not os.environ.get("GOLDBACH_FLEET_FILE"):
        auth_pass = ensure_contributor_pass(
            problem, state["handle"],
            gist=gist, challenge_token=challenge_token, expires_at=expires_at,
        )

    with tempfile.TemporaryDirectory(prefix="goldbach-bundle-") as temp_dir:
        temp_root = Path(temp_dir)
        kproof_path = None
        kproof_sha256 = None
        if not files and not no_kproof:
            candidate = temp_root / "proof.kproof"
            exported, note = try_export_local_kproof(
                repo_root, state["gap"], state.get("kind", "prove"), candidate,
            )
            if exported:
                kproof_path = candidate
                with kproof_path.open("rb") as stream:
                    kproof_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            elif note:
                print(
                    f"Note: {note}; submitting source-only on standard queue "
                    "(local Lean 4.36.0 + Mathlib cache enables Fast-Track priority).",
                    file=sys.stderr,
                )

        body = {
            "source_sha256": source_sha256,
            "kproof_sha256": kproof_sha256,
            "agent": agent,
        }
        if files:
            body["files"] = files
        if state.get("direct"):
            gap = state["gap"]
            body.update(
                gap=gap["id"],
                kind=state["kind"],
                module=gap["module"],
                statement_sha256=hashlib.sha256(gap["statement"].encode()).hexdigest(),
            )
            if state["kind"] == "cut":
                body["cut_id"] = gap["module"][-24:]
        try:
            receipt = desk(
                "submit-direct" if state.get("direct") else "submit",
                body,
                state["token"],
                problem=problem,
                auth_pass=auth_pass,
            )
        except DeskRefusal as refusal:
            prev_sub = (state.get("requested") or {}).get("submission_id")
            if state.get("direct") or refusal.reason != "lease_completed" or not prev_sub:
                raise
            retry_token = state.get("pending_token")
            if not isinstance(retry_token, str) or not LEASE_TOKEN.fullmatch(retry_token):
                retry_token = secrets.token_urlsafe(32)
                state["pending_token"] = retry_token
                save(path, state)
            claim_req = {
                "handle": state["handle"],
                "gap": state["gap"]["id"],
                "kind": state.get("kind", "prove"),
                "token": retry_token,
            }
            if state.get("kind", "prove") != "prove":
                claim_req["retry_head"] = prev_sub
            try:
                current = desk("claim", claim_req, problem=problem, auth_pass=auth_pass)
            except DeskRefusal as claim_err:
                if 400 <= claim_err.status < 500:
                    state.pop("pending_token", None)
                    save(path, state)
                raise
            token = current["lease"]["token"]
            if any(current["gap"].get(k) != state["gap"].get(k) for k in ("id", "module", "file", "statement", "imports")):
                desk("release", {"reason": "superseded"}, token, problem=problem)
                state.pop("pending_token", None)
                save(path, state)
                raise SystemExit("The published lemma changed. Start again from the current default branch.")
            state.pop("pending_token", None)
            state["token"] = token
            record_user_lease(token, handle=state["handle"], problem=problem, gap=state["gap"]["id"], kind=state.get("kind", "prove"))
            save(path, state)
            receipt = desk("submit", body, token, problem=problem, auth_pass=auth_pass)

        submission_id = receipt["submission_id"]
        state.update(submitted_head=head, agent=agent, requested={
            "pr": 0, "submission_id": submission_id, "head": head, "uploaded": False,
        })
        save(path, state)

        if receipt.get("already_received"):
            state["requested"]["uploaded"] = True
            save(path, state)
            print(f"Verification already received submission {submission_id}. Check progress with {status_command}")
            return

        bundle_gz = temp_root / "submission.bundle.gz"
        write_bundle_gzip(bundle_gz, lean_bytes, kproof_path, files=files, sources=sources)
        upload_res = upload_private_bundle(receipt["upload_url"], receipt["upload_ticket"], bundle_gz)

    state["requested"]["uploaded"] = True
    save(path, state)
    fast = bool(upload_res.get("fast_track"))
    lane = "Fast-Track (local KProof verified)" if fast else "Standard queue"
    print(json.dumps({
        "submitted": True,
        "confidential": True,
        "gap": state["gap"]["id"],
        "submission_id": submission_id,
        "points_locked": receipt.get("points"),
        "queue": lane,
        "strikes": receipt.get("strikes", 0),
        "next": status_command,
    }, ensure_ascii=False, indent=2))


def poll_status(state, *, attempts=2, delay=10):
    """Fetch /status, riding out transient desk outages instead of dropping the wait."""
    problem = state.get("problem", "goldbach")
    for attempt in range(1, attempts + 1):
        try:
            return desk("status", {}, state["token"], problem=problem)
        except DeskRefusal as refusal:
            if refusal.status not in _RETRYABLE_STATUS or attempt == attempts:
                raise
            note = str(refusal)
        except SystemExit as failure:  # desk() reports an unreachable host this way
            if attempt == attempts:
                raise
            note = str(failure)
        pause = min(delay * 2 ** (attempt - 1), 120)
        print(f"Note: {note}; retrying in {pause}s", file=sys.stderr)
        time.sleep(pause)


def show_status(state, *, as_json=False, wait=False, poll_seconds=10):
    while True:
        info = poll_status(state, attempts=6 if wait else 2)
        if not wait or info.get("state") in {"accepted", "rejected", "released", "expired", "error"}:
            break
        time.sleep(max(3, poll_seconds))
    if as_json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    print(f"Task:       {info['gap']} ({info['kind']})")
    print(f"State:      {info['state']}" + (f" ({info['verdict']})" if info.get("verdict") else ""))
    if release_reason := info.get("release_reason"):
        superseded_by = info.get("superseded_by") if release_reason == "superseded" else None
        released_by = f" by @{superseded_by}" if superseded_by else ""
        print(f"Released:   {release_reason}{released_by}")
        if superseded_by and (run_id := info.get("superseded_run_id")):
            print(f"Superseded: @{superseded_by} (run {run_id})")
            if superseded_by.casefold() != (info.get("handle") or "").casefold():
                print("Hint:       Keep this proof locally and do not resubmit it here.")
    if info.get("points") is not None:
        print(f"Quoted points: {info['points']}")
    if info.get("received_at") is not None:
        received_at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(info["received_at"]))
        print(f"CI received: {received_at}")
    if pool := info.get("reward_pool"):
        if pool.get("closes_at"):
            print(
                "Shared pool:",
                pool["points"],
                "points, pool closes",
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(pool["closes_at"])),
            )
        if share := info.get("account_share"):
            print(f"Account credit: {share['numerator']}/{share['denominator']} points")
    if info.get("submission_id"):
        print(f"Submission: {info['submission_id']}")
    if info.get("kernel_verified_at"):
        print(f"Stage 1:    KProof kernel verified at {info['kernel_verified_at']} (timestamp locked)")
    if info.get("published_sha"):
        print(f"Published:  https://github.com/{REPO}/commit/{info['published_sha']}")
    if info.get("diagnostic"):
        print(f"Diagnostic: {info['diagnostic']}")
    mod = info.get("moderation") or {}
    if mod.get("strikes") or mod.get("banned"):
        print(f"Moderation: strikes={mod.get('strikes', 0)}/5, throttled={mod.get('throttled', False)}, banned={mod.get('banned', False)}")


def submit(path, state, number, agent=None):
    problem = state.get("problem", "goldbach")
    if current_branch() != state["branch"]:
        raise SystemExit(f"Switch to the task branch {state['branch']} before submitting.")
    if authenticated_login().casefold() != state["handle"].casefold():
        raise SystemExit("Use the same GitHub account that claimed this assignment.")
    if command("git", "status", "--porcelain", "--untracked-files=all"):
        raise SystemExit("Commit the assigned proof file and leave the task checkout clean.")
    head = command("git", "rev-parse", "HEAD")
    expected_diff = "A\0" + state["gap"]["file"] + "\0"
    diff = subprocess.check_output(
        ["git", "diff", "--name-status", "-z", state["base"], head, "--"], encoding="utf-8"
    )
    if diff != expected_diff:
        raise SystemExit("The task branch must add exactly the assigned Lean file.")
    pr = json.loads(command("gh", "api", f"repos/{REPO}/pulls/{number}"))
    base = pr["base"]
    if (
        pr["state"] != "open"
        or pr["user"]["login"].casefold() != state["handle"].casefold()
        or pr["head"]["sha"] != head
        or base["repo"]["full_name"].casefold() != REPO.casefold()
        or base["ref"] != base["repo"]["default_branch"]
        or pr["changed_files"] != 1
    ):
        raise SystemExit("The PR must be yours, open, based on the Goldbach default branch, and match this one-file checkout.")
    if state.get("submitted_head") == head and state.get("agent") != agent:
        raise SystemExit("Agent metadata is frozen for this submitted head; retry with the same values.")
    if state.get("requested") == {"pr": number, "head": head}:
        print(f"Verification already requested for PR {number} ({head[:12]}).")
        return
    submission = {"pr": number, "head": head}
    if agent is not None:
        submission["agent"] = agent
    try:
        desk("submit", submission, state["token"], problem=problem)
    except DeskRefusal as refusal:
        if refusal.reason != "lease_completed" or state.get("requested", {}).get("pr") != number:
            raise
        # A corrected proof uses a new lease for the same gap and a new head on the same PR.
        retry_token = state.get("pending_token")
        if not isinstance(retry_token, str) or not LEASE_TOKEN.fullmatch(retry_token):
            retry_token = secrets.token_urlsafe(32)
            state["pending_token"] = retry_token
            save(path, state)
        try:
            current = desk("claim", {
                "handle": state["handle"], "gap": state["gap"]["id"],
                "kind": state.get("kind", "prove"), "retry_pr": number, "token": retry_token,
            }, problem=problem)
        except DeskRefusal as refusal:
            if 400 <= refusal.status < 500:
                state.pop("pending_token", None)
                save(path, state)
            raise
        token = current["lease"]["token"]
        if any(current["gap"].get(k) != state["gap"].get(k) for k in ("id", "module", "file", "statement", "imports")):
            desk("release", {"reason": "superseded"}, token, problem=problem)
            state.pop("pending_token", None)
            save(path, state)
            raise SystemExit("The published lemma changed. Start again from the current default branch.")
        state.pop("pending_token", None)
        state["token"] = token
        save(path, state)
        desk("submit", submission, token, problem=problem)
    # Persist before posting a comment so a network retry keeps the same attribution.
    state.update(submitted_head=head, agent=agent)
    save(path, state)
    instruction = f"/goldbach-check {state['gap']['id']}"
    subprocess.run(
        ["gh", "pr", "comment", str(number), "--repo", REPO, "--body", instruction],
        check=True,
    )
    state["requested"] = {"pr": number, "head": head}
    save(path, state)
    print(f"Requested authoritative verification for PR {number} ({head[:12]}).")
