#!/usr/bin/env python3
"""Publish a new local working set from a verified, closed migration batch."""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.web.desk.three_db_lifecycle import initialize_working_copy, Lifecycle
from ops import verify_sqlite_3db as verify
from ops.sqlite_3db import convert, files, schema

NAMES = (convert.CORE, convert.ACTIVITY, convert.GRAPH)


def snapshot(directory):
    report = directory / 'report.json'
    if directory.is_symlink() or report.is_symlink() or not report.is_file():
        raise ValueError('只接受独立、已完成的离线迁移批次')
    if {p.name for p in directory.iterdir()} != {*NAMES, 'report.json'}:
        raise ValueError('迁移批次存在额外文件、日志或缺失库')
    metadata = json.loads(report.read_text(encoding='utf-8'))
    hashes = {'report.json': files.digest(report)}
    with verify.readonly(directory / convert.CORE) as db:
        points = schema.validate_points(db)
    expected = convert.expected_counts(metadata['sources'], points=points)
    for name in NAMES:
        path = directory / name
        if not path.is_file() or path.is_symlink():
            raise ValueError('禁止通过链接复制数据库')
        checks = metadata['outputs'][name]
        hashes[name] = files.digest(path)
        if (hashes[name] != checks['sha256'] or checks['integrity_check'] != 'ok'
                or checks['foreign_key_violations'] or checks['business_tables'] != expected[name]):
            raise ValueError('成品校验失败 ' + name)
        if name == convert.ACTIVITY:
            with verify.readonly(path) as db:
                actual = verify.objects(db, 'table')
            required = set().union(*(metadata['sources'][key]['tables'] for key in convert.ACTIVITY_SOURCES))
            if actual != required | convert.AUX[name] or len(required) != expected[name]:
                raise ValueError('活动库与来源表清单不一致')
    return hashes


def compare_original_columns(original, candidate):
    """Compare every legacy column and SQLite counter, including duplicates and REAL bits."""
    totals = {}
    for name in NAMES[:2]:
        with verify.readonly(original / name) as a, verify.readonly(candidate / name) as b:
            convert.check(b, name)
            tables = sorted(verify.objects(a, 'table') | {'sqlite_sequence'})
            count = 0
            for table in tables:
                fields = verify.columns(a, table)
                if table == 'device_starts':
                    fields.append('rowid')
                sql = f'SELECT {convert.fields(fields)} FROM {convert.quote(table)}'
                rows = Counter(map(verify.exact_row, a.execute(sql)))
                count += sum(rows.values())
                if rows != Counter(map(verify.exact_row, b.execute(sql))):
                    raise ValueError('初始化改变了已有业务值 ' + table)
            totals[name] = dict(tables_including_sqlite_sequence=len(tables), rows=count)
    if files.digest(original / convert.GRAPH) != files.digest(candidate / convert.GRAPH):
        raise ValueError('图谱副本不一致')
    return totals


def prepare(merged, destination):
    merged = Path(merged).absolute()
    destination = files.safe_output(Path(destination).absolute(), (merged,))
    before = snapshot(merged)
    with files.batch(destination) as stage:
        for name in NAMES:
            shutil.copyfile(merged / name, stage / name)
            if files.digest(stage / name) != before[name]:
                raise ValueError('副本摘要不一致')
        convert.migrate_points(stage / convert.CORE)
        result = initialize_working_copy(stage, confirm_working_copy=True)
        result['original_columns'] = compare_original_columns(merged, stage)
        result['source_sha256'] = before
        Lifecycle(stage)  # Open both connections and verify the shared workspace ID.
        for name in NAMES[:2]:
            with closing(sqlite3.connect((stage / name).as_uri() + '?mode=rw', uri=True)) as db:
                if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                    raise ValueError('无法为工作副本开启 WAL')
        if snapshot(merged) != before:
            raise ValueError('复制期间迁移批次发生变化')
        if {p.name for p in stage.iterdir()} != set(NAMES):
            raise ValueError('工作副本留有未关闭日志')
        (stage / 'workspace.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n',
                                               encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description='从停写的迁移成品创建全新本地三库工作副本')
    parser.add_argument('--merged-dir', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        info = prepare(args.merged_dir, args.output)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print('已创建本地工作副本', args.output.resolve())
    print('未绑定的展示租约', info['unmapped_leases'], '待核题目及租约', len(info['unmapped_tasks']))


if __name__ == '__main__':
    os.umask(0o077)
    main()
