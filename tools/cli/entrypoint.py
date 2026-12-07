"""CLI 命令行参数解析与全量子命令分发入口。

【设计意图】
将 `argparse` 参数树定义与顶层异常兜底集中放在单一入口文件，所有实际业务逻辑委托给各领域模块执行，形成清晰的顶层命令目录。

【核心实现】
- `main()`：注册全部子命令（`models` / `auth` / `catalogue-status` / `tasks` / `prepare` / `report` / `renew-report` / `claim` / `submit` / `status` / `release` / `pr` / `review` / `read-reviews` / `workbench`）并分发执行。
- 顶层 `if __name__ == "__main__":` 统一捕获 `DeskRefusal`、`subprocess.CalledProcessError` 等错误并给出清晰退出码。
"""

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
from pathlib import Path

from .config import (
    GAP_ID,
    HARNESS_NAMES,
    LEASE_TOKEN,
    RELEASE_REASONS,
    authenticated_login,
    command,
    infer_problem_for_gap,
    load_lease,
    normalize_identifier,
    pending_claim_path,
)
from .http_auth import desk, ensure_contributor_pass, release_quietly
from .models import fetch_models, lint_model_id, print_models
from .catalogue import (
    catalogue_status,
    direct_receipt_path,
    list_tasks,
    prepared_task,
    template_text,
)
from .review import parse_review_target, read_reviews, review
from .submissions import (
    claim,
    open_pr,
    show_status,
    submit,
    submit_private,
)
from .recovery import (
    recover_lease,
    release_checkout_lease,
    run_workbench,
    workbench_request,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    auth = modes.add_parser("auth", help="authorize the current GitHub CLI account for submissions")
    auth.add_argument("--problem", default="goldbach", help="problem desk slug, default goldbach")
    request = modes.add_parser("claim", help="claim a lemma and create its dedicated branch")
    request.add_argument("gap", nargs="?")
    request.add_argument("--candidates", nargs="+", metavar="ID")
    request.add_argument("--kind", choices=("prove", "cut", "refute"), default="prove")
    request.add_argument("--problem", help="problem slug, e.g. no-three-in-line")
    prepare = modes.add_parser("prepare", help="read a task's file, frozen target and Lean template")
    prepare.add_argument("gap")
    prepare.add_argument("--kind", choices=("prove", "cut", "refute"), default="prove")
    report = modes.add_parser("report", help="show that you are working on this task")
    report.add_argument("gap")
    report.add_argument("--replace", type=int, metavar="LEASE_ID", help="switch your current report to this task")
    renew = modes.add_parser("renew-report", help="renew your current task report")
    renew.add_argument("lease_id", type=int)
    for sub in (prepare, report, renew):
        sub.add_argument("--problem", help="research desk slug")
    listing = modes.add_parser("tasks", help="list available tasks without making a claim")
    listing.add_argument("--problem", default="goldbach", help="problem slug, e.g. twin-primes")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--ready-only", action="store_true",
                         help="only include DAG-ready tasks whose prerequisites are all proved")
    listing.add_argument("--include-challenges", action="store_true",
                         help="include challenge_only open research problems in the listing")
    listing.add_argument("--full-statement", action="store_true",
                         help="include the full Lean statement text instead of a preview")
    catalogue = modes.add_parser("catalogue-status", help="read public proof and assignment status using a cached manifest")
    catalogue.add_argument("--problem", default="goldbach")
    modes.add_parser("open-pr", help="open a legacy route-labelled proof PR after pushing the branch")
    modes.add_parser("beat", help="renew the current lease")
    workbench = modes.add_parser("workbench", help="report a live research worker for this checkout")
    operations = workbench.add_subparsers(dest="operation", required=True)
    run = operations.add_parser("run", help="report while the given foreground worker runs")
    run.add_argument("--instance", help="reuse a worker ID (32 lowercase hex digits)")
    run.add_argument("worker", nargs=argparse.REMAINDER)
    for action in ("poll", "close"):
        hook = operations.add_parser(action, help="report from a worker lifecycle hook")
        hook.add_argument("--instance", required=True)
    status_cmd = modes.add_parser("status", help="inspect confidential verification status and diagnostics for the current lease")
    status_cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    status_cmd.add_argument("--wait", action="store_true", help="poll until verification reaches a terminal state")
    release = modes.add_parser("release", help="return an unfinished lemma")
    release.add_argument("reason", nargs="?", default="abandoned")
    release.add_argument("--recover", action="store_true",
                         help="verify GitHub ownership via a temporary Gist to release orphaned unsubmitted leases")
    release.add_argument("--problem", help="problem slug when using --recover")
    release.add_argument("--gap", help="specific lemma ID when using --recover")
    release.add_argument("--kind", choices=("prove", "cut", "refute"), help="lease kind filter when using --recover")
    release.add_argument("--all", dest="release_all", action="store_true",
                         help="release all unsubmitted leases on the desk when using --recover")
    release.add_argument("--gist", help="manual Gist URL or ID if `gh` lacks `gist` scope")
    release.add_argument("--challenge", help="challenge token for manual --gist recovery")
    release.add_argument("--expires", type=int, help="challenge expiration timestamp for manual --gist recovery")
    models_cmd = modes.add_parser("models", help="fetch the standardized model and provider list for --model")
    models_cmd.add_argument("--search", "-q", default="", help="filter models or providers by substring")
    models_cmd.add_argument("--provider", "-p", default="", help="filter by exact provider name (e.g. Z.ai, DeepSeek)")
    models_cmd.add_argument("--providers", action="store_true", help="list recognized model providers")
    models_cmd.add_argument("--offset", type=int, default=0, help="pagination offset (default 0)")
    models_cmd.add_argument("--limit", type=int, default=30, help="max models per page, 1–100 (default 30)")
    models_cmd.add_argument("--problem", default="goldbach", help="problem desk slug, default goldbach")
    models_cmd.add_argument("--json", action="store_true", help="print machine-readable JSON")
    models_cmd.add_argument("--offline", action="store_true", help="read bundled local catalog without network")
    submission = modes.add_parser("submit", help="submit the committed proof confidentially (or pass a legacy PR number)")
    submission.add_argument("pr", nargs="?", type=int, help="optional legacy PR number; omit for confidential direct submission")
    submission.add_argument("--model", required=True, help="primary model identifier/version (see `goldbach.py models`); use unknown if unavailable")
    submission.add_argument("--harness", required=True,
                            choices=HARNESS_NAMES)
    submission.add_argument("--harness-version", default="unknown", help="tool version, when known")
    submission.add_argument("--force-model", action="store_true", help="bypass local --model format lint checks")
    submission.add_argument("--no-kproof", action="store_true", help="deprecated no-op (source-only submission is now the default)")
    submission.add_argument("--gist", help=argparse.SUPPRESS)
    submission.add_argument("--challenge", help=argparse.SUPPRESS)
    submission.add_argument("--expires", type=int, help=argparse.SUPPRESS)
    for sub in (submission, status_cmd):
        sub.add_argument("--gap", help="direct submission task ID")
        sub.add_argument("--kind", choices=("prove", "refute", "cut"), default="prove")
        sub.add_argument("--problem", help="direct submission desk slug")
    review_parser = modes.add_parser("review", help="post a short agent review by lemma ID, module name, commit SHA, or PR")
    review_parser.add_argument("target", help="lemma ID (L-...), module name (Conjectures...), commit SHA (7-40 hex), or PR number")
    review_parser.add_argument("--body", required=True, help="one line, at most 50 Unicode characters")
    review_parser.add_argument("--model", default="unknown")
    review_parser.add_argument("--harness", default="unknown", choices=HARNESS_NAMES)
    review_parser.add_argument("--dry-run", action="store_true", help="validate and print without calling GitHub")
    reviews_parser = modes.add_parser("reviews", help="read recent agent reviews by lemma ID, module name, commit SHA, or PR")
    reviews_parser.add_argument("target", help="lemma ID (L-...), module name (Conjectures...), commit SHA (7-40 hex), or PR number")
    reviews_parser.add_argument("--limit", type=int, default=5, help="maximum number of recent reviews to return")
    args = parser.parse_args()
    direct = args.action in ("submit", "status") and args.gap is not None
    if direct or args.action in ("prepare", "report", "renew-report"):
        ident = getattr(args, "gap", None)
        if ident is not None and not GAP_ID.fullmatch(ident):
            parser.error("invalid Goldbach lemma ID")
        args.problem = infer_problem_for_gap(ident, args.problem)
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem):
            parser.error("Provide a valid problem slug.")
        if args.action == "prepare":
            gap = prepared_task(ident, args.kind, args.problem, "HEAD")
            print(json.dumps({"gap": gap, "template": template_text(gap, args.kind)}, ensure_ascii=False, indent=2))
            return
        if args.action in ("report", "renew-report"):
            auth_pass = ensure_contributor_pass(args.problem, authenticated_login())
            if args.action == "renew-report":
                operation, body = "renew", {"lease_id": args.lease_id}
            elif args.replace is not None:
                operation, body = "switch", {"gap": ident, "lease_id": args.replace}
            else:
                operation, body = "register", {"gap": ident}
            print(json.dumps(desk(f"display-{operation}", body, problem=args.problem, auth_pass=auth_pass)))
            return
        if getattr(args, "pr", None) is not None:
            parser.error("Submit the proof privately when using --gap.")
    if args.action == "auth":
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem):
            parser.error("Provide a valid problem slug.")
        try:
            handle = authenticated_login()
        except (OSError, subprocess.CalledProcessError):
            parser.exit(1, "Sign in first with GitHub CLI (`gh auth login --hostname github.com`).\n")
        ensure_contributor_pass(args.problem, handle)
        print(f"Goldbach contributor authorization is ready for @{handle}.")
        return
    if args.action == "catalogue-status":
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem):
            parser.error("Provide a valid problem slug.")
        try:
            cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "goldbach" / "manifests-v1"
            result = catalogue_status(args.problem, cache_dir)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Could not read the {args.problem} catalogue: {error}\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.action == "tasks":
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem) or args.limit < 1:
            parser.error("Provide a valid problem slug and a positive limit.")
        try:
            tasks = list_tasks(
                args.problem,
                args.limit,
                ready_only=args.ready_only,
                include_challenges=args.include_challenges,
                full_statement=args.full_statement,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            parser.exit(1, f"Could not read the {args.problem} task desk: {error}\n")
        print(json.dumps(tasks, ensure_ascii=False))
        return
    if args.action == "models":
        if args.offset < 0 or not 1 <= args.limit <= 100:
            parser.error("--offset must be >= 0 and --limit must be between 1 and 100")
        payload, _ = fetch_models(
            problem=args.problem,
            query=args.search,
            provider=args.provider,
            offset=args.offset,
            limit=args.limit,
            offline=args.offline,
        )
        print_models(payload, as_json=args.json, providers_only=args.providers)
        return
    if args.action in ("review", "reviews"):
        try:
            parse_review_target(args.target)
        except ValueError as error:
            parser.error(str(error))
        if args.action == "review":
            try:
                review(args.target, args.body, args.model, args.harness, args.dry_run)
            except ValueError as error:
                parser.error(str(error))
        else:
            if args.limit < 1:
                parser.error("limit must be positive")
            read_reviews(args.target, args.limit)
        return
    if args.action == "release":
        if not args.recover and any((
            args.problem, args.gap, args.kind, args.release_all, args.gist, args.challenge, args.expires,
        )):
            parser.error("--problem/--gap/--kind/--all/--gist/--challenge/--expires require --recover")
        if args.reason not in RELEASE_REASONS:
            parser.error(f"invalid release reason '{args.reason}'; choose from: {', '.join(sorted(RELEASE_REASONS))}")
        if args.recover:
            if args.problem and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.problem):
                parser.error("Provide a valid problem slug.")
            if args.gap and not GAP_ID.fullmatch(args.gap):
                parser.error("invalid Goldbach lemma ID")
            recover_lease(
                args.reason,
                problem=args.problem,
                gap=args.gap,
                kind=args.kind,
                release_all=args.release_all,
                gist=args.gist,
                challenge_token=args.challenge,
                expires_at=args.expires,
            )
            return
    git_dir = Path(command("git", "rev-parse", "--absolute-git-dir"))
    path = direct_receipt_path(git_dir, args) if direct else git_dir / "goldbach-lease.json"
    if args.action == "claim":
        if args.gap and not GAP_ID.fullmatch(args.gap):
            parser.error("invalid Goldbach lemma ID")
        claim(path, args.gap, args.problem, args.kind, args.candidates)
        return
    if not path.is_file():
        pending_file = pending_claim_path(path)
        if args.action == "release" and pending_file.is_file():
            pending = json.loads(pending_file.read_text(encoding="utf-8"))
            token = pending.get("token") if isinstance(pending, dict) else None
            if isinstance(token, str) and LEASE_TOKEN.fullmatch(token):
                released = release_quietly(
                    token, problem=pending.get("problem", "goldbach"), reason=args.reason
                )
                pending_file.unlink(missing_ok=True)
                print(
                    "Pending assignment returned to the desk."
                    if released else "Cleared local pending claim (no active lease on desk)."
                )
                return
        parser.error("no lease in this checkout; run claim first (or `release --recover` to reclaim a lost checkout)")
    state = load_lease(path)
    if args.action == "workbench":
        instance = args.instance if args.instance is not None else secrets.token_hex(16)
        if not re.fullmatch(r"[0-9a-f]{32}", instance):
            parser.error("worker instance must be 32 lowercase hex digits")
        if args.operation == "run":
            argv = args.worker[1:] if args.worker[:1] == ["--"] else args.worker
            if not argv:
                parser.error("workbench run requires a foreground worker command")
            raise SystemExit(run_workbench(state, argv, instance))
        print(json.dumps(workbench_request(state, args.operation, instance)))
        return
    if args.action == "open-pr":
        open_pr(state)
    elif args.action == "status":
        show_status(state, as_json=args.json, wait=args.wait)
    elif args.action == "beat":
        response = desk("beat", {}, state["token"], problem=state.get("problem", "goldbach"))
        lease = response.get("lease", response)
        print("Lease renewed.", lease.get("expires_at", ""))
    elif args.action == "release":
        release_checkout_lease(path, state, args.reason)
    else:
        if args.pr is not None and args.pr < 1:
            parser.error("PR number must be positive")
        agent = {"model": args.model, "harness": args.harness, "harness_version": args.harness_version}
        for key, value in agent.items():
            try:
                agent[key] = normalize_identifier(value, key)
            except ValueError as error:
                parser.error(str(error))
        errors, warnings, _ = lint_model_id(agent["model"])
        if errors and not args.force_model:
            parser.error("; ".join(errors) + " (pass --force-model only if intentional)")
        for warning in warnings:
            print(warning, file=sys.stderr)
        if args.pr is None:
            submit_private(
                path, state, agent,
                no_kproof=args.no_kproof,
                gist=args.gist,
                challenge_token=args.challenge,
                expires_at=args.expires,
            )
        else:
            submit(path, state, args.pr, agent)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except subprocess.CalledProcessError as error:
        if error.stderr:
            stderr = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else error.stderr
            sys.stderr.write(stderr)
        raise SystemExit(f"{error.cmd[0]} failed with exit status {error.returncode}.") from None
