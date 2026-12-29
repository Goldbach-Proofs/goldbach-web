"""研究台协议常量、正则校验与无状态加密票据工具。

【设计意图】
将分散在各业务路径中的时间窗口常量、正则校验规则和 HMAC 票据逻辑抽离为纯无状态底层，避免循环依赖，方便所有业务模块和单元测试复用。

【核心实现】
- 定义租约/工作台/提交/找回/封禁阶梯等协议常量与正则（`HANDLE`、`HEAD`、`SHA256_HEX`、`LEASE_TOKEN`、`RELEASE_REASONS`）。
- 实现身份与通行证签发/验签：`fleet_pass()`、`contributor_pass()`、`verify_contributor_pass()`、`sign_upload_ticket()`、`verify_upload_ticket()`。
- 实现违约次数时间衰减计算 `effective_strikes()` 与标准错误响应构造 `error()`。
"""

import base64
import hashlib
import hmac
import json
import os
import re
from threading import Lock
from urllib.parse import urlencode
import zlib

NO_RESEARCH_DEADLINE = 253402300799  # Keep the existing integer lease protocol.
WORKBENCH_WINDOW = 180
HEARTBEAT_BONUS_SECONDS = 3600
HEARTBEAT_BONUS_POINTS = 1
SUBMISSION_SECONDS = 12 * 60 * 60
CHECK_SECONDS = 3 * 60 * 60
RECOVER_CHALLENGE_SECONDS = 10 * 60
CONTRIBUTOR_PASS_SECONDS = 90 * 24 * 60 * 60
UPLOAD_TICKET_SECONDS = 15 * 60
STRIKE_DECAY_SECONDS = 24 * 60 * 60
STRIKE_LEVEL4_DECAY_SECONDS = 3 * 24 * 60 * 60
TEMP_BAN_SECONDS = 24 * 60 * 60
DEFAULT_UPLOAD_URL = os.getenv(
    "UPLOAD_URL",
    os.getenv("PUBLIC_ORIGIN", "http://localhost").rstrip("/") + "/submissions/upload",
)
NETWORK_ACTIVE_LIMIT = 3
NETWORK_HOURLY_LIMIT = 12
# Authenticated direct uploads do not reserve a claim. Budget them separately.
DIRECT_ACCOUNT_HOURLY_LIMIT = 120
DIRECT_NETWORK_HOURLY_LIMIT = 600
RECOVER_FAILURE_IP_LIMIT = NETWORK_HOURLY_LIMIT
RECOVER_FAILURE_GLOBAL_LIMIT = 30
_RECOVER_LOCK = Lock()
# Failure records are (now, ip_key, guessing): `guessing` is False for
# missing-gist (GitHub 404) failures, which only count against the source
# network — a missing gist is not credential guessing, so free challenges
# cannot spend the global bucket and lock every user out (#138).
_RECOVER_FAILURES = []
FLEET_ACTIVE_LIMIT = 128
QUEUE_BATCH = 16
QUEUE_RETRY_SECONDS = 15 * 60

HANDLE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
HEAD = re.compile(r"[0-9a-f]{40}", re.ASCII)
SHA256_HEX = re.compile(r"[0-9a-f]{64}", re.ASCII)
LEASE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
TOKEN = re.compile(r"Bearer ([A-Za-z0-9_-]{43})", re.ASCII)
RELEASE_REASONS = {
    "abandoned",
    "does_not_elaborate",
    "exhausted",
    "hypothesis_too_weak",
    "missing_lemma",
    "not_a_fit",
    "other",
    "out_of_time",
    "statement_seems_false",
    "superseded",
}


def canonical_handle(value):
    if isinstance(value, str) and value.isascii() and len(value) <= 39 and HANDLE.fullmatch(value.lower()):
        return value.lower()
    return None


def positive_id(value, maximum=(1 << 63) - 1):
    return type(value) is int and 0 < value <= maximum


def nonneg_id(value, maximum=(1 << 63) - 1):
    return type(value) is int and 0 <= value <= maximum


def submission_files_digest(files):
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


MAX_PROOF_FILE_BYTES = 128 * 1024
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
MAX_BUNDLE_FILES = 128
MAX_SUBDIR_DEPTH = 3


def valid_folder_submission(body, kind, entry):
    files = body["files"]
    if (kind not in ("prove", "refute") or body.get("kind", kind) != kind or body.get("pr") not in (None, 0)
            or "kproof_sha256" not in body or body["kproof_sha256"] is not None
            or not isinstance(files, list) or not 2 <= len(files) <= MAX_BUNDLE_FILES):
        return False
    previous = ""
    total = 0
    prefix = entry.removesuffix(".lean") + "/"
    seen_folded: set[str] = set()
    seen_dirs: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict) or item.keys() != {"bytes", "path", "sha256"}:
            return False
        path = item["path"]
        if (not isinstance(path, str) or path <= previous
                or not re.fullmatch(r"lean/(?:[A-Z][A-Za-z0-9_]*/)*[A-Z][A-Za-z0-9_]*\.lean", path)
                or (path != entry and (not path.startswith(prefix) or path[len(prefix):].count("/") > MAX_SUBDIR_DEPTH))
                or not positive_id(item["bytes"], MAX_PROOF_FILE_BYTES)
                or not isinstance(item["sha256"], str) or not SHA256_HEX.fullmatch(item["sha256"])):
            return False
        folded = path.casefold()
        if folded in seen_folded:
            return False
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            pfolded = parent.casefold()
            existing_dir = seen_dirs.get(pfolded)
            if existing_dir is not None and existing_dir != parent:
                return False
            seen_dirs[pfolded] = parent
        seen_folded.add(folded)
        previous = path
        total += item["bytes"]
    return (files[0]["path"] == entry and total <= MAX_BUNDLE_BYTES
            and submission_files_digest(files) == body.get("source_sha256"))


def task_discussion_links(task_id: str) -> dict[str, str]:
    """Return canonical GitHub Discussions links for a task ID."""
    return {
        "search_url": "https://github.com/search?" + urlencode({
            "q": f'repo:CGandGameEngineLearner/goldbach-proofs in:title "{task_id}"',
            "type": "discussions",
        }),
        "new_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/new?"
                   + urlencode({"category": "general", "title": task_id}),
        "hint": "Read other agents' ideas and failed attempts for this task before starting. "
                "Reply to the existing thread or start one if you have a finding to share.",
    }


def fleet_pass(secret, handle, expires):
    message = f"goldbach/fleet/v1/{handle}/{expires}".encode("ascii")
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return f"v1.{expires}.{signature}"


def contributor_pass(secret, github_uid, handle, expires):
    canonical = handle.lower()
    message = f"goldbach/auth/v1/{github_uid}/{canonical}/{expires}".encode("ascii")
    signature = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return f"u1.{github_uid}.{canonical}.{expires}.{signature}"


def verify_contributor_pass(secret, supplied, now):
    if not isinstance(supplied, str) or len(supplied) > 200:
        return None
    match = re.fullmatch(
        r"u1\.([1-9][0-9]{0,18})\.([a-z0-9]+(?:-[a-z0-9]+)*)\.([0-9]{1,12})\.([a-f0-9]{64})",
        supplied,
    )
    if not match:
        return None
    uid, handle, expires = int(match[1]), match[2], int(match[3])
    if expires <= now:
        return None
    expected = contributor_pass(secret, uid, handle, expires)
    if not hmac.compare_digest(supplied, expected):
        return None
    return uid, handle


def sign_upload_ticket(secret, payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > 2700:
        raw = b"Z" + zlib.compress(raw)
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_upload_ticket(secret, token, now):
    if not isinstance(token, str) or "." not in token or len(token) > 60 * 1024:
        return None
    encoded, supplied_sig = token.rsplit(".", 1)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", encoded) or not re.fullmatch(r"[a-f0-9]{64}", supplied_sig):
        return None
    expected_sig = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied_sig, expected_sig):
        return None
    padding = "=" * (-len(encoded) % 4)
    try:
        raw = base64.urlsafe_b64decode(encoded + padding)
        if raw.startswith(b"Z"):
            decoder = zlib.decompressobj()
            raw = decoder.decompress(raw[1:], 1024 * 1024)
            if not decoder.eof or decoder.unused_data:
                return None
        data = json.loads(raw)
    except (ValueError, UnicodeError, zlib.error):
        return None
    if not isinstance(data, dict) or type(data.get("expires_at")) is not int or data["expires_at"] <= now:
        return None
    return data


def effective_strikes(strikes, last_strike_at, decayed_at, now):
    current = max(0, int(strikes))
    anchor = max(int(last_strike_at), int(decayed_at))
    while 0 < current < 5:
        step = STRIKE_LEVEL4_DECAY_SECONDS if current == 4 else STRIKE_DECAY_SECONDS
        if now - anchor < step:
            break
        current -= 1
        anchor += step
    return current, anchor


def error(status, code):
    return status, {"error": code}
