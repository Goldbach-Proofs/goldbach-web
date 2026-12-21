"""Admin-only operations reports use disposable stores and a deterministic clock."""

from contextlib import closing
from ipaddress import ip_address
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import storage
from deploy.web.control_plane import operations_settings
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from deploy.web.metrics import Metrics
from tests.support.handler import FakeHandler, console_request as request


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = PlatformStore(self.root)
        self.router = ControlPlane(self.store, public_origin="http://localhost", start_ci_v4_dispatcher=False)
        self.addCleanup(self.router.close)
        self.admin = self.store.issue_token("operator", ["admin"])["token"]
        self.writer = self.store.issue_token("writer", ["publish"])["token"]
        self.now = 1_800_123_456
        self.enterContext(patch("deploy.web.control_plane.operations.time.time", return_value=self.now))

    def get(self, path, status=200):
        return request(self.router, "operations/" + path, self.admin, status)

    def post(self, values, status=200, token=None):
        handler = FakeHandler("POST", "/api/v1/admin/operations/settings", values,
                              self.admin if token is None else token)
        self.router.handle_request(handler, "POST")
        self.assertEqual(handler.status, status, handler.json())
        return handler.json()

    def test_scopes_availability_and_validation(self):
        for token, status in (("", 401), (self.writer, 403)):
            for path in ("activity", "agent", "points", "load", "settings"):
                request(self.router, "operations/" + path, token, status)
            self.post({}, status, token)
        self.get("load", 503)
        self.get("points?ledger=desk", 404)
        self.get("points?ledger=heartbeat", 503)
        self.assertIsNone(self.get("activity")["audience"])
        for path in ("activity?range=4d", "activity?offset=-1", "points?mode=oops", "points?ledger=all",
                     "points?limit=300", "points?handle=" + "a" * 257):
            self.get(path, 400)

    def test_settings_validated_versioned_and_audited_in_one_transaction(self):
        cfg = self.get("settings")
        self.assertTrue(cfg["writable"])
        self.assertEqual(cfg["revision"], 0)
        values = dict(cfg["values"], qps=500)
        payload = dict(values=values, revision=0, note="  peak hour  ")
        for bad in (dict(values, qps=True), dict(values, qps=3.5), dict(values, poll_seconds=4),
                    dict(values, before=42), dict(values, error_percent=101), {}, None):
            self.post(dict(payload, values=bad), 400)
        for bad in (dict(payload, note=" "), dict(payload, note="a" * 201), dict(payload, revision=False),
                    dict(payload, extra=True), dict(payload, values=cfg["values"])):
            self.post(bad, 400)
        saved = self.post(payload)
        self.assertEqual((saved["values"], saved["revision"], saved["updated_by"], saved["note"]),
                         (values, 1, "operator", "peak hour"))
        self.post(payload, 409)
        self.assertEqual(self.get("settings"), saved)
        # Two saves in the same wall-clock second must still conflict on version.
        rollback = dict(payload, revision=1, values=cfg["defaults"])
        with patch.object(self.store, "_audit_locked", side_effect=RuntimeError("audit failed")):
            with self.assertRaises(RuntimeError):
                operations_settings.save_settings(self.store, "operator", rollback)
        self.assertEqual(self.get("settings"), saved)
        self.assertEqual(self.post(rollback)["revision"], 2)
        events = request(self.router, "audit?action=operations.update", self.admin)
        self.assertEqual(events["total"], 2)
        self.assertNotIn("peak hour", json.dumps(events))

    def test_anonymous_and_linked_pv_utc_retention_and_partial_days(self):
        path, _, key, _ = storage.init_telemetry_stores(self.root / "db")
        app = SimpleNamespace(PAGE_VIEWS_DB=path, IP_KEY=key,
                              ZHIHU=SimpleNamespace(linked_subject=lambda h: "member-123" if h == "alice" else None))
        self.router.app_view = app
        ip1, ip2 = ip_address("192.0.2.5"), ip_address("192.0.2.7")
        for age, ip, subject in ((30, ip1, "expired"), (2, ip1, None), (1, ip1, "member-123"),
                                 (0, ip2, "member-123"), (0, ip1, "member-123"), (0, ip2, "other"),
                                 (0, ip1, ""), (0, ip2, None)):
            storage.record_page_view(path, key, ip, self.now - age * 86400, subject=subject)
        result = self.get("activity?handle=alice")["audience"]
        self.assertEqual((result["pv"], result["uv"]), (7, 2))
        self.assertEqual(len(result["days"]), 7)
        self.assertEqual([r["selected"] for r in result["days"][-3:]], [None, 1, 2])
        self.assertEqual(result["days"][-1]["accounts"], dict(observed=4, pv=3, users=2, peak=2, once=1))
        self.assertIsNone(result["days"][-3]["accounts"])
        self.assertIsNone(result["days"][0]["pv"])
        self.assertFalse(self.get("activity?handle=unlinked")["audience"]["linked"])
        with patch.object(app.ZHIHU, "linked_subject", side_effect=sqlite3.OperationalError("offline")):
            unavailable = self.get("activity?handle=alice")["audience"]
            self.assertIsNone(unavailable["linked"])
            self.assertEqual(unavailable["pv"], 7)
        with closing(sqlite3.connect(path)) as db:
            digests = [r[0] for r in db.execute("SELECT account FROM account_views_daily WHERE length(account)>0")]
            self.assertEqual(len(set(digests)), 3)
            self.assertEqual(len(digests), 3)
        for raw in ("member-123", "192.0.2.", key.hex(), *(d.hex() for d in digests)):
            self.assertNotIn(raw, json.dumps(result))
        app.PAGE_VIEWS_DB = self.root / "missing.sqlite3"
        self.assertIsNone(self.get("activity")["audience"])
        self.assertFalse(app.PAGE_VIEWS_DB.exists())

    def test_midnight_guest_buckets_and_pre_upgrade_data(self):
        path, _, key, _ = storage.init_telemetry_stores(self.root / "db")
        self.router.app_view = SimpleNamespace(PAGE_VIEWS_DB=path)
        start = self.now - self.now % 86400
        for stamp in (start - 1, start, start + 86400):
            storage.record_page_view(path, key, None, stamp, subject="")
        audience = self.get("activity")["audience"]
        self.assertEqual(audience["pv"], 2)
        self.assertEqual(audience["uv"], 0)
        self.assertEqual([d["pv"] for d in audience["days"][-2:]], [1, 1])
        self.assertEqual(audience["days"][-1]["accounts"]["users"], 0)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE account_views_daily")
        legacy = self.get("activity")["audience"]
        self.assertEqual(legacy["pv"], 2)
        self.assertIsNone(legacy["days"][-1]["accounts"])
        with closing(sqlite3.connect(path)) as db:
            self.assertFalse(db.execute("PRAGMA table_info(account_views_daily)").fetchall())
        with self.assertRaises(sqlite3.OperationalError):
            storage.record_page_view(path, key, ip_address("192.0.2.1"), start + 1, subject="account", client_kind="bot")
        fallback = self.get("activity")["audience"]
        self.assertEqual((fallback["pv"], fallback["uv"]), (3, 1))
        self.assertEqual(fallback["days"][-1]["clients"]["bot_pv"], 1)

    def test_daily_client_coverage_mixed_ips_and_legacy_database(self):
        path, _, key, _ = storage.init_telemetry_stores(self.root / "db")
        self.router.app_view = SimpleNamespace(PAGE_VIEWS_DB=path)
        one, two = ip_address("192.0.2.1"), ip_address("192.0.2.2")
        for ago, ip, kind in ((30, one, "bot"), (1, one, "browser"), (0, one, None),
                              (0, one, "bot"), (0, one, "browser"), (0, two, "bot"), (0, None, "browser")):
            storage.record_page_view(path, key, ip, self.now-ago*86400, client_kind=kind)
        day = self.get("activity")["audience"]["days"][-1]
        self.assertEqual((day["pv"], day["uv"]), (5, 2))
        self.assertEqual(day["clients"], dict(observed=4, browser_pv=2, bot_pv=2, browser_ips=1, only_bot_ips=1))
        with closing(sqlite3.connect(path)) as db, db:
            keys = [v for v, in db.execute("SELECT visitor FROM client_views_daily WHERE length(visitor)>0")]
            self.assertEqual(len(keys), 3)
            self.assertEqual(len(set(keys)), 3)
            self.assertFalse(set(keys).intersection(v for v, in db.execute("SELECT digest FROM visitor_ips_daily")))
            db.execute("DROP TABLE client_views_daily")
        self.assertIsNone(self.get("activity")["audience"]["days"][-1]["clients"])
        self.assertNotIn("192.0.2.", json.dumps(day))

    def seed(self):
        now = self.now
        with self.store._tx():
            db = self.store._conn
            db.execute("""
                INSERT INTO tasks(id,desk,status,depends_on_json,visibility,module,file,statement,statement_sha256,
                                  opened_at,created_at,updated_at)
                VALUES ('t','goldbach','open','[]','public','T','T.lean','statement','hash',0,0,0)
            """)
            db.executemany("""
                INSERT INTO submissions(id,desk,task_id,state,created_at,kind,module,entry_file,actor_id,handle,
                    bundle_sha256,file_count,total_bytes,files_json,diagnostic,model,harness,finished_at,points_awarded)
                VALUES (?,'goldbach','t',?,?,'prove','T','T.lean',?,?,'hash',1,1,'[]','secret diagnostic',?,?,?,?)
            """, [
                ("1", "accepted", now-1, 1, "operator", "M", "tool", now, 1000),
                ("2", "accepted", now-2, 1, "operator", "m", "Tool", now-1, 0),
                ("3", "rejected", now-3, 1, "operator", "", "unknown", now-1, 99),
                ("4", "running", now-4, 2, "writer", "m", "tool", None, 0),
                ("5", "accepted", now-86400, 1, "operator", "m", "tool", now-86399, 5),
                ("6", "accepted", now-8*86400, 1, "operator", "m2", "new", now-5, 2),
                ("7", "accepted", now+1, 1, "operator", "m3", "new", now+2, 3),
            ])
            db.execute("""
                INSERT INTO task_hard_flags(task_id,desk,status,reason_short,flagger_identity,flagger_handle,
                    model,created_at,points_awarded,points_awarded_at)
                VALUES ('t','goldbach','approved','private notes','id:123','writer','m',?,6,?)
            """, (now-2, now))

    def test_same_cutoff_comparison_token_coverage_and_online_instances(self):
        self.seed()
        self.router.app_view = SimpleNamespace(DESKS={
            "first": SimpleNamespace(online_workers=lambda _: [("test", "a"), ("test", "b")]),
            "second": SimpleNamespace(online_workers=lambda _: [("test", "a")]),
        })
        resp = self.get("activity")
        self.assertEqual(resp["online"], dict(users=1, instances=2, seconds=180))
        act = resp["activity"]
        self.assertEqual(act["telemetry"], dict(token_reports=0, reported_tokens=None, unidentified=1))
        comp = act["comparison"]["utc"]
        self.assertEqual(comp["today"]["attempts"], 4)
        self.assertEqual(comp["today"]["unidentified"], 1)
        self.assertEqual(comp["yesterday"]["attempts"], 1)
        self.assertEqual(comp["today"]["agents"], 2)
        self.assertEqual(comp["end"], self.now + 1)
        cst = act["comparison"]["cst"]
        self.assertEqual((cst["start"] + 28800) % 86400, 0)
        self.assertEqual(cst["end"], self.now // 3600 * 3600)
        self.assertEqual(cst["today"]["attempts"], 0)
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE submissions SET token_usage=0 WHERE id='1'")
            db.execute("UPDATE submissions SET token_usage=125 WHERE id='4'")
            db.execute("UPDATE submissions SET created_at=? WHERE id='5'", (self.now-86400+1,))
        filtered = self.get("activity?handle=operator")
        self.assertIsNone(filtered["online"])
        scoped = filtered["activity"]
        self.assertEqual(scoped["telemetry"]["reported_tokens"], 0)
        self.assertEqual(scoped["comparison"]["utc"]["yesterday"]["attempts"], 0)
        self.assertEqual(scoped["comparison"]["utc"]["today"]["agents"], 1)
        act = self.get("activity")["activity"]
        self.assertEqual(act["telemetry"], dict(token_reports=2, reported_tokens=125, unidentified=1))
        self.assertIsNone(act["days"][-2]["reported_tokens"])
        self.assertEqual(act["days"][-1]["reported_tokens"], 125)

    def test_exact_large_token_counts_and_billing_snapshot_cutoff(self):
        self.seed()
        with self.store._tx():
            self.store._conn.execute("UPDATE submissions SET token_usage=? WHERE id IN ('1','2')", (2**62+1,))
        stamp = self.now//3600*3600-1
        snapshot = self.root / "report.json"
        snapshot.write_text(json.dumps({"collected_at":stamp}))
        with patch.dict("os.environ", {"GOLDBACH_TRAFFIC_REPORT_FILE":str(snapshot)}):
            data = self.get("activity")["activity"]
        self.assertEqual(data["telemetry"]["reported_tokens"], str(2**63+2))
        self.assertEqual(data["days"][-1]["reported_tokens"], str(2**63+2))
        self.assertEqual(data["comparison"]["cst"]["end"], stamp//3600*3600)

    def test_agent_deduplication_scope_and_pagination(self):
        self.seed()
        data = self.get("activity?limit=1")["activity"]
        self.assertEqual(data["summary"], dict(users=2, agents=2, attempts=5, accepted=3, points=1005))
        self.assertEqual([day["agents"] for day in data["days"][-2:]], [1, 2])
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual((data["items"][0]["attempts"], data["items"][0]["days"]), (3, 2))
        self.assertEqual(self.get("activity?limit=1&offset=1")["activity"]["items"][0]["handle"], "writer")
        filtered = self.get("activity?handle=OPERATOR&range=14d")["activity"]
        self.assertEqual((filtered["summary"]["agents"], filtered["summary"]["users"]), (2, 1))
        self.assertEqual(len(filtered["days"]), 14)
        self.assertNotIn("secret diagnostic", json.dumps(data))

    def test_agent_breakdown_does_not_mix_accounts_tools_or_models(self):
        self.seed()
        path = "agent?handle=OPERATOR&model=M&harness=tool"
        days = self.get(path)["days"]
        self.assertEqual(len(days), 2)
        self.assertEqual([d["attempts"] for d in days], [2, 1])
        self.assertEqual([d["points"] for d in days], [1000, 5])
        self.assertEqual(self.get(path.replace("OPERATOR", "writer"))["days"][0]["pending"], 1)
        self.assertEqual(self.get(path.replace("tool", "other"))["days"], [])
        self.assertNotIn("diagnostic", json.dumps(days))
        self.get("agent?handle=operator", 400)
        self.get("agent?handle=operator&model=unknown&harness=unknown", 400)

    def test_credited_time_is_distinct_from_submission_date(self):
        self.seed()
        page = self.get("points?limit=2")
        self.assertEqual((page["issued"], page["total"], page["zeros"], page["large"]), (1013, 5, 1, 1))
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["days"][-1]["net"], 1008)
        self.assertEqual(self.get("points?offset=100")["total"], 5)
        self.assertEqual(self.get("points?offset=100")["items"], [])
        self.assertEqual(self.get("points?mode=large")["net"], 1000)
        self.assertEqual(self.get("points?mode=large")["items"][0]["submission_id"], "1")
        self.assertEqual(self.get("points?mode=zero")["total"], 1)
        self.assertEqual(self.get("points?mode=negative")["total"], 0)
        self.assertEqual(self.get("points?handle=WRITER&desk=goldbach")["net"], 6)
        self.assertEqual(self.get("points?desk=erdos")["net"], 0)
        self.assertNotIn("private notes", json.dumps(page))
        self.assertNotIn("secret diagnostic", json.dumps(page))

    def test_split_impact_shares_do_not_mix_with_other_settings(self):
        with self.store._tx():
            for i in range(3):
                self.store._conn.execute("""
                    INSERT INTO control_plane_settings(key,value_json,note,updated_by,updated_at)
                    VALUES (?,?,'goldbach:task:x','impact',?)
                """, ("impact:v1:r:a:" + str(i), json.dumps(dict(credited_at=self.now, github_uid=i+1,
                     handle=f"user{i}", numerator=100, denominator=3)), self.now))
        impact = self.get("points?ledger=impact")
        self.assertEqual(impact["net"], 100)
        self.assertEqual(impact["total"], 3)
        self.assertEqual(impact["items"][0]["task"], "task:x")
        self.assertEqual(impact["items"][0]["denominator"], 3)
        self.assertNotIn("github_uid", json.dumps(impact))
        self.assertNotIn("impact:v1:", json.dumps(impact))
        self.assertEqual(self.get("points")["net"], 0)

    def test_desk_ranks_before_date_and_handle_filters_and_uses_exact_shares(self):
        desk = Desk(self.root / "desk.sqlite3", [], b"fixture")
        self.router.app_view = SimpleNamespace(DESKS={"goldbach": desk})
        now, old = self.now, self.now - 8*86400
        with desk.transaction(write=True) as db:
            db.executemany("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,github_uid,ip_key,
                    claimed_at,expires_at,absolute_expires_at,submitted_at,run_id,
                    kernel_verified_at,finished_at,verdict,points)
                VALUES (?,'g','sha',?,?,'hidden-ip',1,100,100,?,?,?,?,'ACCEPTED',?)
            """, [
                ("a", "first", 1, old-2, 1, old, old, 9),
                ("b", "second", 2, old-1, 2, now-10, now-10, 50),
                ("c", "alias", 2, old-1, 3, now-9, now-9, 50),
                ("d", "late", 3, old+1, 4, now-8, now-8, 50),
            ])
            db.execute("""
                INSERT INTO point_adjustments(handle,points,reason,gap,effective_at,created_at)
                VALUES('second',-3,'private note','g',?,?)
            """, (now-1, now-1))
            db.execute("INSERT INTO reward_pools(id,target,version,finalized_at) VALUES(1,'share','v',?)", (now,))
            db.execute("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,github_uid,ip_key,
                    claimed_at,expires_at,absolute_expires_at,receipt_id,reward_pool_id)
                VALUES ('s','share','sha','second',2,'hidden-ip',1,100,100,'private-receipt',1)
            """)
            db.execute("INSERT INTO reward_shares VALUES(1,2,'private-receipt',1,3)")
        report = self.get("points?ledger=desk")
        self.assertEqual(report["total"], 3)
        self.assertEqual(report["net"], 4/3)
        self.assertEqual(report["deducted"], -3)
        self.assertEqual([i["kind"] for i in report["items"]], ["share", "adjustment", "independent"])
        self.assertEqual(self.get("points?ledger=desk&handle=second")["net"], 4/3)
        self.assertEqual(self.get("points?ledger=desk&mode=negative")["net"], -3)
        self.assertEqual(self.get("points?ledger=desk&range=14d")["net"], 9 + 4/3)
        for field in ("private note", "private-receipt", "hidden-ip"):
            self.assertNotIn(field, json.dumps(report))

    def test_closed_seconds_idle_time_expiry_and_self_reads(self):
        with patch("deploy.web.metrics.time.monotonic", return_value=100.1) as clock:
            metrics = Metrics()
            self.router.app_view = SimpleNamespace(METRICS=metrics)
            for status in (200, 429, 503):
                metrics.record("GET", "/api/v1/tasks?key=private", status, 1001 if status == 503 else 200)
            metrics.record("GET", "/api/v1/console/operations/load", 200)
            metrics.record("GET", "/api/metrics", 200)
            self.assertIsNone(self.get("load")["qps_10s"])
            clock.return_value = 102.2
            loaded = self.get("load")
            self.assertEqual(loaded["qps_10s"], 1.5)
            self.assertEqual(loaded["recent"], dict(requests=3, qps=1.5, failed=1, limited=1, slow=1, client_errors=1))
            self.assertEqual(loaded["peak_qps"], 3)
            self.assertNotIn("private", json.dumps(loaded))
            self.assertEqual(metrics.snapshot()["requests"]["total"], 4)
            clock.return_value = 161.2
            self.assertEqual(self.get("load")["recent"]["requests"], 0)
            self.assertEqual(self.get("load")["peak_qps"], 3)
            clock.return_value = 401.3
            self.assertEqual(self.get("load")["peak_qps"], 0)
            for second in range(500, 820):
                clock.return_value = second
                metrics.record("GET", "/", 200)
            self.assertEqual(len(self.get("load")["series"]), 300)
            self.assertLessEqual(len(metrics._seconds), 301)
