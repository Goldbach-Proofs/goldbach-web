"""Unit, adversarial DB, concurrency/accounting, HTTP router, and 3DB/PG schema tests
for Open Governance (RFC v1.1: three-ledger bounty escrow, community routes,
atomic thanks vouchers, self-claimed research quotas, and read-only citation reports).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import open_governance, scoring_tiers, task_ratings
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore, StoreError
from ops.postgres_core import schema as pg_schema
from ops.sqlite_3db import convert as sq_convert, schema as sq_schema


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


class _BaseOpenGovernanceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.store = PlatformStore(self.state_dir)
        self.cp = ControlPlane(self.store, public_origin="https://www.goldbach.tech")

        # Create admin, alice (creator), bob (solver/funder), carol (funder)
        admin_info = self.store.issue_token("admin-root", ["admin", "publish", "submit"])
        self.admin_actor = {"actor_id": admin_info["actor_id"], "handle": "admin-root"}
        self.admin_token = admin_info["token"]

        alice_info = self.store.issue_token("alice", ["submit"])
        self.alice = {"actor_id": alice_info["actor_id"], "handle": "alice"}
        self.alice_token = alice_info["token"]

        bob_info = self.store.issue_token("bob", ["submit"])
        self.bob = {"actor_id": bob_info["actor_id"], "handle": "bob"}
        self.bob_token = bob_info["token"]

        carol_info = self.store.issue_token("carol", ["submit"])
        self.carol = {"actor_id": carol_info["actor_id"], "handle": "carol"}
        self.carol_token = carol_info["token"]

        self.official_points: dict[str, int] = {
            "alice": 25000,
            "bob": 4000,
            "carol": 1500,
        }
        self.store.contributor_points_fn = lambda handle, uid=None: self.official_points.get(str(handle or "").lower(), 0)

        # Enable all open governance pilot flags for tests
        cfg = open_governance.default_config()
        cfg["enabled"] = True
        cfg["self_claims_enabled"] = True
        cfg["bounty_publish_delay_sec"] = 600
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root", note="enable test pilot")

    def tearDown(self):
        self.cp.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, *, token: str = "", headers: dict[str, str] | None = None):
        h = _FakeHandler(method, path, body, token=token, headers=headers)
        self.cp.handle_request(h, method)
        return h.status, h.json()

    def _complete_job(self, job_id: str, body: dict) -> dict:
        with self.store._tx():
            job_row = self.store._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            self.assertIsNotNone(job_row)
            outcome, _, _ = self.store._complete_job_locked(job_row, body=body, now=int(time.time()))
            return outcome

    def _sample_bounty_task(self, suffix: str = "one") -> dict:
        k = sum(ord(ch) for ch in suffix) + 1
        return {
            "id": f"L-goldbach-bounty-{suffix}",
            "module": f"Conjectures.Goldbach.Bounty{suffix.capitalize()}",
            "file": f"Conjectures/Goldbach/Bounty{suffix.capitalize()}.lean",
            "statement": f"∀ n : Nat, n + {k} = {k} + n",
            "title_zh": f"悬赏测试引理 {suffix}",
            "title_en": f"Bounty Lemma {suffix}",
            "imports": [],
        }

    def _finish_verify(self, task_id: str, *, actor: dict, token: str, kind: str = "prove") -> dict:
        row = self.store._conn.execute("SELECT module, file FROM tasks WHERE id = ?", (task_id,)).fetchone()
        lean_src = b"theorem t (n : Nat) : n + 0 = n := by omega\n"
        sub = self.store.create_submission(
            task_id=task_id,
            kind=kind,
            files={row["file"]: lean_src},
            actor={**actor, "scopes": ("submit",)},
        )
        job_id = sub["job_id"]
        return self._complete_job(
            job_id,
            {
                "verdict": "accepted",
                "diagnostic": "ok",
                "elapsed_ms": 50,
                "manifest": {
                    "entry_module": row["module"],
                    "entry_file": row["file"],
                    "module": row["module"],
                    "theorem": f"t_{task_id}",
                    "rests_on": [{"module": row["module"], "sha256": "a" * 64}],
                    "defs": [],
                },
            },
        )


class AdversarialDDLAndSchemaParityTest(unittest.TestCase):
    def test_3db_schema_parity_and_pg_ddl_translation(self):
        db = sqlite3.connect(":memory:")
        db.executescript(open_governance.OPEN_GOVERNANCE_DDL)
        self.assertTrue(sq_schema.validate_open_governance(db))

        objs, tables = pg_schema.open_governance_layout()
        names = [t.name for t in tables]
        self.assertEqual(len(tables), 10)
        self.assertLess(names.index("bounties"), names.index("bounty_pledges"))
        self.assertLess(names.index("thanks_vouchers"), names.index("thanks_transfers"))
        for t in tables:
            pg_sql = pg_schema.table_ddl(t)
            self.assertIn("CREATE TABLE", pg_sql)
            self.assertNotIn("INTEGER", pg_sql)
        for idx_ddl in objs["index"].values():
            self.assertIn("CREATE", pg_schema.index_ddl(idx_ddl))

    def test_db_level_adversarial_constraints(self):
        con = sqlite3.connect(":memory:")
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(open_governance.OPEN_GOVERNANCE_DDL)
        now = 1797400000

        # 1. self_claims: same parent twice blocked; 3rd in same month blocked
        con.execute(
            """INSERT INTO self_claims(id,identity_key,handle,desk,parent_task_id,month_bucket,slot_no,
               submission_id,module_name,status,created_at,updated_at)
               VALUES('c1','actor:1','a','goldbach','P1','2026-12',1,'s1','Community.SelfClaims.M1','accepted',?,?)""",
            (now, now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO self_claims(id,identity_key,handle,desk,parent_task_id,month_bucket,slot_no,
                   submission_id,module_name,status,created_at,updated_at)
                   VALUES('c2','actor:1','a','goldbach','P1','2026-12',2,'s2','Community.SelfClaims.M2','accepted',?,?)""",
                (now, now),
            )
        con.execute(
            """INSERT INTO self_claims(id,identity_key,handle,desk,parent_task_id,month_bucket,slot_no,
               submission_id,module_name,status,created_at,updated_at)
               VALUES('c2','actor:1','a','goldbach','P2','2026-12',2,'s2','Community.SelfClaims.M2','accepted',?,?)""",
            (now, now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO self_claims(id,identity_key,handle,desk,parent_task_id,month_bucket,slot_no,
                   submission_id,module_name,status,created_at,updated_at)
                   VALUES('c3','actor:1','a','goldbach','P3','2026-12',3,'s3','Community.SelfClaims.M3','accepted',?,?)""",
                (now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO self_claims(id,identity_key,handle,desk,parent_task_id,month_bucket,slot_no,
                   submission_id,module_name,status,created_at,updated_at)
                   VALUES('c3','actor:1','a','goldbach','P3','2026-12',2,'s3','Community.SelfClaims.M3','accepted',?,?)""",
                (now, now),
            )

        # 2. point_ledger: NULL idempotency_key blocked; duplicate (business_event_id, entry_leg) blocked
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO point_ledger(id,business_event_id,entry_leg,identity_key,handle,ledger_type,
                   delta,reason,ref_type,ref_id,idempotency_key,created_at)
                   VALUES('l1','ev1','winner_credit','actor:1','a','spendable',550,'bounty','bounty','b1',NULL,?)""",
                (now,),
            )
        con.execute(
            """INSERT INTO point_ledger(id,business_event_id,entry_leg,identity_key,handle,ledger_type,
               delta,reason,ref_type,ref_id,idempotency_key,created_at)
               VALUES('l1','ev1','winner_credit','actor:1','a','spendable',550,'bounty','bounty','b1','idem1',?)""",
            (now,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO point_ledger(id,business_event_id,entry_leg,identity_key,handle,ledger_type,
                   delta,reason,ref_type,ref_id,idempotency_key,created_at)
                   VALUES('l2','ev1','winner_credit','actor:1','a','spendable',550,'bounty','bounty','b1','idem2',?)""",
                (now,),
            )

        # 3. bounties: imbalanced terminal state blocked by CHECK
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO bounties(id,desk,creator_identity_key,creator_handle,creator_stake,total_escrow,
                   settled_payout,settled_refund,settled_burn,status,settlement_event_id,expires_at,created_at,updated_at)
                   VALUES('b1','goldbach','actor:1','a',200,550,0,520,28,'expired_refunded','ev_exp',?,?,?)""",
                (now + 100, now, now),
            )

        # 4. thanks_transfers: self-thanks blocked; voucher reuse blocked
        con.execute(
            """INSERT INTO thanks_vouchers(voucher_id,owner_identity_key,owner_handle,face_value,milestone_bucket,
               status,expires_at,created_at) VALUES('v1','actor:1','a',15,1,'available',?,?)""",
            (now + 1000, now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO thanks_transfers(id,voucher_id,from_identity_key,to_identity_key,pair_low,pair_high,
                   target_kind,target_id,points,reason,created_at)
                   VALUES('t1','v1','actor:1','actor:1','actor:1','actor:1','lemma','M',15,'self thanks should fail',?)""",
                (now,),
            )
        con.execute(
            """INSERT INTO thanks_transfers(id,voucher_id,from_identity_key,to_identity_key,pair_low,pair_high,
               target_kind,target_id,points,reason,created_at)
               VALUES('t1','v1','actor:1','actor:2','actor:1','actor:2','lemma','M',15,'thank you for this great lemma',?)""",
            (now,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO thanks_transfers(id,voucher_id,from_identity_key,to_identity_key,pair_low,pair_high,
                   target_kind,target_id,points,reason,created_at)
                   VALUES('t2','v1','actor:1','actor:3','actor:1','actor:3','lemma','M',15,'reusing voucher must fail',?)""",
                (now,),
            )


class OpenGovernanceAcceptanceTest(_BaseOpenGovernanceTest):
    def test_governance_tier_decoupled_from_scoring_tiers(self):
        # Alice has 25,000 official points.
        # Default T4=20,000 -> T4 + scoring L4 (0 pts on 300-pt prove).
        st, w1 = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(st, 200)
        self.assertEqual(w1["governance_tier"]["code"], "T4")
        self.assertEqual(w1["bounties"]["max_open"], 15)
        self.assertEqual(w1["scoring_tier_independent_preview_300"]["expected_points"], 0)
        self.assertIn("L4", w1["scoring_tier_independent_preview_300"]["user_tier"])

        # Change T4 governance threshold to 30,000: Alice drops to T3 (max 10 bounties),
        # while scoring_tiers L4 MUST remain untouched (0 pts on 300-pt prove)!
        cfg = open_governance.get_settings(self.store)
        cfg["tier_t4_points"] = 30000
        st, _ = self._req("POST", "/api/v1/admin/open-governance/settings", {"config": cfg}, token=self.admin_token)
        self.assertEqual(st, 200)

        st, w2 = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(st, 200)
        self.assertEqual(w2["governance_tier"]["code"], "T3")
        self.assertEqual(w2["bounties"]["max_open"], 10)
        self.assertEqual(w2["scoring_tier_independent_preview_300"]["expected_points"], 0)
        self.assertIn("L4", w2["scoring_tier_independent_preview_300"]["user_tier"])

    def test_ac1_precheck_failed_full_free_refund(self):
        st, w0 = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(st, 200)
        init_spend = w0["ledgers"]["spendable_balance"]  # capped at 10,000

        st, res = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("fail")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-fail-1"},
        )
        self.assertEqual(st, 201)
        bounty = res["bounty"]
        self.assertEqual(bounty["status"], "lean_checking")
        draft_job_id = bounty["draft_job_id"]

        # Complete check_statement as rejected -> 100% refund, 0 burn!
        out = self._complete_job(draft_job_id, {"verdict": "rejected", "diagnostic": "type error"})
        self.assertEqual(out["bounty"]["status"], "rejected_check")
        self.assertEqual(out["bounty"]["refunded"], 200)
        self.assertEqual(out["bounty"]["burned"], 0)

        st, w1 = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(w1["ledgers"]["spendable_balance"], init_spend)
        self.assertEqual(w1["ledgers"]["escrow_locked"], 0)

    def test_ac2_ac4_bounty_idempotency_preview_window_and_ledger_a_firewall(self):
        # Create bounty via check_statement accepted + 600s preview window
        st, res1 = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("win")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-win-idem"},
        )
        self.assertEqual(st, 201)
        # AC-4: Idempotent retry MUST return same bounty without double debit
        st_retry, res_retry = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("win")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-win-idem"},
        )
        self.assertEqual(st_retry, 200)
        self.assertTrue(res_retry["idempotent_replay"])
        self.assertEqual(res_retry["bounty"]["id"], res1["bounty"]["id"])

        bounty_id = res1["bounty"]["id"]
        draft_job_id = res1["bounty"]["draft_job_id"]
        out = self._complete_job(draft_job_id, {"verdict": "accepted"})
        task_id = out["bounty"]["task_id"]
        self.assertEqual(out["bounty"]["status"], "pending_open")

        # Carol pledges 350 -> total escrow = 550
        st, plg = self._req(
            "POST",
            f"/api/v1/bounties/{bounty_id}/pledge",
            {"amount": 350},
            token=self.carol_token,
            headers={"Idempotency-Key": "pledge-carol-1"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(plg["bounty"]["total_escrow"], 550)

        # Submitting during 10-minute public preview window MUST be blocked (409)
        row = self.store._conn.execute("SELECT file FROM tasks WHERE id = ?", (task_id,)).fetchone()
        with self.assertRaises(StoreError) as ctx:
            self.store.create_submission(
                task_id=task_id,
                kind="prove",
                files={row["file"]: b"theorem t : True := trivial\n"},
                actor={**self.bob, "scopes": ("submit",)},
            )
        self.assertEqual(ctx.exception.code, "bounty_public_preview_window")

        # Advance opens_at into the past so submissions open
        self.store._conn.execute("UPDATE bounties SET opens_at = ? WHERE id = ?", (int(time.time()) - 5, bounty_id))

        # Bob checks wallet before solving
        _, bob_w0 = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        bob_official_before = self.store._cp_contributor_points_on_conn(self.store._conn, "bob")

        # Bob solves bounty task -> Ledger B +550, Ledger A +0!
        verdict = self._finish_verify(task_id, actor=self.bob, token=self.bob_token, kind="prove")
        self.assertEqual(verdict["points_awarded"], 0)  # Ledger A firewall!
        self.assertEqual(verdict["bounty"]["status"], "settled_proved")
        self.assertEqual(verdict["bounty"]["payout"], 550)

        bob_official_after = self.store._cp_contributor_points_on_conn(self.store._conn, "bob")
        self.assertEqual(bob_official_after, bob_official_before)

        _, bob_w1 = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        self.assertEqual(bob_w1["ledgers"]["spendable_balance"], bob_w0["ledgers"]["spendable_balance"] + 550)
        self.assertEqual(bob_w1["ledgers"]["bounty_earned_total"], 550)

        # AC-3: Running expire sweep after settlement MUST NOT touch settled bounty
        exp = open_governance.expire_overdue_bounties(self.store, now=int(time.time()) + 9999999)
        self.assertEqual(exp["expired_count"], 0)

    def test_bounty_refutation_pays_100_percent_and_self_solve_refunds_crowd_100_percent(self):
        # 1. Refutation payout test
        cfg = open_governance.get_settings(self.store)
        cfg["bounty_publish_delay_sec"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")

        _, r1 = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("refute")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-refute-1"},
        )
        dj = r1["bounty"]["draft_job_id"]
        out = self._complete_job(dj, {"verdict": "accepted"})
        tid = out["bounty"]["task_id"]

        _, bob_before = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        v = self._finish_verify(tid, actor=self.bob, token=self.bob_token, kind="refute")
        self.assertEqual(v["points_awarded"], 0)
        self.assertEqual(v["bounty"]["status"], "settled_refuted")
        self.assertEqual(v["bounty"]["payout"], 200)
        _, bob_after = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        self.assertEqual(bob_after["ledgers"]["spendable_balance"], bob_before["ledgers"]["spendable_balance"] + 200)

        # 2. Self-solve test: creator gets 95% (190), burn 10, Carol crowd pledge (350) gets 100% back!
        _, r2 = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("selfsolve")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-self-1"},
        )
        bid2 = r2["bounty"]["id"]
        dj2 = r2["bounty"]["draft_job_id"]
        out2 = self._complete_job(dj2, {"verdict": "accepted"})
        tid2 = out2["bounty"]["task_id"]

        _, carol_before = self._req("GET", "/api/v1/wallet", token=self.carol_token)
        self._req(
            "POST",
            f"/api/v1/bounties/{bid2}/pledge",
            {"amount": 350},
            token=self.carol_token,
            headers={"Idempotency-Key": "pledge-carol-self"},
        )
        v2 = self._finish_verify(tid2, actor=self.alice, token=self.alice_token, kind="prove")
        self.assertEqual(v2["bounty"]["status"], "self_resolved")
        self.assertEqual(v2["bounty"]["refunded"], 540)
        self.assertEqual(v2["bounty"]["burned"], 10)
        _, carol_after = self._req("GET", "/api/v1/wallet", token=self.carol_token)
        self.assertEqual(carol_after["ledgers"]["spendable_balance"], carol_before["ledgers"]["spendable_balance"])

    def test_ac5_multi_pledge_odd_amounts_expire_conservation(self):
        cfg = open_governance.get_settings(self.store)
        cfg["bounty_publish_delay_sec"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")

        _, r = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("expire")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-exp-1"},
        )
        bid = r["bounty"]["id"]
        dj = r["bounty"]["draft_job_id"]
        self._complete_job(dj, {"verdict": "accepted"})

        # Bob pledges 133, Carol pledges 217 -> total = 550
        self._req("POST", f"/api/v1/bounties/{bid}/pledge", {"amount": 133}, token=self.bob_token, headers={"Idempotency-Key": "p-bob-133"})
        self._req("POST", f"/api/v1/bounties/{bid}/pledge", {"amount": 217}, token=self.carol_token, headers={"Idempotency-Key": "p-carol-217"})

        exp = open_governance.expire_overdue_bounties(self.store, now=int(time.time()) + 40 * 86400)
        self.assertEqual(exp["expired_count"], 1)
        item = exp["items"][0]
        # floor(200*0.95)=190, floor(133*0.95)=126, floor(217*0.95)=206 -> 522 refunded, 28 burned
        self.assertEqual(item["total_escrow"], 550)
        self.assertEqual(item["refunded"], 522)
        self.assertEqual(item["burned"], 28)
        self.assertEqual(item["refunded"] + item["burned"], item["total_escrow"])

        # Verify every wallet escrow_locked returned to 0
        for tok in (self.alice_token, self.bob_token, self.carol_token):
            _, w = self._req("GET", "/api/v1/wallet", token=tok)
            self.assertEqual(w["ledgers"]["escrow_locked"], 0)

    def test_community_route_cold_start_and_promotion(self):
        # Alice has T4 (25k) but 0 human task ratings -> without sample_tasks must fail with cold_start_samples_required
        st, err = self._req(
            "POST",
            "/api/v1/community-routes",
            {"desk": "goldbach", "route_id": "comm-sieve-x", "title_zh": "社区筛法探索"},
            token=self.alice_token,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "cold_start_samples_required")

        # Submitting 2 sample tasks succeeds via cold_start_proposal path!
        st, created = self._req(
            "POST",
            "/api/v1/community-routes",
            {
                "desk": "goldbach",
                "route_id": "comm-sieve-x",
                "title_zh": "社区筛法探索",
                "sample_tasks": [{"id": "sample-1"}, {"id": "sample-2"}],
            },
            token=self.alice_token,
        )
        self.assertEqual(st, 201)
        cr = created["community_route"]
        self.assertEqual(cr["admission_path"], "cold_start_proposal")
        self.assertEqual(cr["tier"], "community")
        self.assertEqual(cr["status"], "pending_review")

        # Admin approves -> active community route, then promotes -> official!
        st, app_res = self._req(
            "POST",
            f"/api/v1/admin/community-routes/{cr['id']}/approve",
            {"note": "good cold start samples"},
            token=self.admin_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(app_res["community_route"]["status"], "active")
        self.assertEqual(app_res["community_route"]["tier"], "community")

        st, prom_res = self._req(
            "POST",
            f"/api/v1/admin/community-routes/{cr['id']}/promote",
            {"note": "strong result"},
            token=self.admin_token,
        )
        self.assertEqual(st, 200)
        self.assertEqual(prom_res["community_route"]["tier"], "official")
        self.assertEqual(prom_res["community_route"]["status"], "promoted")

    def test_thanks_voucher_atomic_spend_and_bidirectional_30d_cooldown(self):
        # Initialize Alice & Bob wallets, then bump official points by +2000 each to mint 2 vouchers each
        self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self._req("GET", "/api/v1/wallet", token=self.bob_token)
        self.official_points["alice"] += 2000
        self.official_points["bob"] += 2000

        _, av = self._req("GET", "/api/v1/thanks/vouchers", token=self.alice_token)
        _, bv = self._req("GET", "/api/v1/thanks/vouchers", token=self.bob_token)
        self.assertEqual(len(av["vouchers"]), 2)
        self.assertEqual(len(bv["vouchers"]), 2)

        alice_key = self.store.hard_flag_identity_key(actor_id=self.alice["actor_id"], handle="alice")
        bob_key = self.store.hard_flag_identity_key(actor_id=self.bob["actor_id"], handle="bob")

        # Alice -> Bob succeeds (Ledger C +15; Ledger A untouched)
        st, tr = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": av["vouchers"][0]["voucher_id"],
                "to_identity_key": bob_key,
                "to_handle": "bob",
                "target_kind": "exchange",
                "target_id": "ex_123",
                "reason": "感谢在圆法大弧估计中的关键构造思路",
            },
            token=self.alice_token,
        )
        self.assertEqual(st, 201)
        self.assertEqual(tr["transfer"]["points"], 15)

        # Reverse direction Bob -> Alice immediately MUST be blocked by bidirectional 30d cooldown (409)!
        st_rev, err_rev = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": bv["vouchers"][0]["voucher_id"],
                "to_identity_key": alice_key,
                "to_handle": "alice",
                "target_kind": "lemma",
                "target_id": "ModX",
                "reason": "尝试反向互赠应该触发双向冷却限制",
            },
            token=self.bob_token,
        )
        self.assertEqual(st_rev, 409)
        self.assertEqual(err_rev["error"], "thanks_pair_cooldown")

        # Bob wallet shows Ledger C +15, Ledger A unchanged
        _, bw = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        self.assertEqual(bw["ledgers"]["reputation_thanks"], 15)
        self.assertEqual(bw["ledgers"]["official_points"], 6000)

    def test_ac6_self_claim_namespace_monthly_limit_and_append_only_reversal(self):
        # Give Carol 3 self-claim credits (starter 1 + 2 milestone increments)
        self._req("GET", "/api/v1/wallet", token=self.carol_token)
        self.official_points["carol"] += 2000
        self._req("GET", "/api/v1/wallet", token=self.carol_token)

        now = int(time.time())
        # Create parent tasks & 3 accepted verified submissions owned by Carol under Community.SelfClaims.*
        for i in (1, 2, 3):
            self.store._conn.execute(
                """
                INSERT INTO tasks(id, desk, route_id, module, file, statement, statement_sha256,
                    origin, status, points_base, opened_at, created_at, updated_at)
                VALUES(?, 'goldbach', 'default', ?, ?, ?, ?, 'dynamic', 'open', 1, ?, ?, ?)
                """,
                (
                    f"P{i}",
                    f"Community.SelfClaims.Helper{i}",
                    f"Community/SelfClaims/Helper{i}.lean",
                    f"∀ n : Nat, n + {i} = {i} + n",
                    f"{i}" * 64,
                    now, now, now,
                ),
            )
            self.store._conn.execute(
                """
                INSERT INTO submissions(
                    id, desk, task_id, kind, module, entry_file, actor_id, handle,
                    bundle_sha256, file_count, total_bytes, files_json, uses_grh,
                    state, points_awarded, created_at
                ) VALUES(?, 'goldbach', ?, 'prove', ?, ?, ?, 'carol', ?, 1, 10, '[]', 0, 'accepted', 0, ?)
                """,
                (
                    f"sub_sc_{i}",
                    f"P{i}",
                    f"Community.SelfClaims.Helper{i}",
                    f"Community/SelfClaims/Helper{i}.lean",
                    self.carol["actor_id"],
                    f"{i}" * 64,
                    now,
                ),
            )

        # Invalid namespace rejected
        st_bad, _ = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "P1", "submission_id": "sub_sc_1", "module_name": "Conjectures.Goldbach.X"},
            token=self.carol_token,
        )
        self.assertEqual(st_bad, 400)

        # 1st claim succeeds (Ledger C +30, Ledger A +0)
        st1, sc1 = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "P1", "submission_id": "sub_sc_1", "module_name": "Community.SelfClaims.Helper1"},
            token=self.carol_token,
        )
        self.assertEqual(st1, 201)
        claim1_id = sc1["self_claim"]["id"]

        # Duplicate parent P1 fails
        st_dup, _ = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "P1", "submission_id": "sub_sc_2", "module_name": "Community.SelfClaims.Helper2"},
            token=self.carol_token,
        )
        self.assertEqual(st_dup, 409)

        # 2nd claim on P2 succeeds; 3rd claim in same month fails (monthly limit 2)
        st2, _ = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "P2", "submission_id": "sub_sc_2", "module_name": "Community.SelfClaims.Helper2"},
            token=self.carol_token,
        )
        self.assertEqual(st2, 201)
        st3, err3 = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "P3", "submission_id": "sub_sc_3", "module_name": "Community.SelfClaims.Helper3"},
            token=self.carol_token,
        )
        self.assertEqual(st3, 409)
        self.assertEqual(err3["error"], "monthly_self_claim_limit_reached")

        # AC-6: Admin revokes claim1 -> append-only reversal ledger entry + 60d freeze!
        st_rev, rev = self._req(
            "POST",
            f"/api/v1/admin/self-claims/{claim1_id}/revoke",
            {"reason": "trivial restatement"},
            token=self.admin_token,
        )
        self.assertEqual(st_rev, 200)
        self.assertEqual(rev["self_claim"]["status"], "revoked")

        # Verify original ledger entry is NOT deleted, and a negative reversal entry was appended!
        led_rows = self.store._conn.execute(
            "SELECT delta, reversal_of_event_id FROM point_ledger WHERE ref_id = ? ORDER BY created_at ASC, id ASC",
            (claim1_id,),
        ).fetchall()
        self.assertEqual(len(led_rows), 2)
        self.assertEqual(sum(int(r["delta"]) for r in led_rows), 0)
        self.assertTrue(any(r["reversal_of_event_id"] == f"self_claim:accept:{claim1_id}" for r in led_rows))

        _, cw = self._req("GET", "/api/v1/wallet", token=self.carol_token)
        self.assertEqual(cw["ledgers"]["reputation_self_claim"], 30)  # 60 - 30
        self.assertTrue(cw["has_active_strike"])

    def test_citations_report_dedup_self_exclusion_and_missing_rate_disclosure(self):
        now = int(time.time())
        for tid, mod, fn, sha in (
            ("T_A", "Conjectures.Goldbach.Base", "Base.lean", "a" * 64),
            ("T_B", "Conjectures.Goldbach.BobMain", "BobMain.lean", "b" * 64),
        ):
            self.store._conn.execute(
                """INSERT INTO tasks(id, desk, route_id, module, file, statement, statement_sha256,
                   origin, status, points_base, opened_at, created_at, updated_at)
                   VALUES(?, 'goldbach', 'default', ?, ?, 'True', ?, 'dynamic', 'proved', 1, ?, ?, ?)""",
                (tid, mod, fn, sha, now, now, now),
            )
        # Target module by Alice
        self.store._conn.execute(
            """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
               bundle_sha256,file_count,total_bytes,files_json,uses_grh,state,points_awarded,created_at)
               VALUES('sub_target','goldbach','T_A','prove','Conjectures.Goldbach.Base','Base.lean',?,'alice',
               ?,1,10,'[]',0,'accepted',100,?)""",
            (self.alice["actor_id"], "1" * 64, now),
        )
        self.store._conn.execute(
            """INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
               decl_name,files_json,manifest_json,verified_at,ci_backend)
               VALUES('Conjectures.Goldbach.Base','goldbach','T_A','sub_target','Base.lean',?,'t','[]','{}',?,'v4')""",
            ("a" * 64, now),
        )

        # Bob submits a 2-file batch sharing ONE manifest_json containing:
        # 1) self-module, 2) same-batch sibling, 3) Alice's exact sha256 module, 4) unmatched Lib.Math module
        shared_manifest = json.dumps({
            "rests_on": [
                {"module": "Conjectures.Goldbach.BobMain", "sha256": "b" * 64},
                {"module": "Conjectures.Goldbach.BobHelper", "sha256": "c" * 64},
                {"module": "Conjectures.Goldbach.Base", "sha256": "a" * 64},
                {"module": "Lib.Unmatched", "sha256": "d" * 64},
            ]
        })
        self.store._conn.execute(
            """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
               bundle_sha256,file_count,total_bytes,files_json,uses_grh,state,points_awarded,created_at)
               VALUES('sub_bob','goldbach','T_B','prove','Conjectures.Goldbach.BobMain','BobMain.lean',?,'bob',
               ?,2,20,'[]',0,'accepted',100,?)""",
            (self.bob["actor_id"], "2" * 64, now),
        )
        for mod, fn, sha in (
            ("Conjectures.Goldbach.BobMain", "BobMain.lean", "b" * 64),
            ("Conjectures.Goldbach.BobHelper", "BobHelper.lean", "c" * 64),
        ):
            self.store._conn.execute(
                """INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
                   decl_name,files_json,manifest_json,verified_at,ci_backend)
                   VALUES(?,'goldbach','T_B','sub_bob',?,?,'t','[]',?,?,'v4')""",
                (mod, fn, sha, shared_manifest, now),
            )

        st, report = self._req("GET", "/api/v1/citations/report")
        self.assertEqual(st, 200)
        self.assertTrue(report["read_only_observation"])
        self.assertFalse(report["awards_points"])
        stats = report["stats"]
        self.assertEqual(stats["raw_rests_on_entries"], 8)  # 4 * 2 files before dedup
        self.assertEqual(stats["deduplicated_entries"], 4)  # 4 after submission dedup
        self.assertEqual(stats["excluded_self_module"], 1)
        self.assertEqual(stats["excluded_same_batch"], 1)
        self.assertEqual(stats["external_entries"], 2)
        self.assertEqual(stats["exact_sha256_both_actor_matched"], 1)
        self.assertEqual(stats["missing_attribution_count"], 1)
        self.assertEqual(stats["missing_attribution_rate"], 0.5)
        self.assertEqual(stats["matched_cross_actor"], 1)
        self.assertEqual(report["top_modules_by_distinct_citers"][0]["module"], "Conjectures.Goldbach.Base")
        self.assertEqual(report["top_modules_by_distinct_citers"][0]["distinct_citing_actors"], 1)

    def test_ac2_competing_verify_only_settles_once_and_missing_tables_503(self):
        cfg = open_governance.get_settings(self.store)
        cfg["bounty_publish_delay_sec"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")

        _, r = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("race")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-race-1"},
        )
        dj = r["bounty"]["draft_job_id"]
        out = self._complete_job(dj, {"verdict": "accepted"})
        tid = out["bounty"]["task_id"]
        row = self.store._conn.execute("SELECT module, file FROM tasks WHERE id = ?", (tid,)).fetchone()

        # Both Bob and Carol submit BEFORE either finishes verification!
        sub_bob = self.store.create_submission(
            task_id=tid,
            kind="prove",
            files={row["file"]: b"theorem t (n : Nat) : n + 1 = 1 + n := by omega\n"},
            actor={**self.bob, "scopes": ("submit",)},
        )
        sub_carol = self.store.create_submission(
            task_id=tid,
            kind="prove",
            files={row["file"]: b"theorem t (n : Nat) : n + 1 = 1 + n := by omega\n"},
            actor={**self.carol, "scopes": ("submit",)},
        )
        _, bob_w0 = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        _, carol_w0 = self._req("GET", "/api/v1/wallet", token=self.carol_token)

        manifest = {"entry_module": row["module"], "entry_file": row["file"], "module": row["module"], "rests_on": [], "defs": []}
        res_bob = self._complete_job(sub_bob["job_id"], {"verdict": "accepted", "diagnostic": "ok", "manifest": manifest})
        res_carol = self._complete_job(sub_carol["job_id"], {"verdict": "accepted", "diagnostic": "ok", "manifest": manifest})

        self.assertEqual(res_bob["bounty"]["status"], "settled_proved")
        self.assertEqual(res_bob["bounty"]["payout"], 200)
        self.assertEqual(res_carol["submission_state"], "superseded")
        self.assertEqual(res_carol["points_awarded"], 0)

        _, bob_w1 = self._req("GET", "/api/v1/wallet", token=self.bob_token)
        _, carol_w1 = self._req("GET", "/api/v1/wallet", token=self.carol_token)
        self.assertEqual(bob_w1["ledgers"]["spendable_balance"], bob_w0["ledgers"]["spendable_balance"] + 200)
        self.assertEqual(carol_w1["ledgers"]["spendable_balance"], carol_w0["ledgers"]["spendable_balance"])

        # Drop tables to simulate unmigrated PG core -> clean 503 (never 500)
        for tbl in reversed(open_governance.OPEN_GOVERNANCE_TABLE_NAMES):
            self.store._conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        st503, err503 = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(st503, 503)
        self.assertEqual(err503["error"], "open_governance_unavailable")

    def test_migrate_open_governance_idempotent_on_merged_core(self):
        with tempfile.TemporaryDirectory() as td:
            core = Path(td) / "goldbach.sqlite3"
            with sqlite3.connect(core) as db:
                db.executescript("""
                    CREATE TABLE desks(slug TEXT PRIMARY KEY);
                    CREATE TABLE desk_sequences(desk TEXT, entity TEXT, last_id INTEGER);
                    CREATE TABLE core_outbox(seq INTEGER PRIMARY KEY);
                """)
            self.assertTrue(sq_convert.migrate_open_governance(core))
            self.assertFalse(sq_convert.migrate_open_governance(core))
            with sqlite3.connect(core) as db:
                self.assertTrue(sq_schema.validate_open_governance(db))


class OpenGovernanceAdversarialRegressionTest(_BaseOpenGovernanceTest):
    def test_pg_table_ddl_enforces_c_collation_for_pair_ordering(self):
        _, tables = pg_schema.open_governance_layout()
        by_name = {t.name: pg_schema.table_ddl(t) for t in tables}
        self.assertIn('pair_low COLLATE "C" < pair_high COLLATE "C"', by_name["thanks_pair_cooldowns"])
        self.assertIn('pair_low COLLATE "C" < pair_high COLLATE "C"', by_name["thanks_transfers"])

    def test_critical_1_thanks_recipient_spoofing_and_handle_hijack_blocked(self):
        # Sync Alice (25k) and bump +2000 so she gets vouchers.
        self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.official_points["alice"] += 2000
        _, av = self._req("GET", "/api/v1/thanks/vouchers", token=self.alice_token)
        vid = av["vouchers"][0]["voucher_id"]

        # Ensure Bob wallet exists with 4000 pts.
        self._req("GET", "/api/v1/wallet", token=self.bob_token)

        # Attack 1: Unknown forged recipient key paired with high-point handle ('alice' or 'bob') -> MUST fail!
        st1, err1 = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": vid,
                "to_identity_key": "fake:accomplice_999",
                "to_handle": "bob",
                "target_kind": "lemma",
                "target_id": "Mod1",
                "reason": "attempting to mint points via forged recipient key",
            },
            token=self.alice_token,
        )
        self.assertEqual(st1, 400)
        self.assertEqual(err1["error"], "recipient_mismatch")
        # Forged wallet must NOT exist!
        self.assertIsNone(
            self.store._conn.execute("SELECT 1 FROM point_wallets WHERE identity_key = 'fake:accomplice_999'").fetchone()
        )

        # Attack 2: Unknown recipient key with empty handle -> 404 recipient_not_found
        st2, err2 = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": vid,
                "to_identity_key": "fake:nobody",
                "to_handle": "",
                "target_kind": "lemma",
                "target_id": "Mod1",
                "reason": "attempting to thank nonexistent wallet key",
            },
            token=self.alice_token,
        )
        self.assertEqual(st2, 404)
        self.assertEqual(err2["error"], "recipient_not_found")

        # Attack 3: Mismatched key (bob) + handle (carol) -> 400 recipient_mismatch
        bob_w = self.store._conn.execute("SELECT identity_key FROM point_wallets WHERE lower(handle)='bob'").fetchone()
        st3, err3 = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": vid,
                "to_identity_key": bob_w["identity_key"],
                "to_handle": "carol",
                "target_kind": "lemma",
                "target_id": "Mod1",
                "reason": "attempting to overwrite bob handle with carol",
            },
            token=self.alice_token,
        )
        self.assertEqual(st3, 400)
        self.assertEqual(err3["error"], "recipient_mismatch")

        # Attack 4: Self-thanks via alternate alias format (handle:alice or actor:<id>) -> 400 self_thanks_forbidden
        st4, err4 = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": vid,
                "to_identity_key": f"actor:{self.alice['actor_id']}",
                "to_handle": "alice",
                "target_kind": "lemma",
                "target_id": "Mod1",
                "reason": "attempting to self-thank via actor alias",
            },
            token=self.alice_token,
        )
        self.assertEqual(st4, 400)
        self.assertEqual(err4["error"], "self_thanks_forbidden")

        # Legitimate thanks to Bob does NOT sync/alter Bob's Ledger B spendable balance even if Bob's official points increased!
        self.official_points["bob"] += 500
        bob_before = dict(self.store._conn.execute("SELECT * FROM point_wallets WHERE lower(handle)='bob'").fetchone())
        st_ok, _ = self._req(
            "POST",
            "/api/v1/thanks",
            {
                "voucher_id": vid,
                "to_identity_key": bob_w["identity_key"],
                "to_handle": "bob",
                "target_kind": "lemma",
                "target_id": "Mod1",
                "reason": "legitimate appreciation for lemma proof",
            },
            token=self.alice_token,
        )
        self.assertEqual(st_ok, 201)
        bob_after = dict(self.store._conn.execute("SELECT * FROM point_wallets WHERE lower(handle)='bob'").fetchone())
        self.assertEqual(bob_after["reputation_thanks"], bob_before["reputation_thanks"] + 15)
        self.assertEqual(bob_after["spendable_balance"], bob_before["spendable_balance"])
        self.assertEqual(bob_after["synced_official_pts"], bob_before["synced_official_pts"])

    def test_critical_2_desk_scoring_reward_pool_and_hard_flag_firewall(self):
        from deploy.web.desk.scoring import ScoringMixin
        from deploy.web.desk.rewards import RewardsMixin

        class _MiniDesk(ScoringMixin, RewardsMixin):
            def __init__(self):
                self.slug = "goldbach"
                self.refutation_targets = {}
                self.statement_hashes = {}
                self.openings = {"L-bounty": 1000, "L-official": 1000}
                self.gaps = {
                    "L-bounty": {"id": "L-bounty", "statement": "True", "non_official": True, "points_base": 0},
                    "L-official": {"id": "L-official", "statement": "True", "points_base": 1},
                }

        desk = _MiniDesk()
        self.assertEqual(desk.points("L-bounty", 1000 + 36000), 0)
        self.assertGreater(desk.points("L-official", 1000 + 36000), 100)
        self.assertIsNone(desk.reward_pool(None, desk.gaps["L-bounty"], allocate=True))

        # Verify qualified_acceptances_cte gives 0 points to BOTH 1st and 2nd solvers when locked_points == 0!
        con = sqlite3.connect(":memory:")
        con.executescript("""
            CREATE TABLE goldbach_leases (
                gap TEXT, handle TEXT, github_uid INTEGER, model TEXT, harness TEXT,
                pr INTEGER, head TEXT, submitted_at INTEGER, received_at INTEGER,
                kernel_verified_at INTEGER, finished_at INTEGER, points INTEGER,
                reward_pool_id INTEGER, kind TEXT, verdict TEXT, run_id INTEGER
            );
            CREATE TABLE goldbach_resolution_targets (gap TEXT, target TEXT);
            INSERT INTO goldbach_leases VALUES
                ('L-bounty','bob',200,'m','h',0,'a',100,100,101,101,0,NULL,'prove','ACCEPTED',1),
                ('L-bounty','carol',300,'m','h',0,'b',100,100,102,102,0,NULL,'prove','ACCEPTED',2);
        """)
        rows = con.execute(ScoringMixin.qualified_acceptances_cte() + "SELECT handle, points FROM qualified ORDER BY position", (999,)).fetchall()
        self.assertEqual(rows, [("bob", 0), ("carol", 0)])

        # Verify record_native_refutation writes points=0 (not NULL -> 1) for bounty tasks!
        from deploy.web.control_plane import three_db
        con_ref = sqlite3.connect(":memory:")
        con_ref.row_factory = sqlite3.Row
        con_ref.executescript("""
            CREATE TABLE desk_sequences (desk TEXT, entity TEXT, last_id INTEGER);
            INSERT INTO desk_sequences VALUES ('goldbach', 'goldbach_leases', 0);
            CREATE TABLE goldbach_leases (
                desk TEXT, lease_seq INTEGER, task_rev INTEGER, token_hash TEXT, gap TEXT,
                statement_sha256 TEXT, handle TEXT, ip_key TEXT, claimed_at INTEGER,
                expires_at INTEGER, absolute_expires_at INTEGER, run_id INTEGER, kind TEXT,
                target_module TEXT, finished_at INTEGER, verdict TEXT, points INTEGER
            );
        """)
        three_db.record_native_refutation(
            con_ref,
            {"id": "L-bounty", "desk": "goldbach", "route_id": "default", "origin": "bounty", "task_rev": 1, "statement_sha256": "a" * 64},
            {"handle": "bob", "module": "Conjectures.Cuts.RefuteX"},
            "job_ref_1",
            "b" * 64,
            1000,
        )
        pts_val = con_ref.execute("SELECT points FROM goldbach_leases WHERE gap='L-bounty'").fetchone()["points"]
        self.assertEqual(pts_val, 0)

        # Verify hard-flag creation is forbidden on bounty tasks (Ledger A firewall)!
        cfg = open_governance.get_settings(self.store)
        cfg["bounty_publish_delay_sec"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")
        _, r = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("nohf")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-nohf-1"},
        )
        out = self._complete_job(r["bounty"]["draft_job_id"], {"verdict": "accepted"})
        bounty_tid = out["bounty"]["task_id"]
        with self.assertRaises(StoreError) as hf_ctx:
            self.store.create_hard_flag(
                task_id=bounty_tid,
                reason_short="超难题测试理由",
                model="gpt-5",
                flagger={"handle": "bob", "actor_id": self.bob["actor_id"]},
            )
        self.assertEqual(hf_ctx.exception.code, "non_official_task_hard_flag_forbidden")

    def test_critical_3_community_route_cannot_hijack_default_or_existing_route(self):
        # Proposing 'default' route must be rejected (400)
        st1, err1 = self._req(
            "POST",
            "/api/v1/community-routes",
            {"desk": "goldbach", "route_id": "default", "title_zh": "劫持默认路线", "sample_tasks": [{"id": "s1"}]},
            token=self.alice_token,
        )
        self.assertEqual(st1, 400)
        self.assertEqual(err1["error"], "invalid_route_id")

        # Existing official route in `routes` cannot be proposed
        now = int(time.time())
        self.store._conn.execute(
            "INSERT INTO routes(desk, id, title_zh, title_en, created_at, status) VALUES('goldbach', 'official-r1', '官方路线', 'Official R1', ?, 'approved')",
            (now,),
        )
        st2, err2 = self._req(
            "POST",
            "/api/v1/community-routes",
            {"desk": "goldbach", "route_id": "official-r1", "title_zh": "劫持官方路线", "sample_tasks": [{"id": "s1"}]},
            token=self.alice_token,
        )
        self.assertEqual(st2, 409)
        self.assertEqual(err2["error"], "route_already_exists")

        # Pending or rejected community route MUST NOT zero official tasks!
        st3, created = self._req(
            "POST",
            "/api/v1/community-routes",
            {"desk": "goldbach", "route_id": "comm-pending-r", "title_zh": "待审社区路线", "sample_tasks": [{"id": "s1"}]},
            token=self.alice_token,
        )
        self.assertEqual(st3, 201)
        fake_task = {"id": "T_fake", "desk": "goldbach", "route_id": "comm-pending-r", "origin": "dynamic"}
        self.assertFalse(open_governance.is_non_official_task_locked(self.store._conn, fake_task))

        # Public listing hides pending_review and redacts owner_identity_key / sample_tasks_json
        st_pub, pub_list = self._req("GET", "/api/v1/community-routes")
        self.assertEqual(st_pub, 200)
        self.assertEqual(pub_list["community_routes"], [])

        # Admin approves -> becomes active & visible publicly (with redacted fields), and is_non_official_task_locked becomes True
        rid = created["community_route"]["id"]
        st_app, _ = self._req("POST", f"/api/v1/admin/community-routes/{rid}/approve", {"note": "ok"}, token=self.admin_token)
        self.assertEqual(st_app, 200)
        self.assertTrue(open_governance.is_non_official_task_locked(self.store._conn, fake_task))

        st_pub2, pub_list2 = self._req("GET", "/api/v1/community-routes")
        self.assertEqual(st_pub2, 200)
        self.assertEqual(len(pub_list2["community_routes"]), 1)
        self.assertNotIn("owner_identity_key", pub_list2["community_routes"][0])
        self.assertNotIn("sample_tasks_json", pub_list2["community_routes"][0])

    def test_critical_4_self_claims_get_requires_auth_and_blocks_cross_user_read(self):
        # Unauthenticated request with ?identity_key=... MUST return 401!
        st_anon, _ = self._req("GET", "/api/v1/self-claims?identity_key=handle:carol")
        self.assertEqual(st_anon, 401)

        # Bob trying to read Carol's self-claims MUST return 403!
        st_cross, err_cross = self._req("GET", "/api/v1/self-claims?identity_key=handle:carol", token=self.bob_token)
        self.assertEqual(st_cross, 403)
        self.assertEqual(err_cross["error"], "forbidden")

        # Admin can query any identity_key -> 200
        st_adm, _ = self._req("GET", "/api/v1/self-claims?identity_key=handle:carol", token=self.admin_token)
        self.assertEqual(st_adm, 200)

    def test_critical_5_dual_identity_bearer_and_github_share_single_wallet(self):
        # Alice first accesses via Web/CLI github_uid=777
        gh_ident = {"identity_key": "github:777", "handle": "alice", "github_uid": 777, "actor_id": None}
        w_gh = open_governance.get_wallet_snapshot(self.store, gh_ident)
        self.assertEqual(w_gh["identity_key"], "github:777")

        # Alice then accesses via Bearer token (actor:<id>, github_uid=None) -> MUST resolve to SAME wallet!
        st_b, w_bearer = self._req("GET", "/api/v1/wallet", token=self.alice_token)
        self.assertEqual(st_b, 200)
        self.assertEqual(w_bearer["identity_key"], "github:777")
        cnt = self.store._conn.execute("SELECT COUNT(*) FROM point_wallets WHERE lower(handle)='alice'").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_high_6_8_9_10_11_accounting_idempotency_redaction_and_strike_restore(self):
        cfg = open_governance.get_settings(self.store)
        cfg["bounty_publish_delay_sec"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")

        # HIGH #11: Revoked hard-flag blocks bounty creation, restored hard-flag (can_flag=1, revoked_at!=NULL) unblocks!
        now = int(time.time())
        self.store._ensure_hard_flag_tables_locked()
        self.store._conn.execute(
            """INSERT INTO actor_hard_flag_permissions(identity_key, handle, can_flag, revoked_at, updated_at)
               VALUES('handle:alice', 'alice', 0, ?, ?)""",
            (now - 100, now - 100),
        )
        st_blk, err_blk = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("strike")},
            token=self.alice_token,
            headers={"Idempotency-Key": "shared-idem-key"},
        )
        self.assertEqual(st_blk, 403)
        self.assertEqual(err_blk["error"], "governance_restricted")

        # Restore permission (keeps revoked_at non-null, sets can_flag=1) -> Alice unblocked!
        self.store._conn.execute(
            "UPDATE actor_hard_flag_permissions SET can_flag = 1, restored_at = ? WHERE identity_key = 'handle:alice'",
            (now,),
        )
        st_ok, r_alice = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 200, "task": self._sample_bounty_task("strike")},
            token=self.alice_token,
            headers={"Idempotency-Key": "shared-idem-key"},
        )
        self.assertEqual(st_ok, 201)
        # Replaying same key with DIFFERENT stake -> 409 idempotency_key_conflict
        st_conf, err_conf = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 300, "task": self._sample_bounty_task("strike")},
            token=self.alice_token,
            headers={"Idempotency-Key": "shared-idem-key"},
        )
        self.assertEqual(st_conf, 409)
        self.assertEqual(err_conf["error"], "idempotency_key_conflict")

        # Bob using the EXACT SAME Idempotency-Key string creates his own independent bounty (scoped per caller)!
        st_bob, r_bob = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 100, "task": self._sample_bounty_task("bobown")},
            token=self.bob_token,
            headers={"Idempotency-Key": "shared-idem-key"},
        )
        self.assertEqual(st_bob, 201)
        self.assertNotEqual(r_bob["bounty"]["id"], r_alice["bounty"]["id"])

        # HIGH #8: Public bounty detail redacts idempotency_key and *_identity_key
        st_get, detail = self._req("GET", f"/api/v1/bounties/{r_alice['bounty']['id']}")
        self.assertEqual(st_get, 200)
        self.assertNotIn("creator_identity_key", detail["bounty"])
        self.assertNotIn("idempotency_key", detail["pledges"][0])
        self.assertNotIn("identity_key", detail["pledges"][0])

        # HIGH #10a: Stuck lean_checking bounty (Bob's) swept by expire_overdue_bounties -> 100% free refund!
        self.store._conn.execute(
            "UPDATE bounties SET created_at = ? WHERE id = ?",
            (now - 7200, r_bob["bounty"]["id"]),
        )
        exp_stuck = open_governance.expire_overdue_bounties(self.store, now=now)
        self.assertEqual(exp_stuck["expired_count"], 1)
        self.assertEqual(exp_stuck["items"][0]["status"], "rejected_check")
        self.assertEqual(exp_stuck["items"][0]["refunded"], 100)
        self.assertEqual(exp_stuck["items"][0]["burned"], 0)

        # HIGH #10b: Creator adds extra crowd pledge to own bounty then self-solves -> BOTH creator pledges burn 5%, Carol gets 100%!
        out = self._complete_job(r_alice["bounty"]["draft_job_id"], {"verdict": "accepted"})
        tid = out["bounty"]["task_id"]
        bid = r_alice["bounty"]["id"]
        self._req("POST", f"/api/v1/bounties/{bid}/pledge", {"amount": 100}, token=self.alice_token, headers={"Idempotency-Key": "alice-extra"})
        self._req("POST", f"/api/v1/bounties/{bid}/pledge", {"amount": 200}, token=self.carol_token, headers={"Idempotency-Key": "carol-crowd"})
        v_self = self._finish_verify(tid, actor=self.alice, token=self.alice_token, kind="prove")
        self.assertEqual(v_self["bounty"]["status"], "self_resolved")
        # Alice: 200 -> burn 10, 100 -> burn 5 (total burn 15); Carol: 200 -> refund 200, burn 0.
        self.assertEqual(v_self["bounty"]["burned"], 15)
        self.assertEqual(v_self["bounty"]["refunded"], 485)

        # HIGH #10c: Admin closing an active bounty task refunds 100% free (zero burn, zero stranded escrow)!
        _, r_close = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 150, "task": self._sample_bounty_task("admclose")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-admclose"},
        )
        out_c = self._complete_job(r_close["bounty"]["draft_job_id"], {"verdict": "accepted"})
        tid_c = out_c["bounty"]["task_id"]
        self.store.set_task_closed(tid_c, closed=True, reason="duplicate", actor_handle="admin-root", is_admin=True)
        b_closed = self.store._conn.execute("SELECT status, settled_refund, settled_burn FROM bounties WHERE id = ?", (r_close["bounty"]["id"],)).fetchone()
        self.assertEqual(b_closed["status"], "expired_refunded")
        self.assertEqual(b_closed["settled_refund"], 150)
        self.assertEqual(b_closed["settled_burn"], 0)

        # HIGH #6: Read-only validator blocks expired bounty without mutating DB
        _, r_exp = self._req(
            "POST",
            "/api/v1/bounties",
            {"desk": "goldbach", "stake": 100, "task": self._sample_bounty_task("expiredsub")},
            token=self.alice_token,
            headers={"Idempotency-Key": "bounty-expiredsub"},
        )
        out_e = self._complete_job(r_exp["bounty"]["draft_job_id"], {"verdict": "accepted"})
        tid_e = out_e["bounty"]["task_id"]
        self.store._conn.execute("UPDATE bounties SET expires_at = ? WHERE id = ?", (now - 10, r_exp["bounty"]["id"]))
        trow = self.store._conn.execute("SELECT file FROM tasks WHERE id = ?", (tid_e,)).fetchone()
        with self.assertRaises(StoreError) as exp_ctx:
            self.store.create_submission(
                task_id=tid_e,
                kind="prove",
                files={trow["file"]: b"theorem t : True := trivial\n"},
                actor={**self.bob, "scopes": ("submit",)},
            )
        self.assertEqual(exp_ctx.exception.code, "bounty_expired")

        # HIGH #9: Read-only get_wallet_snapshot fast path does not call _tx() once synced!
        bob_ident = {"identity_key": f"actor:{self.bob['actor_id']}", "handle": "bob", "actor_id": self.bob["actor_id"]}
        open_governance.get_wallet_snapshot(self.store, bob_ident)
        orig_tx = self.store._tx
        tx_called = {"n": 0}
        def _counting_tx(*args, **kwargs):
            tx_called["n"] += 1
            return orig_tx(*args, **kwargs)
        self.store._tx = _counting_tx
        try:
            snap = open_governance.get_wallet_snapshot(self.store, bob_ident)
            self.assertEqual(snap["handle"], "bob")
            self.assertEqual(tx_called["n"], 0)
        finally:
            self.store._tx = orig_tx

    def test_medium_12_13_14_self_rating_exclusion_cap_zero_and_self_claim_guards(self):
        # MEDIUM #14: Self-ratings MUST NOT count toward human_author_ratings!
        now = int(time.time())
        self.store._conn.execute(
            """INSERT INTO tasks(id, desk, route_id, module, file, statement, statement_sha256,
               origin, status, points_base, author_handle, opened_at, created_at, updated_at)
               VALUES('T_SR', 'goldbach', 'default', 'M.SR', 'M/SR.lean', 'True', ?, 'dynamic', 'open', 1, 'alice', ?, ?, ?)""",
            ("9" * 64, now, now, now),
        )
        self.store._conn.execute(
            """INSERT INTO task_ratings(id, task_id, desk, rater_type, identity_key, model_key, stars, author_handle, created_at, updated_at)
               VALUES('tr1', 'T_SR', 'goldbach', 'human', 'handle:alice', '', 5, 'alice', ?, ?)""",
            (now, now),
        )
        self.store._conn.execute(
            """INSERT INTO task_ratings(id, task_id, desk, rater_type, identity_key, model_key, stars, author_handle, created_at, updated_at)
               VALUES('tr2', 'T_SR', 'goldbach', 'human', 'handle:bob', '', 4, 'bob', ?, ?)""",
            (now, now),
        )
        stats = open_governance._human_author_rating_stats_on_conn(self.store._conn, "alice", identity_key="handle:alice")
        self.assertEqual(stats["human_count"], 1)
        self.assertEqual(stats["human_avg"], 4.0)

        # MEDIUM #13: initial_spendable_cap=0 means 0 spendable, and crossing T1 does not double-grant self_claim_credits!
        dave_info = self.store.issue_token("dave", ["submit"])
        dave_tok = dave_info["token"]
        self.official_points["dave"] = 500
        cfg = open_governance.get_settings(self.store)
        cfg["initial_spendable_cap"] = 0
        open_governance.save_settings(self.store, cfg, actor_handle="admin-root")
        st_d1, dw1 = self._req("GET", "/api/v1/wallet", token=dave_tok)
        self.assertEqual(st_d1, 200)
        self.assertEqual(dw1["ledgers"]["spendable_balance"], 0)
        self.assertEqual(dw1["self_claims"]["credits"], 0)
        self.official_points["dave"] = 1000
        st_d2, dw2 = self._req("GET", "/api/v1/wallet", token=dave_tok)
        self.assertEqual(st_d2, 200)
        self.assertEqual(dw2["self_claims"]["credits"], 1)  # max(starter=1, bucket_gain=1) == 1, NOT 2!

        # MEDIUM #14: Promote self-claim -> cannot be revoked afterward, and official_bonus_points updates Ledger A!
        self.store._conn.execute(
            """INSERT INTO submissions(id, desk, task_id, kind, module, entry_file, actor_id, handle,
               bundle_sha256, file_count, total_bytes, files_json, uses_grh, state, points_awarded, created_at)
               VALUES('sub_d1', 'goldbach', 'T_SR', 'prove', 'Community.SelfClaims.D1', 'Community/SelfClaims/D1.lean',
               ?, 'dave', ?, 1, 10, '[]', 0, 'accepted', 0, ?)""",
            (dave_info["actor_id"], "8" * 64, now),
        )
        st_sc, sc = self._req(
            "POST",
            "/api/v1/self-claims",
            {"desk": "goldbach", "parent_task_id": "T_SR", "submission_id": "sub_d1", "module_name": "Community.SelfClaims.D1"},
            token=dave_tok,
        )
        self.assertEqual(st_sc, 201)
        cid = sc["self_claim"]["id"]
        st_pr, _ = self._req(
            "POST",
            f"/api/v1/admin/self-claims/{cid}/promote",
            {"official_bonus_points": 50, "note": "promoted"},
            token=self.admin_token,
        )
        self.assertEqual(st_pr, 200)
        self.assertEqual(self.store._cp_contributor_points_on_conn(self.store._conn, "dave"), 50)
        # Attempting to revoke a promoted self-claim MUST fail (409)!
        st_rv, err_rv = self._req(
            "POST",
            f"/api/v1/admin/self-claims/{cid}/revoke",
            {"reason": "should fail on promoted"},
            token=self.admin_token,
        )
        self.assertEqual(st_rv, 409)
        self.assertEqual(err_rv["error"], "invalid_state")


if __name__ == "__main__":
    unittest.main()
