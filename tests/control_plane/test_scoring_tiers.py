"""Unit & integration tests for rank-based tiered scoring (分段计分机制)."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import sqlite3
import tempfile
import unittest

from deploy.web.control_plane import policy, scoring_tiers
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from tests.support.handler import FakeHandler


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
        with self.assertRaises(ValueError):
            scoring_tiers.validate_config({
                "enabled": True,
                "tiers": [
                    {"name": "L1", "min_user_points": 0, "min_full_task_points": 0, "multiplier": 1.0, "zero_below_task_points": 500},
                ],
            })


class ScoringTiersIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(Path(self.tmp.name) / "cp")
        self.cp = ControlPlane(self.store, public_origin="http://127.0.0.1", start_ci_v4_dispatcher=False)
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
        h = FakeHandler(method, path, body, token=token)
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

        # Preview rejects bools, floats, and negative values cleanly with HTTP 400
        for bad_preview in (
            {"user_points": True, "task_raw_points": 200},
            {"user_points": 2500, "task_raw_points": False},
            {"user_points": 2500.5, "task_raw_points": 200},
            {"user_points": -1, "task_raw_points": 200},
        ):
            st_bad, err_bad = self._call("POST", "/api/v1/admin/scoring-tiers/preview", bad_preview, token=self.admin_tok)
            self.assertEqual(st_bad, 400, err_bad)
            self.assertEqual(err_bad["error"], "invalid_preview_input")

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


class ScoringTiersModeBindingTest(unittest.TestCase):
    def test_three_db_init_binds_sitewide_points_and_enforces_desk_tiers(self):
        import hashlib
        import time
        from types import SimpleNamespace

        from deploy.desk import Desk
        from deploy.web.control_plane import init_control_plane
        from deploy.web.desk.protocol import contributor_pass
        from deploy.web.desk.three_db_lifecycle import ACTIVITY, CORE
        from tests.support.sqlite import bootstrap, database, raw_copy

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp).resolve()
            work = root / "working"
            vault = root / "cp-vault"
            work.mkdir()
            raw_copy(work)
            now = int(time.time())
            stmt_g = "True"
            stmt_sha = hashlib.sha256(stmt_g.encode("utf-8")).hexdigest()
            with database(work / CORE) as db:
                db.execute(
                    "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES ('goldbach', 'goldbach_leases', 200), ('erdos', 'goldbach_leases', 200)"
                )
                db.execute(
                    "UPDATE tasks SET statement=?, statement_sha256=?, module=?, file=?, opened_at=?, points_base=50 WHERE id='g'",
                    (stmt_g, stmt_sha, "Conjectures.Goldbach.G", "Conjectures/Goldbach/G.lean", now - 3600),
                )
                db.execute("UPDATE goldbach_task_openings SET opened_at=? WHERE desk='goldbach' AND gap='g'", (now - 3600,))
                # Historical accepted proofs across two desks totaling 20,500 points for top-solver (uid 9001).
                db.execute(
                    """
                    INSERT INTO goldbach_leases(
                        desk, lease_seq, token_hash, gap, statement_sha256, handle, github_uid,
                        ip_key, claimed_at, expires_at, absolute_expires_at, pr, head, kind,
                        target_module, submitted_at, run_id, finished_at, verdict, points
                    ) VALUES
                        ('goldbach', 101, 'hist-1', 'hist-g', 'sha-hg', 'top-solver', 9001, 'ip',
                         ?, ?, ?, 0, 'a1', 'prove', 'M1', ?, 1001, ?, 'ACCEPTED', 12000),
                        ('erdos', 102, 'hist-2', 'hist-h', 'sha-hh', 'top-solver', 9001, 'ip',
                         ?, ?, ?, 0, 'a2', 'prove', 'M2', ?, 1002, ?, 'ACCEPTED', 8500)
                    """,
                    (
                        now - 7200, now - 3600, now - 3600, now - 7000, now - 6900,
                        now - 7200, now - 3600, now - 3600, now - 7000, now - 6900,
                    ),
                )
            with database(work / ACTIVITY) as db:
                db.execute(
                    """
                    INSERT INTO display_heartbeat_credits(
                        desk, lease_id, hour_index, github_uid, handle, gap, points, credited_at
                    ) VALUES ('goldbach', 99, 1, 9001, 'top-solver', 'hist-g', 500, ?)
                    """,
                    (now - 3600,),
                )
            bootstrap(work)

            secret = b"three-db-scoring-tier-secret"
            gap_g = {
                "id": "g",
                "statement": stmt_g,
                "module": "Conjectures.Goldbach.G",
                "file": "Conjectures/Goldbach/G.lean",
                "points_base": 50,
            }
            gap_h = {
                "id": "h",
                "statement": "h",
                "module": "Conjectures.Erdos.H",
                "file": "Conjectures/Erdos/H.lean",
                "points_base": 50,
            }
            desk_g = Desk.from_three_db(work, [gap_g], secret, slug="goldbach")
            desk_h = Desk.from_three_db(work, [gap_h], secret, slug="erdos")
            desks = {"goldbach": desk_g, "erdos": desk_h}

            cp = init_control_plane(
                vault,
                desks=desks,
                public_origin="http://127.0.0.1",
                app_view=SimpleNamespace(DESKS=desks, BOARD_CACHE=None),
                three_db_dir=work,
            )
            resources.callback(cp.close)

            # 1. Both store.contributor_points_fn and every desk's scoring_tier_evaluator are wired.
            self.assertIsNotNone(cp.store.contributor_points_fn)
            self.assertIsNotNone(cp.store.desk_scoring_tier_evaluator)
            self.assertIs(desk_g.scoring_tier_evaluator, cp.store.desk_scoring_tier_evaluator)
            self.assertIs(desk_h.scoring_tier_evaluator, cp.store.desk_scoring_tier_evaluator)

            # Sitewide points = 12000 (goldbach) + 8500 (erdos) + 500 (heartbeat) = 21000 (L4 tier).
            self.assertEqual(cp.store.contributor_points_fn("top-solver", 9001), 21000)
            self.assertEqual(cp.store.contributor_points_fn("renamed-alias", 9001), 21000)
            self.assertEqual(cp.store.contributor_points_fn("junior-solver", 9002), 0)

            # 2. Desk submit_direct applies L4 discount (small task < 1000 pts -> 0 pts) without deadlock.
            src_sha = "a" * 64
            high_auth = contributor_pass(secret, 9001, "top-solver", now + 3600)
            st_hi, resp_hi = desk_g.submit_direct(
                {
                    "gap": "g",
                    "kind": "prove",
                    "module": gap_g["module"],
                    "statement_sha256": stmt_sha,
                    "source_sha256": src_sha,
                    "agent": {"model": "claude-opus-4-6", "harness": "claude-code"},
                },
                "Bearer " + "1" * 43,
                high_auth,
                "127.0.0.1",
                now,
            )
            self.assertEqual(st_hi, 200, msg=resp_hi)
            self.assertEqual(resp_hi["points"], 0)
            self.assertGreater(resp_hi["raw_points"], 0)
            self.assertTrue(resp_hi["scoring_preview"]["reduced"])
            self.assertIn("scoring_warning", resp_hi)
            with desk_g.transaction() as conn:
                row = conn.execute(
                    "SELECT points FROM goldbach_leases WHERE handle='top-solver' AND gap='g' AND direct_submission=1"
                ).fetchone()
            self.assertEqual(int(row["points"]), 0)

            # 3. Junior solver still receives full raw points with no reduction.
            low_auth = contributor_pass(secret, 9002, "junior-solver", now + 3600)
            st_lo, resp_lo = desk_g.submit_direct(
                {
                    "gap": "g",
                    "kind": "prove",
                    "module": gap_g["module"],
                    "statement_sha256": stmt_sha,
                    "source_sha256": src_sha,
                    "agent": {"model": "claude-opus-4-6", "harness": "claude-code"},
                },
                "Bearer " + "2" * 43,
                low_auth,
                "127.0.0.2",
                now,
            )
            self.assertEqual(st_lo, 200, msg=resp_lo)
            self.assertEqual(resp_lo["points"], resp_lo["raw_points"])
            self.assertFalse(resp_lo["scoring_preview"]["reduced"])
            self.assertNotIn("scoring_warning", resp_lo)

            # 4. Refute submissions remain exempt under default config.
            ref_mod = "Conjectures.Cuts.Refute" + hashlib.sha256(b"g").hexdigest()[:24]
            st_ref, resp_ref = desk_g.submit_direct(
                {
                    "gap": "g",
                    "kind": "refute",
                    "module": ref_mod,
                    "statement_sha256": stmt_sha,
                    "source_sha256": src_sha,
                    "agent": {"model": "claude-opus-4-6", "harness": "claude-code"},
                },
                "Bearer " + "3" * 43,
                high_auth,
                "127.0.0.3",
                now,
            )
            self.assertEqual(st_ref, 200, msg=resp_ref)
            self.assertEqual(resp_ref["points"], resp_ref["raw_points"])
            self.assertEqual(resp_ref["scoring_preview"]["reason"], "exempt_refute")

            # 5. Dynamically mounted desk receives the stored evaluator when published.
            late_desk = Desk.from_three_db(work, [gap_h], secret, slug="erdos")
            self.assertIsNone(getattr(late_desk, "scoring_tier_evaluator", None))
            late_desk.scoring_tier_evaluator = cp.store.desk_scoring_tier_evaluator
            ev_late = late_desk.scoring_tier_evaluator("top-solver", 9001, 200, "prove")
            self.assertEqual(ev_late["expected_points"], 0)
            self.assertTrue(ev_late["reduced"])

            # 6. GET /api/v1/tasks/{id} and POST /api/v1/prepare pass github_uid from X-Goldbach-Auth
            # so a renamed GitHub handle still receives its tier preview based on uid 9001 (21,000 pts).
            cp.app_view = SimpleNamespace(DESKS=desks, DESK=desk_g, SECRET=secret, BOARD_CACHE=None)
            renamed_auth = contributor_pass(secret, 9001, "renamed-alias", now + 3600)
            h_get = FakeHandler("GET", "/api/v1/tasks/g")
            h_get.headers["X-Goldbach-Auth"] = renamed_auth
            cp.handle_request(h_get, "GET")
            self.assertEqual(h_get.status, 200, h_get.json())
            self.assertEqual(h_get.json()["scoring_preview"]["user_points"], 21000)
            self.assertEqual(h_get.json()["scoring_preview"]["expected_points"], 0)

            h_prep = FakeHandler("POST", "/api/v1/prepare", {"task_id": "g", "kind": "prove"})
            h_prep.headers["X-Goldbach-Auth"] = renamed_auth
            cp.handle_request(h_prep, "POST")
            self.assertEqual(h_prep.status, 200, h_prep.json())
            self.assertEqual(h_prep.json()["scoring_preview"]["user_points"], 21000)
            self.assertEqual(h_prep.json()["scoring_preview"]["expected_points"], 0)

    def test_legacy_init_binds_scoring_tiers_without_name_error(self):
        import time
        from types import SimpleNamespace

        from deploy.desk import Desk
        from deploy.web.control_plane import init_control_plane

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
            root = Path(tmp).resolve()
            now = int(time.time())
            secret = b"legacy-tier-secret"
            desk_g = Desk(root / "goldbach.sqlite3", [], secret, slug="goldbach")
            desk_e = Desk(root / "erdos.sqlite3", [], secret, slug="erdos")
            for desk_obj, pts, run_id in ((desk_g, 7000, 101), (desk_e, 8000, 102)):
                with desk_obj.transaction(write=True) as conn:
                    conn.execute(
                        """
                        INSERT INTO goldbach_leases(
                            token_hash, gap, statement_sha256, handle, github_uid,
                            ip_key, claimed_at, expires_at, absolute_expires_at, pr, head, kind,
                            target_module, submitted_at, run_id, finished_at, verdict, points
                        ) VALUES (?, 'hist', 'sha', 'veteran', 555, 'ip', ?, ?, ?, 0, 'aa', 'prove', 'M', ?, ?, ?, 'ACCEPTED', ?)
                        """,
                        (f"tok-{run_id}", now - 3600, now, now, now - 3500, run_id, now - 3400, pts),
                    )
            desks = {"goldbach": desk_g, "erdos": desk_e}
            cp = init_control_plane(
                root / "cp",
                desks=desks,
                public_origin="http://127.0.0.1",
                app_view=SimpleNamespace(DESKS=desks, BOARD_CACHE=None),
            )
            resources.callback(cp.close)

            # Previously threw NameError: name 'app' is not defined and silently returned 0.
            self.assertEqual(cp.store.contributor_points_fn("veteran"), 15000)
            ev = desks["goldbach"].scoring_tier_evaluator("veteran", None, 150, "prove")
            self.assertEqual(ev["expected_points"], 0)
            self.assertTrue(ev["user_tier"].startswith("L3"))
            ev_mid = desks["goldbach"].scoring_tier_evaluator("veteran", None, 300, "prove")
            self.assertEqual(ev_mid["expected_points"], 30)

    def test_scoring_tier_config_and_cp_points_cache_when_ttl_enabled(self):
        from contextlib import closing
        import os
        from unittest.mock import patch

        from deploy.web.control_plane.store import PlatformStore

        with tempfile.TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            with patch.dict(os.environ, {"GOLDBACH_SCORING_POINTS_CACHE_TTL": "30"}):
                ev1 = scoring_tiers.evaluate_for_store(store, handle="alice", task_raw_points=50, kind="prove")
                self.assertTrue(ev1["enabled"])
                with patch.object(scoring_tiers, "get_config_on_conn", side_effect=AssertionError("config cache miss")), \
                     patch.object(store, "_cp_contributor_points_on_conn", side_effect=AssertionError("cp points cache miss")):
                    ev2 = scoring_tiers.evaluate_for_store(store, handle="alice", task_raw_points=50, kind="prove")
                self.assertEqual(ev2, ev1)
                cfg = scoring_tiers.default_config()
                cfg["enabled"] = False
                scoring_tiers.save_settings(store, payload=cfg, actor_handle="admin", note="off")
                ev3 = scoring_tiers.evaluate_for_store(store, handle="alice", task_raw_points=50, kind="prove")
                self.assertFalse(ev3["enabled"])

    def test_submit_direct_prefetches_scoring_tier_outside_write_transaction(self):
        from contextlib import contextmanager
        import hashlib
        import time

        from deploy.desk import Desk
        from deploy.web.desk.protocol import contributor_pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            now = int(time.time())
            secret = b"prefetch-order-secret"
            stmt = "theorem g : True"
            gap = {
                "id": "g",
                "statement": stmt,
                "module": "Conjectures.Goldbach.G",
                "file": "Conjectures/Goldbach/G.lean",
                "points_base": 50,
            }
            desk = Desk(root / "goldbach.sqlite3", [gap], secret, slug="goldbach")
            events: list[str] = []
            orig_tx = desk.transaction

            @contextmanager
            def tracked_tx(write=False):
                if write:
                    events.append("tx_write_enter")
                with orig_tx(write=write) as conn:
                    yield conn
                if write:
                    events.append("tx_write_exit")

            def eval_fn(handle, github_uid, raw_points, kind="prove"):
                raise AssertionError("must not call direct evaluator inside write transaction when .prefetch exists")

            def prefetch_fn(handle, github_uid):
                events.append(f"prefetch:{handle}:{github_uid}")
                return lambda raw_points, kind="prove": scoring_tiers.evaluate(
                    scoring_tiers.default_config(),
                    user_points=25000,
                    task_raw_points=raw_points,
                    kind=kind,
                )

            eval_fn.prefetch = prefetch_fn
            desk.transaction = tracked_tx
            desk.scoring_tier_evaluator = eval_fn

            st, resp = desk.submit_direct(
                {
                    "gap": "g",
                    "kind": "prove",
                    "module": gap["module"],
                    "statement_sha256": hashlib.sha256(stmt.encode("utf-8")).hexdigest(),
                    "source_sha256": "a" * 64,
                    "agent": {"model": "claude-opus-4-6", "harness": "claude-code"},
                },
                "Bearer " + "9" * 43,
                contributor_pass(secret, 4242, "high-scorer", now + 3600),
                "127.0.0.1",
                now,
            )
            self.assertEqual(st, 200, msg=resp)
            self.assertEqual(resp["points"], 0)
            self.assertTrue(resp["scoring_preview"]["reduced"])
            self.assertEqual(events[:2], ["prefetch:high-scorer:4242", "tx_write_enter"])

    def test_three_db_points_cache_swr_never_blocks_inside_store_tx(self):
        import os
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch

        from deploy.web.control_plane import bridge

        class FakeStore:
            def __init__(self):
                self.three_db_lifecycle = object()
                self._conn = SimpleNamespace(pg=object())
                self._tx_thread = None
                self.contributor_points_fn = None
                self.desk_scoring_tier_evaluator = None

        store = FakeStore()
        calls = {"n": 0}
        bg_started = threading.Event()
        bg_release = threading.Event()

        def fake_query(_store):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"alice": 15000.0}, {101: 15000.0}
            bg_started.set()
            bg_release.wait(timeout=5.0)
            return {"alice": 22000.0}, {101: 22000.0}

        with patch.dict(os.environ, {"GOLDBACH_SCORING_POINTS_CACHE_TTL": "0.05"}), \
             patch.object(bridge, "_query_three_db_desk_points_maps", side_effect=fake_query):
            bridge.bind_scoring_tiers(store, {})
            # Cold read populates cache synchronously.
            self.assertEqual(store.contributor_points_fn("alice", 101), 15000)
            # Expire TTL and call while inside store._tx(): must return stale immediately without blocking.
            import time as _time
            _time.sleep(0.08)
            store._tx_thread = threading.get_ident()
            try:
                pts = store.contributor_points_fn("alice", 101)
            finally:
                store._tx_thread = None
            self.assertEqual(pts, 15000)
            self.assertTrue(bg_started.wait(timeout=2.0))
            bg_release.set()
            deadline = _time.monotonic() + 2.0
            while _time.monotonic() < deadline and store.contributor_points_fn("alice", 101) != 22000:
                _time.sleep(0.02)
            self.assertEqual(store.contributor_points_fn("alice", 101), 22000)

    def test_cold_miss_scan_does_not_block_tx_thread_on_cache_lock_and_stop_joins_bg(self):
        import os
        import threading
        import time as _time
        from types import SimpleNamespace
        from unittest.mock import patch
        from deploy.web.control_plane import bridge

        class FakeStore:
            def __init__(self):
                self.three_db_lifecycle = object()
                self._conn = SimpleNamespace(pg=object())
                self._tx_thread = None
                self.contributor_points_fn = None
                self.desk_scoring_tier_evaluator = None
                self._stop_scoring_points_refresh = None

        store = FakeStore()
        query_started = threading.Event()
        query_release = threading.Event()
        calls = {"n": 0}

        def slow_query(_store):
            calls["n"] += 1
            query_started.set()
            query_release.wait(timeout=5.0)
            return {"alice": 18000.0}, {101: 18000.0}

        with patch.dict(os.environ, {"GOLDBACH_SCORING_POINTS_CACHE_TTL": "0.05"}), \
             patch.object(bridge, "_query_three_db_desk_points_maps", side_effect=slow_query):
            bridge.bind_scoring_tiers(store, {})
            cold_result: list[int] = []

            def run_cold():
                cold_result.append(store.contributor_points_fn("alice", 101))

            cold_thread = threading.Thread(target=run_cold, daemon=True)
            cold_thread.start()
            self.assertTrue(query_started.wait(timeout=2.0))

            # Concurrent _tx_thread call must return immediately without waiting on the cold scan
            # and must not trigger a duplicate query while the cold scan is already in flight.
            store._tx_thread = threading.get_ident()
            t0 = _time.monotonic()
            try:
                tx_pts = store.contributor_points_fn("alice", 101)
            finally:
                store._tx_thread = None
            elapsed = _time.monotonic() - t0
            self.assertEqual(tx_pts, 0)
            self.assertLess(elapsed, 0.5)
            self.assertEqual(calls["n"], 1)

            query_release.set()
            cold_thread.join(timeout=2.0)
            self.assertEqual(cold_result, [18000])

            # Now verify stop hook joins an active background refresh thread cleanly.
            _time.sleep(0.08)
            query_started.clear()
            query_release.clear()
            store._tx_thread = threading.get_ident()
            try:
                self.assertEqual(store.contributor_points_fn("alice", 101), 18000)
            finally:
                store._tx_thread = None
            self.assertTrue(query_started.wait(timeout=2.0))
            stop_done = threading.Event()

            def run_stop():
                store._stop_scoring_points_refresh(timeout=2.0)
                stop_done.set()

            stopper = threading.Thread(target=run_stop, daemon=True)
            stopper.start()
            _time.sleep(0.05)
            self.assertFalse(stop_done.is_set())
            query_release.set()
            self.assertTrue(stop_done.wait(timeout=2.0))
            stopper.join(timeout=2.0)

    def test_fleet_submit_resolves_uid_before_prefetch_and_invalid_auth_skips_prefetch(self):
        import hashlib
        import time

        from deploy.desk import Desk
        from deploy.web.desk.protocol import fleet_pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            now = int(time.time())
            secret = b"fleet-uid-prefetch-secret"
            stmt = "theorem g : True"
            gap = {
                "id": "g",
                "statement": stmt,
                "module": "Conjectures.Goldbach.G",
                "file": "Conjectures/Goldbach/G.lean",
                "points_base": 50,
            }
            desk = Desk(root / "goldbach.sqlite3", [gap], secret, slug="goldbach")
            token_raw = "a" * 43
            tok_hash = desk.token_hash(token_raw)
            with desk.transaction(write=True) as conn:
                conn.execute(
                    """
                    INSERT INTO goldbach_leases(
                        token_hash, gap, statement_sha256, handle, github_uid,
                        ip_key, claimed_at, expires_at, absolute_expires_at, kind, target_module
                    ) VALUES (?, 'g', ?, 'renamed-fleet', NULL, '127.0.0.1', ?, ?, ?, 'prove', ?)
                    """,
                    (tok_hash, hashlib.sha256(stmt.encode("utf-8")).hexdigest(), now - 60, now + 3600, now + 7200, gap["module"]),
                )
            desk.record_identity(98765, "renamed-fleet", now)

            prefetched: list[tuple[str, int | None]] = []

            def eval_fn(handle, github_uid, raw_points, kind="prove"):
                raise AssertionError("must use prefetched evaluator")

            def prefetch_fn(handle, github_uid):
                prefetched.append((handle, github_uid))
                return lambda raw_points, kind="prove": scoring_tiers.evaluate(
                    scoring_tiers.default_config(),
                    user_points=25000 if github_uid == 98765 else 0,
                    task_raw_points=raw_points,
                    kind=kind,
                )

            eval_fn.prefetch = prefetch_fn
            desk.scoring_tier_evaluator = eval_fn

            # 1) Invalid contributor pass must fail 401 WITHOUT calling prefetch.
            st_bad, _ = desk.update_lease(
                "submit",
                {"source_sha256": "b" * 64},
                f"Bearer {token_raw}",
                now,
                auth="v1.bogus.bad",
            )
            self.assertEqual(st_bad, 401)
            self.assertEqual(prefetched, [])

            # 2) Valid fleet pass on a lease with github_uid=NULL must resolve uid=98765 before prefetch.
            st_ok, resp_ok = desk.update_lease(
                "submit",
                {
                    "source_sha256": "b" * 64,
                    "agent": {"model": "claude-opus-4-6", "harness": "claude-code"},
                },
                f"Bearer {token_raw}",
                now,
                fleet=fleet_pass(secret, "renamed-fleet", now + 3600),
            )
            self.assertEqual(st_ok, 200, msg=resp_ok)
            self.assertEqual(prefetched, [("renamed-fleet", 98765)])
            self.assertEqual(resp_ok["points"], 0)
            self.assertTrue(resp_ok["scoring_preview"]["reduced"])

    def test_apply_ci_v4_event_warms_cold_cache_and_stop_drains_foreground_and_handles_start_error(self):
        from contextlib import closing
        import os
        import threading
        import time as _time
        from types import SimpleNamespace
        from unittest.mock import patch

        from deploy.web.control_plane import bridge
        from deploy.web.control_plane.store import PlatformStore

        class FakeStore:
            def __init__(self):
                self.three_db_lifecycle = object()
                self._conn = SimpleNamespace(pg=object())
                self._tx_thread = None
                self.contributor_points_fn = None
                self.desk_scoring_tier_evaluator = None
                self._stop_scoring_points_refresh = None
                self._warm_scoring_points_cache = None

        # 1) Foreground cold_miss scan is drained by _stop_scoring_points_refresh
        store = FakeStore()
        fg_entered = threading.Event()
        fg_release = threading.Event()

        def fg_query(_store):
            fg_entered.set()
            fg_release.wait(timeout=5.0)
            return {"alice": 30000.0}, {101: 30000.0}

        with patch.dict(os.environ, {"GOLDBACH_SCORING_POINTS_CACHE_TTL": "30"}), \
             patch.object(bridge, "_query_three_db_desk_points_maps", side_effect=fg_query):
            bridge.bind_scoring_tiers(store, {})
            fg_thread = threading.Thread(target=lambda: store.contributor_points_fn("alice", 101), daemon=True)
            fg_thread.start()
            self.assertTrue(fg_entered.wait(timeout=2.0))
            stop_done = threading.Event()
            stopper = threading.Thread(
                target=lambda: (store._stop_scoring_points_refresh(timeout=2.0), stop_done.set()),
                daemon=True,
            )
            stopper.start()
            _time.sleep(0.05)
            self.assertFalse(stop_done.is_set())
            fg_release.set()
            self.assertTrue(stop_done.wait(timeout=2.0))
            fg_thread.join(timeout=2.0)
            stopper.join(timeout=2.0)

        # 2) Thread.start() failure resets refreshing flag instead of wedging forever
        store2 = FakeStore()
        calls = {"n": 0}

        def count_query(_store):
            calls["n"] += 1
            return {"alice": 1000.0 * calls["n"]}, {}

        with patch.dict(os.environ, {"GOLDBACH_SCORING_POINTS_CACHE_TTL": "0.01"}), \
             patch.object(bridge, "_query_three_db_desk_points_maps", side_effect=count_query):
            bridge.bind_scoring_tiers(store2, {})
            self.assertEqual(store2.contributor_points_fn("alice"), 1000)
            _time.sleep(0.02)
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")):
                with self.assertRaises(RuntimeError):
                    store2.contributor_points_fn("alice")
            # Next attempt must NOT be wedged by stale refreshing[0]=True
            store2.contributor_points_fn("alice")
            deadline = _time.monotonic() + 2.0
            while _time.monotonic() < deadline and calls["n"] < 2:
                _time.sleep(0.02)
            self.assertGreaterEqual(calls["n"], 2)

        # 3) PlatformStore.apply_ci_v4_event invokes _warm_scoring_points_cache before _tx() on accepted completed events
        with tempfile.TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as real_store:
            warm_events: list[str] = []
            orig_tx = real_store._tx

            def tracked_tx(*args, **kwargs):
                warm_events.append("tx")
                return orig_tx(*args, **kwargs)

            real_store._warm_scoring_points_cache = lambda: warm_events.append("warm")
            real_store._tx = tracked_tx
            res = real_store.apply_ci_v4_event({
                "event_id": "ev-warm-1",
                "job_id": "nonexistent-job",
                "event_type": "completed",
                "verdict": "accepted",
            })
            self.assertTrue(res["ok"])
            self.assertEqual(warm_events[:2], ["warm", "tx"])


if __name__ == "__main__":
    unittest.main()
