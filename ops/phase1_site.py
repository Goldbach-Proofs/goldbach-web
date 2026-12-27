#!/usr/bin/env python3
"""Run on the Compose host. Operate only on the active staging or production release."""
import argparse
import base64
import fcntl
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import socket
import subprocess
import time
import uuid

if __package__:
    from .operator_container import command as operator_command
else:
    from operator_container import command as operator_command


BASE = Path('/opt/goldbach-web-compose')
STAGING_BASE = Path('/var/lib/goldbach-compose')
GATE = '/app/ops/phase1_gate.py'


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def read(*args):
    return subprocess.check_output(args, text=True, timeout=65).strip()


class Site:
    def __init__(self, environment='production'):
        self.env = environment
        self.base = BASE if environment == 'production' else STAGING_BASE
        self.prefix = 'goldbach-prod-' if environment == 'production' else 'goldbach-'
        self.socket = self.base / 'active.sock'
        self.target = self.socket.resolve()
        slot = self.target.parent.name
        require(slot in ('blue', 'green') and self.target == self.base / slot / 'site.sock', '活动槽路径异常')
        self.slot = slot
        self.name = f'{self.prefix}{slot}-web-1'
        info = json.loads(read('docker', 'inspect', self.name))[0]
        self.container = info['Id']
        require(info['State']['Running'], '活动容器未运行')
        mounts = {v['Destination']: Path(v['Source']) for v in info['Mounts']}
        self.app = mounts['/app']
        self.state = mounts['/state']
        self.credentials = mounts.get('/credentials')
        require(self.env != 'staging' or self.credentials is not None, '预发认证目录未挂载')
        self.sha = self.app.name
        self.image = info['Image']
        self.user = info['Config']['User']
        self.network = info['HostConfig']['NetworkMode']
        require(re.fullmatch('[a-f0-9]{40}', self.sha) and self.app == self.base / 'releases' / self.sha,
                '发布路径异常')
        require(mounts['/socket'] == self.target.parent, '容器与活动槽不一致')
        require('SITE_SHA=' + self.sha in info['Config']['Env'] and 'WEB_ENV=' + self.env in info['Config']['Env'],
                '版本或环境异常')

    def active(self):
        require(self.socket.resolve() == self.target and
                read('docker', 'inspect', '--format', '{{.Id}}', self.name) == self.container,
                '槽位或容器已变化，请重新检查')

    def probe(self, path):
        headers = {'User-Agent': 'Goldbach-HealthBot/1.0'}
        if self.env == 'staging':
            token = (self.credentials / 'staging-basic').read_bytes().strip()
            headers['Authorization'] = 'Basic ' + base64.b64encode(token).decode('ascii')
        conn = HTTPConnection('localhost', timeout=60)
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.sock.settimeout(60)
            conn.sock.connect(str(path))
            conn.request('GET', '/health', headers=headers)
            response = conn.getresponse()
            result = json.loads(response.read(65536))
            if response.status == 503 and result.get('mode') == 'unavailable' and result.get('writes_enabled') is False:
                return result
            require(response.status == 200 and result.get('status') == 'ok', '活动版本健康检查失败')
            return result
        finally:
            conn.close()

    def health(self):
        self.active()
        result = self.probe(self.socket)
        require(result.get('environment') == self.env and result.get('site_revision') == self.sha,
                '活动版本或环境异常')
        print('槽位', self.slot, '版本', self.sha, '模式', result.get('mode', '旧版'),
              '允许写入', result.get('writes_enabled', '旧版未提供'))
        return result

    RESTART_HEALTH_TIMEOUT_S = 240

    def restart(self):
        before = self.health()
        self.active()
        subprocess.run(['docker', 'restart', '--time', '30', self.container], check=True)
        deadline = time.monotonic() + self.RESTART_HEALTH_TIMEOUT_S
        while True:
            self.active()
            try:
                current = self.health()
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError, SystemExit):
                if time.monotonic() >= deadline:
                    raise SystemExit('重启后健康检查未通过，请检查活动槽日志')
                time.sleep(1)
                continue
            require(all(current.get(k) == before.get(k) for k in ('mode', 'writes_enabled', 'maintenance')),
                    '重启后服务模式发生变化，请保持停写并检查授权及日志')
            return

    def command(self, args, snapshot, merged):
        # The existing web container has no access to the frozen input paths.
        # Run the exact same image without network, with only /state writable on the host.
        require(re.fullmatch('[1-9][0-9]*:[1-9][0-9]*', self.user), '无法确认 Web 服务账号')
        mounts = {'/snapshot': snapshot, '/merged': merged, '/state': self.state, '/app': self.app}
        paths = [p.resolve(strict=True) for p in mounts.values()]
        for index, path in enumerate(paths):
            require(path.is_dir() and path != Path('/') and ',' not in str(path), '挂载目录异常')
            require(all(not path.is_relative_to(other) for i, other in enumerate(paths) if i != index),
                    '输入、输出、服务状态和代码目录须相互独立')
        require((paths[0] / 'state/control-plane/platform.sqlite3').is_file()
                and (paths[1] / 'report.json').is_file(), '请提供完整停写快照与三库目录')
        cmd = ['docker', 'run', '--rm', '--pull=never', '--network=none', '--cap-drop=ALL',
               '--security-opt=no-new-privileges', '--user', self.user, '--entrypoint', 'python', '-w', '/app']
        for destination, path in zip(mounts, paths):
            suffix = '' if destination == '/state' else ',readonly'
            cmd.extend(['--mount', f'type=bind,src={path},dst={destination}{suffix}'])
        return [*cmd, self.image, *args, '--backup-root', '/snapshot', '--merged-dir', '/merged']

    def maintenance_command(self, args):
        return operator_command(image=self.image, user=self.user, network=self.network,
                                app=self.app, state=self.state, credentials=self.credentials,
                                environment=self.env, sha=self.sha, args=args)

    def change(self, action, snapshot, merged):
        require((self.app / 'ops/phase1_gate.py').is_file(), '请先部署包含维护入口的版本')
        args = ['-B', GATE, action, '--environment', self.env, '--state-dir', '/state',
                '--site-sha', self.sha]
        if action != 'hold':
            current = self.health()
            require(current.get('writes_enabled') is False and
                    current.get('mode') in ('maintenance', 'three-db-readonly', 'unavailable'), '请先确认停写')
            if action == 'open':
                require(current.get('writer_slot_active') is True, '请检查本版镜像、活动槽和 /routing 挂载')
            other = 'green' if self.slot == 'blue' else 'blue'
            running = read('docker', 'ps', '--format', '{{.Names}}').splitlines()
            if f'{self.prefix}{other}-web-1' in running:
                require(snapshot is None and (self.state / f'phase1-{self.env}-writer.json').is_file(),
                        '首次迁移前请停止旧槽')
                info = json.loads(read('docker', 'inspect', f'{self.prefix}{other}-web-1'))[0]
                mounts = {m['Destination']: (Path(m['Source']), m['RW']) for m in info['Mounts']}
                standby = self.probe(self.base / other / 'site.sock')
                sha = standby.get('site_revision', '')
                require(re.fullmatch('[0-9a-f]{40}', sha) and 'SITE_SHA=' + sha in info['Config']['Env']
                        and 'WEB_ENV=' + self.env in info['Config']['Env']
                        and mounts.get('/state') == (self.state, True)
                        and mounts.get('/routing') == (self.base, False)
                        and mounts.get('/socket') == (self.base / other, True)
                        and standby.get('environment') == self.env and standby.get('writer_slot_active') is False
                        and standby.get('writes_enabled') is False, '旧槽身份、路由或停写状态未确认')
            operation = uuid.uuid4().hex
            args.extend(['--confirm-writers-stopped', '--operation-id', operation])
        if snapshot:
            cmd = self.command(args, snapshot, merged)
        else:
            cmd = self.maintenance_command(args)
        self.active()
        expected = {'hold': 'maintenance', 'open-readonly': 'three-db-readonly', 'open': 'three-db-readwrite'}
        try:
            subprocess.run(cmd, check=True)
            result = self.health()
            require(result.get('mode') == expected[action] and result.get('writes_enabled') is (action == 'open'),
                    '切换后状态与预期不符，请检查当前槽和应用日志')
        except (Exception, SystemExit, KeyboardInterrupt):
            # An approved but unhealthy writer must not silently start on a later request.
            if action != 'hold':
                print('放行后未能确认服务，尝试撤销本次授权，保留当前工作集')
                try:
                    rollback = ['-B', GATE, 'hold', '--environment', self.env, '--state-dir', '/state',
                                '--site-sha', self.sha, '--if-operation', operation]
                    subprocess.run(self.maintenance_command(rollback), check=True)
                    check = self.health()
                    require(check.get('mode') == 'maintenance' and check.get('writes_enabled') is False,
                            '无法确认已停写')
                except (Exception, SystemExit) as err:
                    raise SystemExit('放行未确认，不能假定已停写。立即核对活动槽和写入开关，必要时执行 hold') from err
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--environment', choices=('staging', 'production'), default='production')
    parser.add_argument('action', choices=('status', 'hold', 'open', 'open-readonly', 'restart'))
    parser.add_argument('snapshot', nargs='?', type=Path)
    parser.add_argument('merged', nargs='?', type=Path)
    parser.add_argument('--confirm-writers-stopped', action='store_true')
    args = parser.parse_args()
    if args.action in ('open', 'open-readonly'):
        require(args.confirm_writers_stopped, '先排空旧槽和独立写入任务，再加 --confirm-writers-stopped')
        require(bool(args.snapshot) == bool(args.merged), '同时提供快照和三库目录')
        require(args.snapshot or args.action == 'open', '首次只读验收需要快照和三库目录')
        if args.snapshot:
            require(args.snapshot.is_absolute() and args.merged.is_absolute(), '请提供宿主机绝对路径')
    else:
        require(not (args.snapshot or args.merged or args.confirm_writers_stopped), '多余参数')
    if args.action == 'status':
        Site(args.environment).health()
        return
    production = args.environment == 'production'
    lock = (BASE / 'release.lock') if production else (STAGING_BASE / 'control.lock')
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        site = Site(args.environment)
        if args.action == 'restart':
            site.restart()
        else:
            site.change(args.action, args.snapshot, args.merged)


if __name__ == '__main__':
    main()
