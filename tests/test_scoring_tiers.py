"""Unit & integration tests for rank-based tiered scoring (分段计分机制)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import policy, scoring_tiers
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore


class _FakeHandler:
    def __init__(
        self,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        *,
        token: str = "",
        headers: dict[str, str] | None = None,
    ):
        self.command = method
        self.path = path
        if isinstance(body, bytes):
            raw = body
        elif body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            raw = b""
        self.rfile = io.BytesIO(raw)
        self.headers: dict[str, str] = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        if headers:
            self.headers.update(headers)
        self.status = 0
        self.resp_body = b""
        self.close_connection = False

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.status = status
        self.resp_body = body if isinstance(body, bytes) else str(body).encode("utf-8")

    def json(self):
        return json.loads(self.resp_body.decode("utf-8"))


class ScoringTiersEvaluationTest(unittest.TestCase):
    def test_default_four_tier_boundaries(self):
        cfg = scoring_tiers.default_config()

        # L1 (< 3000): always 100%
        r = scoring_tiers.evaluate(cfg, user_points=0, task_raw_points=10, kind="prove")
        self.assertEqual(r["expected_points"], 10)
        self.assertFalse(r["reduced"])
        self.assertEqual(r["warning"], "")

        r = scoring_tiers.evaluate(cfg, user_points=2999, task_raw_points=50, kind="prove")
        self.assertEqual(r["expected_points"], 50)
        self.assertFalse(r["reduced"])

        # L2 (3000..9999): < 200 -> 30%, >= 200 -> 100%
        r = scoring_tiers.evaluate(cfg, user_points=3000, task_raw_points=100, kind="prove")
        self.assertEqual(r["expected_points"], 30)
        self.assertEqual(r["multiplier"], 0.3)
        self.assertTrue(r["reduced"])
        self.assertIn("分段计分提醒", r["warning"])

        r = scoring_tiers.evaluate(cfg, user_points=9999, task_raw_points=200, kind="prove")
        self.assertEqual(r["expected_points"], 200)
        self.assertFalse(r["reduced"])

        # L3 (10000..19999): < 200 -> 0, 200..499 -> 10%, >= 500 -> 100%
        r = scoring_tiers.evaluate(cfg, user_points=10000, task_raw_points=199, kind="prove")
        self.assertEqual(r["expected_points"], 0)
        self.assertEqual(r["multiplier"], 0.0)
        self.assertEqual(r["reason"], "below_zero_threshold")
        self.assertTrue(r["reduced"])
        self.assertIn("0 分", r["warning"])

        r = scoring_tiers.evaluate(cfg, user_points=15000, task_raw_points=300, kind="prove")
        self.assertEqual(r["expected_points"], 30)
        self.assertEqual(r["multiplier"], 0.1)
        self.assertTrue(r["reduced"])

        r = scoring_tiers.evaluate(cfg, user_points=15000, task_raw_points=500, kind="prove")
        self.assertEqual(r["expected_points"], 500)
        self.assertFalse(r["reduced"])

        # L4 (>= 20000): < 1000 -> 0, >= 1000 -> 100%
        r = scoring_tiers.evaluate(cfg, user_points=20000, task_raw_points=999, kind="prove")
        self.assertEqual(r["expected_points"], 0)
        self.assertTrue(r["reduced"])

        r = scoring_tiers.evaluate(cfg, user_points=48216, task_raw_points=1000, kind="prove")
        self.assertEqual(r["expected_points"], 1000)
        self.assertFalse(r["reduced"])

    def test_exemptions_and_global_toggle(self):
        cfg = scoring_tiers.default_config()

        # Default: refute and cut are exempt
        r_ref = scoring_tiers.evaluate(cfg, user_points=25000, task_raw_points=50, kind="refute")
        self.assertEqual(r_ref["expected_points"], 50)
        self.assertEqual(r_ref["reason"], "exempt_refute")
        self.assertFalse(r_ref["reduced"])

        r_cut = scoring_tiers.evaluate(cfg, user_points=25000, task_raw_points=1, kind="cut")
        self.assertEqual(r_cut["expected_points"], 1)
        self.assertEqual(r_cut["reason"], "exempt_cut")

        # Disable refute exemption
        cfg_no_ref = {**cfg, "exempt_refute": False}
        r_ref2 = scoring_tiers.evaluate(cfg_no_ref, user_points=25000, task_raw_points=50, kind="refute")
        self.assertEqual(r_ref2["expected_points"], 0)
        self.assertTrue(r_ref2["reduced"])

        # Disable entire policy
        cfg_off = {**cfg, "enabled": False}
        r_off = scoring_tiers.evaluate(cfg_off, user_points=25000, task_raw_points=50, kind="prove")
        self.assertEqual(r_off["expected_points"], 50)
        self.assertEqual(r_off["reason"], "policy_disabled")
        self.assertFalse(r_off["reduced"])

    def test_validate_config_errors(self):
        with self.assertRaises(ValueError):
            scoring_tiers.validate_config({"enabled": True, "tiers": []})
        with self.assertRaises(ValueError):
            scoring_tiers.validate_config({
                "enabled": True,
                "tiers": [{"name": "L2", "min_user_points": 100, "min_full_task_points": 50, "multiplier": 0.5}],
            })
        with self.assertRaises(ValueError):
            scoring_tiers.validate_config({
                "enabled": True,
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.5},
                ],
            })
        with self.assertRaises(ValueError):
            scoring_tiers.validate_config({
                "enabled": True,
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 100, "multiplier": 0.5, "zero_below_task_points": 200},
                ],
            })


class ScoringTiersIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(Path(self.tmp.name) / "cp")
        self.cp = ControlPlane(self.store, public_origin="http://127.0.0.1")
        self.admin_tok = self.store.issue_token("admin-user", ["admin", "publish", "submit"])["token"]
        self.worker_tok = self.store.issue_token("worker-1", ["worker"])["token"]
        self.high_tok = self.store.issue_token("top-solver", ["submit"])["token"]
        self.low_tok = self.store.issue_token("junior-solver", ["submit"])["token"]

        # Create a public 100-point task
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {
                    "id": "L-goldbach-tier-small-task",
                    "statement": "True",
                    "points_base": 100,
                },
                {
                    "id": "L-goldbach-tier-big-task",
                    "statement": "1 + 1 = 2",
                    "points_base": 1200,
                },
            ],
            actor={"actor_id": 1, "handle": "admin-user", "scopes": ["admin", "publish"]},
            skip_lean_check=True,
        )

    def tearDown(self):
        self.cp.close()
        self.tmp.cleanup()

    def _call(self, method: str, path: str, body=None, token: str = ""):
        h = _FakeHandler(method, path, body, token=token)
        self.cp.handle_request(h, method)
        return h.status, h.json()

    def test_admin_endpoints_and_audit_log(self):
        # Anonymous cannot read/write admin endpoint
        status, _ = self._call("GET", "/api/v1/admin/scoring-tiers")
        self.assertEqual(status, 401)
        # Non-admin gets 403
        status, _ = self._call("GET", "/api/v1/admin/scoring-tiers", token=self.low_tok)
        self.assertEqual(status, 403)
        # Public read-only endpoint works without auth
        status, pub = self._call("GET", "/api/v1/scoring-tiers")
        self.assertEqual(status, 200)
        self.assertEqual(len(pub["tiers"]), 4)
        self.assertNotIn("updated_by", pub)

        # Admin GET returns defaults + metadata
        status, cfg = self._call("GET", "/api/v1/admin/scoring-tiers", token=self.admin_tok)
        self.assertEqual(status, 200)
        self.assertTrue(cfg["is_default"])
        self.assertTrue(cfg["enabled"])

        # Admin POST updates config and writes audit_log
        new_cfg = {
            "enabled": True,
            "exempt_refute": True,
            "exempt_cut": True,
            "note": "adjust L2 threshold",
            "tiers": [
                {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.0, "zero_below_task_points": 0},
                {"name": "L2", "min_user_points": 2000, "min_full_task_points": 300, "multiplier": 0.25, "zero_below_task_points": 50},
            ],
        }
        status, saved = self._call("POST", "/api/v1/admin/scoring-tiers", new_cfg, token=self.admin_tok)
        self.assertEqual(status, 200)
        self.assertFalse(saved["is_default"])
        self.assertEqual(saved["updated_by"], "admin-user")
        self.assertEqual(saved["note"], "adjust L2 threshold")
        self.assertEqual(len(saved["tiers"]), 2)

        # Verify audit_log entry exists
        row = self.store._conn.execute(
            "SELECT action, actor_handle, target FROM audit_log WHERE action = 'scoring_tiers.update' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["actor_handle"], "admin-user")
        self.assertEqual(row["target"], policy.SCORING_TIERS_SETTING_KEY)

        # Admin preview endpoint works with both saved and draft configs
        status, prev = self._call(
            "POST",
            "/api/v1/admin/scoring-tiers/preview",
            {"user_points": 2500, "task_raw_points": 200, "kind": "prove"},
            token=self.admin_tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(prev["expected_points"], 50)
        self.assertTrue(prev["reduced"])

    def _complete_accepted(self, job_id: str, entry_mod: str, entry_file: str) -> dict:
        import time

        with self.store._tx():
            job_row = self.store._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            self.assertIsNotNone(job_row)
            outcome, _, _ = self.store._complete_job_locked(
                job_row,
                body={
                    "verdict": "accepted",
                    "diagnostic": "ok",
                    "manifest": {"entry_module": entry_mod, "entry_file": entry_file},
                    "elapsed_ms": 50,
                },
                now=int(time.time()),
            )
            return outcome

    def test_prepare_task_and_settlement_diminishing_returns_non_retroactive(self):
        # Simulate top-solver already having 25,000 sitewide points
        self.store.contributor_points_fn = lambda handle, uid=None: 25000 if handle == "top-solver" else 0

        # 1. GET /api/v1/tasks/{id} returns scoring_preview & warning for top-solver on small task
        status, t_high = self._call("GET", "/api/v1/tasks/L-goldbach-tier-small-task", token=self.high_tok)
        self.assertEqual(status, 200)
        self.assertEqual(t_high["scoring_preview"]["expected_points"], 0)
        self.assertTrue(t_high["scoring_preview"]["reduced"])
        self.assertIn("scoring_warning", t_high)

        # Junior solver gets full points and no warning
        status, t_low = self._call("GET", "/api/v1/tasks/L-goldbach-tier-small-task", token=self.low_tok)
        self.assertEqual(status, 200)
        self.assertEqual(t_low["scoring_preview"]["expected_points"], 100)
        self.assertFalse(t_low["scoring_preview"]["reduced"])
        self.assertNotIn("scoring_warning", t_low)

        # 2. POST /api/v1/prepare includes scoring_preview & warning for top-solver
        status, prep = self._call(
            "POST",
            "/api/v1/prepare",
            {"task_id": "L-goldbach-tier-small-task", "kind": "prove"},
            token=self.high_tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(prep["scoring_preview"]["expected_points"], 0)
        self.assertIn("scoring_warning", prep)

        # 3. POST /api/v1/submissions does NOT hard-block, returns scoring_warning, and settles to 0 pts
        entry_file = prep["target_file"]
        entry_mod = prep["target_module"]
        decl_name = entry_mod.rsplit(".", 1)[-1]
        proof_src = f"import Mathlib\n\ntheorem {decl_name} : (True) := by\n  trivial\n"
        status, sub = self._call(
            "POST",
            "/api/v1/submissions",
            {"task_id": "L-goldbach-tier-small-task", "kind": "prove", "source": proof_src},
            token=self.high_tok,
        )
        self.assertEqual(status, 201, msg=sub)
        self.assertEqual(sub["scoring_preview"]["expected_points"], 0)
        self.assertIn("scoring_warning", sub)

        # Complete job as accepted
        outcome = self._complete_accepted(sub["job_id"], entry_mod, entry_file)
        self.assertEqual(outcome["points_awarded"], 0)

        # 4. Big task (>= 1000 pts) still awards full 1200 pts to top-solver
        status, prep_big = self._call(
            "POST",
            "/api/v1/prepare",
            {"task_id": "L-goldbach-tier-big-task", "kind": "prove"},
            token=self.high_tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(prep_big["scoring_preview"]["expected_points"], 1200)
        self.assertFalse(prep_big["scoring_preview"]["reduced"])

        big_decl = prep_big["target_module"].rsplit(".", 1)[-1]
        big_src = f"import Mathlib\n\ntheorem {big_decl} : (1 + 1 = 2) := by\n  rfl\n"
        status, sub_big = self._call(
            "POST",
            "/api/v1/submissions",
            {"task_id": "L-goldbach-tier-big-task", "kind": "prove", "source": big_src},
            token=self.high_tok,
        )
        self.assertEqual(status, 201, msg=sub_big)
        outcome2 = self._complete_accepted(sub_big["job_id"], prep_big["target_module"], prep_big["target_file"])
        self.assertEqual(outcome2["points_awarded"], 1200)

        # 5. Changing tiers afterwards is strictly non-retroactive
        scoring_tiers.save_settings(
            self.store,
            payload={
                "enabled": True,
                "exempt_refute": True,
                "exempt_cut": True,
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 5000, "multiplier": 0.0, "zero_below_task_points": 5000},
                ],
            },
            actor_handle="admin-user",
        )
        row = self.store._conn.execute(
            "SELECT points_awarded FROM submissions WHERE id = ?",
            (sub_big["submission_id"],),
        ).fetchone()
        self.assertEqual(int(row["points_awarded"]), 1200)

    def test_save_settings_skips_ddl_when_table_exists_on_non_sqlite_connection(self):
        class _NoCreateSchemaProxy:
            """Mimic PostgreSQL web role: full DML on existing tables, no CREATE on schema."""

            def __init__(self, inner: sqlite3.Connection):
                self._inner = inner

            def execute(self, sql: str, *args, **kwargs):
                if "CREATE TABLE" in sql.upper():
                    raise sqlite3.OperationalError("PostgreSQL InsufficientPrivilege (42501)")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        real_conn = self.store._conn
        self.store._conn = _NoCreateSchemaProxy(real_conn)
        try:
            payload = {
                "enabled": True,
                "exempt_refute": True,
                "exempt_cut": True,
                "note": "pg-no-create-test",
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.0, "zero_below_task_points": 0},
                    {"name": "L2", "min_user_points": 5000, "min_full_task_points": 300, "multiplier": 0.2, "zero_below_task_points": 100},
                ],
            }
            status, saved = self._call("POST", "/api/v1/admin/scoring-tiers", payload, token=self.admin_tok)
            self.assertEqual(status, 200, msg=saved)
            self.assertFalse(saved["is_default"])
            self.assertEqual(saved["note"], "pg-no-create-test")
            self.assertEqual(len(saved["tiers"]), 2)
        finally:
            self.store._conn = real_conn

    def test_save_settings_returns_503_when_table_missing_on_non_sqlite_connection(self):
        class _NoCreateSchemaProxy:
            def __init__(self, inner: sqlite3.Connection):
                self._inner = inner

            def execute(self, sql: str, *args, **kwargs):
                if "CREATE TABLE" in sql.upper():
                    raise sqlite3.OperationalError("PostgreSQL InsufficientPrivilege (42501)")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        real_conn = self.store._conn
        with self.store._tx():
            real_conn.execute("DROP TABLE control_plane_settings")
        self.store._conn = _NoCreateSchemaProxy(real_conn)
        try:
            payload = {
                "enabled": True,
                "exempt_refute": True,
                "exempt_cut": True,
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.0, "zero_below_task_points": 0},
                ],
            }
            status, body = self._call("POST", "/api/v1/admin/scoring-tiers", payload, token=self.admin_tok)
            self.assertEqual(status, 503, msg=body)
            self.assertEqual(body["error"], "scoring_tiers_unavailable")
        finally:
            self.store._conn = real_conn

    def test_save_settings_auto_creates_table_on_sqlite_when_missing(self):
        with self.store._tx():
            self.store._conn.execute("DROP TABLE control_plane_settings")
        payload = {
            "enabled": False,
            "exempt_refute": True,
            "exempt_cut": True,
            "note": "recreated-on-sqlite",
            "tiers": [
                {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.0, "zero_below_task_points": 0},
            ],
        }
        status, saved = self._call("POST", "/api/v1/admin/scoring-tiers", payload, token=self.admin_tok)
        self.assertEqual(status, 200, msg=saved)
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["note"], "recreated-on-sqlite")


if __name__ == "__main__":
    unittest.main()
