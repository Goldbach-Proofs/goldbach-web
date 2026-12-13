"""Local end-to-end migration -> working set -> Desk, using generated data only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from deploy import reductions
from deploy.desk import Desk
from deploy.web.control_plane import bridge
from deploy.web.desk.three_db_lifecycle import LifecycleError
from ops.prepare_sqlite_3db import prepare
from ops.sqlite_3db import files

if __package__:
    from .test_sqlite_3db_migration import SnapshotFixture
else:
    from test_sqlite_3db_migration import SnapshotFixture


class RuntimeTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.work = self.parent / 'working'
        self.gaps = {}
        for slug, name, gap in [('goldbach', 'verdicts', 'g'), ('erdos', 'erdos', 'h')]:
            self.gaps[slug] = [dict(id=gap, statement=gap, file=gap, module=gap)]
            self.edit('platform', f"""INSERT INTO tasks(
                id,desk,module,file,statement,statement_sha256,opened_at,created_at,updated_at)
                VALUES('{gap}','{slug}','{gap}','{gap}','{gap}','{reductions.digest(gap)}',1,1,1)""")
            self.edit(name, f"INSERT INTO goldbach_task_openings VALUES('{gap}',1)")
        self.migrate()
        self.before = {p: files.digest(p) for p in self.out.iterdir()}
        prepare(self.out, self.work)
        self.a = self.open_desk('goldbach')
        self.b = self.open_desk('erdos')

    def tearDown(self):
        self.assertEqual({p: files.digest(p) for p in self.out.iterdir()}, self.before)

    def open_desk(self, slug):
        return Desk.from_three_db(self.work, self.gaps[slug], b'synthetic', slug=slug)

    def claim(self, desk, handle='alice', token='x'*43):
        return desk.claim({'handle':handle, 'gap':self.gaps[desk.slug][0]['id'], 'token':token},
                          '192.0.2.1', 10000)

    def test_wallet_uses_one_sitewide_balance(self):
        from deploy.web.desk.wallet import raw_core

        with self.b.transaction(write=True) as conn:
            conn.execute("""INSERT INTO point_adjustments
                (handle, github_uid, points, reason, effective_at, created_at)
                VALUES ('alice', 11, 18, 'test', 10000, 10000)""")
            raw_core(conn).execute("""INSERT INTO main.goldbach_leases
                (desk, lease_seq, token_hash, gap, statement_sha256, handle, github_uid, ip_key,
                 claimed_at, expires_at, absolute_expires_at, run_id, finished_at, verdict, points, task_rev)
                VALUES ('erdos', 1, 'seed', 'h', ?, 'alice', 11, 'net', 1, 2, 2, 1, 2, 'ACCEPTED', 7, 1)""",
                (reductions.digest('h'),))
        with self.a.transaction(write=True) as conn:
            self.assertEqual(self.a.points_wallet(conn, 11, 10000)["available_points"], 25)
            self.a.record_redemption(conn, 11, "verification_extension", "submission-1", 10, 10000)
        with self.b.transaction() as conn:
            self.assertEqual(self.b.points_wallet(conn, 11, 10000)["available_points"], 15)
            self.assertEqual(self.b.points_wallet(conn, 22, 10000)["available_points"], 0)

    def test_legacy_startup_cannot_touch_either_batch(self):
        from deploy.web.control_plane.store import PlatformStore
        for root in (self.out, self.work):
            before = {p.name: files.digest(p) for p in root.iterdir()}
            for name in ('goldbach.sqlite3', 'activity.sqlite3', 'verdicts.sqlite3'):
                with self.assertRaisesRegex(ValueError, '旧服务'):
                    Desk(root / name, [], b'local')
            for directory in (root, root / 'control-plane'):
                with self.assertRaisesRegex(ValueError, '旧服务'):
                    PlatformStore(directory)
            alias = self.parent / (root.name + '-alias')
            alias.symlink_to(root / 'goldbach.sqlite3')
            with self.assertRaisesRegex(ValueError, '旧服务'):
                Desk(alias, [], b'local')
            self.assertEqual({p.name: files.digest(p) for p in root.iterdir()}, before)

    def test_two_desks_same_token_and_generation(self):
        for desk in (self.a, self.b):
            self.assertEqual(self.claim(desk)[0], 201)
            with desk.transaction() as conn:
                self.assertEqual(conn.execute('SELECT rowid FROM goldbach_leases').fetchone()[0], 1)
        lifecycle = self.a.three_db_lifecycle
        lifecycle.begin_close('goldbach', 'g', event_id='a', expected_rev=1, now=10001)
        self.assertEqual(self.claim(self.a, 'bob', 'y'*43)[0], 409)
        self.assertEqual(self.claim(self.a)[0], 409)
        self.assertEqual(self.claim(self.b)[0], 201)
        lifecycle.recover(now=10002)
        lifecycle.reopen('goldbach', 'g', event_id='b', expected_rev=2, now=10003)
        self.assertEqual(self.claim(self.a, 'alice', 'z'*43)[0], 201)
        self.assertEqual(self.claim(self.a)[0], 409)
        lifecycle.process('a', now=10004)
        with self.a.transaction() as conn:
            self.assertEqual([tuple(r) for r in conn.execute(
                'SELECT rowid, released_at IS NULL FROM goldbach_leases ORDER BY rowid')], [(1,0),(2,1)])
        with self.b.transaction() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM goldbach_leases WHERE released_at IS NULL').fetchone()[0], 1)

    def test_denied_reads_writes_and_rollback(self):
        with self.a.transaction(write=True) as conn:
            for sql in (
                "SELECT count(*) FROM 'main'.goldbach_leases",
                'SELECT count(*) FROM tasks',
                'WITH goldbach_leases AS (SELECT * FROM tasks) SELECT * FROM goldbach_leases',
                "UPDATE workbench_sessions SET instance=(SELECT id FROM tasks LIMIT 1) WHERE token_hash='x'",
                "INSERT INTO workbench_sessions VALUES('x','a',1) ON CONFLICT(token_hash) "
                "DO UPDATE SET instance=excluded.instance, desk='erdos'",
                "UPDATE goldbach_leases SET handle='h' WHERE rowid=1",
                "DELETE FROM workbench_sessions",
                "UPDATE goldbach_leases SET desk='erdos' WHERE 1",
                "INSERT INTO reductions VALUES (1,'g','m','live',NULL),(2,'h','m','live',NULL)",
            ):
                with self.subTest(sql=sql), self.assertRaises((ValueError, sqlite3.DatabaseError)):
                    conn.execute(sql).fetchall()
            for _ in range(2):
                cur = conn.execute("""INSERT INTO workbench_sessions VALUES (?, ?, ?)
                    ON CONFLICT(token_hash) DO UPDATE SET instance=excluded.instance, last_seen=excluded.last_seen
                    WHERE instance=excluded.instance""", ('x', 'i', 2))
                self.assertEqual(cur.rowcount, 1)
            conn.execute("INSERT INTO reward_pools(target,version) VALUES('g','one')")
            conn.rollback()
        with self.a.transaction(write=True) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM workbench_sessions').fetchone()[0], 0)
            conn.execute("INSERT INTO reward_pools(target,version) VALUES('g','two')")
            self.assertEqual(conn.execute('SELECT id FROM reward_pools').fetchone()[0], 1)

    def test_concurrent_claims_distinct_sequence_and_nested_query(self):
        def take(i):
            return self.a.claim(dict(handle=f"u{i}", gap="g"), f"192.0.{i}.1", 10000)[0]
        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(list(workers.map(take, range(8))), [201]*8)
        with self.a.transaction(write=True) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT rowid FROM goldbach_leases ORDER BY rowid')],
                             list(range(1,9)))
            result = db.execute("""UPDATE goldbach_leases SET published_sha = ?,
                head = CASE WHEN EXISTS ( SELECT 1 FROM goldbach_leases
                WHERE pr = ? AND head = ? AND run_id IS NOT NULL AND token_hash != ? )
                THEN head ELSE ? END WHERE token_hash = ?""", ('x', 1, 'h', 'z', 'z', 'missing'))
            self.assertEqual(result.rowcount, 0)
            db.execute("INSERT INTO reductions VALUES (1,'g','m','live',NULL)")
            db.execute("INSERT INTO cut_premises VALUES(1,1,'h')")
            db.execute("UPDATE reductions SET state='refuted' WHERE state='live' AND run IN "
                       "(SELECT run FROM cut_premises WHERE child=?)", ('h',))
            self.assertEqual(db.execute('SELECT state FROM reductions').fetchone()[0], 'refuted')
        with self.b.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM reductions').fetchone()[0], 0)

    def test_no_old_init_no_reuse_or_unpaired_switch(self):
        with self.assertRaises(FileExistsError):
            prepare(self.out, self.work)
        with self.assertRaises(LifecycleError):
            Desk.from_three_db(self.out, [], b'synthetic')
        self.assertFalse((self.work / 'task-display.sqlite3').exists())
        self.assertFalse((self.work / 'actor-moderation.sqlite3').exists())
        app = SimpleNamespace(DESKS={'goldbach':self.a,'erdos':self.b})
        with self.assertRaises(ValueError):
            bridge.remove_task_from_desk(app, 'goldbach', 'g')
        self.assertIn('g', self.a.gaps)
        with self.assertRaises(ValueError):
            bridge.migrate_task_records_between_desks(app, 'goldbach', 'erdos', 'g')
        with self.assertRaises(ValueError):
            bridge.seed_tasks_from_desks(None, app.DESKS)
        with closing(sqlite3.connect(self.a.db_path)) as db, db:
            db.execute("UPDATE lifecycle_workspace SET workspace_id='wrong'")
        with self.assertRaises(LifecycleError):
            with self.a.transaction():
                self.fail('workspace switched')

    def test_corrupt_snapshot_does_not_publish(self):
        source = self.parent / 'corrupt'
        source.mkdir()
        for p in self.out.iterdir():
            (source / p.name).write_bytes(p.read_bytes())
        with (source / 'activity.sqlite3').open('ab') as fp:
            fp.write(b'other')
        target = self.parent / 'failed'
        with self.assertRaises(ValueError):
            prepare(source, target)
        self.assertFalse(target.exists())
