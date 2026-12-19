"""Two actual SQLite files, synthetic rows only. No service, production or fixture credentials."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web.desk.three_db_lifecycle import (
    ACTIVITY, CORE, KIND, Lifecycle, LifecycleError, initialize_working_copy,
)
from ops.sqlite_3db import convert, schema

ROOT = Path(__file__).resolve().parents[1]
G = ("goldbach", "g")
H = ("erdos", "h")
CLOSE = dict(event_id="e1", expected_rev=1, now=3601)
REOPEN = dict(event_id="e2", expected_rev=2, now=3602)
CUT = "L-goldbach-cut-" + hashlib.sha256(b"goldbach\nchild").hexdigest()[:24]
CUT_SHA = hashlib.sha256(b"child").hexdigest()


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db


def _build_raw(root):
    with database(root / CORE) as db:
        schema.create_empty(db, "platform")
        schema.create_empty(db, "actor-moderation")
        db.executescript(Path(convert.__file__).with_name("desks.sql").read_text(encoding="utf-8"))
        db.executescript(convert.OUTBOX.format(name="core_outbox"))
        for desk, gap in (G, H):
            db.execute("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES(?,'','',0)", (desk,))
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                         opened_at,created_at,updated_at) VALUES(?,?,?,?,?,?,0,0,0)""",
                       (gap, desk, gap, gap, gap, "sha-" + gap))
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,?,0)", (desk, gap))
        db.execute("INSERT INTO goldbach_task_openings VALUES('goldbach',?,0)", (CUT,))
        db.execute("INSERT INTO desk_reductions VALUES('goldbach',11,'g','m','live',NULL)")
        db.execute("INSERT INTO cut_premises VALUES('goldbach',11,1,?)", (CUT,))
        db.execute("INSERT INTO cut_tasks VALUES('goldbach',?,?)",
                   (CUT, json.dumps(dict(id=CUT, statement="child"))))
        db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                      handle,ip_key,claimed_at,expires_at,absolute_expires_at)
                      VALUES('goldbach',20,'old','g','sha-g','a','ip',0,8000,8000),
                            ('erdos',20,'old','g','sha-g','a','ip',0,8000,8000)""")
    with database(root / ACTIVITY) as db:
        schema.create_empty(db, "task-display")
        db.executescript(convert.RECEIPTS + convert.OUTBOX.format(name="activity_outbox"))
        db.execute("""INSERT INTO task_display_leases(lease_id,github_uid,desk,gap,statement_sha256,
                      created_at,renewed_at,expires_at,handle)
                      VALUES(10,1,'goldbach','g','sha-g',0,3540,3720,'a'),
                            (11,2,'goldbach','g','sha-g',0,3540,3720,'b'),
                            (12,3,'erdos','g','sha-g',0,3540,3720,'c')""")
        db.execute("""INSERT INTO display_heartbeat_credits(desk,lease_id,hour_index,github_uid,
                      handle,gap,points,credited_at) VALUES('goldbach',5,1,1,'a','old',1,0)""")


_raw_init = Lock()


@cache
def _raw_images():
    # Stop before bootstrap so each test creates its own workspace identity,
    # WAL files, lifecycle guards and migration history.
    with TemporaryDirectory() as folder:
        root = Path(folder)
        _build_raw(root)
        return tuple((name, (root / name).read_bytes()) for name in (CORE, ACTIVITY))


def raw_copy(root):
    with _raw_init:
        images = _raw_images()
    for name, image in images:
        with (root / name).open("xb") as output:
            output.write(image)


def bootstrap(root):
    result = initialize_working_copy(root, confirm_working_copy=True)
    for name in (CORE, ACTIVITY):
        with database(root / name) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    return result


def claim(db, rev=1, seq=21, desk="goldbach", gap="g", sha="sha-g"):
    db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                 handle,ip_key,claimed_at,expires_at,absolute_expires_at,task_rev)
                 VALUES(?,?,?,?,?,'a','ip',0,8000,8000,?)""", (desk, seq, str(seq), gap, sha, rev))


def renew(svc, now=3600):
    return svc.display("renew", uid=1, handle="a", desk="goldbach", lease_id=10, now=now)


def register(svc, desk="goldbach", gap="g", uid=1, now=3603, **kwargs):
    return svc.display("register", uid=uid, handle="a", desk=desk, gap=gap, now=now, **kwargs)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "work"
        self.root.mkdir()
        raw_copy(self.root)

    def start(self):
        self.summary = bootstrap(self.root)
        return Lifecycle(self.root)

    def test_raw_copies_bootstrap_independently(self):
        peer = self.root.parent / "other"
        peer.mkdir()
        raw_copy(peer)
        for name in (CORE, ACTIVITY):
            self.assertFalse((self.root / name).samefile(peer / name))
            self.assertEqual((self.root / name).read_bytes(), (peer / name).read_bytes())
        first = bootstrap(self.root)
        second = bootstrap(peer)
        self.assertNotEqual(first["workspace_id"], second["workspace_id"])

    def test_explicit_initialization_and_pair_identity(self):
        with self.assertRaises(LifecycleError):
            initialize_working_copy(self.root)
        with self.assertRaises(LifecycleError):
            Lifecycle(self.root)
        marker = self.root / "report.json"
        marker.touch()
        with self.assertRaises(LifecycleError):
            bootstrap(self.root)
        marker.unlink()
        alias = self.root / "linked"
        os.link(self.root / CORE, alias)
        with self.assertRaises(LifecycleError):
            bootstrap(self.root)
        alias.unlink()
        alternate = self.root.parent / "other"
        shutil.copytree(self.root, alternate)
        svc = self.start()
        with self.assertRaises(LifecycleError):
            bootstrap(self.root)
        bootstrap(alternate)
        shutil.copyfile(alternate / ACTIVITY, self.root / ACTIVITY)
        with self.assertRaises(LifecycleError):
            Lifecycle(self.root)
        with self.assertRaises(LifecycleError):
            register(svc)

    def test_backfill_history_and_unmapped_rows_are_preserved(self):
        svc = self.start()
        self.assertEqual((self.summary["mapped_leases"], self.summary["unmapped_leases"],
                          self.summary["mapped_formal_leases"]), (2, 1, 1))
        self.assertIn(dict(desk="erdos", gap="g", reason="unmapped_formal_lease"),
                      self.summary["unmapped_tasks"])
        self.assertEqual(register(svc, "erdos", "g", 3)[0], 404)
        self.assertEqual(register(svc, *H, uid=3)[0], 409)
        self.assertEqual(svc.display("renew", uid=3, handle="c", desk="erdos",
                                     lease_id=12, now=3600)[0], 409)
        self.assertEqual(svc.display_counts("goldbach", 3600), {("g", "sha-g"): 2})
        self.assertEqual(svc.display_counts("erdos", 3600), {})
        self.assertEqual(renew(svc)[1]["heartbeat_bonus_points"], 2)
        self.assertEqual(svc.close(*G, **CLOSE)["removed"], 2)
        with database(svc.activity_path) as db:
            self.assertEqual(db.execute("SELECT lease_id,task_rev FROM task_display_leases").fetchall(),
                             [(12, None)])
            self.assertEqual(db.execute("SELECT lease_id FROM display_heartbeat_credits ORDER BY id").fetchall(),
                             [(5,), (10,)])
        with database(svc.core_path) as db:
            self.assertEqual(db.execute("SELECT desk,task_rev,released_at FROM goldbach_leases ORDER BY desk")
                             .fetchall(), [("erdos", None, None), ("goldbach", 1, 3601)])

    def test_proof_does_not_rewrite_snapshot_display_counts_or_allow_renewal(self):
        with database(self.root / CORE) as db:
            db.execute("UPDATE tasks SET status='proved' WHERE id='g'")
        svc = self.start()
        self.assertEqual(svc.display_counts("goldbach", 3600), {("g", "sha-g"): 2})
        self.assertNotEqual(renew(svc)[0], 200)
        self.assertEqual(svc.display_counts("goldbach", 5000), {})
        with database(svc.activity_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM display_heartbeat_credits").fetchone()[0], 1)

    def test_cross_desk_switch_replay_and_expiry(self):
        svc = self.start()
        self.assertEqual(register(svc, *H)[0], 409)
        args = dict(uid=1, handle="a", desk="erdos", gap="h", lease_id=10, now=3600)
        status, result = svc.display("switch", **args)
        self.assertEqual(status, 200)
        self.assertGreater(result["lease_id"], 12)
        self.assertEqual(svc.display("switch", **args)[0], 409)
        self.assertEqual(renew(svc)[0], 410)
        self.assertEqual(svc.display_counts("erdos", 3779), {("h", "sha-h"): 1})
        self.assertEqual(svc.display_counts("erdos", 3780), {})
        self.assertEqual(register(svc, now=3780)[0], 200)
        self.assertEqual(svc.display("renew", uid=1, handle="a", desk="erdos",
                                     lease_id=result["lease_id"], now=3780)[0], 410)

    def test_two_workers_hour_credit_once_and_cutoff(self):
        svc = self.start()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(renew, (svc, Lifecycle(self.root))))
        self.assertEqual(sorted(body["credited_now"] for status, body in results if status == 200), [0, 1])
        with database(svc.core_path) as db:
            db.execute("""INSERT INTO reward_pools(desk,id,target,version,opened_at,closes_at)
                          VALUES('goldbach',1,'g','sha-g',0,3600)""")
        response = svc.display("renew", uid=2, handle="b", desk="goldbach", lease_id=11, now=3600)
        self.assertEqual((response[0], response[1]["gap_status"]), (409, "reward_window_closed"))
        with database(svc.activity_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM display_heartbeat_credits").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT renewed_at FROM task_display_leases WHERE lease_id=11").fetchone()[0], 3540)

    def test_stale_heartbeat_after_reopen_and_delayed_close_replay(self):
        svc = self.start()
        ticket = svc.ticket(*G)
        newer = []

        def after_read(point):
            if point == "display.after_read":
                svc.close(*G, **CLOSE)
                svc.reopen(*G, **REOPEN)
                newer.append(register(svc)[1]["lease_id"])

        self.assertEqual(renew(Lifecycle(self.root, checkpoint=after_read))[0], 409)
        self.assertEqual(register(svc, ticket=ticket)[0], 409)
        self.assertEqual(svc.process("e1")["task_rev"], 2)
        self.assertEqual(svc.close(*G, **CLOSE)["removed"], 2)
        self.assertEqual(svc.ticket(*G)["task_rev"], 3)
        with self.assertRaises(LifecycleError):
            svc.close(*G, **CLOSE, reason="different")
        with self.assertRaises(LifecycleError):
            svc.close(*G, event_id="stale", expected_rev=1)
        with database(svc.activity_path) as db:
            self.assertEqual(db.execute("SELECT lease_id,task_rev FROM task_display_leases WHERE github_uid=1")
                             .fetchone(), (newer[0], 3))
            self.assertEqual(db.execute("SELECT count(*) FROM display_heartbeat_credits").fetchone()[0], 1)

    def test_claim_and_submission_fences_keep_judgement_callbacks(self):
        svc = self.start()
        with database(svc.core_path) as db:
            for args in (dict(rev=None), dict(rev=2), dict(sha="other"), dict(desk="erdos")):
                with self.assertRaises(sqlite3.IntegrityError):
                    claim(db, **args)
            claim(db)
            db.execute("UPDATE goldbach_leases SET pr=0,head='x',submitted_at=3599,direct_submission=1 WHERE lease_seq=21")
        svc.begin_close(*G, **CLOSE)
        self.assertEqual(register(svc)[0], 409)
        self.assertEqual(renew(svc)[0], 409)
        with database(svc.core_path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                claim(db, rev=2, seq=22)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("""UPDATE goldbach_leases SET pr=0,head='y',submitted_at=3600,direct_submission=1
                              WHERE desk='goldbach' AND lease_seq=20""")
        svc.process("e1")
        with database(svc.core_path) as db:
            db.execute("UPDATE goldbach_leases SET run_id=1,finished_at=3602,verdict='ACCEPTED' WHERE lease_seq=21")
            self.assertEqual(db.execute("SELECT released_at,verdict FROM goldbach_leases WHERE lease_seq=21")
                             .fetchone(), (None, "ACCEPTED"))
            with self.assertRaises(sqlite3.IntegrityError):
                claim(db, seq=22, rev=2)
        svc.reopen(*G, **REOPEN)
        with database(svc.core_path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                claim(db, seq=22)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE goldbach_leases SET task_rev=3 WHERE lease_seq=20")
            claim(db, seq=22, rev=3)

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_live_cut_then_retired_and_missing_opening(self):
        with database(self.root / CORE) as db:
            db.execute("DELETE FROM goldbach_task_openings WHERE desk='erdos'")
        svc = self.start()
        self.assertEqual(self.summary["legacy_cut_bindings"], 1)
        self.assertEqual(svc.ticket("goldbach", CUT)["source"], "cut")
        self.assertEqual(register(svc, gap=CUT, uid=4)[0], 200)
        self.assertEqual(register(svc, *H, uid=5)[0], 409)
        with database(svc.core_path) as db:
            claim(db, gap=CUT, sha=CUT_SHA)
            with self.assertRaises(sqlite3.IntegrityError):
                claim(db, desk="erdos", gap="h", sha="sha-h")
            db.execute("UPDATE desk_reductions SET state='retired'")
            with self.assertRaises(sqlite3.IntegrityError):
                claim(db, seq=22, gap=CUT, sha=CUT_SHA)
        self.assertEqual(register(svc, gap=CUT, uid=5)[0], 409)
        self.assertEqual(svc.close("goldbach", CUT, **CLOSE)["removed"], 1)

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_heal_rebinds_legacy_cut_with_complete_evidence(self):
        # A legacy cut whose lifecycle row was lost (working-copy staleness or
        # a pre-lifecycle commit) keeps its catalog evidence: claim-time heal
        # re-binds it with freshly re-derived positive evidence, and the formal
        # lease guard then passes again.
        svc = self.start()
        self.assertEqual(self.summary["legacy_cut_bindings"], 1)
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        with database(svc.core_path) as db:
            db.execute("DELETE FROM lifecycle_cut_tasks")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        with desk.transaction(write=True) as conn:
            self.assertNotIn(CUT, conn.open_tasks())
            self.assertTrue(desk._heal_legacy_cut_binding(conn, CUT))
            self.assertEqual(conn.open_tasks(CUT), {CUT: CUT_SHA})
        with database(svc.core_path) as db:
            claim(db, gap=CUT, sha=CUT_SHA)

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_heal_never_resurrects_a_closed_cut(self):
        svc = self.start()
        self.assertEqual(svc.close("goldbach", CUT, **CLOSE)["status"], "closed")
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        with desk.transaction(write=True) as conn:
            self.assertFalse(desk._heal_legacy_cut_binding(conn, CUT))
            self.assertEqual(
                desk._task_closed_detail(conn, CUT, conn.open_tasks(CUT)), "closed")

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_closed_cut_claim_and_prepare_return_409_closed(self):
        # Review #315: from the real entry points, a closed cut must yield an
        # actionable 409 on both claim and prepare-task, keep the closed row,
        # and not mint a new lease.
        svc = self.start()
        self.assertEqual(svc.close("goldbach", CUT, **CLOSE)["status"], "closed")
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        code, body = desk.claim(dict(handle="alice", gap=CUT), "192.0.2.1", 3603)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["error"], "task_closed")
        self.assertEqual(body.get("task_closed_detail"), "closed")
        with desk.transaction() as conn:
            st, res = desk.direct_task(conn, {"gap": CUT, "kind": "cut"})
        self.assertEqual(st, 409, res)
        self.assertEqual(res["error"], "task_closed")
        self.assertEqual(res.get("task_closed_detail"), "closed")
        with database(svc.core_path) as db:
            rows = db.execute(
                "SELECT status FROM lifecycle_cut_tasks WHERE desk='goldbach' AND id=?",
                (CUT,),
            ).fetchall()
            leases = db.execute(
                "SELECT COUNT(*) FROM goldbach_leases WHERE gap=?", (CUT,)
            ).fetchone()[0]
        self.assertEqual([r[0] for r in rows], ["closed"])
        self.assertEqual(leases, 0)

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_valid_missing_cut_heals_once_via_claim(self):
        # Review #315: drive the heal through the real claim entry point (not
        # the internal helper) so a future deletion of the claim-time heal call
        # fails this test. prepare-task stays read-only; after the heal there is
        # exactly one open binding matching the statement digest.
        svc = self.start()
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        with database(svc.core_path) as db:
            db.execute("DELETE FROM lifecycle_cut_tasks")
        with database(svc.core_path) as db:
            db.execute(
                "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id)"
                " VALUES('goldbach', 'goldbach_leases', 0)")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        with desk.transaction() as conn:
            st, res = desk.direct_task(conn, {"gap": CUT, "kind": "cut"})
        with database(svc.core_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM lifecycle_cut_tasks WHERE desk='goldbach' AND id=?",
                    (CUT,),
                ).fetchone()[0],
                0,
                "prepare-task must not write a binding",
            )
        code, body = desk.claim(dict(handle="alice", gap=CUT), "192.0.2.1", 3603)
        with database(svc.core_path) as db:
            rows = db.execute(
                "SELECT status, statement_sha256 FROM lifecycle_cut_tasks"
                " WHERE desk='goldbach' AND id=?",
                (CUT,),
            ).fetchall()
        self.assertEqual(len(rows), 1, "claim must heal exactly one binding")
        self.assertEqual(rows[0][1], CUT_SHA)

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_inactive_parent_edge_claim_returns_cut_inactive_no_binding(self):
        # Review #315: with the only parent edge deactivated, claim must return
        # 409 cut_inactive and leave zero bindings (the heal guard's other
        # direction), so an inactive cut never resurrects.
        svc = self.start()
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        with database(svc.core_path) as db:
            db.execute("DELETE FROM lifecycle_cut_tasks")
            db.execute("DELETE FROM cut_premises WHERE child=?", (CUT,))
        with database(svc.core_path) as db:
            db.execute(
                "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id)"
                " VALUES('goldbach', 'goldbach_leases', 0)")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        code, body = desk.claim(dict(handle="alice", gap=CUT), "192.0.2.1", 3603)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["error"], "cut_inactive")
        with database(svc.core_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM lifecycle_cut_tasks WHERE desk='goldbach' AND id=?",
                    (CUT,),
                ).fetchone()[0],
                0,
                "inactive cut must not gain a binding",
            )


    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_heal_refuses_missing_opening_and_reports_detail(self):
        with database(self.root / CORE) as db:
            db.execute("DELETE FROM goldbach_task_openings WHERE desk='goldbach' AND gap=?", (CUT,))
        self.summary = bootstrap(self.root)
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        self.assertEqual(self.summary["legacy_cut_bindings"], 0)
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        with desk.transaction(write=True) as conn:
            self.assertFalse(desk._heal_legacy_cut_binding(conn, CUT))
            self.assertEqual(
                desk._task_closed_detail(conn, CUT, conn.open_tasks(CUT)), "missing_opening")

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_heal_refuses_statement_drift_and_reports_detail(self):
        # The descriptor moved after binding: the old lifecycle row stays
        # authoritative, heal must not re-derive a new identity, and the 409
        # detail must say so.
        svc = self.start()
        with database(svc.core_path) as db:
            db.execute("UPDATE cut_tasks SET descriptor=? WHERE id=?",
                       (json.dumps(dict(id=CUT, statement="child-renamed")), CUT))
        (self.root / "workspace.json").write_text(json.dumps(self.summary), encoding="utf-8")
        desk = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"test")
        with desk.transaction(write=True) as conn:
            bound = conn.open_tasks(CUT)
            self.assertEqual(bound, {CUT: CUT_SHA})
            self.assertFalse(desk._heal_legacy_cut_binding(conn, CUT))
            self.assertEqual(desk._task_closed_detail(conn, CUT, bound), "statement_drift")

    def test_pool_number_alone_never_holds_an_unsubmitted_formal_lease(self):
        svc = self.start()
        with database(svc.core_path) as db:
            db.execute("INSERT INTO reward_pools(desk,id,target,version) VALUES('goldbach',1,'g','sha-g')")
            for seq in range(21, 26):
                claim(db, seq=seq)
            db.execute("UPDATE goldbach_leases SET reward_pool_id=1 WHERE desk='goldbach'")
            db.execute("UPDATE goldbach_leases SET receipt_id='r' WHERE lease_seq=21")
            db.execute("UPDATE goldbach_leases SET received_at=2 WHERE lease_seq=22")
            db.execute("UPDATE goldbach_leases SET points=2 WHERE lease_seq=23")
            db.execute("UPDATE goldbach_leases SET checking_at=1 WHERE lease_seq=24")
            db.execute("UPDATE goldbach_leases SET run_id=9 WHERE lease_seq=25")
        svc.close(*G, **CLOSE)
        with database(svc.core_path) as db:
            self.assertEqual(db.execute("""SELECT lease_seq,reward_pool_id FROM goldbach_leases
                                            WHERE released_at IS NOT NULL""").fetchall(), [(20, 1)])
            self.assertEqual(db.execute("SELECT count(*) FROM reward_pools").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM goldbach_leases WHERE reward_pool_id=1")
                             .fetchone()[0], 6)

    def test_conflicting_receipt_blocks_acknowledgement(self):
        svc = self.start()
        svc.begin_close(*G, **CLOSE)
        with database(svc.activity_path) as db:
            db.execute("INSERT INTO op_receipts VALUES(?,?,'bad','{}',0)", (KIND + ":e1", KIND))
        with self.assertRaises(LifecycleError):
            svc.recover()
        self.assertEqual(svc.ticket(*G)["status"], "closing")
        self.assertEqual(svc.display_counts("goldbach", 3600), {("g", "sha-g"): 2})

    @unittest.skipIf(sys.version_info < (3, 10), "dev reductions requires Python 3.10+")
    def test_display_mixin_authenticates_and_uses_paired_copy(self):
        from deploy.web.desk.display import DisplayMixin
        from deploy.web.desk.protocol import contributor_pass
        desk = DisplayMixin()
        desk.secret, desk.slug = b"test", "goldbach"
        desk.three_db_lifecycle = self.start()
        desk.external_pending_fn = lambda: {"g": 2}
        self.assertEqual(desk.display_lease("register", {"gap": "g"}, "bad", 3600)[0], 401)
        auth = contributor_pass(desk.secret, 7, "User", 4000)
        status, result = desk.display_lease("register", {"gap": "g"}, auth, 3600)
        self.assertEqual((status, result["pending_verifications"], result["expires_at"]), (200, 2, 3780))
        self.assertEqual(desk.heartbeat_ranking_totals(3600)["a"]["points"], 1)
        with database(desk.three_db_lifecycle.core_path) as db:
            db.execute("INSERT INTO actor_bans VALUES('uid:7',7,'user','test',0,NULL)")
        self.assertEqual(desk.display_lease("register", {"gap": "g"}, auth, 3600)[0], 403)

    def test_wal_file_unlink_race_and_sidecar_link_rejection(self):
        svc = self.start()
        sidecar = svc.core_path.parent / (CORE + "-wal")
        original = Path.lstat
        calls = []

        def disappearing(path):
            if path == sidecar:
                calls.append(path)
                if len(calls) == 1:
                    values = list(original(self.root / CORE))
                    values[3] = 0  # regular file, already unlinked
                    return os.stat_result(values)
                raise FileNotFoundError
            return original(path)

        with patch.object(Path, "lstat", disappearing):
            self.assertEqual(svc.ticket(*G)["task_rev"], 1)
        self.assertGreaterEqual(len(calls), 2)
        sidecar = svc.core_path.parent / (CORE + "-journal")
        sidecar.symlink_to(self.root / ACTIVITY)
        with self.assertRaises(LifecycleError):
            svc.ticket(*G)
        sidecar.unlink()
        dummy = self.root / "dummy"
        dummy.touch()
        os.link(dummy, sidecar)
        with self.assertRaises(LifecycleError):
            svc.ticket(*G)
        sidecar.unlink()

    def test_opening_blocks_both_kinds_of_lease_until_recovery(self):
        svc = self.start()
        svc.close(*G, **CLOSE)

        def interrupt(point):
            if point == "activity.after_commit":
                raise RuntimeError("ack lost")

        with self.assertRaises(RuntimeError):
            Lifecycle(self.root, checkpoint=interrupt).reopen(*G, **REOPEN)
        self.assertEqual(svc.ticket(*G)["status"], "opening")
        self.assertEqual(register(svc)[0], 409)
        with database(svc.core_path) as db, self.assertRaises(sqlite3.IntegrityError):
            claim(db, rev=3)
        self.assertEqual(svc.recover()[0]["status"], "open")
        self.assertEqual(svc.reopen(*G, **REOPEN)["task_rev"], 3)
        self.assertEqual(register(svc)[0], 200)

    def test_delayed_renewal_rechecks_reward_and_lease_deadlines(self):
        svc = self.start()
        with database(svc.core_path) as db:
            db.execute("""INSERT INTO reward_pools(desk,id,target,version,opened_at,closes_at)
                          VALUES('goldbach',1,'g','sha-g',0,3600)""")
        with patch("deploy.web.desk.three_db_lifecycle.time.time", side_effect=(3599, 3599, 3600)):
            self.assertEqual(renew(svc, None)[1]["gap_status"], "reward_window_closed")
        with database(svc.core_path) as db:
            db.execute("DELETE FROM reward_pools")
        with patch("deploy.web.desk.three_db_lifecycle.time.time", side_effect=(3719, 3719, 3720)):
            self.assertEqual(renew(svc, None)[0], 410)
        with database(svc.activity_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM display_heartbeat_credits").fetchone()[0], 1)

    def test_lost_display_ack_or_aborted_credit_is_safe_to_retry(self):
        svc = self.start()
        for outcome, expected in (("before_commit", 1), ("after_commit", 2)):
            def interrupt(point):
                if point == "display." + outcome:
                    raise RuntimeError("interrupt")

            with self.assertRaises(RuntimeError):
                renew(Lifecycle(self.root, checkpoint=interrupt))
            with database(svc.activity_path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM display_heartbeat_credits").fetchone()[0], expected)
        self.assertEqual(renew(svc)[1]["credited_now"], 0)

    def test_actual_process_loss_around_every_commit(self):
        self.start()
        child = """
import os, sys
from deploy.web.desk.three_db_lifecycle import Lifecycle
def crash(point):
    if point == sys.argv[2]:
        os._exit(77)
svc = Lifecycle(sys.argv[1], checkpoint=crash)
svc.close('goldbach', 'g', event_id='e1', expected_rev=1, now=3601)
"""
        for phase in ("intent", "activity", "final"):
            for boundary in ("before_commit", "after_commit"):
                point = phase + "." + boundary
                with self.subTest(point=point):
                    work = self.root.parent / point
                    shutil.copytree(self.root, work)
                    result = subprocess.run([sys.executable, "-B", "-c", child, str(work), point],
                                            cwd=ROOT, timeout=20, check=False)
                    self.assertEqual(result.returncode, 77)
                    svc = Lifecycle(work)
                    expected = {"intent.before_commit": "open", "final.after_commit": "closed"}
                    self.assertEqual(svc.ticket(*G)["status"], expected.get(point, "closing"))
                    if point == "intent.before_commit":
                        self.assertEqual(svc.recover(), [])
                        svc.begin_close(*G, **CLOSE)
                    svc.recover(now=3602)
                    self.assertEqual(svc.recover(), [])
                    self.assertEqual(svc.close(*G, **CLOSE)["removed"], 2)
                    self.assertEqual(svc.ticket(*G)["status"], "closed")
                    self.assertNotEqual(renew(svc)[0], 200)
                    for path in (svc.core_path, svc.activity_path):
                        with database(path) as db:
                            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
