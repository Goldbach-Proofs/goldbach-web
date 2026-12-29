"""Read-only projections for submissions, CI jobs and aggregate queue counters.

The caller owns the connection and its transaction. Row conversion and JSON
decoding run after database access, without holding the platform writer lock.
"""

from __future__ import annotations

import json
from typing import Any


# Require both the original submission desk and the task's current location.
# Moving a task must not make a previously hidden desk's archive public.
_PUBLIC_SUBMISSION = """EXISTS (
    SELECT 1 FROM tasks t JOIN desks d ON d.slug=t.desk JOIN desks original ON original.slug=submissions.desk
    WHERE t.id=submissions.task_id AND t.visibility='public'
      AND d.visibility='public' AND original.visibility='public')"""


def public_proof_history(db, handle: str, limit: int | None = None) -> list[dict[str, Any]]:
    """Read both generations of the shared core, never a private lease payload.

    A verified control-plane submission may also have a mirrored Desk lease.
    The Desk receipt is not a submission ID. Prefer native records for a given
    contributor, task and kind, even if the task moved to another public desk.
    Apply visibility before ranking and limit only after discarding mirrors.
    """
    limit_sql = "" if limit is None else "\n        LIMIT ?"
    params: tuple[Any, ...] = (handle, handle) if limit is None else (handle, handle, limit)
    rows = db.execute(f"""
        WITH history AS (
            SELECT id, desk, task_id, kind, module, handle, model, harness,
                   harness_version, file_count, total_bytes, state, points_awarded,
                   elapsed_ms, created_at, started_at, finished_at, 0 AS legacy
            FROM submissions WHERE lower(handle)=lower(?) AND state='accepted'
            UNION ALL
            SELECT 'legacy:' || l.desk || ':' || CAST(l.run_id AS TEXT), l.desk, l.gap,
                   l.kind, l.target_module, l.handle, l.model, l.harness, l.harness_version,
                   0, 0, 'accepted', 0, 0, COALESCE(l.submitted_at, l.claimed_at),
                   NULL, l.finished_at, 1
            FROM goldbach_leases l JOIN tasks current_task ON current_task.id=l.gap
                 AND current_task.statement_sha256=l.statement_sha256 AND l.statement_sha256<>''
            WHERE lower(l.handle)=lower(?) AND l.verdict='ACCEPTED' AND l.kind IN ('prove','cut')
              AND l.run_id IS NOT NULL AND l.finished_at IS NOT NULL
        ), ranked AS (
            SELECT submissions.*, ROW_NUMBER() OVER (
                PARTITION BY task_id, kind ORDER BY legacy, finished_at DESC, id DESC
            ) AS position
            FROM history AS submissions WHERE {_PUBLIC_SUBMISSION}
        )
        SELECT * FROM ranked WHERE legacy=0 OR position=1
        ORDER BY COALESCE(NULLIF(finished_at, 0), created_at) DESC, id DESC{limit_sql}
    """, params).fetchall()
    return [dict(row) for row in rows]


_PUBLIC_JOB = f"""EXISTS (SELECT 1 FROM desks d WHERE d.slug=jobs.desk AND d.visibility='public')
    AND (jobs.kind!='verify' OR EXISTS (
        SELECT 1 FROM submissions WHERE submissions.id=jobs.target_id AND {_PUBLIC_SUBMISSION}))"""

# Bulk reads can reuse the small set of public slugs. IS TRUE keeps these
# membership tests as filters in PostgreSQL, avoiding a distinct task ID scan
# followed by one submission lookup per (task, desk) on small desk catalogues.
_PUBLIC_DESKS = "(SELECT slug FROM desks WHERE visibility='public')"
_PUBLIC_SUBMISSIONS_SCAN = f"""(submissions.desk IN {_PUBLIC_DESKS}) IS TRUE
    AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=submissions.task_id
                AND t.visibility='public' AND (t.desk IN {_PUBLIC_DESKS}) IS TRUE)"""


def _public_jobs_scan(submission_ids: str) -> str:
    return f"""(jobs.desk IN {_PUBLIC_DESKS}) IS TRUE
        AND (jobs.kind!='verify' OR jobs.target_id IN ({submission_ids}))"""


_PUBLIC_JOBS_SCAN = _public_jobs_scan(f"SELECT id FROM submissions WHERE {_PUBLIC_SUBMISSIONS_SCAN}")


_SUBMISSION_FIELDS = (
    "id", "desk", "task_id", "kind", "module", "entry_file", "handle", "model", "harness",
    "harness_version", "bundle_sha256", "file_count", "total_bytes", "state", "points_awarded",
    "elapsed_ms", "created_at", "started_at", "finished_at",
)
_JOB_FIELDS = (
    "id", "kind", "desk", "target_id", "capability", "ci_backend", "state", "stage", "attempts",
    "created_at", "started_at", "finished_at",
)
_LATEST_JOB = ("id", "state", "stage", "worker_id", "attempts")
QUEUE_PHASES = ("v3_queued", "v3_running", "v4_ready", "v4_retry", "v4_dispatched", "v4_running")


def event_job(db, job_id: str, *, progress: bool, child: bool):
    """Avoid transferring the batch's entire list of Lean statements for every child."""
    columns = "id, kind, target_id, state, stage, attempts"
    if child:
        columns += ", ci_v4_subresults_json"
        if not progress:
            size = (
                "CASE WHEN kind = 'check_statement' THEN"
                " CASE WHEN payload_json IS JSON OBJECT THEN"
                " CASE WHEN json_typeof(payload_json::json->'statements') = 'array'"
                " THEN json_array_length(payload_json::json->'statements') ELSE 0 END"
                " ELSE 0 END ELSE 0 END"
                if hasattr(db, "pg")
                else "CASE WHEN kind = 'check_statement' THEN"
                " CASE WHEN json_valid(payload_json) AND json_type(payload_json, '$.statements') = 'array'"
                " THEN json_array_length(payload_json, '$.statements') ELSE 0 END"
                " ELSE 0 END"
            )
            columns += f", {size} AS batch_size"
    elif not progress:
        columns = "*"
    return db.execute(f"SELECT {columns} FROM jobs WHERE id = ?", (job_id,)).fetchone()


def queue_summary(counts: dict[str, int]) -> dict[str, Any]:
    return {
        "ci_queue": counts,
        "ci_v3_inflight": counts["v3_queued"] + counts["v3_running"],
        "ci_v4_inflight": counts["v4_ready"] + counts["v4_retry"] + counts["v4_dispatched"] + counts["v4_running"],
    }


def submission_row(db, submission_id: str, *, authenticated: bool):
    # Visibility, current state and the latest job must come from one statement.
    private = ("files_json, diagnostic, manifest_json" if authenticated else
               "CASE WHEN submissions.state='accepted' THEN manifest_json END AS manifest_json")
    return db.execute(f"""
        SELECT {', '.join('submissions.' + field for field in _SUBMISSION_FIELDS)},
               submissions.actor_id, submissions.uses_grh, submissions.priority,
               {private}, ({_PUBLIC_SUBMISSION}) AS is_public,
               {', '.join('j.' + field + ' AS job_' + field for field in _LATEST_JOB)}
        FROM submissions
        LEFT JOIN jobs j ON j.id=(
            SELECT id FROM jobs WHERE target_id=submissions.id ORDER BY created_at DESC LIMIT 1
        )
        WHERE submissions.id=?
    """, (submission_id,)).fetchone()


def submission_view(row, *, privileged: bool) -> dict[str, Any]:
    out = {key: row[key] for key in _SUBMISSION_FIELDS}
    priority = int(row["priority"] or 0)
    job = {key: row["job_" + key] for key in _LATEST_JOB} if row["job_id"] is not None else None
    out.update(uses_grh=bool(row["uses_grh"]), priority=priority,
               queue="priority" if priority > 0 else "normal", job=job)
    if privileged:
        out["files"] = json.loads(row["files_json"] or "[]")
        out["diagnostic"] = row["diagnostic"]
    if privileged or row["state"] == "accepted":
        out["manifest"] = json.loads(row["manifest_json"]) if row["manifest_json"] else None
    return out


def job_row(db, job_id: str, *, authenticated: bool):
    private = ", worker_id, payload_json, result_json" if authenticated else ""
    return db.execute(f"""
        SELECT {', '.join(_JOB_FIELDS)}, owner_actor_id, ({_PUBLIC_JOB}) AS is_public {private}
        FROM jobs WHERE id=?
    """, (job_id,)).fetchone()


def job_view(row, *, privileged: bool) -> dict[str, Any]:
    out = {key: row[key] for key in _JOB_FIELDS}
    if privileged:
        out["worker_id"] = row["worker_id"]
        out["payload"] = json.loads(row["payload_json"] or "{}")
        out["result"] = json.loads(row["result_json"]) if row["result_json"] else None
        if isinstance(out["result"], dict):
            out["result"].pop("_leck_audit", None)
    return out


def _queue_counts(db, *, public_only: bool, now: int):
    # Count submissions and jobs in a single snapshot. A public scan checks
    # each submission's current and original desk only once. Operator totals
    # can use the state index alone for the historical part of the queue.
    if public_only:
        visible = f"""WITH visible AS MATERIALIZED (
            SELECT id, state FROM submissions WHERE {_PUBLIC_SUBMISSIONS_SCAN}
        )"""
        submissions = "visible"
        where = _public_jobs_scan("SELECT id FROM visible")
        backend = "CASE WHEN state IN ('queued','running') THEN ci_backend ELSE '' END"
        historical = ""
    else:
        visible = ""
        submissions = "submissions"
        where = "state IN ('queued','running')"
        backend = "ci_backend"
        historical = """UNION ALL SELECT 'job', state, '', COUNT(*), 0, 0 FROM jobs
            WHERE state NOT IN ('queued','running') GROUP BY state"""
    return db.execute(f"""
        {visible}
        SELECT 'submission', state, '', COUNT(*), 0, 0 FROM {submissions} GROUP BY state
        UNION ALL
        SELECT 'job', state, {backend}, COUNT(*), COUNT(ci_v4_dispatched_at),
               COUNT(CASE WHEN ci_v4_dispatched_at IS NULL AND ci_v4_next_retry_at <= ? THEN 1 END)
        FROM jobs WHERE {where} GROUP BY {backend}, state
        {historical}
    """, (now,))


def verified_proof_count(db) -> int:
    return db.execute("SELECT COUNT(*) FROM verified_proofs").fetchone()[0]


def overview_counts(db, *, public_only: bool, now: int) -> dict[str, Any]:
    task_filter = f"WHERE visibility='public' AND desk IN {_PUBLIC_DESKS}" if public_only else ""
    tasks = dict(db.execute(f"SELECT status, COUNT(*) FROM tasks {task_filter} GROUP BY status"))
    queue = dict.fromkeys(QUEUE_PHASES, 0)
    jobs, submissions = {}, {}
    for source, state, backend, n, sent, ready in _queue_counts(db, public_only=public_only, now=now):
        if source == "submission":
            submissions[state] = n
            continue
        jobs[state] = jobs.get(state, 0) + n
        if backend == "v4" and state == "queued":
            queue.update(v4_ready=ready, v4_retry=n - sent - ready, v4_dispatched=sent)
        elif state in ("queued", "running") and backend in ("v3", "v4"):
            queue[f"{backend}_{state}"] = n
    workers, online = db.execute("""
        SELECT COUNT(*), COUNT(CASE WHEN last_seen_at >= ? THEN 1 END) FROM workers
    """, (now - 180,)).fetchone()
    return {
        "tasks": tasks, "submissions": submissions, "jobs": jobs, **queue_summary(queue),
        "verified_imports_count": verified_proof_count(db),
        "workers_online": online, "workers_total": workers,
    }


# A child can report progress while its siblings are still being submitted.
# Such parents have a result map but no full-batch acknowledgement. Keep the
# explicit state filter so polling can use the existing active-job indexes.
# IS TRUE keeps PostgreSQL from scanning the target/kind index for the OR.
DISPATCHABLE_V4 = """
    ci_backend='v4' AND state IN ('queued','running') AND ci_v4_dispatched_at IS NULL
    AND (state='queued' OR (kind='check_statement' AND ci_v4_subresults_json IS NOT NULL)) IS TRUE
"""


def pending_jobs(db, *, now: int, limit: int):
    # Sort narrow IDs first. Only the selected batch needs job payloads,
    # submitter metadata and potentially large statement drafts.
    return db.execute(f"""
        WITH pending AS (
            SELECT id, CASE kind WHEN 'check_statement' THEN 0 WHEN 'assembly' THEN 1 ELSE 2 END AS rank
            FROM jobs
            WHERE {DISPATCHABLE_V4} AND ci_v4_next_retry_at <= ?
            ORDER BY rank, created_at LIMIT ?
        )
        SELECT j.id, j.kind, j.desk, j.target_id, j.capability, j.created_at, j.ci_v4_attempts, j.payload_json,
               s.handle AS sub_handle, s.model AS sub_model, s.harness AS sub_harness,
               s.files_json AS sub_files_json,
               s.harness_version AS sub_harness_version, d.handle AS draft_handle, d.tasks_json AS draft_tasks_json
        FROM pending p JOIN jobs j ON j.id=p.id
        LEFT JOIN submissions s ON j.kind='verify' AND s.id=j.target_id
        LEFT JOIN pending_task_drafts d ON j.kind='check_statement' AND d.job_id=j.id
        ORDER BY p.rank, j.created_at
    """, (now, limit)).fetchall()


def dispatch_item(row) -> dict[str, Any]:
    draft_modules = {}
    if row["draft_tasks_json"]:
        try:
            for task in json.loads(row["draft_tasks_json"]):
                if isinstance(task, dict) and task.get("id") and task.get("module"):
                    draft_modules[str(task["id"])] = str(task["module"])
        except ValueError:
            pass
    try:
        files_json = row["sub_files_json"]
    except (KeyError, IndexError):
        files_json = None
    return {
        "id": row["id"],
        "kind": row["kind"],
        "desk": row["desk"],
        "target_id": row["target_id"],
        "capability": row["capability"],
        "created_at": int(row["created_at"]),
        "ci_v4_attempts": int(row["ci_v4_attempts"] or 0),
        "payload": json.loads(row["payload_json"] or "{}"),
        # The pending query already joined the submission row. Carry its file
        # manifest with the payload so dispatch does not retake the store's
        # writer lock for every job.
        "files_json": files_json,
        "submitter": row["sub_handle"] or row["draft_handle"] or "contributor",
        "model": row["sub_model"] or "",
        "harness": row["sub_harness"] or "",
        "harness_version": row["sub_harness_version"] or "",
        "draft_modules": draft_modules,
    }


def stale_dispatched_v4_jobs(db, *, stale_before: int, limit: int):
    """Select active CI v4 jobs dispatched at or before `stale_before` using idx_jobs_backend."""
    return db.execute(
        """
        SELECT id, kind, desk, target_id, state, stage, created_at, started_at,
               ci_v4_dispatched_at, ci_v4_subresults_json,
               CASE WHEN kind = 'check_statement' THEN payload_json ELSE NULL END AS payload_json
        FROM jobs
        WHERE ci_backend = 'v4'
          AND state IN ('queued', 'running')
          AND ci_v4_dispatched_at IS NOT NULL
          AND ci_v4_dispatched_at <= ?
        ORDER BY created_at ASC
        LIMIT ?
        """,
        (stale_before, limit),
    ).fetchall()


def stale_job_item(row) -> dict[str, Any]:
    try:
        subresults = json.loads(row["ci_v4_subresults_json"] or "{}")
    except ValueError:
        subresults = {}
    if not isinstance(subresults, dict):
        subresults = {}
    statement_count = 0
    if row["kind"] == "check_statement":
        try:
            payload = json.loads(row["payload_json"] or "{}")
            stmts = payload.get("statements") if isinstance(payload, dict) else None
            if isinstance(stmts, list):
                statement_count = len(stmts)
        except ValueError:
            statement_count = 0
    return {
        "id": str(row["id"]),
        "kind": str(row["kind"]),
        "desk": str(row["desk"]),
        "target_id": str(row["target_id"] or ""),
        "state": str(row["state"]),
        "stage": str(row["stage"] or ""),
        "created_at": int(row["created_at"]),
        "started_at": int(row["started_at"]) if row["started_at"] is not None else None,
        "ci_v4_dispatched_at": int(row["ci_v4_dispatched_at"]),
        "subresults": subresults,
        "statement_count": statement_count,
    }
