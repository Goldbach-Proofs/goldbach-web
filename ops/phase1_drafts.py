#!/usr/bin/env python3
"""Review missing draft parents and preserve the exact records outside a NEW offline input."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

if __package__:
    from . import phase1_recovery as recovery, phase1_writer as writer
    from .sqlite_3db import audit, convert as c, files, schema
else:
    import phase1_recovery as recovery, phase1_writer as writer
    from sqlite_3db import audit, convert as c, files, schema


PLATFORM = 'state/control-plane/platform.sqlite3'
DRAFTS = 'pending_task_drafts'
ARCHIVE = 'orphaned-drafts.json'


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n').encode()


def review(source):
    """Bind approval to the entire frozen input. The console summary contains no draft text."""
    before = recovery.inventory(source)
    platform = source / PLATFORM
    files.require_no_sidecars(platform)
    files.inputs(source / 'state', platform, source / 'content/current/fact-graph.sqlite')
    with c.reader(platform) as db:
        schema.validate(db, 'platform')
        c.require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], '控制库完整性异常')
        violations = db.execute('PRAGMA foreign_key_check').fetchall()
        db.row_factory = sqlite3.Row
        drafts = [dict(row) for row in db.execute("""
            SELECT d.rowid AS source_rowid, d.* FROM pending_task_drafts d
            LEFT JOIN jobs j ON j.id=d.job_id WHERE j.id IS NULL ORDER BY d.job_id
        """)]
        expected = [(DRAFTS, d['source_rowid'], 'jobs', 0) for d in drafts]
        c.require(drafts and Counter(violations) == Counter(expected),
                  '只支持草稿缺少父任务这一类外键异常，或当前无须隔离')
        statements = []
        for d in drafts:
            c.require(isinstance(d['job_id'], str) and d['job_id'] and
                      db.execute('SELECT 1 FROM desks WHERE slug=?', (d['desk'],)).fetchone() and
                      db.execute('SELECT 1 FROM actors WHERE id=?', (d['actor_id'],)).fetchone(),
                      '草稿缺少有效的任务编号、研究桌或作者')
            items = json.loads(d['tasks_json'])
            c.require(isinstance(items, list) and items and isinstance(json.loads(d['routes_json']), list),
                      '草稿内容异常')
            for item in items:
                c.require(isinstance(item, dict) and isinstance(item.get('id'), str) and item['id']
                          and isinstance(item.get('statement'), str) and
                          hashlib.sha256(item['statement'].encode()).hexdigest() == item.get('statement_sha256'),
                          '草稿声明或摘要不符')
                statements.append(item)
        events = [dict(row) for row in db.execute("""
            SELECT e.* FROM ci_v4_events e JOIN pending_task_drafts d ON d.job_id=e.job_id
            LEFT JOIN jobs j ON j.id=d.job_id WHERE j.id IS NULL ORDER BY e.event_id
        """)]
        total = db.execute('SELECT count(*) FROM pending_task_drafts').fetchone()[0]
        published = sum(bool(db.execute('SELECT 1 FROM tasks WHERE id=? OR statement=? LIMIT 1',
                                        (i['id'], i['statement'])).fetchone()) for i in statements)
    archive = dict(version=1, platform_sha256=before[PLATFORM], drafts=drafts, ci_events=events)
    summary = dict(source_drafts=total, retained_drafts=total-len(drafts), archived_drafts=len(drafts),
                   desks=dict(Counter(d['desk'] for d in drafts)), statements=len(statements),
                   distinct_task_ids=len({i['id'] for i in statements}), published_matches=published,
                   ci_events=len(events), drafts_with_events=len({e['job_id'] for e in events}),
                   archive_sha256=hashlib.sha256(encoded(archive)).hexdigest())
    summary['plan_sha256'] = hashlib.sha256(encoded([before, summary])).hexdigest()
    c.require(before == recovery.inventory(source), '复核期间源文件变化')
    return before, archive, summary


def compare_drafts(source, target, archive):
    cols = c.columns(source, DRAFTS)
    sql = f'SELECT {c.fields(cols)} FROM pending_task_drafts'
    restored = Counter(target.execute(sql))
    restored.update(tuple(r[k] for k in cols) for r in archive['drafts'])
    c.require(restored == Counter(source.execute(sql)), '有效草稿和归档合计与原始数据不一致')


def verify(source, output, plan_sha256, core=None):
    before, archive, summary = review(source)
    c.require(plan_sha256 == summary['plan_sha256'], '来源或隔离清单与已复核计划不符')
    c.require(not output.is_symlink() and {p.name for p in output.iterdir()} == {'backup', ARCHIVE},
              '隔离批次目录异常')
    archive_path = output / ARCHIVE
    c.require(writer.digest(archive_path) == summary['archive_sha256'], '草稿归档摘要不符')
    clean = output / 'backup'
    hashes = recovery.inventory(clean)
    c.require(PLATFORM in hashes and {**hashes, PLATFORM: before[PLATFORM]} == before,
              '副本中其他文件发生变化')
    with c.reader(source / PLATFORM) as original, c.reader(clean / PLATFORM) as copy:
        schema.validate(copy, 'platform')
        c.check(copy, '隔离副本')
        compare_drafts(original, copy, archive)
        for table in [*c.tables(original), 'sqlite_sequence']:
            if table == DRAFTS:
                continue
            fields = ['rowid', *c.columns(original, table)]
            c.require(audit.signature(original, table, fields) == audit.signature(copy, table, fields),
                      f'隔离副本改变了 {table}')
        if core is not None:
            files.require_no_sidecars(core)
            core_sha = writer.digest(core)
            with c.reader(core) as merged:
                c.check(merged, '合库成品')
                compare_drafts(original, merged, archive)
                for table in ('jobs', 'ci_v4_events'):
                    fields = c.columns(original, table)
                    c.require(audit.signature(original, table, fields) == audit.signature(merged, table, fields),
                              f'合库成品改变了 {table}')
            files.require_no_sidecars(core)
            c.require(core_sha == writer.digest(core), '验证期间目标库变化')
    c.require(before == recovery.inventory(source) and hashes == recovery.inventory(clean)
              and writer.digest(archive_path) == summary['archive_sha256'], '验证期间文件变化')
    return dict(summary, verified=True, core_verified=core is not None)


def isolate(source, output, plan_sha256):
    before, archive, summary = review(source)
    c.require(plan_sha256 == summary['plan_sha256'], '来源或隔离清单与已复核计划不符')
    with recovery.publish_directory(output, [source]) as stage:
        path = stage / ARCHIVE
        path.write_bytes(encoded(archive))
        path.chmod(0o400)
        c.require(files.digest(path) == summary['archive_sha256'], '归档写入失败')
        clean = stage / 'backup'
        for name, digest in before.items():
            recovery.copy_verified(source / name, clean / name, digest)
        # Only the private clone is writable. Match the exact row identities already archived.
        with closing(sqlite3.connect(clean / PLATFORM)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            for row in archive['drafts']:
                changed = db.execute('DELETE FROM pending_task_drafts WHERE rowid=? AND job_id=? '
                                     'AND NOT EXISTS (SELECT 1 FROM jobs WHERE id=pending_task_drafts.job_id)',
                                     (row['source_rowid'], row['job_id']))
                c.require(changed.rowcount == 1, '待归档草稿已变化')
            c.check(db, '隔离副本')
        result = verify(source, stage, plan_sha256)
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('plan', 'isolate', 'verify'):
        p = commands.add_parser(action)
        p.add_argument('--backup-root', type=Path, required=True)
        if action != 'plan':
            p.add_argument('--output', type=Path, required=True)
            p.add_argument('--plan-sha256', required=True)
        if action == 'verify':
            p.add_argument('--core', type=Path, help='可选，已关闭且无旁文件的合库成品或反向拆库控制库')
    args = parser.parse_args()
    root = args.backup_root.absolute()
    try:
        if args.action == 'plan':
            result = review(root)[2]
        elif args.action == 'isolate':
            result = isolate(root, args.output.absolute(), args.plan_sha256)
        else:
            result = verify(root, args.output.absolute(), args.plan_sha256,
                            args.core.absolute() if args.core else None)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    except (ValueError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
