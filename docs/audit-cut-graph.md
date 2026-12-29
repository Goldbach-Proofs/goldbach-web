# Cut graph read-only audit

`deploy/audit_cut_graph.py` is a private, maintainer-side, **read-only** consistency
checker for a persisted cut graph. It checks that `cut_tasks`, `reductions`,
`cut_premises`, `assembled_proofs`, `goldbach_task_openings`, `goldbach_leases` and
`verdicts` agree, and reports structure/state/provenance inconsistencies without
repairing or writing anything.

Migrated from `CGandGameEngineLearner/goldbach-proofs` PR #6665. The tool and its
82 unit tests (`tests/test_audit_cut_graph.py`) are unchanged in logic; the scope
note below reflects `goldbach-web`'s current storage architecture.

```sh
python -m deploy.audit_cut_graph --db desk.sqlite3 [--json] [--gaps gaps.json] \
    [--include-provenance] [--output report.json] [--max-alerts N]
python -m unittest tests.test_audit_cut_graph -v
```

## Read-only guarantee

- SQLite is opened `file:...?mode=ro` plus `PRAGMA query_only=ON`; no INSERT,
  UPDATE, DELETE or DDL is issued.
- Live WAL databases are refused: SQLite may create or rewrite `-wal`/`-shm`
  sidecars even through a read-only connection. Audit a copied/checkpointed
  snapshot or a plain-journal database. Plain-journal audits leave the database
  byte-identical.
- The lease reader uses a fixed `SELECT` whitelist (`run_id, gap, kind, verdict,
  head, pr`, plus optional `published_sha`); `token_hash`, `ip_key`, `github_uid`,
  `private_diagnostic`, `handle` and `finished_at` are never selected.
- Default reports are sanitized (task/run IDs, state/reason, child IDs, depth and
  alerts). `--include-provenance` adds run/pr/head provenance, never auth material.
- `--output` refuses paths inside the repository and SQLite sidecars.

Exit codes: `0` clean, `1` alerts (error/warning), `2` fail-closed (missing file,
missing tables/columns, malformed catalogue, corrupt records). Unverified
references are reported separately and never claimed as confirmed or missing.

## Scope in `goldbach-web`

Production desks now use a three-file SQLite layout: the logical `reductions`
table maps to `desk_reductions` with a `desk` column, and the control plane and
fact graph live in Postgres. This auditor operates on a **single-desk SQLite
snapshot or exported desk database** exposing the logical table names produced
by `deploy/web/desk/three_db.py`. It does not connect to Postgres or to a live
three-file core database directly, and it does not guess a schema mapping;
fail-closed schema checks report missing tables instead.

The audit's rules mirror the current `deploy/reductions.py` implementation in
this repository: 1-based `cut_origin.position` vs 0-based `cut_premises.position`,
2–4 premises per adopted run, exact textual `by_statement` reuse, same-parent
live `duplicate_cut`, `MAX_DEPTH = 8`, `MAX_LIVE = 3`, and the `AWARDED_CUTS`
identity (`reason IS NULL` + `cut_premises` rows). See
[discussions/526](https://github.com/Goldbach-Proofs/goldbach-web/discussions/526)
and [discussions/531](https://github.com/Goldbach-Proofs/goldbach-web/discussions/531)
for the mathematical equivalence and textual-identity audit context.
