"""Host command tests use fake Docker metadata and temporary directories only."""
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from ops import phase1_site as site
from ops.phase1_writer import owns_socket


class SiteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = root = Path(temp.name).resolve()
        self.app = root / 'releases' / ('a' * 40)
        self.snapshot = root / 'freeze'
        self.merged = root / 'merged'
        for name in (self.app / 'ops/phase1_gate.py', root / 'blue/site.sock',
                     self.snapshot / 'state/control-plane/platform.sqlite3', self.merged / 'report.json'):
            name.parent.mkdir(parents=True)
            name.touch()
        (root / 'state').mkdir()
        self.link = root / 'active.sock'
        self.link.symlink_to('blue/site.sock')
        self.old_running = False
        self.commands = []
        self.mode = 'maintenance'
        for mock in (patch.object(site, 'BASE', root), patch.object(site.Site, 'probe', side_effect=self.probe),
                     patch.object(site, 'read', self.read),
                     patch.object(site.subprocess, 'run', self.run_command)):
            mock.start()
            self.addCleanup(mock.stop)
        self.site = site.Site()

    def read(self, *args):
        if args[1] == 'ps':
            return 'goldbach-prod-green-web-1' if self.old_running else ''
        if '--format' in args:
            return 'exact-id'
        mounts = {'/app': self.app, '/state': self.base / 'state', '/socket': self.base / 'blue'}
        return json.dumps([dict(Id='exact-id', Image='pinned-image', State=dict(Running=True),
                                Config=dict(User='1001:1001', Env=['WEB_ENV=production', 'SITE_SHA=' + self.app.name]),
                                HostConfig=dict(NetworkMode='host'),
                                Mounts=[dict(Destination=k, Source=str(v)) for k, v in mounts.items()])])

    def probe(self, path):
        return dict(environment='production', site_revision=self.app.name, status='ok', mode=self.mode,
                    writer_slot_active=path == self.link, writes_enabled=self.mode == 'three-db-readwrite')

    def run_command(self, cmd, check):
        self.assertTrue(check)
        self.commands.append(cmd)
        if 'open' in cmd:
            self.mode = 'three-db-readwrite'
        if 'hold' in cmd:
            self.mode = 'maintenance'

    def test_open_hold_resume_and_restart(self):
        self.site.change('open', self.snapshot, self.merged)
        cmd = self.commands[0]
        self.assertIn('--network=none', cmd)
        self.assertIn('pinned-image', cmd)
        self.assertIn('--confirm-writers-stopped', cmd)
        self.assertEqual(sum(x.endswith(',readonly') for x in cmd), 3)
        self.assertTrue(any(x.endswith('dst=/state') for x in cmd))
        self.site.change('hold', None, None)
        self.site.change('open', None, None)
        for command in self.commands[1:]:
            self.assertEqual(command[:3], ['docker', 'run', '--rm'])
            self.assertIn('--network=host', command)
            self.assertIn('--memory=1g', command)
            self.assertIn('pinned-image', command)
            self.assertIn(f'type=bind,src={self.site.state},dst=/state', command)
            self.assertNotIn('--backup-root', command)
        self.site.restart()
        self.assertEqual(self.commands[-1][-1], 'exact-id')

    def test_refuse_old_writers_overlapping_inputs_or_slot_change(self):
        self.old_running = True
        with self.assertRaises(SystemExit):
            self.site.change('open', self.snapshot, self.merged)
        self.old_running = False
        with self.assertRaises(SystemExit):
            self.site.change('open', self.snapshot, self.snapshot)
        self.link.unlink()
        self.link.symlink_to('green/site.sock')
        with self.assertRaises(SystemExit):
            self.site.restart()
        self.assertEqual(self.commands, [])

    def test_manual_reopen_with_a_fenced_standby(self):
        self.old_running = True
        (self.site.state / 'phase1-production-writer.json').touch()
        standby = dict(Config=dict(Env=['WEB_ENV=production', 'SITE_SHA=' + self.app.name]),
            Mounts=[dict(Destination=d, Source=str(src), RW=rw) for d, src, rw in [
                ('/routing', self.base, False), ('/state', self.site.state, True), ('/socket', self.base/'green', True)]])
        read = lambda *args: json.dumps([standby]) if args[:3] == ('docker', 'inspect', 'goldbach-prod-green-web-1') else self.read(*args)
        with patch.object(site, 'read', side_effect=read):
            self.site.change('open', None, None)
            self.site.change('hold', None, None)
            standby['Mounts'][0]['RW'] = True
            with self.assertRaises(SystemExit):
                self.site.change('open', None, None)
        self.assertEqual(self.mode, 'maintenance')

    def test_staging_uses_its_own_container_environment_and_gate(self):
        def inspect(*args):
            if args == ('docker', 'inspect', 'goldbach-blue-web-1'):
                info, = json.loads(self.read(*args))
                info['Config']['Env'][0] = 'WEB_ENV=staging'
                info['HostConfig']['NetworkMode'] = 'stage-db-net'
                info['Mounts'].append(dict(Destination='/credentials', Source=str(self.base/'credentials')))
                return json.dumps([info])
            return self.read(*args)
        with patch.object(site, 'STAGING_BASE', self.base), patch.object(site, 'read', side_effect=inspect):
            staging = site.Site('staging')
            with patch.object(staging, 'probe', return_value=dict(environment='staging', site_revision=self.app.name,
                                                                  mode='maintenance', writes_enabled=False)):
                staging.change('hold', None, None)
        cmd = self.commands[-1]
        self.assertEqual(cmd[cmd.index('--environment') + 1], 'staging')
        self.assertIn('--network=stage-db-net', cmd)
        self.assertIn(f'type=bind,src={self.base / "credentials"},dst=/credentials,readonly', cmd)
        self.assertEqual(staging.name, 'goldbach-blue-web-1')

    def test_approval_is_revoked_if_runtime_stays_closed(self):
        with patch.object(self.site, 'health', return_value={'mode': 'maintenance', 'writes_enabled': False, 'writer_slot_active': True}):
            with self.assertRaises(SystemExit):
                self.site.change('open', self.snapshot, self.merged)
        self.assertIn('hold', self.commands[-1])
        self.assertEqual(self.mode, 'maintenance')

    def test_error_after_open_revokes_only_that_operation(self):
        def fail_after_write(cmd, check):
            self.run_command(cmd, check)
            if 'open' in cmd:
                raise OSError('lost command reply')

        with patch.object(site.subprocess, 'run', fail_after_write), self.assertRaises(OSError):
            self.site.change('open', self.snapshot, self.merged)
        grant, revoke = self.commands
        self.assertEqual(revoke[:3], ['docker', 'run', '--rm'])
        self.assertEqual(grant[grant.index('--operation-id') + 1], revoke[revoke.index('--if-operation') + 1])
        self.assertEqual(self.mode, 'maintenance')

    def test_restart_checks_read_write_mode(self):
        for mode, flag in (('maintenance', False), ('three-db-readwrite', False)):
            with patch.object(self.site, 'health', side_effect=[
                    dict(mode='three-db-readwrite', writes_enabled=True),
                    dict(mode=mode, writes_enabled=flag)]), self.assertRaises(SystemExit):
                self.site.restart()

    def test_restart_retries_transient_socket_and_boot_errors(self):
        ok = dict(mode='three-db-readwrite', writes_enabled=True, maintenance=False)
        with patch.object(self.site, 'health', side_effect=[
                ok,
                FileNotFoundError('socket booting'),
                ConnectionRefusedError('socket not listening'),
                SystemExit('活动版本健康检查失败'),
                ok]), patch.object(site.time, 'sleep') as sleep:
            self.site.restart()
        self.assertEqual(sleep.call_count, 3)

    def test_refuse_unconfirmed_open_before_docker(self):
        with patch.object(site, 'Site') as factory, patch('sys.argv', ['site', 'open']):
            with self.assertRaises(SystemExit):
                site.main()
            factory.assert_not_called()

    def test_retired_socket_loses_permission_even_without_analytics(self):
        with socket.socket(socket.AF_UNIX) as sock:
            path = self.base / 'blue/site.sock'
            path.unlink()
            sock.bind(str(path))
            own = path.stat()
            self.assertTrue(owns_socket(self.link, own))
            self.link.unlink()
            self.assertFalse(owns_socket(self.link, own))
            (self.base / 'green').mkdir()
            (self.base / 'green/site.sock').touch()
            self.link.symlink_to('green/site.sock')
            self.assertFalse(owns_socket(self.link, own))
