"""Frozen proof policies and the module index for operator-installed baselines."""

from __future__ import annotations

import hashlib
import json
import re
from functools import cache
from pathlib import Path
from typing import Any


PROOF_FLAGS = frozenset({"without-mathlib", "without-choice"})
BASELINE_ID = re.compile(r"[0-9a-f]{64}\Z")


def is_core_import(module: str) -> bool:
    return module.split(".", 1)[0] in {"Init", "Std"}


def normalize_flags(value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) or x not in PROOF_FLAGS for x in value):
        raise ValueError("proof_flags must be a list containing only without-mathlib and without-choice")
    return sorted(set(value))


def desk_settings(state_dir: Path, desk: str) -> dict[str, Any]:
    path = state_dir / "verification-desks.json"
    try:
        record = json.loads(path.read_bytes()).get(desk, {})
    except FileNotFoundError:
        return {}
    return task_policy(record, [])


def task_policy(desk: dict[str, Any], task_flags: Any) -> dict[str, Any]:
    flags = sorted(set(normalize_flags(task_flags)) | set(normalize_flags(desk.get("flags", []))))
    identity = desk.get("baseline_id", "")
    if not isinstance(identity, str) or (identity and not BASELINE_ID.fullmatch(identity)):
        raise ValueError("invalid baseline identity")
    if identity and "without-mathlib" not in flags:
        raise ValueError("a custom baseline requires without-mathlib")
    return {"flags": flags, "baseline_id": identity} if flags else {}


@cache
def baseline_modules(state_dir: Path, identity: str) -> frozenset[str]:
    if not identity:
        return frozenset()
    if not BASELINE_ID.fullmatch(identity):
        raise ValueError("invalid baseline identity")
    content = (state_dir / "verification-baselines" / f"{identity}.json").read_bytes()
    if hashlib.sha256(content).hexdigest() != identity:
        raise ValueError("baseline manifest digest mismatch")
    return frozenset(json.loads(content)["modules"])
