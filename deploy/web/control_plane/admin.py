"""Operator administration CLI for Goldbach v3 (supports PostgreSQL, three-DB, and legacy SQLite)."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path

from .local_tokens import ENVIRONMENTS, TokenOps, open_core_db, resolve_workspace_work_dir
from .store import PlatformStore


def _is_write_command(args: argparse.Namespace) -> bool:
    return args.cmd == "token" and args.tcmd in ("issue", "revoke", "set-scopes")


def _run_with_ops(args: argparse.Namespace, ops: TokenOps, *, actor: str) -> None:
    if args.cmd == "token":
        if args.tcmd == "issue":
            scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
            ttl = args.ttl_days * 86400 if args.ttl_days > 0 else None
            res = ops.issue_token(args.handle, scopes, label=args.label, ttl_seconds=ttl, issued_by=actor)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.tcmd == "list":
            res = ops.list_tokens(handle=args.handle, active_only=args.active_only)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.tcmd == "revoke":
            res = ops.revoke_token(args.token_id, revoked_by=actor, force=args.force)
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.tcmd == "set-scopes":
            scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
            res = ops.update_token_scopes(args.token_id, scopes, updated_by=actor, force=args.force)
            print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "overview":
        print(json.dumps(ops.overview(), indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Goldbach v3 local admin CLI")
    parser.add_argument(
        "--state",
        "--state-dir",
        dest="state",
        default=os.environ.get("STATE_DIRECTORY") or os.environ.get("GB_STATE_DIR", "/var/lib/goldbach-v3"),
        help="State directory (three-DB/PG binding root or legacy v3 directory)",
    )
    parser.add_argument(
        "--environment",
        "--env",
        dest="environment",
        choices=ENVIRONMENTS,
        default=None,
        help="Explicit three-DB/PostgreSQL environment when auto-detection is ambiguous",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tok = sub.add_parser("token", help="Manage API tokens")
    tsub = p_tok.add_subparsers(dest="tcmd", required=True)

    p_issue = tsub.add_parser("issue", help="Issue a new bearer token")
    p_issue.add_argument("--handle", required=True)
    p_issue.add_argument(
        "--scopes",
        required=True,
        help="Comma-separated: submit,publish,priority_queue,worker,admin,super_admin",
    )
    p_issue.add_argument("--label", default="")
    p_issue.add_argument("--ttl-days", type=int, default=0, help="0 = no expiry")

    p_list = tsub.add_parser("list", help="List tokens")
    p_list.add_argument("--handle", default=None)
    p_list.add_argument("--active-only", action="store_true")

    p_rev = tsub.add_parser("revoke", help="Revoke a token by token_id")
    p_rev.add_argument("token_id")
    p_rev.add_argument("--force", action="store_true", help="Override last super_admin protection")

    p_set = tsub.add_parser("set-scopes", help="Replace scopes on an existing active token")
    p_set.add_argument("token_id")
    p_set.add_argument(
        "--scopes",
        required=True,
        help="Comma-separated: submit,publish,priority_queue,worker,admin,super_admin",
    )
    p_set.add_argument("--force", action="store_true", help="Override last super_admin protection")

    sub.add_parser("overview", help="Show database summary")

    args = parser.parse_args(argv)
    operator = os.environ.get("SUDO_USER") or os.environ.get("USER") or "admin"
    actor = f"local-cli:{operator}"

    resolved = resolve_workspace_work_dir(Path(args.state), args.environment)
    if resolved is not None:
        work_dir, _, _ = resolved
        write = _is_write_command(args)
        conn, _, _ = open_core_db(work_dir, read_only=not write, platform=write)
        with closing(conn):
            _run_with_ops(args, TokenOps(conn), actor=actor)
        return

    if args.environment is not None:
        raise SystemExit(f"未在 {args.state} 中找到 phase1-{args.environment}-writer.json 绑定")

    store = PlatformStore(args.state)
    try:
        if args.cmd == "token":
            if args.tcmd == "issue":
                scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
                ttl = args.ttl_days * 86400 if args.ttl_days > 0 else None
                res = store.issue_token(args.handle, scopes, label=args.label, ttl_seconds=ttl, issued_by=actor)
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif args.tcmd == "list":
                rows = store.list_tokens()
                if args.handle:
                    rows = [r for r in rows if str(r.get("handle", "")).lower() == args.handle.strip().lower()]
                if args.active_only:
                    import time
                    now = int(time.time())
                    rows = [
                        r for r in rows
                        if r.get("revoked_at") is None and (r.get("expires_at") is None or int(r["expires_at"]) >= now)
                    ]
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            elif args.tcmd == "revoke":
                ok = store.revoke_token(args.token_id, revoked_by=actor)
                print(json.dumps({"revoked": ok, "token_id": args.token_id}))
            elif args.tcmd == "set-scopes":
                scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
                res = store.update_token_scopes(args.token_id, scopes, updated_by=actor)
                print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "overview":
            print(json.dumps(store.overview(), indent=2, ensure_ascii=False))
    finally:
        store.close()


if __name__ == "__main__":
    main()
