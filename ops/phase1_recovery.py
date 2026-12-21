#!/usr/bin/env python3
"""Offline administration of a stopped phase-one writer. Never replace live files."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid

OPS = Path(__file__).resolve().parent
if __package__:
    from . import phase1_writer as writer
    from .postgres_core import workspace as pg_core
    from .sqlite_3db import files
else:
    sys.path[:0] = [str(OPS.parent), str(OPS.parent / 'deploy')]
    import phase1_writer as writer
    from postgres_core import workspace as pg_core
    from sqlite_3db import files


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sync_tree(folder):
    # Ensure the new files and nested directories are durable before publishing a pointer.
    for base, _, names in os.walk(folder, topdown=False):
        for name in names:
            with (Path(base) / name).open('rb') as stream:
                os.fsync(stream.fileno())
        sync_dir(base)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def publish_directory(output, protected):
    out = files.safe_output(Path(output).absolute(), protected)
    for parent in out.parents:
        if any(os.path.lexists(writer.pin_path(parent, e)) for e in ('production', 'staging', 'local')):
            raise ValueError('请在站点状态目录之外创建独立恢复点')
    with tempfile.TemporaryDirectory(dir=out.parent, prefix='.phase1-') as tmp:
        stage = Path(tmp) / 'stage'
        stage.mkdir(mode=0o700)
        yield stage
        sync_tree(stage)
        files.publish(stage, out)
        sync_dir(out.parent)


def inventory(path):
    result = {}
    require(path.is_dir() and not path.is_symlink(), '目录不存在或有链接')
    for child in path.iterdir():
        require(not child.is_symlink(), '拒绝链接文件')
        if child.is_dir():
            for name, digest in inventory(child).items():
                result[child.name + '/' + name] = digest
        else:
            result[child.name] = writer.digest(child)
    return result


def copy_verified(source, dest, expected):
    require(writer.digest(source) == expected, '源文件摘要不符')
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with source.open('rb') as src, dest.open('xb') as out:
        shutil.copyfileobj(src, out, 1024 * 1024)
    require(writer.digest(dest) == expected and writer.digest(source) == expected, '复制期间文件变化')


def clone(root, dest, doc):
    writer.verify_hold(root, doc)
    for name, digest in doc['hashes'].items():
        if name in ('work/' + f for f in writer.DATA_FILES):
            digest = doc['held_hashes'][Path(name).name]
        copy_verified(root / name, dest / name, digest)
    (dest / 'work/fact-graph.sqlite').chmod(0o400)
    return pg_core.materialize(dest / 'work')


def preflight(root):
    # Use the same public catalogue, desk and graph loading path as the maintenance gate.
    search = sys.path[:]
    try:
        sys.path[:0] = [str(OPS), str(OPS.parent / 'deploy')]
        from phase1_gate import load_app
        app = load_app(root, 'http://127.0.0.1')
        for desk in app.DESKS.values():
            app.board_snapshot(desk)
    finally:
        sys.path[:] = search


@contextmanager
def candidate(state, root, doc, *, preview=False, backend=None):
    """One immutable lineage pin, one atomic current pointer. Always leave the service held."""
    batch = uuid.uuid4().hex
    stage = root.parent / batch
    stage.mkdir(mode=0o700)
    binding = writer.writer_path(state, doc['environment'])
    published = False
    try:
        previous_core = pg_core.core_postgres.binding(root / 'work/goldbach.sqlite3')
        clone(root, stage, doc)
        yield stage
        if backend == 'postgresql' or (backend is None and previous_core):
            pg_core.promote(stage / 'work', doc['environment'])
        hashes = writer.pair_hashes(stage, checkpoint=True)
        allowed = {'work/' + name: writer.digest(stage / 'work' / name)
                   for name in (*writer.DATA_FILES, 'fact-graph.sqlite', 'workspace.json')}
        allowed.update({'catalogue/' + k: v for k, v in inventory(stage / 'catalogue').items()})
        require(all(len(Path(k).parts) == 2 for k in allowed), '目录中含未登记的子目录')
        next_doc = dict(doc, batch=batch, origin_batch=writer.pin(doc)['batch'], hashes=allowed,
                        data_ids=writer.data_ids(stage), held_hashes=hashes, site_revision=doc['owner'])
        writer.atomic_json(stage / 'approval.json', next_doc)
        writer.atomic_json(stage / 'previous.json', doc)
        writer.validate_writer(state, next_doc)
        preflight(stage)
        writer.verify_hold(stage, next_doc)
        writer.verify_hold(root, doc)
        require(writer.read_binding(binding, doc['environment']) == doc, '工作集已变化')
        if not preview:
            sync_tree(stage)
            sync_dir(stage.parent)
            # Never remove the candidate if replace succeeded but directory fsync failed.
            published = True
            if previous_core:
                schema, high = doc['held_hashes']['postgres'].split(':')
                pg_core.set_writable(schema, int(high), False, doc['environment'])
            try:
                writer.atomic_json(binding, next_doc)
            except BaseException:
                if previous_core and writer.read_binding(binding, doc['environment']) == doc:
                    pg_core.set_writable(schema, int(high), True, doc['environment'])
                raise
    finally:
        if not published:
            shutil.rmtree(stage)


def _pg_seal(root, doc):
    target = pg_core.core_postgres.binding(root / 'work/goldbach.sqlite3')
    seal = (doc.get('held_hashes') or {}).get('postgres')
    if target is None and seal is None:
        return None
    require(target is not None and isinstance(seal, str) and ':' in seal, 'PostgreSQL 停写回执不完整')
    schema, high = seal.split(':', 1)
    require(schema == target[0] and high.isdigit(), 'PostgreSQL 停写回执与工作区不匹配')
    return schema, int(high)


def revert(state, env):
    binding = writer.writer_path(state, env)
    with writer.maintenance(state, env) as (root, doc):
        require(doc.get('origin_batch') and (root / 'previous.json').is_file(), '当前批次没有可撤销的前一版')
        cur_pg = _pg_seal(root, doc)
        expected_sqlite = {k: doc['hashes']['work/' + k] for k in writer.DATA_FILES}
        actual_sqlite = {k: doc['held_hashes'].get(k) for k in writer.DATA_FILES}
        require(actual_sqlite == expected_sqlite, '本批次已产生写入，禁止撤回到旧批次')
        if cur_pg is not None:
            require((root / 'approval.json').is_file(), '当前批次缺少初始审批回执，禁止撤回')
            approval = json.loads((root / 'approval.json').read_bytes())
            require(
                approval.get('batch') == doc['batch']
                and doc['held_hashes'] == approval.get('held_hashes'),
                '本批次已产生写入，禁止撤回到旧批次',
            )
        else:
            require(set(doc['held_hashes']) == set(writer.DATA_FILES), '本批次已产生写入，禁止撤回到旧批次')
        previous = json.loads((root / 'previous.json').read_bytes())
        require(writer.pin(previous) == writer.pin(doc) and re.fullmatch('[0-9a-f]{32}', previous['batch'])
                and previous['enabled'] is False, '前序批次不匹配')
        old, _ = writer.verify_binding_files(state, previous)
        writer.verify_hold(old, previous)
        prev_pg = _pg_seal(old, previous)
        swapped = False
        try:
            if cur_pg or prev_pg:
                pg_core.swap_writable(env, disable=cur_pg, enable=prev_pg)
                swapped = True
                pg_core.core_postgres.close_pools()
            old, _ = writer.validate_writer(state, previous)
            preflight(old)
            writer.atomic_json(binding, previous)
        except BaseException:
            if swapped and writer.read_binding(binding, env) == doc:
                pg_core.swap_writable(env, disable=prev_pg, enable=cur_pg)
                pg_core.core_postgres.close_pools()
            raise
        return {'reverted_to': previous['batch'], 'enabled': False}


def catalogue(state, env, source, *, preview, plan_sha256=None):
    require(not source.is_symlink(), '请指定独立题库版本目录')
    state = state.resolve(strict=True)
    source = source.resolve(strict=True)
    require(not state.is_relative_to(source) and not source.is_relative_to(state), '题库与状态目录必须分开')
    if __package__:
        from .phase1_catalogue import stage_catalogue
    else:
        from phase1_catalogue import stage_catalogue
    with writer.maintenance(state, env) as (root, doc):
        with candidate(state, root, doc, preview=preview) as stage:
            report = stage_catalogue(stage, source)
            # Hash the files actually staged. SQLite pages and "now" may differ between both runs.
            plan = dict(batch=doc['batch'], pair=doc['held_hashes'], current=doc['hashes'],
                        catalogue=inventory(stage / 'catalogue'), graph=writer.digest(stage / 'work/fact-graph.sqlite'))
            digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            require(preview or digest == plan_sha256, '题库或基础批次与预览不一致，请重新预览')
            report['plan_sha256'] = digest
    return dict(report, preview=preview, enabled=False)


def copy_assets(state, target):
    key = state / 'ip-count.key'
    copy_verified(key, target / key.name, writer.digest(key))
    vault = state / 'control-plane'
    if not os.path.lexists(vault):
        return
    require(vault.is_dir() and not vault.is_symlink(), '附件目录异常')
    for name in ('proofs', 'submissions', 'verified-imports.json'):
        path = vault / name
        dest = target / 'control-plane' / name
        if not os.path.lexists(path):
            continue
        if name == 'verified-imports.json':
            copy_verified(path, dest, writer.digest(path))
            continue
        before = inventory(path)
        dest.mkdir(mode=0o700, parents=True)
        for rel, value in before.items():
            copy_verified(path / rel, dest / rel, value)
        require(before == inventory(path), '复制期间附件发生变化')


def watermarks(work):
    result = {}
    for name, queries in {
        'goldbach.sqlite3': ['SELECT count(*),max(seq) FROM audit_log',
                             'SELECT count(*) FROM ci_v4_events',
                             'SELECT count(*) FROM submissions',
                             'SELECT count(*),max(seq) FROM core_outbox WHERE processed_at IS NULL'],
        'activity.sqlite3': ['SELECT count(*) FROM op_receipts',
                             'SELECT count(*),max(seq) FROM activity_outbox WHERE processed_at IS NULL'],
    }.items():
        with closing(sqlite3.connect((work / name).as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            result[name] = {q: list(db.execute(q).fetchone()) for q in queries}
    return result


def backup(state, env, output):
    state = state.resolve(strict=True)
    with writer.maintenance(state, env) as (root, doc), publish_directory(output, (state,)) as stage:
        data = stage / 'state'
        dest = data / root.relative_to(state)
        exported = clone(root, dest, doc)
        original = doc
        if exported is not None:
            hashes = dict(doc['hashes'])
            for name in ('work/workspace.json','work/goldbach.sqlite3'):
                hashes[name] = writer.digest(dest / name)
            doc = dict(doc, hashes=hashes, held_hashes=writer.pair_hashes(dest, checkpoint=True),
                       data_ids=writer.data_ids(dest))
        copy_assets(state, data)
        if exported is None:
            copy_verified(root / 'approval.json', dest / 'approval.json', writer.digest(root / 'approval.json'))
        else:
            writer.atomic_json(dest / 'approval.json', doc)
        hold = writer.manual_hold_path(state, env)
        if os.path.lexists(hold):
            copy_verified(hold, writer.manual_hold_path(data, env), writer.digest(hold))
        writer.atomic_json(writer.pin_path(data, env), writer.pin(doc))
        writer.atomic_json(writer.writer_path(data, env), doc)
        writer.verify_hold(root, original)
        manifest = dict(format=1, environment=env, batch=doc['batch'], checkpoint=uuid.uuid4().hex,
                        files=inventory(data), watermarks=watermarks(dest / 'work'))
        writer.atomic_json(stage / 'manifest.json', manifest)
        sha = writer.digest(stage / 'manifest.json')
    return {'manifest_sha256': sha, 'checkpoint': manifest['checkpoint'], 'files': len(manifest['files'])}


def verify_backup(source, env, sha):
    require(not source.is_symlink() and source.is_dir(), '备份路径异常')
    source = source.resolve(strict=True)
    manifest = source / 'manifest.json'
    require(writer.digest(manifest) == sha, '备份清单与独立保存的摘要不匹配')
    info = json.loads(manifest.read_bytes())
    data = source / 'state'
    require(info['format'] == 1 and info['environment'] == env and inventory(data) == info['files'],
            '备份文件清单不符或环境不匹配')
    doc = writer.read_binding(writer.writer_path(data, env), env)
    require(doc['batch'] == info['batch'] and not doc['enabled'], '备份批次异常')
    root = writer.working_root(data, doc)
    writer.verify_hold(root, doc)
    require(info['watermarks'] == watermarks(root / 'work'), '恢复点业务记录不匹配')
    return info


def restore(source, env, sha, output):
    """Recover a complete state, never replace a current state or silently open the site."""
    info = verify_backup(source, env, sha)
    with publish_directory(output, (source,)) as stage:
        for name, value in info['files'].items():
            copy_verified(source / 'state' / name, stage / name, value)
        require(inventory(stage) == info['files'], '恢复文件摘要不一致')
        path = writer.writer_path(stage, env)
        doc = writer.read_binding(path, env)
        root = writer.working_root(stage, doc)
        (root / 'work/fact-graph.sqlite').chmod(0o400)
        doc.update(data_ids=writer.data_ids(root), restored_checkpoint=info['checkpoint'])
        writer.atomic_json(path, doc)
        writer.validate_writer(stage, doc)
        preflight(root)
        writer.verify_hold(root, doc)
        verify_backup(source, env, sha)
    return {'restored': info['checkpoint'], 'enabled': False}


def reverse(source, env, sha, output):
    """Produce an independent legacy tree. No slot changes or callback replay."""
    if __package__:
        from .phase1_reverse import export
    else:
        from phase1_reverse import export
    info = verify_backup(source, env, sha)
    data = source / 'state'
    doc = writer.read_binding(writer.writer_path(data, env), env)
    root = writer.working_root(data, doc)
    with publish_directory(output, (source,)) as stage:
        copy_assets(data, stage / 'state')
        cat = stage / 'content/current'
        for name, digest in inventory(root / 'catalogue').items():
            copy_verified(root / 'catalogue' / name, cat / name, digest)
        graph = 'work/fact-graph.sqlite'
        copy_verified(root / graph, cat / 'fact-graph.sqlite', doc['hashes'][graph])
        (cat / 'fact-graph.sqlite').chmod(0o400)
        summary = export(root / 'work', stage / 'state')
        summary.update(checkpoint=info['checkpoint'], backup_sha256=sha, activated=False,
                       notice='仅限隔离验收，先核对在途任务和回调。三库协议记录保留在对应整组备份中。')
        writer.atomic_json(stage / 'reverse-report.json', summary)
        verify_backup(source, env, sha)
    return summary


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest='command', required=True)
    for action in ('backup', 'verify', 'restore', 'reverse', 'plan-catalogue', 'publish-catalogue', 'revert'):
        sub = commands.add_parser(action)
        sub.add_argument('--environment', required=True, choices=('production', 'staging', 'local'))
        if action in ('verify', 'restore', 'reverse'):
            sub.add_argument('--backup', type=Path, required=True)
            sub.add_argument('--manifest-sha256', required=True)
        else:
            sub.add_argument('--state-dir', type=Path, required=True)
        if action in ('backup', 'restore', 'reverse'):
            sub.add_argument('--output', type=Path, required=True)
        if action.endswith('catalogue'):
            sub.add_argument('--catalogue', type=Path, required=True)
        if action == 'publish-catalogue':
            sub.add_argument('--plan-sha256', required=True)
    args = p.parse_args()
    env = args.environment
    try:
        if args.command == 'backup':
            result = backup(args.state_dir, env, args.output)
        elif args.command == 'verify':
            info = verify_backup(args.backup, env, args.manifest_sha256)
            result = dict(checkpoint=info['checkpoint'], files=len(info['files']), verified=True)
        elif args.command in ('restore', 'reverse'):
            func = restore if args.command == 'restore' else reverse
            result = func(args.backup.absolute(), env, args.manifest_sha256, args.output)
        elif args.command == 'revert':
            result = revert(args.state_dir.resolve(strict=True), env)
        else:
            result = catalogue(args.state_dir.resolve(strict=True), env, args.catalogue,
                               preview=args.command == 'plan-catalogue', plan_sha256=getattr(args, 'plan_sha256', None))
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error) as exc:
        p.error(str(exc))


if __name__ == '__main__':
    main()
