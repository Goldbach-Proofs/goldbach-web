"""Shared shape of signed assembly imports and their archive-only index rows."""

import json
import re

from . import policy

REPO = "CGandGameEngineLearner/goldbach-proofs"
PROVENANCE = {"repo", "pr", "owner", "head", "merge", "base", "approval_id", "assembly_root", "audit_sha256"}
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Existing support modules can be nested deeper than new submission paths.
SUPPORT = re.compile(r"Conjectures(?:\.[A-Za-z_][A-Za-z0-9_]*){2,32}")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def unique_object(items):
    result = dict(items)
    require(len(result) == len(items), "duplicate receipt field or module")
    return result


def valid(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and bool(value.strip("0"))


def check_provenance(data):
    require(data["repo"] == REPO and data["owner"] == 103875245, "unexpected repository")
    require(
        all(type(data[k]) is int and 0 < data[k] < 2**63 for k in ("pr", "approval_id", "owner")),
        "missing approval or PR",
    )
    require(
        all(valid(COMMIT, data[k]) for k in ("base", "head", "merge"))
        and data["base"] not in (data["head"], data["merge"]),
        "invalid revision",
    )
    require(valid(DIGEST, data["audit_sha256"]), "invalid audit hash")
    root = data["assembly_root"]
    require(
        isinstance(root, str) and policy.PROOF_MODULE_RE.fullmatch(root) and root.endswith(".Assembly"),
        "invalid assembly namespace",
    )


def check_module(root, role, name, sha):
    require(isinstance(name, str) and len(name) <= 512 and valid(DIGEST, sha), "invalid module or digest")
    if role == "export":
        require(name.startswith(root + ".") and policy.PROOF_MODULE_RE.fullmatch(name), "invalid export")
    else:
        require(
            role == "support" and SUPPORT.fullmatch(name) and name != root and not name.startswith(root + "."),
            "invalid support",
        )


def check_index_row(entry, digest, files, sid, module, manifest, commit, url, verified_at, archived_at):
    # The operator validates the signature on intake. The index stores provenance,
    # not the signed envelope or a copy of the source; check its exact projection.
    require(isinstance(manifest, str) and isinstance(files, str), "missing assembly provenance")
    data = json.loads(manifest, object_pairs_hook=unique_object)
    require(
        isinstance(data, dict) and data.keys() == PROVENANCE | {"kind", "role", "module", "entry_sha256"}
        and data["kind"] == "assembly-v1",
        "invalid assembly provenance",
    )
    check_provenance(data)
    check_module(data["assembly_root"], data["role"], module, digest)
    require(
        sid == f"lib:assembly:{data['pr']}:{data['head']}"
        and commit == data["merge"] and url == f"https://github.com/{REPO}/pull/{data['pr']}"
        and type(verified_at) is int and type(archived_at) is int and verified_at == archived_at > 0,
        "inconsistent assembly archive",
    )
    require(
        data["module"] == module and data["entry_sha256"] == digest and entry == policy.module_to_relpath(module)
        and json.loads(files, object_pairs_hook=unique_object) == [{"path": entry, "sha256": digest}],
        "inconsistent assembly fingerprint",
    )
