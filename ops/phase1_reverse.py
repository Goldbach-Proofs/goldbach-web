"""Project a verified stopped backup back into the legacy layout, never the live directory."""
from collections import Counter
from contextlib import closing
import re
import sqlite3

if __package__:
    from .sqlite_3db import audit, convert as c, schema
else:
    from sqlite_3db import audit, convert as c, schema


# These columns coordinate work across the two writable databases. Only the
# matched three-database backup can represent them. All business fields must fit.
_WORKSPACE_COLUMNS = {
    'tasks': {'task_rev', 'closing_event'},
    'goldbach_leases': {'task_rev'},
    'task_display_leases': {'task_rev'},
    'submissions': {'priority'},
}


def split_database(target, db_path, path, name, desk, totals):
    with closing(sqlite3.connect(path, uri=True)) as out:
        out.execute('PRAGMA foreign_keys=ON')
        known = name in schema.ALL_SOURCES
        mapping_name = name if known else 'verdicts'
        telemetry = (schema.has_telemetry(target, 'goldbach_leases') if desk else
                     name == 'platform' and schema.has_telemetry(target, 'submissions'))
        if known:
            # Rebuild a complete usable desk even if the original lazy schema
            # lacked verdicts. It may have received its first verdict since.
            schema.create_empty(
                out, name, include_recovery=True, include_open_gap=bool(desk),
                include_account_views=name == 'page-views' and 'account_views_daily' in c.tables(target),
                include_client_views=name == 'page-views' and 'client_views_daily' in c.tables(target),
                include_click_targets=name == 'link-clicks' and schema.has_click_targets(c.tables(target)),
                include_mirrored_logos=name == 'contributor-links' and 'mirrored_cdn_logos' in c.tables(target),
                include_desk_profiles=name == 'platform' and 'desk_profiles' in c.tables(target),
                include_hard_flags=name == 'platform' and schema.has_hard_flags(c.tables(target)),
                include_agent_exchange=name == 'platform' and schema.has_agent_exchange(c.tables(target)),
                include_task_ratings=name == 'platform' and schema.has_task_ratings(c.tables(target)),
                include_telemetry=telemetry,
            )
        else:
            # A desk introduced after cutover has no retired legacy-only tables.
            c.require(desk and desk == name, '未知旧库')
            sections = schema._sections()
            for section in ('desk', 'accepted_lemma', 'recovery'):
                out.executescript(sections[section])
            if telemetry:
                out.executescript(sections['lease-telemetry'])
        if desk and schema.has_points(c.tables(target)):
            schema.create_points(out)
        water = (dict(target.execute('SELECT entity,last_id FROM desk_sequences WHERE desk=?', (desk,)))
                 if desk else c.sequences(target))
        if desk:
            c.require(water.keys() == c.DESK_KEYS.keys(), '缺少研究桌序列')
        out.execute('ATTACH DATABASE ? AS merged', (c.uri(db_path),))
        with out:
            out.execute('BEGIN')
            out.execute('PRAGMA defer_foreign_keys=ON')
            for table in c.tables(out):
                dest, old, new = c.mapping(out, mapping_name, table)
                required = (set(new) - {'rowid'}) | ({'desk'} if desk else set())
                # Include generated columns too, so a future business extension
                # cannot silently disappear from an otherwise valid legacy table.
                columns = {row[1] for row in target.execute(f'PRAGMA table_xinfo({c.quote(dest)})')}
                c.require(required <= columns <= required | _WORKSPACE_COLUMNS.get(dest, set()),
                          f'{name}.{table} 字段不能无损投影')
                where = ' WHERE desk=?' if desk else ''
                # Desk views page cuts in creation order, independently of their text keys.
                if table in ('cut_tasks', 'tasks'):
                    where += ' ORDER BY rowid'
                out.execute(f'INSERT INTO main.{c.quote(table)} ({c.fields(old)}) '
                            f'SELECT {c.fields(new)} FROM merged.{c.quote(dest)}{where}', (desk,) if desk else ())
                if table in water and table not in ('goldbach_leases', 'reward_pools'):
                    c.set_sequence(out, table, water[table])
        out.execute('DETACH DATABASE merged')
        c.check(out, name)
        if known:
            schema.validate(out, name)
        for table in c.tables(out):
            dest, old, new = c.mapping(out, mapping_name, table)
            actual = audit.signature(out, table, old)
            c.require(actual == audit.signature(target, dest, new, desk), f'{name}.{table} 逐值检查失败')
            totals[dest] += actual[0]
        if desk:
            for table in ('posted_reward_shares', 'public_reward_pools'):
                cols = c.columns(out, table)
                c.require(audit.signature(out, table, cols) == audit.signature(target, table, cols, desk),
                          f'{name}.{table} 奖励视图不匹配')
        restored = c.high_water(out, mapping_name)
        for table, record in restored.items():
            c.require(record['last_id'] == water.get(table, 0), f'{name}.{table} 序列不能无损恢复')


def export(work, state):
    """Legacy business columns only. The matched full backup retains the entire protocol journal."""
    summary = {}
    with c.reader(work / c.CORE) as core:
        schema.validate_points(core)
        schema.validate_agent_exchange(core)
        schema.validate_task_ratings(core)
        slugs = {row[0] for row in core.execute('SELECT slug FROM desks')}
        c.require('goldbach' in slugs, '主桌缺失')
        reserved = (set(schema.ALL_SOURCES) - set(schema.ALL_DESKS)) | {'verdicts', 'control-plane', 'activity'}
        c.require(all(re.fullmatch('[a-z]+(?:-[a-z]+)*', slug) and slug not in reserved for slug in slugs),
                  '研究桌无法安全映射到旧文件名')
        c.require(not core.execute('SELECT 1 FROM lifecycle_tasks WHERE closing_event IS NOT NULL LIMIT 1').fetchone(),
                  '请先完成在途关题操作')
        summary['jobs_to_reconcile'] = core.execute(
            "SELECT count(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
        summary['submissions_to_reconcile'] = core.execute(
            "SELECT count(*) FROM submissions WHERE state IN ('queued','running')").fetchone()[0]
    for file, stores, metadata in (
        (c.CORE, ('platform', *c.EXTRA_CORE), {'desk_sequences', 'core_outbox', 'lifecycle_workspace', 'lifecycle_cut_tasks'}),
        (c.ACTIVITY, c.ACTIVITY_SOURCES, {'activity_outbox', 'op_receipts', 'lifecycle_workspace', 'task_fences'}),
    ):
        totals = Counter()
        with c.reader(work / file) as db:
            c.check(db, file)
            outbox = 'core_outbox' if file == c.CORE else 'activity_outbox'
            c.require(not db.execute(f'SELECT 1 FROM {outbox} WHERE processed_at IS NULL LIMIT 1').fetchone(),
                      '尚有未处理的跨库操作，请先完成恢复并重新备份')
            pairs = [(name, None) for name in stores]
            if file == c.CORE:
                pairs += [('verdicts' if slug == 'goldbach' else slug, slug) for slug in sorted(slugs)]
            for name, desk in pairs:
                parent = state / 'control-plane' if name == 'platform' else state
                parent.mkdir(parents=True, exist_ok=True)
                path = parent / (name + '.sqlite3')
                c.require(not path.exists(), '回退文件冲突')
                split_database(db, work / file, path, name, desk, totals)
            for table in set(c.tables(db)) - metadata:
                count = db.execute(f'SELECT count(*) FROM {c.quote(table)}').fetchone()[0]
                c.require(table in totals and count == totals[table], f'{table} 存在未投影记录')
            summary[file] = {'files': len(pairs), 'rows': sum(totals.values()), 'business_tables': len(totals)}
    return summary
