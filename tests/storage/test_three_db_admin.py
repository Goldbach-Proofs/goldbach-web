"""Administration and public snapshots against disposable, synthetic sites."""
from contextlib import closing, redirect_stdout, redirect_stderr
import gzip
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from ops import phase1_writer
from ops.snapshots import snapshot

from tests.storage.test_sqlite_3db_migration import SnapshotFixture

from tests import DEPLOY, ROOT


class AdminTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        previous = sys.path[:]
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), previous))
        self.edit('platform', """UPDATE desks SET visibility='reserve' WHERE slug != 'goldbach';""")
        for key, visibility in [('visible', 'public'), ('private_task', 'reserve')]:
            self.edit('platform', f"""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                    opened_at,created_at,updated_at,visibility)
                VALUES('{key}','goldbach','{key}','{key}.lean','example : True',
                    '{hashlib.sha256(b"example : True").hexdigest()}',1,1,1,'{visibility}')""")
        for name in ('verdicts', 'erdos'):
            self.edit(name, """INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                claimed_at,expires_at,absolute_expires_at,github_uid,submitted_at,run_id)
                VALUES('a','visible','sha','fixture','ip',1,2,2,1,NULL,NULL),
                      ('b','visible','sha','fixture','ip',1,2,2,1,2,41)""")
        self.edit('verdicts', """INSERT INTO goldbach_task_openings VALUES('visible',1); INSERT INTO verdicts VALUES
                    (41,1,'{"lemma_id":"visible","verdict":"REJECTED","private":"secret_body"}'),
                    (42,1,'{"lemma_id":"private_task","verdict":"REJECTED"}'),
                    (43,1,'{"lemma_id":"retired","verdict":"REJECTED"}')""")
        self.edit('task-display', """INSERT INTO display_heartbeat_credits(
            desk,lease_id,hour_index,github_uid,handle,gap,points,credited_at)
            VALUES('goldbach',123,1,1,'fixture','visible',1,1700000000)""")
        self.migrate()
        self.control = self.parent / "control"
        self.control.mkdir()
        (self.control / 'ip-count.key').write_bytes(b'k' * 32)
        from deploy.web.dep_overlay import empty_overlay
        for name, data in [('gaps.json','{"gaps": [], "tracks": []}'),('problems.json','{}'),
                           ('history.json','[]'),('revision','d'*40), ('openings.json', '{}'),
                           ('verified-imports.json', '{}'),
                           ('proof-base-revision', hashlib.sha256(b'{}').hexdigest()[:16]),
                           ('dependency-overlay.json', json.dumps(empty_overlay('d' * 40)))]:
            (self.graph.parent / name).write_text(data)
        self.before = self.snapshot()
        self.options = ('--state-dir', str(self.control), '--environment', 'production')
        self.gate('open', '--backup-root', str(self.root), '--merged-dir', str(self.out),
                  '--confirm-writers-stopped')

    def command(self, script, *args, ok=True):
        p = subprocess.run([sys.executable, '-B', str(ROOT / script), *args],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode == 0, ok, p.stderr[-1600:] + p.stdout[-250:])
        return p.stdout

    def gate(self, action, *args):
        return self.command('ops/phase1_gate.py', action, *self.options, '--site-sha', 'e'*40, *args)

    def admin(self, name, *args, desk='goldbach', ok=True):
        output = self.command('deploy/' + name + '.py', *self.options,
                              *(['--desk', desk] if name != 'ban_actor' else []), *args, ok=ok)
        if ok:
            return json.loads(output)
        self.assertEqual(output, '')

    def current(self):
        doc = phase1_writer.read_binding(phase1_writer.writer_path(self.control, 'production'), 'production')
        return phase1_writer.working_root(self.control, doc) / 'work' / 'goldbach.sqlite3'

    def test_admin_writes_require_hold_are_scoped_and_preserve_previous_pair(self):
        credit = ('--credit', '--handle', 'fixture', '--points', '8', '--reason', 'audit')
        self.admin('credit_points', *credit, ok=False)
        self.assertEqual(self.admin('credit_points', '--list')['adjustments'], [])
        self.gate('hold')
        first = self.current()
        original = hashlib.sha256(first.read_bytes()).digest()
        self.admin('credit_points', *credit, desk='missing', ok=False)
        self.admin('credit_points', *credit, '--run-id', '77', ok=False)
        self.admin('credit_points', *credit, '--run-id', '41', '--uid', '999', ok=False)
        self.assertEqual(first, self.current())
        self.assertEqual(self.admin('credit_points', *credit, '--run-id', '41')['id'], 1)
        self.assertTrue(self.admin('credit_points', *credit, '--run-id', '41')['duplicate'])
        self.assertNotEqual(first, self.current())
        self.assertEqual(hashlib.sha256(first.read_bytes()).digest(), original)
        self.assertEqual(self.admin('credit_points', '--list', desk='erdos')['adjustments'], [])
        self.assertEqual(self.admin('credit_points', *credit, desk='erdos')['id'], 1)
        self.assertTrue(self.admin('credit_points', '--revoke', '--id', '1')['revoked'])
        self.assertEqual(len(self.admin('credit_points', '--list', desk='erdos')['adjustments']), 1)
        proof = ('--record', '--run-id', '41', '--source-sha256', 'c'*64, '--commit-sha', 'd'*40,
                 '--file-path', 'lean/Archive/X.lean', '--reason', 'audit')
        self.assertEqual(self.admin('record_additional_proof', *proof)['id'], 1)
        self.assertEqual(self.admin('record_additional_proof', '--list', desk='erdos')['additional_proofs'], [])
        self.assertTrue(self.admin('record_additional_proof', '--revoke', '--run-id', '41')['revoked'])
        self.assertEqual(self.admin('ban_actor', '--ban', '--uid', '1')['revoked_leases'], 2)
        self.assertEqual(len(self.admin('ban_actor', '--list')['active_bans']), 1)
        with closing(sqlite3.connect(self.current().as_uri()+'?mode=ro',uri=True)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM goldbach_leases WHERE released_at IS NULL '
                                        'AND submitted_at IS NOT NULL').fetchone()[0], 2)
        self.admin('ban_actor', '--unban', '--uid', '1')
        self.gate('open', '--confirm-writers-stopped')
        self.assertEqual(self.admin('ban_actor', '--list')['active_bans'], [])
        self.assertEqual(self.snapshot(), self.before)

    def test_bound_site_never_falls_back_to_legacy(self):
        for name in ('credit_points', 'record_additional_proof', 'ban_actor'):
            self.command('deploy/'+name+'.py','--state-dir',str(self.control),'--list',ok=False)
        self.command('deploy/credit_points.py', '--db', str(self.current()), '--list', ok=False)
        self.command('ops/afdian.py', 'status', '--db', str(self.control/'contributor-links.sqlite3'), ok=False)
        self.command('tools/sync_models.py','audit','--db', str(self.control/'verdicts.sqlite3'),ok=False)
        self.assertFalse(list(self.control.glob('*.sqlite3')))
        self.assertEqual(json.loads(self.command('ops/afdian.py','status',*self.options))['orders'],0)
        self.assertEqual(json.loads(self.command('tools/sync_models.py','audit',*self.options,
                                                 '--desk','goldbach','--json')), [])
        self.assertEqual(json.loads(self.command('tools/sync_models.py', 'audit', *self.options,
                                                 '--all-desks', '--json')), [])
        from ops.snapshots import sync_public_logos
        with patch.object(sync_public_logos, 'KeepAliveClient') as client:
            with self.assertRaises(ValueError):
                sync_public_logos.sync_from_origin('http://localhost',self.control/'contributor-links.sqlite3')
            client.assert_not_called()
        self.assertEqual(self.snapshot(), self.before)

    def test_public_export_uses_bound_wal_pair_and_public_tasks_only(self):
        env = dict(os.environ, PRODUCTION_STATE=str(self.control), PRODUCTION_APP=str(DEPLOY),
                   PRODUCTION_CATALOGUE=str(self.parent / "no-legacy-catalogue"))
        def export():
            return subprocess.run([sys.executable, '-IB', str(ROOT/'ops/snapshots/export_public.py')],
                                  env=env, capture_output=True, timeout=30)
        core = self.current()
        with closing(sqlite3.connect(core)) as db, closing(sqlite3.connect(core.parent/'activity.sqlite3')) as activity:
            db.execute("""INSERT INTO verdicts(desk,run_id,attempt,body)
                        VALUES('goldbach',77,1,'{"lemma_id":"visible","verdict":"REJECTED"}')""")
            db.commit()
            activity.execute("""UPDATE display_heartbeat_credits SET points=73 WHERE github_uid=1""")
            activity.commit()
            result = export()
            self.assertEqual(result.returncode, 0, result.stderr[-1500:])
            data = gzip.decompress(result.stdout)
            self.assertNotIn(b'private_task', data)
            self.assertNotIn(b'secret_body', data)
            document = json.loads(data)
            self.assertEqual(list(document['desks']), ['goldbach'])
            views = document['desks']['goldbach']
            self.assertEqual([item['run_id'] for item in views['records']], [77, 43, 41])
            self.assertEqual(views['rankings']['all_time'][0]['heartbeat_points'], 73)
            snapshot.build(document, self.parent / 'published.sqlite')
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse(list(self.control.glob('*.sqlite3')))
        phase1_writer.writer_path(self.control, 'production').unlink()
        result = export()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')

    def test_failed_donation_sync_does_not_publish_partial_candidate(self):
        from ops import afdian

        self.gate('hold')
        original = self.current()

        def fail_after_page(path, *unused):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO afdian_sync VALUES('last_sync_at','42')")
            raise RuntimeError('interrupted test response')

        with redirect_stderr(io.StringIO()), patch.dict(os.environ, AFDIAN_USER_ID='fixture', AFDIAN_TOKEN='fixture'), \
                patch.object(afdian.donations, 'sync', side_effect=fail_after_page) as call, \
                self.assertRaises(SystemExit):
            afdian.main(['sync', *self.options])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(original, self.current())
        self.assertIsNone(json.loads(self.command('ops/afdian.py','status',*self.options))['last_sync_at'])

    def test_staging_mirror_updates_only_held_staging_pair(self):
        from ops.snapshots import sync_public_logos
        self.control = self.parent / 'staging'
        self.control.mkdir()
        (self.control / 'ip-count.key').write_bytes(b'x' * 32)
        self.options = ('--state-dir', str(self.control), '--environment', 'staging')
        self.gate('open', '--backup-root', str(self.root), '--merged-dir', str(self.out),
                  '--confirm-writers-stopped')
        html = (b'<section class="shell sponsor-wall sponsor-wall-participant">'
                b'<figure><img src="sponsors/logo/6-1.png"><figcaption>Lab</figcaption></figure></section>')
        with patch.object(sys, 'argv', ['mirror', *self.options]), \
                patch.object(sync_public_logos,'KeepAliveClient') as client:
            with self.assertRaises(ValueError):
                sync_public_logos.main()
            client.assert_not_called()
            self.gate('hold')
            client.return_value.get.side_effect = [html, b'fixture-image']
            with redirect_stdout(io.StringIO()):
                sync_public_logos.main()
        doc = phase1_writer.read_binding(phase1_writer.writer_path(self.control, 'staging'), 'staging')
        core = phase1_writer.working_root(self.control, doc) / 'work/goldbach.sqlite3'
        self.assertFalse(doc['enabled'])
        with closing(sqlite3.connect(core.as_uri()+'?mode=ro',uri=True)) as db:
            self.assertEqual(db.execute('SELECT owner,png FROM sponsor_logos').fetchall(),
                             [('mirror:6', b'fixture-image')])
        self.assertEqual(self.snapshot(), self.before)
