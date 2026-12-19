"""Exercise production desk methods against disposable legacy and merged ledgers."""
from contextlib import closing, contextmanager, nullcontext
from fractions import Fraction
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk import auth_recover, models, rewards, scoring, verdicts
from ops.sqlite_3db import schema


class Desk(auth_recover.AuthRecoverMixin, rewards.RewardsMixin, scoring.ScoringMixin, verdicts.VerdictsMixin):
    _DESK_MOD = models
    secret = b"synthetic-test-only"

    def __init__(self, path, slug, merged):
        self.path, self.slug, self.merged = path, slug, merged

    @contextmanager
    def transaction(self, write=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if self.merged:
                from deploy.web.desk.three_db import scoped_connection
                conn = scoped_connection(db, self.slug, write=write)
            else:
                conn = db
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def network_key(self, client_ip):
        return "local-test"

    def heartbeat_ranking_totals(self, now):
        return {}


class BusinessContract:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.sqlite3"
        self.desk = Desk(self.path, "goldbach", self.merged)
        with closing(sqlite3.connect(self.path)) as db:
            if self.merged:
                db.executescript("""
                    CREATE TABLE desks(slug TEXT PRIMARY KEY);
                    INSERT INTO desks VALUES ('goldbach'),('erdos');
                """)
                db.executescript(Path(schema.__file__).with_name("desks.sql").read_text(encoding="utf-8"))
                db.executescript("""
                    INSERT INTO desk_sequences SELECT slug, 'goldbach_leases', 0 FROM desks;
                    INSERT INTO desk_sequences SELECT slug, 'reward_pools', 0 FROM desks;
                """)
            else:
                schema.create_empty(db, "verdicts", include_recovery=True)

    def raw(self, script):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(script)

    def pool(self, desk, points):
        with desk.transaction(write=True) as db:
            db.execute("""INSERT INTO reward_pools(target,version,opener,points,opened_at,closes_at)
                          VALUES ('g','v','r4',?,0,3600)""", (points,))
            for i, uid in enumerate((1, 2, 3, 1, 4), 1):
                db.execute("""
                    INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                        claimed_at,expires_at,absolute_expires_at,github_uid,receipt_id,received_at,
                        reward_pool_id,verdict)
                    VALUES (?,'g','sha',?,'ip',0,3600,7200,?,?,?,1,'ACCEPTED')
                """, (f"t{i}", f"user{uid}", uid, f"r{i}", i if i < 5 else 3600))

    def test_exact_reward_shares_and_replay(self):
        desks = [(self.desk, 7)]
        if self.merged:
            desks.append((Desk(self.path, "erdos", True), 11))
        for desk, points in desks:
            self.pool(desk, points)
        for desk, points in desks:
            self.assertEqual(desk.finalize_rewards(3600, 3600), 1)
            self.assertEqual(desk.finalize_rewards(3600, 3601), 0)
            with desk.transaction() as db:
                rows = db.execute("""SELECT receipt_id,numerator,denominator FROM posted_reward_shares
                                     ORDER BY github_uid""").fetchall()
                self.assertEqual([tuple(r) for r in rows], [(f"r{i}", points, 3) for i in (1, 2, 3)])
                self.assertEqual(sum(Fraction(r[1], r[2]) for r in rows), points)

    def test_missing_opener_does_not_pay_other_winners(self):
        self.pool(self.desk, 7)
        with self.desk.transaction(write=True) as db:
            db.execute("UPDATE goldbach_leases SET verdict='REJECTED' WHERE receipt_id='r4'")
        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.desk.finalize_rewards(3600, 3600), 0)
        with self.desk.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reward_shares").fetchone()[0], 0)
            self.assertEqual(tuple(db.execute("SELECT finalized_at,settlement_retry_at FROM reward_pools")
                                   .fetchone()), (None, 7200))

    def test_bad_postings_roll_back_and_retry(self):
        self.pool(self.desk, 7)
        # Simulate inconsistent materialization inside the same savepoint. All
        # cases satisfy the pool foreign key, including the dangling receipt.
        for i, mutation in enumerate((
            "UPDATE reward_shares SET submission='missing' WHERE github_uid=1",
            "UPDATE reward_shares SET github_uid=99 WHERE github_uid=1",
            "UPDATE goldbach_leases SET reward_pool_id=2 WHERE receipt_id='r1'",
            "UPDATE goldbach_leases SET verdict='REJECTED' WHERE receipt_id='r1'",
            "UPDATE reward_shares SET denominator=7 WHERE github_uid=1",
            "UPDATE reward_shares SET numerator=8 WHERE github_uid=1",
            "DELETE FROM reward_shares WHERE github_uid=1",
        ), 1):
            with self.subTest(mutation=mutation):
                self.raw(f"""CREATE TRIGGER corrupt AFTER INSERT ON reward_shares
                             WHEN NEW.github_uid=1 BEGIN {mutation}; END;""")
                with self.assertLogs(level="ERROR"):
                    self.assertEqual(self.desk.finalize_rewards(3600, 3600*i), 0)
                self.raw("DROP TRIGGER corrupt")
                with self.desk.transaction() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM reward_shares").fetchone()[0], 0)
                    self.assertIsNone(db.execute("SELECT finalized_at FROM reward_pools").fetchone()[0])
        self.assertEqual(self.desk.finalize_rewards(3600, 3600*(i+1)), 1)

    def test_recover_atomic_release_exact_conflict_and_replay(self):
        with self.desk.transaction(write=True) as db:
            db.execute("""INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                          claimed_at,expires_at,absolute_expires_at) VALUES ('t','g','s','alice','ip',1,1000,2000)""")
        body = dict(handle="alice", expires_at=610, gist="f"*32,
                    challenge=self.desk._recovery_challenge("alice", 610))
        other = Desk(self.path, "erdos", self.merged)
        with patch.object(auth_recover.github_identity, "verify_gist") as verify, \
                patch.object(auth_recover, "_RECOVER_FAILURES", []):
            self.assertEqual(other.recover(body, "local", 11)[0], 401)
            verify.assert_not_called()
            if self.merged:
                # Same hash in another desk cannot consume this desk's challenge.
                digest = self.desk._verify_recovery_challenge(body["challenge"], "alice", 610)
                with other.transaction(write=True) as db:
                    db.execute("""INSERT INTO consumed_recover_challenges(challenge_hash,expires_at,consumed_at)
                                  VALUES (?,610,10)""", (digest,))
            self.raw("""CREATE TRIGGER block_release BEFORE UPDATE OF released_at ON goldbach_leases
                        BEGIN SELECT RAISE(IGNORE); END;""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.desk.recover(body, "local", 11)
            self.raw("DROP TRIGGER block_release")
            with self.desk.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM consumed_recover_challenges").fetchone()[0], 0)
            self.assertEqual(self.desk.recover(body, "local", 12), (200, {"released": True, "count": 1, "gaps": ["g"]}))
            self.assertEqual(self.desk.recover(body, "local", 13), (409, {"error": "challenge_already_used"}))
            self.assertEqual(verify.call_count, 2)

    def test_only_duplicate_challenges_are_idempotent(self):
        body = dict(handle="alice", expires_at=610, gist="f"*32,
                    challenge=self.desk._recovery_challenge("alice", 610))
        self.raw("CREATE UNIQUE INDEX unrelated ON consumed_recover_challenges(consumed_at)")
        with self.desk.transaction(write=True) as db:
            db.execute("""INSERT INTO consumed_recover_challenges(challenge_hash,expires_at,consumed_at)
                          VALUES ('other',610,11)""")
        with patch.object(auth_recover.github_identity, "verify_gist"), \
                patch.object(auth_recover, "_RECOVER_FAILURES", []), self.assertRaises(sqlite3.IntegrityError):
            self.desk.recover(body, "local", 11)

    def test_recover_rechecks_after_external_verification(self):
        body = dict(handle="alice", expires_at=610, gist="f"*32,
                    challenge=self.desk._recovery_challenge("alice", 610))
        digest = self.desk._verify_recovery_challenge(body["challenge"], "alice", 610)

        def competing_recovery(*args, **kwargs):
            with self.desk.transaction(write=True) as db:
                db.execute("""INSERT INTO consumed_recover_challenges(challenge_hash,expires_at,consumed_at)
                              VALUES (?,610,10)""", (digest,))

        with patch.object(auth_recover.github_identity, "verify_gist", side_effect=competing_recovery), \
                patch.object(auth_recover, "_RECOVER_FAILURES", []):
            self.assertEqual(self.desk.recover(body, "local", 11), (409, {"error": "challenge_already_used"}))
        with self.desk.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT consumed_at FROM consumed_recover_challenges")], [10])

    def test_recent_activity_ties_keep_logical_order_at_limit(self):
        # Physical row order in the merged table deliberately opposes the lease cursor.
        key = "desk,lease_seq" if self.merged else "rowid"
        prefix = "'goldbach'," if self.merged else ""
        with closing(sqlite3.connect(self.path)) as db, db:
            for seq in (40, 10):
                db.execute(f"""INSERT INTO goldbach_leases({key},token_hash,gap,statement_sha256,
                               handle,ip_key,claimed_at,expires_at,absolute_expires_at,released_at,release_reason)
                               VALUES ({prefix}?,?,'g','s','alice','ip',1,500,500,100,?)""",
                           (seq, f"t{seq}", f"reason{seq}"))
            desk_column = "desk," if self.merged else ""
            db.executemany(f"""INSERT INTO goldbach_check_failures({desk_column}run_id,at,gap,handle,pr,head)
                                VALUES ({prefix}?,100,'g','alice',1,'head')""", [(i,) for i in range(33, 0, -1)])
        with patch.object(scoring, "time", SimpleNamespace(time=lambda: 100)):
            rows = self.desk.public_status()["activities"]
        self.assertEqual([r["reason"] for r in rows[:2]], ["reason10", "reason40"])
        self.assertEqual([r["run_id"] for r in rows[2:]], list(range(1, 29)))
        self.assertFalse(any("branch" in r or "event_seq" in r for r in rows))


class LegacyBusinessTests(BusinessContract, unittest.TestCase):
    merged = False


class MergedBusinessTests(BusinessContract, unittest.TestCase):
    merged = True


class SubmissionOrderTests(unittest.TestCase):
    def test_same_second_task_filter(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE submissions(id TEXT PRIMARY KEY, desk, task_id, kind, module, handle, model,
                    harness, file_count, total_bytes, state, points_awarded, elapsed_ms, created_at,
                    started_at, finished_at);
                CREATE INDEX by_task ON submissions(task_id, state);
                INSERT INTO submissions(id,task_id,created_at,state) VALUES ('a','t',42,'a'), ('b','t',42,'b');
            """)
            store = SimpleNamespace(_conn=db, _lock=nullcontext())
            for task in (None, "t"):
                rows = PlatformStore.list_submissions(store, task_id=task, limit=1)
                self.assertEqual(rows[0]["id"], "b")
