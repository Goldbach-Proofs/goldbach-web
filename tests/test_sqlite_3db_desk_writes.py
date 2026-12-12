"""Real migrated Desk writes, using generated fixtures and an offline identity check."""
from contextlib import closing
import hashlib
import hmac
import json
import os
import sqlite3
from unittest.mock import patch

from deploy import github_identity, reductions
from deploy.desk import Desk, contributor_pass
from ops.phase1_reverse import export
from ops.prepare_sqlite_3db import prepare

if __package__:
    from .test_sqlite_3db_migration import SnapshotFixture
else:
    from test_sqlite_3db_migration import SnapshotFixture


SECRET = b'synthetic-3db-test-secret'
IP = '192.0.2.60'


class DeskWriteTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.work = self.parent / 'work'
        self.gaps = [
            dict(id=key, statement=statement, module=f'Conjectures.Goldbach.{key.upper()}',
                 file=f'lean/Conjectures/Goldbach/{key.upper()}.lean', imports=[], reductions=True)
            for key, statement in [('g', 'P'), ('h', 'Q'), ('neg', '¬ (P)')]
        ]
        with closing(sqlite3.connect(self.platform)) as db, db:
            db.executemany("""INSERT INTO tasks(
                id,desk,module,file,statement,statement_sha256,opened_at,created_at,updated_at)
                VALUES(?,'goldbach',?,?,?,?,1000,1,1)""",
                [(g['id'], g['module'], g['file'], g['statement'], reductions.digest(g['statement']))
                 for g in self.gaps])
        self.edit('verdicts', "INSERT INTO goldbach_task_openings VALUES('g',500)")
        self.before = self.snapshot()
        self.migrate()
        prepare(self.out, self.work)
        self.desk = self.open_desk(self.gaps)
        self.auth = contributor_pass(SECRET, 101, 'alice', 90000)

    def tearDown(self):
        self.assertEqual(self.snapshot(), self.before)
        for name in ('goldbach.sqlite3', 'activity.sqlite3'):
            with closing(sqlite3.connect((self.work / name).as_uri() + '?mode=ro', uri=True)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def open_desk(self, gaps):
        return Desk.from_three_db(self.work, gaps, SECRET, sync_catalogue=True,
                                  openings={'g': 999, 'h': 900},
                                  upload_url='https://upload.example/submissions/upload')

    def test_catalogue_is_additive_and_visibility_is_checked_on_every_write(self):
        self.assertEqual(self.desk.openings, {'g': 500, 'h': 900, 'neg': 1000})
        self.assertEqual(self.desk.refutation_targets, {'neg': 'g'})
        # A complete catalogue must stay readable even while another writer holds the core.
        with closing(sqlite3.connect(self.desk.db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            again = self.open_desk([self.gaps[0]])
        self.assertEqual(again.openings, self.desk.openings)
        self.assertEqual(again.refutation_targets, self.desk.refutation_targets)
        extra = dict(self.gaps[0], id='unbound')
        self.assertNotIn('unbound', self.open_desk(self.gaps + [extra]).openings)
        for sql in ("UPDATE tasks SET visibility='reserve' WHERE id='g'",
                    "UPDATE tasks SET visibility='public'; UPDATE desks SET visibility='reserve' WHERE slug='goldbach'"):
            with closing(sqlite3.connect(self.desk.db_path)) as db:
                db.executescript(sql)
            self.assertEqual(self.desk.claim(dict(handle='alice', gap='g'), IP, 2100)[0], 409)
            self.assertEqual(self.desk.display_lease('register', dict(gap='g'), self.auth, 2100)[0], 409)

    def test_recover_once_on_snapshot_without_recovery_table(self):
        self.assertEqual(self.desk.claim(dict(handle='alice', gap='g'), IP, 2100)[0], 201)
        code, challenge = self.desk.recover_challenge(dict(handle='alice'), IP, 2101)
        self.assertEqual(code, 200)
        body = dict(handle='alice', gist='a' * 32, expires_at=challenge['expires_at'],
                    challenge=challenge['challenge'])
        with patch.object(github_identity, 'verify_gist', return_value=(101, 'alice')) as verify:
            self.assertEqual(self.desk.recover(body, IP, 2102)[0], 200)
            self.assertEqual(self.desk.recover(body, IP, 2103), (409, {'error': 'challenge_already_used'}))
            verify.assert_called_once()
        with self.desk.transaction() as db:
            self.assertEqual(db.execute('SELECT released_at FROM goldbach_leases').fetchone()[0], 2102)

    @patch.dict(os.environ, {'GOLDBACH_CUTS_ENABLED': '1'})
    def test_new_cut_supports_claim_display_close_and_reopen(self):
        with self.desk.transaction(write=True) as db:
            lease = dict(run_id=44, pr=1, head='f' * 40, finished_at=2200, target_module='Conjectures.Cuts.Foo')
            reductions.register(db, self.desk.gaps['g'], lease, ['ChildA', 'ChildB'],
                                self.desk.gaps, 'goldbach', set(), set())
            a, b = [row[0] for row in db.execute('SELECT child FROM cut_premises ORDER BY child')]
        token = 't' * 43
        code, claim = self.desk.claim(dict(handle='alice', gap=a, token=token), IP, 2201)
        self.assertEqual(code, 201, claim)
        code, lease = self.desk.display_lease('register', dict(gap=a), self.auth, 2202)
        self.assertEqual(code, 200, lease)
        lifecycle = self.desk.three_db_lifecycle
        for gap in (a, b):  # b has never been displayed.
            lifecycle.close('goldbach', gap, event_id='close-' + gap, expected_rev=1, now=2203)
            self.assertEqual(self.desk.claim(dict(handle='bob', gap=gap), IP, 2204)[0], 409)
        self.assertEqual(self.desk.update_lease('beat', {}, 'Bearer ' + token, 2205)[0], 410)
        self.assertEqual(self.desk.display_lease('renew', lease, self.auth, 2205)[0], 410)
        lifecycle.reopen('goldbach', b, event_id='reopen', expected_rev=2, now=2206)
        self.assertEqual(self.desk.display_lease('register', dict(gap=b), self.auth, 2207)[0], 200)

    def test_resolved_display_does_not_block_other_tasks(self):
        code, lease = self.desk.display_lease('register', dict(gap='h'), self.auth, 2100)
        self.assertEqual(code, 200, lease)
        with self.desk.transaction(write=True) as db:
            body = json.dumps(dict(lemma_id='h', verdict='ACCEPTED')).encode()
            db.execute('INSERT INTO verdicts VALUES(1,1,?)', (body,))
        code, result = self.desk.display_lease('renew', lease, self.auth, 2101)
        self.assertEqual(code, 409, result)
        self.assertEqual(result['gap_status'], 'proved')
        self.assertTrue(result['lease_released'])
        self.assertEqual(self.desk.display_lease('register', dict(gap='g'), self.auth, 2102)[0], 200)

    def test_http_renew_rechecks_cutoff_after_waiting_for_writer(self):
        code, lease = self.desk.display_lease('register', dict(gap='g'), self.auth, 3600)
        self.assertEqual(code, 200, lease)
        with self.desk.transaction(write=True) as db:
            db.execute("""INSERT INTO reward_pools(target,version,opened_at,closes_at)
                          VALUES('g',?,2,3602)""", (reductions.digest('P'),))
        with patch('deploy.desk.time.time', side_effect=(3601, 3601, 3601, 3602)):
            code, result = self.desk.dispatch('/api/desk/display-renew', lease,
                                              {'X-Goldbach-Auth': self.auth}, IP, b'')
        self.assertEqual(code, 409, result)
        self.assertEqual(result['gap_status'], 'reward_window_closed')
        self.assertTrue(result['lease_released'])
        self.assertEqual(self.desk.display_lease('register', dict(gap='h'), self.auth, 3603)[0], 200)

    @patch.dict(os.environ, {'GOLDBACH_SHARED_REWARDS': '1'})
    def test_direct_submission_receipt_verdict_and_reward_are_idempotent(self):
        def signed(method, body, now):
            raw = json.dumps(body).encode()
            signature = 'sha256=' + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
            code, result = method(body, signature, raw, now)
            self.assertEqual(code, 200, result)

        sha = reductions.digest('P')
        module = self.desk.gaps['g']['module']
        body = dict(gap='g', module=module, statement_sha256=sha,
                    source_sha256='2' * 64, agent=dict(model='demo', harness='codex',
                        reasoning_effort='high', token_usage=0, task_time_ms=123))
        args = body, 'Bearer ' + 't' * 43, self.auth, IP, 2100
        code, receipt = self.desk.submit_direct(*args)
        self.assertEqual(code, 200, receipt)
        head = receipt['submission_id']
        self.assertEqual(self.desk.submit_direct(*args)[1]['submission_id'], head)
        for _ in range(2):
            signed(self.desk.reward_receipt, dict(gap='g', submission=head, source_sha256='2' * 64,
                                                  received_at=2101), 2102)
        signed(self.desk.authorize, dict(head=head, gap='g', handle='alice', pr=0, run_id=42,
                                         statement_sha256=sha, module=module), 2103)
        with self.desk.transaction(write=True) as db, patch('deploy.desk.time.time', return_value=2110):
            verdict = dict(lemma_id='g', head_sha=head, verdict='ACCEPTED', run_id=42)
            db.execute('INSERT INTO verdicts VALUES(42,1,?)', (json.dumps(verdict).encode(),))
            self.desk.record_verdict(verdict, db)
            self.desk.record_verdict(verdict, db)
        self.assertEqual(self.desk.finalize_rewards(5710, 5710), 1)
        self.assertEqual(self.desk.finalize_rewards(5710, 5711), 0)
        with self.desk.transaction() as db:
            rows = db.execute('SELECT github_uid,numerator,denominator FROM reward_shares')
            self.assertEqual([tuple(row) for row in rows], [(101, self.desk.points('g', 2100), 1)])
            self.assertEqual(db.execute('SELECT count(*) FROM goldbach_leases').fetchone()[0], 1)
        restored = self.parent / 'restored'
        export(self.work, restored)
        with closing(sqlite3.connect(restored / 'verdicts.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT reasoning_effort,token_usage,task_time_ms '
                                        'FROM goldbach_leases').fetchone(), ('high', 0, 123))
