"""Operator administration CLI for Goldbach v3 (runs directly on the server host)."""

from __future__ import annotations

import argparse
import json
import os

from .store import PlatformStore


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Goldbach v3 local admin CLI")
    parser.add_argument("--state", default=os.environ.get("GB_STATE_DIR", "/var/lib/goldbach-v3"))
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

    tsub.add_parser("list", help="List all tokens")

    p_rev = tsub.add_parser("revoke", help="Revoke a token by token_id")
    p_rev.add_argument("token_id")

    p_set = tsub.add_parser("set-scopes", help="Replace scopes on an existing active token")
    p_set.add_argument("token_id")
    p_set.add_argument(
        "--scopes",
        required=True,
        help="Comma-separated: submit,publish,priority_queue,worker,admin,super_admin",
    )

    sub.add_parser("overview", help="Show database summary")

    args = parser.parse_args(argv)
    store = PlatformStore(args.state)
    try:
        if args.cmd == "token":
            if args.tcmd == "issue":
                scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
                ttl = args.ttl_days * 86400 if args.ttl_days > 0 else None
                res = store.issue_token(args.handle, scopes, label=args.label, ttl_seconds=ttl)
                print(json.dumps(res, indent=2, ensure_ascii=False))
            elif args.tcmd == "list":
                print(json.dumps(store.list_tokens(), indent=2, ensure_ascii=False))
            elif args.tcmd == "revoke":
                ok = store.revoke_token(args.token_id)
                print(json.dumps({"revoked": ok, "token_id": args.token_id}))
            elif args.tcmd == "set-scopes":
                scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
                res = store.update_token_scopes(args.token_id, scopes)
                print(json.dumps(res, indent=2, ensure_ascii=False))
        elif args.cmd == "overview":
            print(json.dumps(store.overview(), indent=2, ensure_ascii=False))
    finally:
        store.close()


if __name__ == "__main__":
    main()
