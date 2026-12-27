"""Run an operator command with the active release's image and state."""
from pathlib import Path
import re


def command(*, image, user, network, app, state, credentials, environment, sha,
            args, interactive=False, tty=False):
    if not image or not re.fullmatch(r'[1-9][0-9]*:[1-9][0-9]*', user or ''):
        raise SystemExit('无法确认活动发布镜像与 Web 服务账号')
    cmd = ['docker', 'run', '--rm', '--pull=never', '--read-only',
           '--cap-drop=ALL', '--security-opt=no-new-privileges',
           '--memory=1g', '--pids-limit=160',
           '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m',
           '--label=org.goldbach.role=web-operator', '--network=' + network,
           '--user', user, '--workdir', '/app', '--entrypoint', 'python',
           '--env', 'WEB_ENV=' + environment, '--env', 'SITE_SHA=' + sha,
           '--env', 'STATE_DIRECTORY=/state', '--env', 'CREDENTIALS_DIRECTORY=/credentials']
    if interactive:
        cmd.append('-it' if tty else '-i')
    mounts = [(app, '/app', True), (state, '/state', False)]
    if credentials is not None:
        mounts.append((credentials, '/credentials', True))
    for source, target, readonly in mounts:
        if not source or not Path(source).is_absolute() or str(source) == '/' or ',' in str(source):
            raise SystemExit(f'无效的运维挂载目录: {target}')
        mount = f'type=bind,src={source},dst={target}'
        if readonly:
            mount += ',readonly'
        cmd.extend(['--mount', mount])
    return [*cmd, image, *args]
