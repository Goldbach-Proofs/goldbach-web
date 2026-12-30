"""One-shot operator import of a signed, already merged CI v4 proof receipt.

Run as python -m ops.import_owner_proof in the active container. No HTTP route.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from pathlib import Path

from deploy.web.control_plane import PlatformStore, bridge, ci_v4, policy, three_db
from deploy.web.control_plane.persistence import vault

DOMAIN = b"goldbach-owner-proof-v1\0"
REPO = "CGandGameEngineLearner/goldbach-proofs"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate(raw, key):
    tag, body = raw.strip().split(b"\n", 1)
    require(key and hmac.compare_digest(tag, hmac.new(key, DOMAIN + body, "sha256").hexdigest().encode()),
            "invalid CI signature")
    data = json.loads(body)
    require(data["owner"] == 103875245 and data["repo"] == REPO and data["pr"] > 0, "unexpected repository")
    require(data["review"] > 0 and data["uid"] > 0 and data["handle"], "missing approval or author")
    require(all(re.fullmatch("[0-9a-f]{40}", data[k]) for k in ("head", "merge")), "invalid revision")
    require(0 < len(data["proofs"]) <= 64, "invalid batch")
    seen = set()
    for proof in data["proofs"]:
        manifest = proof["manifest"]
        require(proof["task"] not in seen, "duplicate task")
        seen.add(proof["task"])
        require(manifest["module"] == manifest["theorem"] == proof["module"], "wrong declaration")
        require(set(manifest["axioms"]) <= {"propext", "Classical.choice", "Quot.sound"}, "axiom audit")
        require(manifest["entry_sha256"] == digest(proof["source"].encode()), "wrong source")
    return data


def intake(store, data, now):
    db = store._conn
    actor = db.execute("SELECT id,handle,banned FROM actors WHERE handle=? COLLATE NOCASE",
                       (data["handle"],)).fetchone()
    require(actor and not actor["banned"], "missing or suspended platform actor")
    handle, uid = actor["handle"], data["uid"]
    archive = f"https://github.com/{REPO}/pull/{data['pr']}"
    paid = []
    for proof in data["proofs"]:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (proof["task"],)).fetchone()
        mod, source, manifest = proof["module"], proof["source"].encode(), proof["manifest"]
        require(task and task["module"] == mod and task["statement_sha256"] == proof["statement_sha256"],
                "task or frozen statement changed")
        require(not json.loads(task["metadata_json"] or "{}").get("verification"), "custom verification policy")
        desk, gap, rel, sha = task["desk"], task["id"], task["file"], manifest["entry_sha256"]
        require(policy.relpath_to_module(rel) == mod, "unexpected module path")
        seed = digest(f"owner-pr:{REPO}:{data['head']}:{desk}:{gap}".encode())
        sub, job, receipt = "sub_" + seed[:32], "job_" + seed[:24], seed[:40]
        if task["status"] != "open":
            existing = db.execute("""SELECT 1 FROM verified_proofs WHERE module=? AND submission_id=?
                AND entry_sha256=? AND archived_commit_sha=?""", (mod, sub, sha, data["merge"])).fetchone()
            require(existing and task["canonical_submission_id"] == sub, "task already resolved elsewhere")
            continue
        require(not db.execute("""SELECT 1 FROM goldbach_leases WHERE desk=? AND gap=?
            AND (verdict='ACCEPTED' OR (submitted_at IS NOT NULL AND released_at IS NULL AND finished_at IS NULL
            AND expires_at>?)) LIMIT 1""", (desk, gap, now)).fetchone(), "competing receipt")
        files = [{"path": rel, "bytes": len(source), "sha256": sha}]
        path = policy.safe_join(store.submissions_dir / sub, rel)
        if path.exists():
            require(policy.sha256_file(path) == sha, "conflicting file")
        else:
            vault.atomic_write_bytes(path, source)
        sequence = db.execute("""UPDATE desk_sequences SET last_id=last_id+1
            WHERE desk=? AND entity='goldbach_leases' RETURNING last_id""", (desk,)).fetchone()
        require(sequence, "missing lease sequence")
        db.execute("""INSERT INTO goldbach_leases(
            desk,lease_seq,task_rev,token_hash,gap,statement_sha256,handle,github_uid,ip_key,
            claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,kind,target_module,
            source_sha256,receipt_id,published_sha,points)
            VALUES(?,?,?,?,?,?,?,?,'owner-ci',?,?,?,0,?,?,'prove',?,?,?,?,0)""",
            (desk, sequence[0], task["task_rev"], "owner:" + seed, gap, task["statement_sha256"], handle,
             uid, now, now + 3600, now + 3600, receipt, now, mod, sha, receipt, data["merge"]))
        three_db.bind_submission(db, task, task["task_rev"], receipt, handle, "prove", mod, files, now, github_uid=uid)
        payload = dict(desk=desk, task_id=gap, task_rev=task["task_rev"], kind="prove", module=mod,
                       entry_file=rel, statement=task["statement"], statement_sha256=task["statement_sha256"],
                       files=files, submission_id=sub, desk_submission_id=receipt,
                       owner_pr={k: v for k, v in data.items() if k != "proofs"})
        db.execute("""INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
            model,harness,harness_version,bundle_sha256,file_count,total_bytes,files_json,uses_grh,state,created_at)
            VALUES(?,?,?,'prove',?,?,?,?,'','','',?,1,?,?,1,'running',?)""",
            (sub, desk, gap, mod, rel, actor["id"], handle, digest(f"{rel}\0{sha}\n".encode()),
             len(source), json.dumps(files), now))
        db.execute("""INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,capability,ci_backend,
            payload_json,state,stage,created_at,started_at) VALUES(?,'verify',?,?,?,'grh','v4',?,'running','running',?,?)""",
            (job, desk, sub, actor["id"], json.dumps(payload), now, now))
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        outcome, writes, rebuild = store._complete_job_locked(
            row, body={"verdict": "accepted", "manifest": manifest}, now=now)
        require(rebuild and outcome["submission_state"] == "accepted", "platform did not accept")
        points = outcome["points_awarded"]
        db.execute("UPDATE goldbach_leases SET points=? WHERE desk=? AND head=? AND pr=0", (points, desk, receipt))
        db.execute("""UPDATE verified_proofs SET archived_commit_sha=?, archived_pr_url=?, archived_at=?
            WHERE module=? AND submission_id=?""", (data["merge"], archive, now, mod, sub))
        paid.append((gap, points, job, writes, outcome))
    return paid


def main():
    from ops import phase1_writer
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    data = validate(sys.stdin.buffer.read(8 * 1024 * 1024), ci_v4.get_ci_v4_token().encode())
    state = Path(os.environ["STATE_DIRECTORY"])
    binding = phase1_writer.writer_path(state, "production")
    doc = phase1_writer.read_binding(binding, "production")
    root = phase1_writer.working_root(state, doc)
    store = PlatformStore(state / "control-plane", three_db_dir=root / "work")
    try:
        handles, uids = bridge._query_three_db_desk_points_maps(store)
        store.contributor_points_fn = lambda handle, uid: max(handles.get(handle.lower(), 0), uids.get(data["uid"], 0))
        if not args.apply:
            for proof in data["proofs"]:
                task = store.get_task(proof["task"])
                require(task["statement_sha256"] == proof["statement_sha256"] and task["module"] == proof["module"],
                        "task mismatch")
                print(proof["task"], task["status"])
            return
        with store._tx(points=True):
            require(phase1_writer.read_binding(binding, "production") == doc, "deployment changed")
            paid = intake(store, data, int(time.time()))
        for gap, points, job, writes, outcome in paid:
            for dest, src in writes:
                vault.atomic_copy_path(dest, src)
            store._publish_verified_index_updates(outcome["_verified_index_added"])
            store._settle_impact_after_commit(outcome["_impact_pending"])
            print(gap, points, job)
        print("newly accepted", len(paid))
    finally:
        store.close()


if __name__ == "__main__":
    main()
