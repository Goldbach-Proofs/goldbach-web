"""Submission intake, job status and signed CI callbacks."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from .. import bridge, ci_v4, policy, scoring_tiers
from ..bundles import parse_submission_payload
from ..errors import StoreError
from ..store import DEFAULT_PRIORITY_QUEUE_LEVEL, has_priority_queue_scope
from .request import Request


def list_submissions(req: Request) -> None:
    public_only = "admin" not in (req.optional_auth() or {}).get("scopes", ())
    handle = req.param("handle") or None
    task_id = req.param("task_id") or None
    limit = max(1, min(200, req.int_param("limit", 30)))
    if (
        public_only
        and callable(getattr(type(req.store), "get_cached_public_submissions_json", None))
        and callable(getattr(type(req.plane), "_send_conditional_raw_json", None))
    ):
        key = (handle or "", task_id or "", limit)
        raw, etag = req.store.get_cached_public_submissions_json(
            key,
            lambda: {
                "submissions": req.store.list_submissions(
                    public_only=True,
                    handle=handle,
                    task_id=task_id,
                    limit=limit,
                )
            },
        )
        req.plane._send_conditional_raw_json(req.handler, raw, etag)
        return
    subs = req.store.list_submissions(
        public_only=public_only,
        handle=handle,
        task_id=task_id,
        limit=limit,
    )
    req.send_json(200, {"submissions": subs})


def get_submission(req: Request, submission_id: str) -> None:
    sub = req.store.get_submission(submission_id, viewer=req.optional_auth())
    if "files" in sub:
        is_terminal = str(sub.get("state") or "") not in ("queued", "running")
        sub.update(
            req.plane.fetch_ci_v4_log_fields(
                submission_id=submission_id,
                include_stage=False,
                use_cache=is_terminal,
            )
        )
    req.send_json(200, sub)


def get_job(req: Request, job_id: str) -> None:
    req.send_json(200, req.store.get_job(job_id, viewer=req.optional_auth()))


def submit(req: Request) -> None:
    actor = req.require_auth("submit")
    limits = policy.bundle_limits_for_scopes(actor.get("scopes"))
    with tempfile.TemporaryDirectory(
        prefix=".upload-",
        dir=req.store.state_dir,
    ) as upload_dir:
        raw_body_path = Path(upload_dir) / "request-body"
        req.plane._read_body_to_path(
            req.handler,
            raw_body_path,
            max_bytes=limits.max_bundle_archive_bytes,
        )
        with raw_body_path.open("rb") as raw_body:
            meta, files = parse_submission_payload(
                req.handler.headers.get("Content-Type", ""),
                raw_body,
                req.query,
                limits=limits,
                temp_dir=Path(upload_dir),
            )
        sub_task_id = str(meta.get("task_id", "")).strip()
        req.ensure_legacy_task(sub_task_id)
        sub_desk = req.store.get_task_desk(sub_task_id, allow_reserved=True)
        if not sub_desk:
            raise StoreError("task_not_found", f"task {sub_task_id!r} not found", status=404)
        req.plane._enforce_assembly_lock(sub_desk, sub_task_id)
        no_prio_hdr = (req.handler.headers.get("X-Goldbach-No-Priority") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        no_prio_meta = str(meta.get("no_priority", "")).strip().lower() in ("1", "true", "yes")
        explicit_zero = str(meta.get("priority", "")).strip() == "0"
        eff_priority = (
            DEFAULT_PRIORITY_QUEUE_LEVEL
            if has_priority_queue_scope(actor.get("scopes"))
            and not (no_prio_hdr or no_prio_meta or explicit_zero)
            else 0
        )
        res = req.store.create_submission(
            task_id=sub_task_id,
            kind=str(meta.get("kind", "prove")).strip().lower(),
            files=files,
            actor=actor,
            model=str(meta.get("model", "")),
            harness=str(meta.get("harness", "")),
            harness_version=str(meta.get("harness_version", "")),
            reasoning_effort=meta.get("reasoning_effort"),
            token_usage=meta.get("token_usage"),
            task_time_ms=meta.get("task_time_ms"),
            compile_profile=str(meta.get("compile_profile", "")),
            priority=eff_priority,
        )
    for old_jid in res.pop("_superseded_job_ids", ()):
        bridge.sync_cancelled_to_desk(
            req.app_view,
            req.store,
            old_jid,
            reason="superseded_by_new_submission",
            diagnostic="Superseded by newer submission.",
        )
    for old_v4_id in res.pop("_cancelled_v4_job_ids", ()):
        req.plane.ci_v4_dispatcher.cancel_remote_async(old_v4_id, reason="superseded_by_new_submission")
    if res.get("ci_backend") == "v4":
        req.plane.ci_v4_dispatcher.wake()
    try:
        sub_task = req.store.get_task(sub_task_id, can_view_reserve=True)
        raw_pts = sub_task.get("points")
        if isinstance(raw_pts, int):
            sp = scoring_tiers.evaluate_for_store(
                req.store,
                handle=actor["handle"],
                task_raw_points=raw_pts,
                kind=str(meta.get("kind", "prove")).strip().lower(),
            )
            res["scoring_preview"] = sp
            if sp.get("reduced") and sp.get("warning"):
                res["scoring_warning"] = sp["warning"]
    except Exception:
        pass
    req.send_json(201, res)


def cancel(req: Request, submission_id: str) -> None:
    actor = req.require_auth("submit")
    req.plane._read_body(req.handler)
    res = req.store.cancel_submission(submission_id, actor=actor)
    for jid in res.pop("_cancelled_job_ids", ()):
        bridge.sync_cancelled_to_desk(
            req.app_view,
            req.store,
            jid,
            reason="cancelled_by_user",
            diagnostic="Cancelled by submitter.",
        )
    for v4_id in res.pop("_cancelled_v4_job_ids", ()):
        req.plane.ci_v4_dispatcher.cancel_remote_async(v4_id, reason="cancelled_by_user")
    req.send_json(200, res)


def _read_ci_webhook(req: Request) -> dict[str, Any]:
    raw_body = req.plane._read_body(req.handler)
    secret = req.plane.ci_v4_dispatcher.client.token
    if not ci_v4.verify_ci_v4_webhook(
        secret,
        req.handler.headers.get("X-Goldbach-CI-Timestamp") or "",
        req.handler.headers.get("X-Goldbach-CI-Signature") or "",
        raw_body,
    ):
        raise StoreError("invalid_signature", "invalid CI v4 webhook signature", status=401)
    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreError("invalid_json", f"invalid JSON: {exc}")
    if not isinstance(body, dict):
        raise StoreError("invalid_json", "JSON body must be an object")
    return body


def ci_batch(req: Request) -> None:
    body = _read_ci_webhook(req)
    if req.plane.ci_inbox is None:
        raise StoreError("unsupported", "CI inbox unavailable", status=404)
    accepted = req.plane.ci_inbox.accept(body.get("events"))
    req.send_json(202, {"accepted": accepted})


def ci_event(req: Request) -> None:
    body = _read_ci_webhook(req)
    if body.get("event_type") == "leck_observation":
        req.send_json(200, req.store.record_leck_observation(body))
        return
    res = req.store.apply_ci_v4_event(body)
    req.plane._handle_ci_v4_event_outcome(body, res, raise_on_recovery_busy=True)
    req.send_json(200, res)


def ci_archived(req: Request) -> None:
    body = _read_ci_webhook(req)
    res = req.store.apply_ci_v4_archived(body)
    req.plane._handle_ci_v4_archived_outcome(res)
    req.send_json(200, res)


def desk_upload(req: Request) -> None:
    req.plane._handle_desk_upload(req.handler)
