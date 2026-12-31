"""Register a merged, signed Goldbach CI assembly in the production index (default: dry run)."""

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from pathlib import Path

from deploy.web.control_plane import ci_v4, policy
from deploy.web.control_plane.persistence import vault
from deploy.web.desk.three_db_lifecycle import Lifecycle
from ops import phase1_writer
from ops.import_owner_proof import REPO, require

DOMAIN = b"goldbach-assembly-v1\0"
LIMIT = 16 * 1024 * 1024
FIELDS = {
    "repo",
    "pr",
    "owner",
    "head",
    "merge",
    "base",
    "approval_id",
    "assembly_root",
    "exports",
    "support",
    "audit_sha256",
}
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
# Existing support modules can be nested deeper than *new submission* paths.
SUPPORT = re.compile(r"Conjectures(?:\.[A-Za-z_][A-Za-z0-9_]*){2,32}")


def unique_object(items):
    result = dict(items)
    require(len(result) == len(items), "duplicate receipt field or module")
    return result


def valid(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and bool(value.strip("0"))


def validate(raw, key):
    require(0 < len(raw) <= LIMIT, "invalid receipt size")
    tag, _, body = raw.strip().partition(b"\n")
    require(
        key and hmac.compare_digest(tag, hmac.new(key, DOMAIN + body, "sha256").hexdigest().encode()),
        "invalid assembly signature",
    )
    data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
    require(isinstance(data, dict) and data.keys() == FIELDS, "unexpected assembly fields")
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
    exports, support = data["exports"], data["support"]
    require(
        isinstance(exports, dict)
        and isinstance(support, dict)
        and exports
        and len(exports) + len(support) <= 50000,
        "invalid module count",
    )
    for name in exports:
        require(name.startswith(root + ".") and policy.PROOF_MODULE_RE.fullmatch(name), "invalid export")
    for name in support:
        require(
            SUPPORT.fullmatch(name) and name != root and not name.startswith(root + "."), "invalid support"
        )
    for name, sha in (exports | support).items():
        require(len(name) <= 512 and valid(DIGEST, sha), "invalid module or digest")
    return data


def chunks(items, size):
    for pos in range(0, len(items), size):
        yield items[pos : pos + size]


def plan(db, data, baseline):
    """Check both layers, even when a module exists in the frozen catalogue."""
    expected = data["exports"] | data["support"]
    missing = set(expected)
    for name, sha in expected.items():
        if name in baseline:
            require(baseline[name] == sha, f"catalogue source conflict: {name}")
            missing.remove(name)
    for names in chunks(sorted(expected), 400):
        marks = ",".join("?" for _ in names)
        rows = db.execute(
            f"""SELECT module,entry_sha256,archived_commit_sha FROM verified_proofs
                             WHERE module IN ({marks})""",
            names,
        )
        for name, sha, archived in rows:
            require(expected[name] == sha, f"registered source conflict: {name}")
            require(valid(COMMIT, archived), f"existing proof not archived: {name}")
            missing.discard(name)
    # Never reserve or resolve a task via the non-task path.
    for names in chunks(sorted(missing), 400):
        marks = ",".join("?" for _ in names)
        for table in ("tasks", "reductions"):
            row = db.execute(
                f"SELECT module FROM {table} WHERE module IN ({marks}) LIMIT 1", names
            ).fetchone()
            if row:
                raise ValueError(f"module reserved by {table}: {row[0]}")
    return {n: expected[n] for n in sorted(missing)}


def insert(db, data, missing, now):
    archive = f"https://github.com/{REPO}/pull/{data['pr']}"
    provenance = {k: v for k, v in data.items() if k not in ("support", "exports")}
    # lib: is excluded from impact credit. No actor, job, task, lease or submission is created.
    sid = f"lib:assembly:{data['pr']}:{data['head']}"
    for group in chunks(list(missing.items()), 64):
        rows = []
        for name, sha in group:
            path = policy.module_to_relpath(name)
            role = "export" if name in data["exports"] else "support"
            manifest = dict(provenance, kind="assembly-v1", role=role, module=name, entry_sha256=sha)
            rows.extend((name, path, sha, json.dumps([{"path": path, "sha256": sha}]), json.dumps(manifest)))
        marks = ",".join(["(?,?,?,?,?)"] * len(group))
        db.execute(
            f"""WITH batch(module,entry_file,entry_sha256,files_json,manifest_json) AS (VALUES {marks})
            INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
                files_json,manifest_json,verified_at,ci_backend,archived_commit_sha,archived_pr_url,archived_at)
            SELECT module,'','',?,entry_file,entry_sha256,files_json,manifest_json,?,'v4',?,?,? FROM batch""",
            [*rows, sid, now, data["merge"], archive, now],
        )


def publish(service, path, check):
    """Reconcile from committed rows, including after a prior post-commit publication failure."""
    for _ in range(3):
        with service._db(service.core_path) as db:
            mapping = dict(db.execute("SELECT module,entry_sha256 FROM verified_proofs"))
        raw, sha = vault.VaultMixin._encode_verified_index(mapping)
        check()
        vault.atomic_write_bytes(path, raw)
        # An unrelated writer may have committed during encoding; never report a stale sweep as success.
        with service._db(service.core_path) as db:
            count = db.execute("SELECT COUNT(*) FROM verified_proofs").fetchone()[0]
        if count == len(mapping) and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            check()
            return sha
    raise RuntimeError("index changed concurrently; retry the same receipt")


def run(service, data, baseline, index, check, *, apply=False):
    with service._db(service.core_path, "assembly.import" if apply else None) as db:
        check()
        missing = plan(db, data, baseline)
        if apply:
            insert(db, data, missing, int(time.time()))
        check()
    summary = {
        "mode": "apply" if apply else "dry-run",
        "pr": data["pr"],
        "merge": data["merge"],
        "new_exports": len(missing.keys() & data["exports"].keys()),
        "new_support": len(missing.keys() & data["support"].keys()),
        "reused": len(data["exports"]) + len(data["support"]) - len(missing),
    }
    if apply:
        summary["overlay_sha256"] = publish(service, index, check)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    data = validate(sys.stdin.buffer.read(LIMIT + 1), ci_v4.get_ci_v4_token().encode())
    state = Path(os.environ["STATE_DIRECTORY"])
    binding = phase1_writer.writer_path(state, "production")
    doc = phase1_writer.read_binding(binding, "production")
    root = phase1_writer.working_root(state, doc)

    def check():
        require(
            doc["enabled"]
            and phase1_writer.read_binding(binding, "production") == doc
            and not os.path.lexists(phase1_writer.manual_hold_path(state, "production")),
            "writer disabled or changed",
        )

    check()
    snapshot = (root / "catalogue" / "verified-imports.json").read_bytes()
    require(
        hashlib.sha256(snapshot).hexdigest() == doc["hashes"]["catalogue/verified-imports.json"],
        "catalogue hash mismatch",
    )
    baseline = json.loads(snapshot, object_pairs_hook=unique_object)
    require(isinstance(baseline, dict), "invalid catalogue")
    service = Lifecycle(root / "work")
    index = state / "control-plane" / "verified-imports.json"
    result = run(service, data, baseline, index, check, apply=args.apply)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
