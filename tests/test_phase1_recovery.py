"""Exercise stopped recovery, rollback guards and atomic offline changes on synthetic data."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
import shutil
import sqlite3
from unittest.mock import patch

from ops import migrate_sqlite_3db as migrate
from ops import phase1_recovery as recovery, phase1_writer as writer, switch_core_database as switch
from ops.sqlite_3db import convert, schema

if __package__:
    from . import test_phase1_catalogue as fixtures, test_phase1_release as release
    from .test_sqlite_3db_staging import add_staging_desks
else:
    import test_phase1_catalogue as fixtures, test_phase1_release as release
    from test_sqlite_3db_staging import add_staging_desks


class RecoveryTests(release.ApprovalFixture):
    env = 'production'

    def setUp(self):
        super().setUp()
        (self.control / 'ip-count.key').write_bytes(b'x' * 32)
        self.options = ('--backup-root', str(self.root), '--merged-dir', str(self.out),
                        '--confirm-writers-stopped')
        self.binding = writer.writer_path(self.control, self.env)
        self.output = self.parent / 'backup'

    def active(self, state=None):
        state = state or self.control
        data = writer.read_binding(writer.writer_path(state, self.env), self.env)
        return writer.working_root(state, data), data

    def write(self, root):
        for file, query in (
                ('activity.sqlite3', "INSERT INTO link_clicks VALUES('trial',42)"),
                ('goldbach.sqlite3', "INSERT INTO actors(id,handle,created_at) VALUES(923,'trial',17)")):
            with closing(sqlite3.connect(root / 'work' / file)) as db, db:
                db.execute(query)

    def test_marker_cleanup_and_conditional_revocation(self):
        self.marker.mkdir(parents=True)
        self.command('open', *self.options, ok=False)
        self.assertFalse(self.binding.exists())
        self.marker.rmdir()
        self.command('open', *self.options, '--operation-id', '1' * 32)
        self.command('hold', '--if-operation', '2' * 32, ok=False)
        self.assertTrue(self.active()[1]['enabled'])
        self.command('hold', '--if-operation', '1' * 32)
        self.assertFalse(self.active()[1]['enabled'])

    def test_publish_error_after_replace_leaves_disabled_binding(self):
        def fail_once(path, doc):
            original(path, doc)
            if doc['enabled']:
                raise OSError('sync failed')
        original = writer.atomic_json
        with patch.object(writer, 'atomic_json', fail_once), self.assertRaises(OSError):
            writer.enable(self.binding, {'enabled': True})
        self.assertFalse(json.loads(self.binding.read_bytes())['enabled'])

    def test_mixed_checkpoints_cannot_be_resealed(self):
        self.command('open', *self.options)
        root, _ = self.active()
        activity = root / 'work/activity.sqlite3'
        old = self.parent / 'stale'
        shutil.copyfile(activity, old)
        self.write(root)
        self.command('hold')
        shutil.copyfile(old, activity)  # Even overwriting in place keeps the same inode.
        self.command('hold', ok=False)
        self.command('open', '--confirm-writers-stopped', ok=False)
        with self.assertRaises(ValueError):
            recovery.backup(self.control, self.env, self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.active()[1]['enabled'])

    def test_switch_points_upgrades_held_sqlite_without_reopening(self):
        self.command('open', *self.options)
        root, _ = self.active()
        core = root / 'work' / convert.CORE
        with closing(sqlite3.connect(core)) as db, db:
            for table in schema.POINT_TABLES:
                db.execute(f'DROP TABLE {table}')
        self.write(root)
        self.command('hold')
        args = ['switch', '--state-dir', str(self.control), '--environment', self.env, '--to', 'migrate-points']
        with patch.dict(os.environ, WEB_ENV=self.env, SITE_SHA=release.SHA, STATE_DIRECTORY=str(self.control)), \
                patch('sys.argv', args), redirect_stdout(StringIO()):
            switch.main()
        upgraded, doc = self.active()
        self.assertNotEqual(upgraded, root)
        writer.verify_hold(upgraded, doc)
        with convert.reader(upgraded / 'work' / convert.CORE) as db:
            self.assertTrue(schema.validate_points(db))
            self.assertEqual(db.execute("SELECT handle FROM actors WHERE id=923").fetchone(), ('trial',))
        with convert.reader(core) as db:
            self.assertFalse(schema.validate_points(db))

    def test_round_trip_includes_new_writes_and_checks_all_attachments(self):
        self.command('open', *self.options)
        with self.assertRaises(ValueError):
            recovery.backup(self.control, self.env, self.output)
        self.write(self.active()[0])
        with closing(sqlite3.connect(self.active()[0] / 'work' / convert.CORE)) as db, db:
            db.execute("INSERT INTO point_redemptions VALUES('goldbach',7,'priority','t',20,1)")
            db.execute("INSERT INTO point_claim_priority VALUES('goldbach','g','s',7,2)")
        blob = 'control-plane/proofs/trial/file.lean'
        (self.control / blob).parent.mkdir(parents=True)
        (self.control / blob).write_bytes(b'trial')
        self.command('hold')
        sha = recovery.backup(self.control, self.env, self.output)['manifest_sha256']
        with self.assertRaises(FileExistsError):
            recovery.backup(self.control, self.env, self.output)
        with self.assertRaises(ValueError):
            recovery.verify_backup(self.output, self.env, '0' * 64)
        restored = self.parent / 'new-state'
        recovery.restore(self.output, self.env, sha, restored)
        self.assertEqual((restored / blob).read_bytes(), b'trial')
        self.assertEqual((restored / 'ip-count.key').read_bytes(), b'x' * 32)
        self.assertEqual(writer.manual_hold_path(restored, self.env).read_bytes(),
                         writer.manual_hold_path(self.control, self.env).read_bytes())
        root, doc = self.active(restored)
        self.assertFalse(doc['enabled'])
        self.assertEqual(doc['held_hashes'], self.active()[1]['held_hashes'])
        self.assertEqual(writer.validate_writer(restored, doc)[0], root)
        legacy, merged = self.parent / 'split', self.parent / 'roundtrip'
        recovery.reverse(self.output, self.env, sha, legacy)
        src = legacy / 'state'
        migrate.migrate(src, src / 'control-plane/platform.sqlite3', legacy / 'content/current/fact-graph.sqlite',
                        merged, legacy)
        for file, query, expected in [('activity.sqlite3', 'SELECT total FROM link_clicks', 42),
                                      ('goldbach.sqlite3', "SELECT id FROM actors WHERE handle='trial'", 923),
                                      (convert.CORE, 'SELECT cost FROM point_redemptions', 20),
                                      (convert.CORE, 'SELECT queued_at FROM point_claim_priority', 2)]:
            with closing(sqlite3.connect(merged / file)) as db:
                self.assertEqual(db.execute(query).fetchone()[0], expected)
        (self.output / 'state' / blob).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            recovery.restore(self.output, self.env, sha, self.parent / 'bad')
        self.assertFalse((self.parent / 'bad').exists())

    def test_reverse_includes_empty_runtime_logo_table(self):
        # A staging worker can initialize this table on a legacy 13-desk batch.
        from deploy.web.logo_publication import setup_mirrored_cdn

        self.command('open', *self.options)
        with closing(sqlite3.connect(self.active()[0] / 'work' / convert.CORE)) as db, db:
            setup_mirrored_cdn(db)
        self.command('hold')
        sha = recovery.backup(self.control, self.env, self.output)['manifest_sha256']
        legacy = self.parent / 'split'
        recovery.reverse(self.output, self.env, sha, legacy)
        with convert.reader(legacy / 'state/contributor-links.sqlite3') as db:
            self.assertEqual(db.execute('SELECT logo_id,revision FROM mirrored_cdn_logos').fetchall(), [])

    def test_reverse_rejects_unmapped_logo_column_without_publishing(self):
        self.command('open', *self.options)
        with closing(sqlite3.connect(self.active()[0] / 'work' / convert.CORE)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS mirrored_cdn_logos(logo_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)')
            db.execute('ALTER TABLE mirrored_cdn_logos ADD COLUMN future INTEGER')
            db.execute('INSERT INTO mirrored_cdn_logos VALUES(1,2,3)')
        self.command('hold')
        sha = recovery.backup(self.control, self.env, self.output)['manifest_sha256']
        legacy = self.parent / 'split'
        with self.assertRaisesRegex(ValueError, 'mirrored_cdn_logos.*字段'):
            recovery.reverse(self.output, self.env, sha, legacy)
        self.assertFalse(legacy.exists())
        self.assertFalse(list(self.parent.glob('.phase1-*')))
        recovery.verify_backup(self.output, self.env, sha)

    def test_reverse_and_remerge_fifteen_desks_after_new_verdicts(self):
        add_staging_desks(self)
        self.edit('platform', "UPDATE desks SET visibility='reserve' WHERE slug != 'goldbach'")
        self.out = self.parent / 'fifteen'
        self.migrate()
        self.command('open', '--backup-root', str(self.root), '--merged-dir', str(self.out),
                     '--confirm-writers-stopped')
        work = self.active()[0] / 'work'
        with closing(sqlite3.connect(work / convert.CORE)) as db, db:
            db.execute('UPDATE mirrored_cdn_logos SET revision=revision+1')
            logos = db.execute('SELECT * FROM mirrored_cdn_logos ORDER BY logo_id').fetchall()
            self.assertTrue(logos)
            for desk in schema.EXTRA_DESKS:
                body = json.dumps(dict(verdict='REJECTED', lemma_id=desk)).encode()
                db.execute('INSERT INTO verdicts(desk,run_id,attempt,body) VALUES(?,7,1,?)', (desk, body))
                db.execute("UPDATE desk_sequences SET last_id=45 WHERE desk=? AND entity='point_adjustments'", (desk,))
        self.command('hold')
        sha = recovery.backup(self.control, self.env, self.output)['manifest_sha256']
        legacy = self.parent / 'split'
        summary = recovery.reverse(self.output, self.env, sha, legacy)
        self.assertEqual(summary[convert.CORE]['files'], 19)
        src = legacy / 'state'
        for desk in schema.EXTRA_DESKS:
            with convert.reader(src / (desk + '.sqlite3')) as db:
                row = db.execute('SELECT body FROM verdicts WHERE run_id=7 AND attempt=1').fetchone()
                self.assertEqual(json.loads(row[0])['lemma_id'], desk)
                self.assertEqual(convert.sequences(db)['point_adjustments'], 45)
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        merged = self.parent / 'roundtrip'
        migrate.migrate(src, src / 'control-plane/platform.sqlite3', legacy / 'content/current/fact-graph.sqlite',
                        merged, legacy)
        with convert.reader(merged / convert.CORE) as db:
            self.assertEqual(db.execute('SELECT * FROM mirrored_cdn_logos ORDER BY logo_id').fetchall(), logos)
            self.assertEqual({r[0] for r in db.execute('SELECT desk FROM verdicts WHERE run_id=7')},
                             set(schema.EXTRA_DESKS))
            self.assertEqual(db.execute('SELECT count(*) FROM desk_sequences').fetchone(), (75,))
        recovery.verify_backup(self.output, self.env, sha)

    def test_candidate_failure_and_revert_before_and_after_writes(self):
        self.command('open', *self.options)
        self.command('hold')
        initial = self.active()[0]
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with writer.offline_update(self.control, self.env) as temp:
                raise RuntimeError('abort')
        self.assertFalse(temp.exists())
        self.assertEqual(self.active()[0], initial)
        with writer.offline_update(self.control, self.env) as published:
            pass
        self.assertEqual(self.active()[0], published)
        recovery.revert(self.control, self.env)
        self.assertEqual(self.active()[0], initial)
        with writer.offline_update(self.control, self.env) as updated:
            pass
        self.command('open', '--confirm-writers-stopped')
        self.write(updated)
        self.command('hold')
        with self.assertRaisesRegex(ValueError, '写入'):
            recovery.revert(self.control, self.env)
        self.assertEqual(self.active()[0], updated)

    def test_catalogue_preview_pins_files_and_does_not_drop_post_migration_writes(self):
        self.command('open', *self.options)
        before, _ = self.active()
        self.write(before)
        self.command('hold')
        new = self.parent / 'incoming'
        gap = fixtures.gap('hilbert', 'Second')
        title = fixtures.both('Title')
        desk = dict(title=title, summary=title, question=title, formula='X', gaps=[gap],
                    roadmap=[dict(route_source='one', zh=['题', '说明'], en=['Title', 'Desc'],
                                  tasks=[dict(id=gap['id'], **title)])])
        fixtures.snapshot(new, 'f' * 40, dict(gaps=[], tracks=[]), {'hilbert': desk})
        report = recovery.catalogue(self.control, self.env, new, preview=True)
        self.assertEqual(report['desks_added'], ['hilbert'])
        self.assertEqual(before, self.active()[0])
        with self.assertRaisesRegex(ValueError, '预览'):
            recovery.catalogue(self.control, self.env, new, preview=False, plan_sha256='0' * 64)
        self.assertEqual(before, self.active()[0])
        recovery.catalogue(self.control, self.env, new, preview=False, plan_sha256=report['plan_sha256'])
        root, doc = self.active()
        self.assertFalse(doc['enabled'])
        with closing(sqlite3.connect(root / 'work/activity.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT total FROM link_clicks').fetchone(), (42,))
        sha = recovery.backup(self.control, self.env, self.output)['manifest_sha256']
        legacy = self.parent / 'split'
        recovery.reverse(self.output, self.env, sha, legacy)
        self.assertTrue((legacy / 'state/hilbert.sqlite3').is_file())
        recovery.revert(self.control, self.env)
        self.assertEqual(before, self.active()[0])

    def test_revert_postgres_batches_swaps_authority_and_handles_failures(self):
        self.command('open', *self.options)
        self.command('hold')
        prev_root, prev_doc = self.active()
        prev_schema = 'core_' + '1' * 32
        cur_schema = 'core_' + '2' * 32

        # Simulate a held PostgreSQL batch followed by a second held PostgreSQL candidate batch.
        def bind_pg_receipt(root, doc, schema_name, gen):
            ws_path = root / 'work/workspace.json'
            ws = json.loads(ws_path.read_bytes())
            ws['postgres_schema'] = schema_name
            ws_path.write_text(json.dumps(ws, ensure_ascii=False, sort_keys=True) + '\n')
            doc['hashes']['work/workspace.json'] = writer.digest(ws_path)
            doc['held_hashes']['postgres'] = f'{schema_name}:{gen}'
            writer.atomic_json(root / 'approval.json', doc)

        with writer.offline_update(self.control, self.env) as cur_root:
            pass
        _, cur_doc = self.active()

        # Case 1: PG -> PG revert swaps authority atomically BEFORE validate_writer/preflight.
        authority = {prev_schema: [False, 10], cur_schema: [True, 20]}
        events = []

        def fake_generation(core_path):
            ws = json.loads((core_path.parent / 'workspace.json').read_bytes())
            sc = ws['postgres_schema']
            return f'{sc}:{authority[sc][1]}'

        def fake_swap(env, *, disable=None, enable=None):
            events.append(('swap', env, disable, enable))
            if disable is not None:
                sc, gen = disable
                if not authority[sc][0] or authority[sc][1] != gen:
                    raise ValueError('Current PostgreSQL core changed')
                authority[sc][0] = False
            if enable is not None:
                sc, gen = enable
                if authority[sc][0] or authority[sc][1] != gen:
                    raise ValueError('Previous PostgreSQL core changed')
                authority[sc][0] = True

        def fake_validate(state, doc):
            old_root, identity = writer.verify_binding_files(state, doc)
            ws = json.loads((old_root / 'work/workspace.json').read_bytes())
            sc = ws.get('postgres_schema')
            if sc is not None and not authority[sc][0]:
                raise ValueError('PostgreSQL core writer has been retired')
            events.append(('validate', sc))
            return old_root, identity

        bind_pg_receipt(prev_root, prev_doc, prev_schema, 10)
        bind_pg_receipt(cur_root, cur_doc, cur_schema, 20)
        writer.atomic_json(cur_root / 'previous.json', prev_doc)
        writer.atomic_json(self.binding, cur_doc)

        with patch('ops.postgres_core.workspace.generation', fake_generation), \
                patch.object(recovery.pg_core, 'swap_writable', fake_swap), \
                patch.object(recovery.pg_core.core_postgres, 'close_pools') as close_pools, \
                patch.object(writer, 'validate_writer', fake_validate), \
                patch.object(recovery, 'preflight') as preflight_mock:
            # Failure during preflight must roll back core_authority and keep current binding.
            preflight_mock.side_effect = RuntimeError('boom')
            with self.assertRaisesRegex(RuntimeError, 'boom'):
                recovery.revert(self.control, self.env)
            self.assertEqual(authority, {prev_schema: [False, 10], cur_schema: [True, 20]})
            self.assertEqual(self.active()[0], cur_root)

            # A PG write (generation bump after approval) must be rejected before touching authority.
            events.clear()
            authority[cur_schema][1] = 21
            cur_doc_written = dict(cur_doc, held_hashes=dict(cur_doc['held_hashes'], postgres=f'{cur_schema}:21'))
            writer.atomic_json(self.binding, cur_doc_written)
            with self.assertRaisesRegex(ValueError, '写入'):
                recovery.revert(self.control, self.env)
            self.assertEqual(events, [('validate', cur_schema)])

            # Restore sealed generation and run clean PG -> PG revert.
            events.clear()
            authority[cur_schema][1] = 20
            writer.atomic_json(self.binding, cur_doc)
            preflight_mock.side_effect = None
            res = recovery.revert(self.control, self.env)
            self.assertEqual(res, {'reverted_to': prev_doc['batch'], 'enabled': False})
            self.assertEqual(self.active()[0], prev_root)
            self.assertEqual(authority, {prev_schema: [True, 10], cur_schema: [False, 20]})
            self.assertEqual(
                events,
                [
                    ('validate', cur_schema),
                    ('swap', self.env, (cur_schema, 20), (prev_schema, 10)),
                    ('validate', prev_schema),
                ],
            )
            self.assertGreaterEqual(close_pools.call_count, 1)

            # Case 2: Reverting from a PG candidate back to a SQLite previous batch disables current PG schema.
            events.clear()
            authority[cur_schema] = [True, 30]
            ws_prev = prev_root / 'work/workspace.json'
            ws_doc = json.loads(ws_prev.read_bytes())
            ws_doc.pop('postgres_schema', None)
            ws_prev.write_text(json.dumps(ws_doc, ensure_ascii=False, sort_keys=True) + '\n')
            prev_sqlite = dict(prev_doc, hashes=dict(prev_doc['hashes']), held_hashes=dict(prev_doc['held_hashes']))
            prev_sqlite['hashes']['work/workspace.json'] = writer.digest(ws_prev)
            prev_sqlite['held_hashes'].pop('postgres', None)
            cur_doc2 = dict(cur_doc, held_hashes=dict(cur_doc['held_hashes'], postgres=f'{cur_schema}:30'))
            writer.atomic_json(prev_root / 'approval.json', prev_sqlite)
            writer.atomic_json(cur_root / 'previous.json', prev_sqlite)
            writer.atomic_json(cur_root / 'approval.json', cur_doc2)
            writer.atomic_json(self.binding, cur_doc2)
            res2 = recovery.revert(self.control, self.env)
            self.assertEqual(res2['reverted_to'], prev_sqlite['batch'])
            self.assertEqual(
                events,
                [
                    ('validate', cur_schema),
                    ('swap', self.env, (cur_schema, 30), None),
                    ('validate', None),
                ],
            )
            self.assertFalse(authority[cur_schema][0])

            # Case 3: Reverting from a SQLite candidate back to a PG previous batch re-enables previous PG schema.
            events.clear()
            authority[prev_schema] = [False, 10]
            bind_pg_receipt(prev_root, prev_doc, prev_schema, 10)
            ws_cur = cur_root / 'work/workspace.json'
            ws_cur_doc = json.loads(ws_cur.read_bytes())
            ws_cur_doc.pop('postgres_schema', None)
            ws_cur.write_text(json.dumps(ws_cur_doc, ensure_ascii=False, sort_keys=True) + '\n')
            cur_sqlite = dict(cur_doc, hashes=dict(cur_doc['hashes']), held_hashes=dict(cur_doc['held_hashes']))
            cur_sqlite['hashes']['work/workspace.json'] = writer.digest(ws_cur)
            cur_sqlite['held_hashes'].pop('postgres', None)
            writer.atomic_json(cur_root / 'previous.json', prev_doc)
            writer.atomic_json(cur_root / 'approval.json', cur_sqlite)
            writer.atomic_json(self.binding, cur_sqlite)
            res3 = recovery.revert(self.control, self.env)
            self.assertEqual(res3['reverted_to'], prev_doc['batch'])
            self.assertEqual(
                events,
                [
                    ('validate', None),
                    ('swap', self.env, None, (prev_schema, 10)),
                    ('validate', prev_schema),
                ],
            )
            self.assertTrue(authority[prev_schema][0])
