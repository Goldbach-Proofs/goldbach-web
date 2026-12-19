"""Tests for token scope hierarchy (super_admin/admin/publish/priority_queue) and CI v4 priority forwarding."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests import enable_deploy_imports

enable_deploy_imports()

from web.control_plane.ci_v4 import CiV4Dispatcher
from web.control_plane.router import ControlPlane
from web.control_plane.store import PlatformStore


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w:") as tf:
            for rel, data in sorted(files.items()):
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = 0
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _FakeHandler:
    def __init__(self, path: str, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.path = path
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self.rfile = io.BytesIO(body)
        self.status: int = 0
        self.reply_body: bytes = b""
        self.reply_ctype: str = ""

    def reply(self, status: int, body: bytes, ctype: str = "application/json", cache: str = "") -> None:
        self.status = status
        self.reply_body = body
        self.reply_ctype = ctype

    def json_body(self) -> dict:
        return json.loads(self.reply_body.decode("utf-8"))


class _FakeCiV4Client:
    def __init__(self) -> None:
        self.token = "test-ci-v4-token"
        self.submitted: list[tuple[dict, bytes | None]] = []

    def submit_job(self, meta: dict, bundle_tar_gz: bytes | None = None) -> tuple[int, dict]:
        self.submitted.append((meta, bundle_tar_gz))
        return 202, {"job_id": meta["job_id"], "status": "queued"}


class TokenPriorityQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = PlatformStore(self.state_dir)
        # Seed a clean open task
        admin = self.store.issue_token("catalogue-admin", ["super_admin"], label="super-admin-governance")
        self.super_tok = admin["token"]
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {
                    "id": "L-goldbach-prio-demo",
                    "statement": "1 + 1 = 2",
                    "imports": [],
                    "title": "Priority Demo",
                    "role": "lemma",
                }
            ],
            actor={"actor_id": admin["actor_id"], "handle": admin["handle"], "scopes": admin["scopes"]},
            skip_lean_check=True,
        )
        self.router = ControlPlane(self.store, public_origin="https://test.goldbach.tech",
                                   start_ci_v4_dispatcher=False)

    def tearDown(self) -> None:
        self.router.close()
        self.tmp.cleanup()

    def test_startup_auto_migration_grants_priority_queue_and_super_admin(self) -> None:
        # Simulate pre-upgrade legacy rows directly in SQLite
        a_pub = self.store.ensure_actor("task-publisher")
        a_adm = self.store.ensure_actor("kingsznhone")
        a_own = self.store.ensure_actor("owner-admin")
        a_wrk = self.store.ensure_actor("elastic-ci-main")
        with self.store._tx():
            self.store._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at) VALUES(?,?,?,?,?,1)",
                ("tok_leg_pub", a_pub["id"], "h_pub", "publish", "teammate-publish-permanent"),
            )
            self.store._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at) VALUES(?,?,?,?,?,1)",
                ("tok_leg_adm", a_adm["id"], "h_adm", "admin,publish,submit", "kingsznhone-admin-submit"),
            )
            self.store._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at) VALUES(?,?,?,?,?,1)",
                ("tok_leg_own", a_own["id"], "h_own", "admin,publish,submit", "prod-owner"),
            )
            self.store._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at) VALUES(?,?,?,?,?,1)",
                ("tok_leg_wrk", a_wrk["id"], "h_wrk", "worker", "elastic-ci-114-main"),
            )
            # Simulate a pre-upgrade DB that has not yet run token.auto_migrate.v1
            self.store._conn.execute("DELETE FROM audit_log WHERE action = 'token.auto_migrate.v1'")

        # Re-open store to trigger idempotent startup migration
        self.router.close()
        self.store = PlatformStore(self.state_dir)
        self.router = ControlPlane(self.store, public_origin="https://test.goldbach.tech",
                                   start_ci_v4_dispatcher=False)
        by_id = {t["id"]: set(t["scopes"]) for t in self.store.list_tokens()}

        self.assertEqual(by_id["tok_leg_pub"], {"publish", "priority_queue", "submit"})
        self.assertEqual(by_id["tok_leg_adm"], {"admin", "publish", "priority_queue", "submit"})
        self.assertNotIn("super_admin", by_id["tok_leg_adm"])
        self.assertEqual(by_id["tok_leg_own"], {"admin", "publish", "priority_queue", "submit", "super_admin"})
        self.assertEqual(by_id["tok_leg_wrk"], {"worker"})

    def test_super_admin_gates_token_management_while_admin_keeps_task_admin(self) -> None:
        # Issue a regular admin (not super_admin)
        reg_adm = self.store.issue_token("regular-admin", ["admin"], label="regular-admin")
        self.assertIn("priority_queue", reg_adm["scopes"])
        self.assertNotIn("super_admin", reg_adm["scopes"])

        # Regular admin is blocked from listing or issuing tokens when an active super_admin exists
        h_list_forbid = _FakeHandler(
            "/api/v1/admin/tokens",
            headers={"Authorization": f"Bearer {reg_adm['token']}"},
        )
        self.router.handle_request(h_list_forbid, "GET")
        self.assertEqual(h_list_forbid.status, 403)

        h_list_ok = _FakeHandler(
            "/api/v1/admin/tokens",
            headers={"Authorization": f"Bearer {self.super_tok}"},
        )
        self.router.handle_request(h_list_ok, "GET")
        self.assertEqual(h_list_ok.status, 200)

        h_forbid = _FakeHandler(
            "/api/v1/admin/tokens",
            headers={"Authorization": f"Bearer {reg_adm['token']}", "Content-Type": "application/json"},
            body=json.dumps({"handle": "new-user", "scopes": ["submit"]}).encode("utf-8"),
        )
        self.router.handle_request(h_forbid, "POST")
        self.assertEqual(h_forbid.status, 403)

        # Super admin cannot revoke or demote the LAST active super_admin token (409)
        super_id = next(t["id"] for t in self.store.list_tokens() if "super_admin" in t["scopes"])
        h_rev_last = _FakeHandler(
            f"/api/v1/admin/tokens/{super_id}/revoke",
            headers={"Authorization": f"Bearer {self.super_tok}"},
        )
        self.router.handle_request(h_rev_last, "POST")
        self.assertEqual(h_rev_last.status, 409)
        self.assertEqual(h_rev_last.json_body()["error"], "last_super_admin")

        h_demote_last = _FakeHandler(
            f"/api/v1/admin/tokens/{super_id}/scopes",
            headers={"Authorization": f"Bearer {self.super_tok}", "Content-Type": "application/json"},
            body=json.dumps({"scopes": ["admin", "publish", "submit"]}).encode("utf-8"),
        )
        self.router.handle_request(h_demote_last, "POST")
        self.assertEqual(h_demote_last.status, 409)
        self.assertEqual(h_demote_last.json_body()["error"], "last_super_admin")

        # Super admin can issue and update scopes
        h_ok = _FakeHandler(
            "/api/v1/admin/tokens",
            headers={"Authorization": f"Bearer {self.super_tok}", "Content-Type": "application/json"},
            body=json.dumps({"handle": "teacher-1", "scopes": ["publish"], "label": "math-prof"}).encode("utf-8"),
        )
        self.router.handle_request(h_ok, "POST")
        self.assertEqual(h_ok.status, 201)
        issued = h_ok.json_body()
        self.assertEqual(set(issued["scopes"]), {"publish", "priority_queue", "submit"})

        # Super admin can explicitly adjust scopes on existing token, and restart does NOT revert it
        h_upd = _FakeHandler(
            f"/api/v1/admin/tokens/{issued['token_id']}/scopes",
            headers={"Authorization": f"Bearer {self.super_tok}", "Content-Type": "application/json"},
            body=json.dumps({"scopes": ["publish", "submit"]}).encode("utf-8"),
        )
        self.router.handle_request(h_upd, "POST")
        self.assertEqual(h_upd.status, 200)
        self.assertEqual(h_upd.json_body()["scopes"], ["publish", "submit"])

        # Issue a plain admin token whose label mentions "super-admin" and reopen DB:
        # one-shot migration must neither revert teacher-1 nor promote the new admin token!
        tricky = self.store.issue_token("helper-admin", ["admin"], label="issued-by-super-admin")
        self.router.close()
        reopened = PlatformStore(self.state_dir)
        self.store = reopened
        self.router = ControlPlane(self.store, public_origin="https://test.goldbach.tech",
                                   start_ci_v4_dispatcher=False)
        by_id = {t["id"]: set(t["scopes"]) for t in reopened.list_tokens()}
        self.assertEqual(by_id[issued["token_id"]], {"publish", "submit"})
        self.assertNotIn("super_admin", by_id[tricky["token_id"]])

    def test_v1_submissions_priority_for_publish_token_and_opt_out_and_ci_v4_dispatch(self) -> None:
        pub = self.store.issue_token("prof-euler", ["publish"], label="prof")
        norm = self.store.issue_token("normal-user", ["submit"], label="normal")

        task = self.store.get_task("L-goldbach-prio-demo")
        archive = _make_tar_gz(
            {task["file"]: f"import Mathlib\n\ntheorem {task['module']} : 1 + 1 = 2 := rfl\n".encode("utf-8")}
        )

        # 1. Publish token -> priority = 10
        h1 = _FakeHandler(
            "/api/v1/submissions?task_id=L-goldbach-prio-demo&kind=prove",
            headers={"Authorization": f"Bearer {pub['token']}", "Content-Type": "application/gzip"},
            body=archive,
        )
        self.router.handle_request(h1, "POST")
        self.assertEqual(h1.status, 201, h1.reply_body)
        r1 = h1.json_body()
        self.assertEqual(r1["priority"], 10)
        self.assertEqual(r1["queue"], "priority")
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT reasoning_effort, token_usage, task_time_ms FROM submissions WHERE id=?",
                (r1["submission_id"],),
            ).fetchone()
        self.assertEqual(tuple(row), (None, None, None))

        # 2. Publish token with opt-out header -> priority = 0
        h2 = _FakeHandler(
            "/api/v1/submissions?task_id=L-goldbach-prio-demo&kind=prove",
            headers={
                "Authorization": f"Bearer {pub['token']}",
                "Content-Type": "application/gzip",
                "X-Goldbach-No-Priority": "1",
            },
            body=archive,
        )
        self.router.handle_request(h2, "POST")
        self.assertEqual(h2.status, 201, h2.reply_body)
        r2 = h2.json_body()
        self.assertEqual(r2["priority"], 0)
        self.assertEqual(r2["queue"], "normal")

        # 2b. Publish token with gzip query-param no_priority=1 (no header) -> priority = 0
        h2b = _FakeHandler(
            "/api/v1/submissions?task_id=L-goldbach-prio-demo&kind=prove&no_priority=1",
            headers={"Authorization": f"Bearer {pub['token']}", "Content-Type": "application/gzip"},
            body=archive,
        )
        self.router.handle_request(h2b, "POST")
        self.assertEqual(h2b.status, 201, h2b.reply_body)
        self.assertEqual(h2b.json_body()["priority"], 0)
        self.assertEqual(h2b.json_body()["queue"], "normal")

        # 3. Normal submit-only token -> priority = 0
        h3 = _FakeHandler(
            "/api/v1/submissions?task_id=L-goldbach-prio-demo&kind=prove",
            headers={"Authorization": f"Bearer {norm['token']}", "Content-Type": "application/gzip"},
            body=archive,
        )
        self.router.handle_request(h3, "POST")
        self.assertEqual(h3.status, 201, h3.reply_body)
        r3 = h3.json_body()
        self.assertEqual(r3["priority"], 0)
        self.assertEqual(r3["queue"], "normal")

        # 4. Verify CiV4Dispatcher forwards priority=10 on priority jobs & check_statement, omits on normal
        with self.store._tx():
            self.store._conn.execute("UPDATE jobs SET ci_backend = 'v4'")
        fake_client = _FakeCiV4Client()
        disp = CiV4Dispatcher(self.store, client=fake_client)
        # Re-queue r1's job (r2 superseded r1 for same actor), so create a fresh priority submission from admin
        h4 = _FakeHandler(
            "/api/v1/submissions?task_id=L-goldbach-prio-demo&kind=prove",
            headers={"Authorization": f"Bearer {self.super_tok}", "Content-Type": "application/gzip"},
            body=archive,
        )
        self.router.handle_request(h4, "POST")
        r4 = h4.json_body()
        with self.store._tx():
            self.store._conn.execute("UPDATE jobs SET ci_backend = 'v4' WHERE id = ?", (r4["job_id"],))
        disp.dispatch_pending_once(limit=16)

        by_job = {meta["job_id"]: meta for meta, _ in fake_client.submitted}
        self.assertEqual(by_job[r4["job_id"]].get("priority"), 10)
        self.assertNotIn("priority", by_job[r3["job_id"]])

    def test_desk_upload_accepts_optional_x_goldbach_token_for_priority_without_stealing_handle(self) -> None:
        import hashlib
        import time
        from types import SimpleNamespace
        from web.desk.protocol import sign_upload_ticket

        pub = self.store.issue_token("task-publisher", ["publish"], label="teammate-publish-permanent")
        task = self.store.get_task("L-goldbach-prio-demo")
        lean_src = f"import Mathlib\n\ntheorem {task['module']} : 1 + 1 = 2 := rfl\n".encode("utf-8")
        # Build GBDL v1 gzipped bundle (little-endian uint32 length)
        import struct
        gbdl_raw = b"GBDL\x01" + struct.pack("<I", len(lean_src)) + lean_src
        archive = gzip.compress(gbdl_raw)
        secret = b"test-upload-secret-1234"
        self.router.app_view = SimpleNamespace(
            DESKS={},
            SECRET=secret,
        )
        # Mint a valid desk upload ticket for personal GitHub contributor 'mathematician-li'
        ticket_hdr = sign_upload_ticket(
            secret,
            {
                "desk": "goldbach",
                "gap": "L-goldbach-prio-demo",
                "kind": "prove",
                "module": task["module"],
                "file": task["file"],
                "handle": "mathematician-li",
                "submission_id": "sub_desk_demo_001",
                "source_sha256": hashlib.sha256(lean_src).hexdigest(),
                "expires_at": int(time.time()) + 600,
            },
        )

        # Upload WITH X-Goldbach-Token (shared publish token) -> handle stays mathematician-li AND queue=priority!
        h = _FakeHandler(
            "/api/v1/desk-upload",
            headers={
                "Content-Type": "application/gzip",
                "X-Goldbach-Upload-Ticket": ticket_hdr,
                "X-Goldbach-Token": pub["token"],
            },
            body=archive,
        )
        self.router.handle_request(h, "PUT")
        self.assertEqual(h.status, 200, h.reply_body)
        resp = h.json_body()
        self.assertEqual(resp["priority"], 10)
        self.assertEqual(resp["queue"], "priority")

        # Verify attribution stayed on 'mathematician-li' (NOT 'task-publisher')
        sub_view = self.store.get_submission(
            resp["control_plane_submission_id"],
            viewer={"actor_id": 0, "scopes": ["admin"]},
        )
        self.assertEqual(sub_view["handle"], "mathematician-li")
        self.assertEqual(sub_view["priority"], 10)
        self.assertEqual(sub_view["queue"], "priority")

        # Invalid/unknown X-Goldbach-Token on desk-upload must gracefully fall back to priority=0 without failing upload
        ticket_hdr2 = sign_upload_ticket(
            secret,
            {
                "desk": "goldbach",
                "gap": "L-goldbach-prio-demo",
                "kind": "prove",
                "module": task["module"],
                "file": task["file"],
                "handle": "mathematician-wu",
                "submission_id": "sub_desk_demo_002",
                "source_sha256": hashlib.sha256(lean_src).hexdigest(),
                "expires_at": int(time.time()) + 600,
            },
        )
        h_bad = _FakeHandler(
            "/api/v1/desk-upload",
            headers={
                "Content-Type": "application/gzip",
                "X-Goldbach-Upload-Ticket": ticket_hdr2,
                "X-Goldbach-Token": "gb_invalid_revoked_token_xyz",
            },
            body=archive,
        )
        self.router.handle_request(h_bad, "PUT")
        self.assertEqual(h_bad.status, 200, h_bad.reply_body)
        self.assertEqual(h_bad.json_body()["priority"], 0)
        self.assertEqual(h_bad.json_body()["queue"], "normal")


if __name__ == "__main__":
    unittest.main()
