"""Exercise operator approval and its revocation using synthetic source files only."""
from contextlib import closing
import json
import sqlite3

from tests.support.approval import ApprovalFixture


class ApprovalTests(ApprovalFixture):
    def test_open_is_bound_to_verified_files_and_release_then_hold(self):
        options = ('--backup-root', str(self.root), '--merged-dir', str(self.out),
                   '--catalogue', str(self.catalogue))
        self.command('open-readonly', *options, ok=False)
        self.assertFalse(self.marker.exists())
        with self.running() as get:
            self.assertEqual(get(expected=503)['mode'], 'unavailable')
            self.command('open-readonly', *options, '--confirm-writers-stopped')
            self.assertEqual(get()['mode'],'three-db-readonly')
            self.assertFalse(get()['writes_enabled'])
            self.assertNotIn('服务器维护中'.encode(),get('/'))
            get('/api/overview?lang=zh')
            for retired_path in ('/api/tasks?view=compact', '/api/tasks?view=full', '/api/tasks'):
                self.assertEqual(json.loads(get(retired_path, expected=410))['error'], 'endpoint_retired')
            get('/api/desk/claim','POST',503)
            with self.running('f'*40) as other:
                self.assertEqual(other(expected=503)['mode'], 'unavailable')
            with self.running() as restarted:
                self.assertFalse(restarted()['maintenance'])
            batch = self.marker.parent/json.loads(self.marker.read_bytes())['batch']
            (batch/'catalogue/history.json').write_text('[{}]')
            self.assertEqual(get(expected=503)['mode'], 'unavailable')
            self.command('hold')
            self.assertFalse(self.marker.exists())
            self.assertTrue((batch/'work/goldbach.sqlite3').exists())
            self.assertTrue(get()['maintenance'])

    def test_one_step_write_approval_drain_and_restart_keep_the_same_pair(self):
        (self.parent / 'webhook').write_bytes(b'fixture-webhook')
        (self.parent / 'zhihu-oauth').write_text('{"app_id":"fixture","app_key":"fixture"}')
        options = ('--backup-root', str(self.root), '--merged-dir', str(self.out),
                   '--confirm-writers-stopped')
        binding = self.control / 'phase1-production-writer.json'
        key = self.control / 'ip-count.key'
        self.command('open', *options, ok=False)
        self.assertFalse(binding.exists())
        key.write_bytes(b'k' * 32)
        original = self.snapshot()
        payload = b'{"key":"github-outbound","target":"fixture"}'
        with self.running() as get:
            get('/api/track', 'POST', 503, payload)
            self.command('open', *options)
            self.assertEqual(get()['mode'], 'three-db-readwrite')
            self.assertTrue(get()['writes_enabled'])
            get('/api/track', 'POST', 200, payload)
            get('/auth/zhihu')
            with self.running() as second:
                self.assertEqual(second(expected=503)['mode'], 'unavailable')
                second('/api/track', 'POST', 503, payload)
            with self.running('a' * 40) as other:
                self.assertEqual(other(expected=503)['mode'], 'unavailable')
        work = self.marker.parent / json.loads(binding.read_bytes())['batch'] / 'work'
        with self.running() as restarted:
            self.assertTrue(restarted()['writes_enabled'])
            restarted('/api/tasks?view=compact', expected=410)
            restarted('/api/presence')
            limits = json.loads(restarted('/api/metrics'))['rate_limit']
            self.assertGreater(limits['active_keys'], 0)
            self.command('hold')
            self.assertTrue(restarted()['maintenance'])
            restarted('/api/track', 'POST', 503, payload)
            self.command('open', *options, ok=False)
            self.command('open-readonly', *options, ok=False)
            key.write_bytes(b'x' * 32)
            self.command('open', '--confirm-writers-stopped', ok=False)
            self.assertTrue(restarted()['maintenance'])
            key.write_bytes(b'k' * 32)
            self.command('open', '--confirm-writers-stopped')
            self.assertTrue(restarted()['writes_enabled'])
            resumed = json.loads(restarted('/api/metrics'))['rate_limit']
            self.assertEqual(resumed['mode'], limits['mode'])
            self.assertGreaterEqual(resumed['active_keys'], limits['active_keys'])
            restarted('/api/track', 'POST', 200, payload)
            self.command('hold')
        # A deployment can also revoke a previous SHA before resuming its pair.
        self.command('open', '--confirm-writers-stopped')
        self.command('hold', '--site-sha', 'f' * 40)
        self.assertFalse(json.loads(binding.read_bytes())['enabled'])
        binding.unlink()
        self.command('open', *options, ok=False)
        self.assertFalse(binding.exists())
        with closing(sqlite3.connect(work / 'activity.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT target,total FROM link_click_targets").fetchall(),
                             [('fixture', 2)])
        with closing(sqlite3.connect(work / 'goldbach.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 1)
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(set(self.control.rglob('*.sqlite3')),
                         {work / 'goldbach.sqlite3', work / 'activity.sqlite3'})

    def test_reject_overlapping_output_before_creating_files(self):
        before = set(self.root.rglob('*'))
        self.command('open', '--state-dir', str(self.root / 'state'), '--backup-root', str(self.root),
                     '--merged-dir', str(self.out), '--confirm-writers-stopped', ok=False)
        self.assertEqual(before, set(self.root.rglob('*')))

    def test_damaged_batch_and_broken_approval_never_start_legacy(self):
        with (self.out/'activity.sqlite3').open('ab') as f:
            f.write(b'damage')
        self.command('open-readonly','--backup-root',str(self.root),'--merged-dir',str(self.out),
                     '--catalogue',str(self.catalogue),'--confirm-writers-stopped',ok=False)
        self.assertFalse(self.marker.exists())
        self.marker.write_text('{')
        with self.running() as get:
            self.assertEqual(get(expected=503)['mode'], 'unavailable')
            get('/api/tasks', expected=503)
        self.assertFalse((self.control/'verdicts.sqlite3').exists())
