#!/usr/bin/env python3
"""Switch the held Goldbach core. Use the site gate separately to reopen and verify HTTP."""
import argparse
import json
import os
import re
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "deploy")]

from ops import phase1_recovery, phase1_writer
from ops.postgres_core import workspace
from ops.sqlite_3db.convert import (
    migrate_agent_exchange,
    migrate_open_governance,
    migrate_points,
    migrate_proofmesh,
    migrate_task_ratings,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--environment", required=True, choices=("production", "staging", "local"))
    parser.add_argument("--to", required=True, choices=["sqlite","postgresql","resume-current-postgresql",
                                                        "migrate-points", "migrate-agent-exchange",
                                                        "migrate-task-ratings", "migrate-proofmesh",
                                                        "migrate-open-governance"])
    args = parser.parse_args()
    state = args.state_dir.resolve(strict=True)
    environment = os.environ.get("WEB_ENV")
    if environment is not None and environment != args.environment:
        parser.error("--environment differs from WEB_ENV")
    if args.environment == "production":
        directory = os.environ.get("STATE_DIRECTORY")
        if environment != "production" or not directory or Path(directory).resolve(strict=True) != state:
            parser.error("Production requires WEB_ENV=production and the configured STATE_DIRECTORY")
    started = time.monotonic()
    with phase1_writer.maintenance(state,args.environment) as (root, doc):
        hold = phase1_writer.manual_hold_path(state, args.environment)
        if not hold.is_file():
            raise ValueError("Explicit maintenance hold required")
        if args.environment == "production" or (environment == "staging" and os.environ.get("SITE_SHA")):
            sha = os.environ.get("SITE_SHA", "")
            if (not re.fullmatch(r"[0-9a-f]{40}", sha)
                    or json.loads(hold.read_bytes()) != {"environment": args.environment, "site_revision": sha}):
                raise ValueError("Run hold on the active release and use its SITE_SHA in the operator")
        prev = workspace.core_postgres.binding(root / "work/goldbach.sqlite3")
        if args.to == "migrate-points":
            phase1_writer.verify_hold(root, doc)
            if prev:
                from ops.postgres_core.transfer import migrate_points as migrate_postgres_points
                schema, generation = doc['held_hashes']['postgres'].split(':')
                if prev[0] != schema:
                    raise ValueError('Maintenance receipt mismatch')
                with workspace.operator_connections(args.environment) as (web, owner):
                    migrate_postgres_points(owner, schema, web.info.user, generation=int(generation))
            else:
                with phase1_recovery.candidate(state, root, doc) as stage:
                    migrate_points(stage / 'work/goldbach.sqlite3')
        elif args.to == "migrate-agent-exchange":
            phase1_writer.verify_hold(root, doc)
            if prev:
                from ops.postgres_core.transfer import migrate_agent_exchange as migrate_postgres_agent_exchange
                schema, generation = doc['held_hashes']['postgres'].split(':')
                if prev[0] != schema:
                    raise ValueError('Maintenance receipt mismatch')
                with workspace.operator_connections(args.environment) as (web, owner):
                    migrate_postgres_agent_exchange(owner, schema, web.info.user, generation=int(generation))
            else:
                with phase1_recovery.candidate(state, root, doc) as stage:
                    migrate_agent_exchange(stage / 'work/goldbach.sqlite3')
        elif args.to == "migrate-task-ratings":
            phase1_writer.verify_hold(root, doc)
            if prev:
                from ops.postgres_core.transfer import migrate_task_ratings as migrate_postgres_task_ratings
                schema, generation = doc['held_hashes']['postgres'].split(':')
                if prev[0] != schema:
                    raise ValueError('Maintenance receipt mismatch')
                with workspace.operator_connections(args.environment) as (web, owner):
                    migrate_postgres_task_ratings(owner, schema, web.info.user, generation=int(generation))
            else:
                with phase1_recovery.candidate(state, root, doc) as stage:
                    migrate_task_ratings(stage / 'work/goldbach.sqlite3')
        elif args.to == "migrate-proofmesh":
            phase1_writer.verify_hold(root, doc)
            if prev:
                from ops.postgres_core.transfer import migrate_proofmesh as migrate_postgres_proofmesh
                schema, generation = doc['held_hashes']['postgres'].split(':')
                if prev[0] != schema:
                    raise ValueError('Maintenance receipt mismatch')
                with workspace.operator_connections(args.environment) as (web, owner):
                    migrate_postgres_proofmesh(owner, schema, web.info.user, generation=int(generation))
            else:
                with phase1_recovery.candidate(state, root, doc) as stage:
                    migrate_proofmesh(stage / 'work/goldbach.sqlite3')
        elif args.to == "migrate-open-governance":
            phase1_writer.verify_hold(root, doc)
            if prev:
                from ops.postgres_core.transfer import migrate_open_governance as migrate_postgres_open_governance
                schema, generation = doc['held_hashes']['postgres'].split(':')
                if prev[0] != schema:
                    raise ValueError('Maintenance receipt mismatch')
                with workspace.operator_connections(args.environment) as (web, owner):
                    migrate_postgres_open_governance(owner, schema, web.info.user, generation=int(generation))
            else:
                with phase1_recovery.candidate(state, root, doc) as stage:
                    migrate_open_governance(stage / 'work/goldbach.sqlite3')
        elif args.to == "resume-current-postgresql":
            if not prev:
                raise ValueError("Current batch is not a PostgreSQL batch")
            schema, generation = doc["held_hashes"]["postgres"].split(":")
            if prev[0] != schema:
                raise ValueError("Retirement receipt mismatch")
            workspace.set_writable(schema, int(generation), True, args.environment)
        else:
            current = "postgresql" if prev else "sqlite"
            if args.to == current:
                raise ValueError(f"Current batch already uses {current}")
            with phase1_recovery.candidate(state, root, doc, backend=args.to):
                pass
    print(json.dumps(dict(core=args.to, held=True, elapsed_seconds=round(time.monotonic()-started,3))))


if __name__ == "__main__":
    main()
