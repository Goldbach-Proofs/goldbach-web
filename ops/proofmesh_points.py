"""Install ProofMesh storage in an offline candidate of an existing three-DB site."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from deploy.web.desk.proofmesh import install_scoped
from ops.phase1_writer import offline_update


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--environment", choices=("local", "staging", "production"), required=True)
    args = parser.parse_args()
    with offline_update(args.state_dir, args.environment) as stage:
        core = stage / "goldbach.sqlite3"
        activity = stage / "activity.sqlite3"
        with closing(sqlite3.connect(core.as_uri() + "?mode=rw", uri=True)) as conn, conn:
            conn.execute("ATTACH DATABASE ? AS act", (activity.as_uri() + "?mode=rw",))
            conn.execute("BEGIN IMMEDIATE")
            install_scoped(conn)


if __name__ == "__main__":
    main()
