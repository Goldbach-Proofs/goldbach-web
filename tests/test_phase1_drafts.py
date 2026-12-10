"""Detached draft archives must account for every version without manufacturing jobs."""
from contextlib import closing
import hashlib
import json
import sqlite3
from unittest.mock import patch

from ops import migrate_sqlite_3db, phase1_drafts as drafts
from ops.sqlite_3db import convert

if __package__:
    from .test_sqlite_3db_migration import SnapshotFixture
else:
    from test_sqlite_3db_migration import SnapshotFixture


class DraftPreservationTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.destination = self.parent / 'preserved'
        self.edit('platform', """
            INSERT INTO actors(id,handle,created_at) VALUES (1,'private-handle',1);
            INSERT INTO jobs(id,kind,desk,target_id,payload_json,created_at)
            VALUES('valid','check_statement','neg-moments','valid','{}',2);
            INSERT INTO ci_v4_events VALUES('event1','missing1','completed',4);
        """)
        with closing(sqlite3.connect(self.platform)) as db, db:
            for n, job in enumerate(('valid', 'missing1', 'missing2')):
                text = f'private-statement-{n} 中文'
                body = json.dumps([dict(id='same-id', statement=text, statement_sha256=
                                        hashlib.sha256(text.encode()).hexdigest())], ensure_ascii=False)
                db.execute("INSERT INTO pending_task_drafts VALUES(?, 'neg-moments', 1, "
                           "'private-handle', ?, ' [ ] ', 3)", (job, body))
        self.before = self.snapshot()
        self.plan = drafts.review(self.root)[2]

    def isolate(self):
        return drafts.isolate(self.root, self.destination, self.plan['plan_sha256'])

    def verify(self, core=None):
        return drafts.verify(self.root, self.destination, self.plan['plan_sha256'], core)

    def test_opt_in_only_exact_versions_and_events_survive_migration(self):
        with self.assertRaisesRegex(ValueError, '外键'):
            self.migrate()
        self.assert_clean()
        result = self.isolate()
        self.assertNotIn('private-', json.dumps(result))
        self.assertEqual((result['source_drafts'], result['retained_drafts'], result['archived_drafts'],
                          result['statements'], result['distinct_task_ids'], result['ci_events']),
                         (3, 1, 2, 2, 1, 1))
        archive = self.destination / drafts.ARCHIVE
        self.assertEqual(archive.stat().st_mode & 0o777, 0o400)
        entries = json.loads(archive.read_bytes())
        self.assertEqual([r['routes_json'] for r in entries['drafts']], [' [ ] ', ' [ ] '])
        self.assertEqual(entries['ci_events'][0]['event_type'], 'completed')
        root = self.destination / 'backup'
        migrate_sqlite_3db.migrate(root / 'state', root / drafts.PLATFORM,
                                   root / 'content/current/fact-graph.sqlite', self.out, root)
        core = self.out / convert.CORE
        self.assertTrue(self.verify(core)['core_verified'])
        with closing(sqlite3.connect(core)) as db, db:
            self.assertEqual(db.execute('SELECT id FROM jobs').fetchall(), [('valid',)])
            db.execute('DELETE FROM ci_v4_events')
        with self.assertRaisesRegex(ValueError, 'ci_v4_events'):
            self.verify(core)
        self.assertEqual(self.snapshot(), self.before)

    def test_plan_bound_to_every_file_and_new_directory(self):
        with self.assertRaises(ValueError):
            drafts.isolate(self.root, self.root / 'nested', self.plan['plan_sha256'])
        self.archive.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '计划'):
            self.isolate()
        self.assertFalse(self.destination.exists())
        self.archive.write_bytes(b'never touch')
        self.isolate()
        with self.assertRaises(FileExistsError):
            self.isolate()

    def test_archive_or_valid_row_tampering_is_detected(self):
        self.isolate()
        with closing(sqlite3.connect(self.destination / 'backup' / drafts.PLATFORM)) as db, db:
            db.execute("UPDATE pending_task_drafts SET routes_json='[]'")
        with self.assertRaisesRegex(ValueError, '合计'):
            self.verify()
        archive = self.destination / drafts.ARCHIVE
        archive.chmod(0o600)
        archive.write_text('{}')
        with self.assertRaisesRegex(ValueError, '归档摘要'):
            self.verify()

    def test_unrelated_violation_wal_and_bad_statement_fail_closed(self):
        wal = self.platform.with_name('platform.sqlite3-wal')
        wal.write_bytes(b'not a snapshot')
        with self.assertRaisesRegex(ValueError, '旁文件'):
            drafts.review(self.root)
        wal.unlink()
        self.edit('platform', "INSERT INTO api_tokens(id,actor_id,token_hash,scopes,created_at) "
                  "VALUES('bad',999,'fixture','',0)")
        with self.assertRaisesRegex(ValueError, '外键'):
            drafts.review(self.root)
        self.edit('platform', "DELETE FROM api_tokens; UPDATE pending_task_drafts SET tasks_json='[{}]'")
        with self.assertRaisesRegex(ValueError, '声明'):
            drafts.review(self.root)
        self.assertFalse(self.destination.exists())

    def test_failed_validation_does_not_publish_or_modify_source(self):
        with patch.object(drafts, 'verify', side_effect=ValueError('injected failure')):
            with self.assertRaisesRegex(ValueError, 'injected failure'):
                self.isolate()
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.parent.glob('.phase1-*')))
        self.assertEqual(self.snapshot(), self.before)
