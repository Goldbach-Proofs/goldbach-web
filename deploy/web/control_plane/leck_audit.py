"""Validate the allowlisted CI evidence before storing it with a platform decision."""

import json
import re
from datetime import datetime

_MAX_BYTES = 512 * 1024
_MAX_MODULES = 2048
_HEX = r"[0-9a-f]{64}"
_INVOCATION = r"[0-9a-f]{32}"
_UTC = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00"
_VERSION = r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}(?:[-+][0-9A-Za-z.-]{1,32})?"


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _utc(value):
    if not _matches(value, _UTC):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _object(value, specs):
    if not isinstance(value, dict) or value.keys() - specs.keys():
        return False
    for field, (test, optional) in specs.items():
        item = value.get(field)
        if not (item is None and optional) and not test(item):
            return False
    return True


def _regex(pattern):
    return lambda value: _matches(value, pattern)


def _choice(*values):
    return lambda value: isinstance(value, str) and value in values


def _int(low, high):
    return lambda value: type(value) is int and low <= value <= high


def _bool(value):
    return type(value) is bool


def _rows(specs):
    return lambda value: isinstance(value, list) and len(value) <= _MAX_MODULES and all(
        _object(row, specs) for row in value
    )


_MODULE = {"key": (_regex(_HEX), False), "artifact": (_regex(_HEX), False)}
_KERNEL = _choice("official", "hybrid", "independent")
_OUTCOME = _choice("verified", "rejected", "incomplete")
_PLAN = {
    "kernel": (_KERNEL, True), "module_count": (_int(1, _MAX_MODULES), False),
    "modules": (_rows({**_MODULE, "role": (_choice("entry", "submission", "external"), False),
                        "target": (_bool, False)}), False),
    "baseline_identity": (_regex(_HEX), False), "baseline_scope": (_regex(_HEX), False),
    "baseline_count": (_int(0, _MAX_MODULES), False), "digest": (_regex(_HEX), False),
    "baseline_modules": (lambda value: isinstance(value, list) and len(value) <= _MAX_MODULES
                         and all(_matches(key, _HEX) for key in value), True),
    "resolved_at_utc": (_utc, False),
}
_REPORT = {
    "schema_version": (_int(2, 2), False), "module_outcome": (_OUTCOME, True),
    "outcome": (_OUTCOME, True), "matches_goal": (_bool, True),
    "stage": (_choice("match", "inspect", "theorem", "audit", "policy", "context", "witness", "worker", "prepare", "verify", "goal"), True),
    "code": (_choice("ok", "matched", "goal_mismatch", "wrong_owner", "not_a_theorem", "unknown_theorem",
                     "incomplete_axiom_audit", "host_policy", "policy_error", "context_mismatch", "kernel_error",
                     "worker_error", "query_error", "module_rejected", "module_incomplete"), True),
    "modules": (_rows({**_MODULE, "artifact": (_regex(_HEX), True),
                       "state": (_choice("replayed", "reused", "rejected", "incomplete", "blocked"), True),
                       "replay_count": (_int(0, 1024), True)}), False),
}
_CALL = {
    "invocation_key": (_regex(_INVOCATION), False), "path": (_choice("formal"), False),
    "kernel": (_KERNEL, True),
    "started_at_utc": (_utc, False), "finished_at_utc": (_utc, True),
    "checker_version": (_regex(_VERSION), True), "worker_version": (_regex(_VERSION), False),
    "checker_build": (_regex(_HEX), True), "replay_worker_build": (_regex(_HEX), True),
    "registered_goal_sha256": (_regex(_HEX), True),
    "entry_key": (_regex(_HEX), False), "theorem_key": (_regex(_HEX), True),
    "goal_mode": (_choice("goal-id", "expect"), False),
    "goal_binding": (_regex(_HEX), False), "input_manifest": (_regex(_HEX), False),
    "submission_files": (_regex(_HEX), False), "plan": (lambda value: _object(value, _PLAN), True),
    "elapsed_ms": (_int(0, 2**53 - 1), True), "exit_code": (_int(-2**31, 2**31 - 1), True),
    "termination": (_choice("exit", "cancelled", "timeout", "oom_or_sigkill", "signal"), True),
    "report_status": (_choice("captured", "missing", "invalid", "oversize"), True),
    "report": (lambda value: _object(value, _REPORT), True),
}


def validate_event(payload):
    call, kind = payload.get("call"), payload.get("kind")
    attempt = payload.get("attempt")
    if (payload.get("schema_version") != 1 or kind not in ("started", "plan", "finished")
            or not _int(1, 2**31 - 1)(attempt) or not isinstance(call, dict)):
        return None
    specs = _CALL
    if call.get("path") == "shadow":
        specs = {**_CALL, "path": (_choice("shadow"), False), "submission_files": (_regex(_HEX), True),
                 "goal_mode": (_choice(), True),
                 "goal_binding": (_choice(), True), "report": (
                     lambda value: _object(value, {**_REPORT, "schema_version": (_choice(), True)}), True
                 )}
    if (not _object(call, specs) or payload.get("event_id") != f"{call['invocation_key']}:{kind}"
            or (kind == "plan" and call.get("plan") is None)
            or (kind == "finished" and call.get("finished_at_utc") is None)
            or (kind != "finished" and call.get("finished_at_utc") is not None)):
        return None
    encoded = json.dumps(call, sort_keys=True, separators=(",", ":"))
    return encoded if len(encoded) <= _MAX_BYTES else None


def validate_observation(observation):
    invalid = {"schema_version": 1, "status": "invalid", "calls": [], "adopted": None}
    if not _object(observation, {
        "schema_version": (_int(1, 1), False), "calls": (_rows(_CALL), False),
        "adopted": (_regex(_INVOCATION), True), "status": (_choice("oversize", "capture_failed"), True),
        "transport": (lambda value: _object(value, {field: (_int(0, 2**53 - 1), False) for field in (
            "queue_drops", "upload_failures", "uploaded_bytes", "upload_elapsed_ms",
        )}), True),
    }):
        return invalid
    if len(json.dumps(observation, separators=(",", ":"))) > _MAX_BYTES:
        return invalid
    calls = observation["calls"]
    keys = {call["invocation_key"] for call in calls}
    if len(keys) != len(calls):
        return invalid
    if observation.get("adopted") not in keys:
        return {**observation, "adopted": None}
    return observation
