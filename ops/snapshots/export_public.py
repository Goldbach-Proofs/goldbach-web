"""Run on the production host. Only a new allowlisted public document leaves this process."""
import contextlib
import gzip
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ORIGIN = 'https://www.goldbach.tech'
SLUG=re.compile(r'[a-z]+(?:-[a-z]+)*')
def pick(d,keys):return {k:d[k] for k in keys.split() if k in d}
def rank(r):
    v=pick(r,'handle name accepted points latest_accepted_at cuts heartbeat_points provider icon')
    if 'models' in r:v['models']=[rank(m) for m in r['models']]
    return v
def record(r):
    return pick(r,'lemma_id kind verdict run_id run_attempt check_id')
def sanitize_overview(x):
    o=pick(x,'catalogue_revision counts route_counts program_counts panel_counts available')
    o['tracks']=[pick(r,'id title description feeds') for r in x.get('tracks',[])]
    o['results']=[record(r) for r in x.get('results',[])]
    ds=x['desk'];d=pick(ds,'active sessions')
    d['activities']=[pick(r,'at kind lemma_id handle pr run_id') for r in ds.get('activities',[])]
    d['leaderboard']=[rank(r) for r in ds.get('leaderboard',[])]
    d['rankings']=pick(ds['rankings'],'contributors proofs latest_accepted_at all_time_total hour_total')
    for k in ('all_time','hour'):d['rankings'][k]=[rank(r) for r in ds['rankings'].get(k,[])]
    ag=ds.get('agent_rankings',{})
    d['agent_rankings']={k:[rank(r) for r in ag.get(k,[])] for k in ('models','harnesses','providers')}
    if 'totals' in ag:d['agent_rankings']['totals']={k:v for k,v in ag['totals'].items() if type(v) is int}
    o['desk']=d
    return o

def copy_database(db, schema, dst):
    deadline = time.monotonic() + 50

    def poll(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError("snapshot budget exceeded")

    with contextlib.closing(sqlite3.connect(dst)) as target:
        db.backup(target, name=schema, pages=96, progress=poll, sleep=.04)


def backup_pair(source, dest):
    # Start both WAL read snapshots before copying either database. Never use
    # immutable=1 on live files or copy only a main file and miss its WAL.
    core = (source / 'goldbach.sqlite3').as_uri() + '?mode=ro'
    activity = (source / 'activity.sqlite3').as_uri() + '?mode=ro'
    with contextlib.closing(sqlite3.connect(core, uri=True, timeout=.3)) as db:
        db.execute('ATTACH DATABASE ? AS activity', (activity,))
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        db.execute('SELECT (SELECT count(*) FROM main.sqlite_schema), '
                   '(SELECT count(*) FROM activity.sqlite_schema)').fetchone()
        copy_database(db, 'main', dest / 'goldbach.sqlite3')
        copy_database(db, 'activity', dest / 'activity.sqlite3')


def views(server, desks, projection, *, hidden=None):
    output = {}
    for slug in desks:
        desk = server.DESKS[slug]
        board = server.board_snapshot(desk)
        overview = sanitize_overview(server.board_overview(desk, board))
        ranks, agents = server.rankings_snapshot(desk)
        rankings = {k: [rank(r) for r in ranks[k]] for k in ('all_time', 'hour')}
        rankings.update({k: [rank(r) for r in agents.get(k, [])]
                         for k in ('providers', 'models', 'harnesses')})
        compact = server.catalogue_status(desk, board, {'view': 'compact'})
        tasks = pick(compact, 'manifest_sha256 manifest proved resolved refuted claims_closed catalogue_revision')
        assignments = compact['desk']['assignments']
        if hidden is not None:
            # Public verdict history also contains retired and generated tasks
            # absent from today's catalogue. Only exclude explicitly private IDs.
            if any(row[0] in hidden for row in tasks['manifest']):
                raise ValueError('non-public task in public catalogue')
            overview['results'] = [r for r in overview['results'] if r.get('lemma_id') not in hidden]
            overview['desk']['activities'] = [r for r in overview['desk']['activities']
                                              if r.get('lemma_id') not in hidden]
            assignments = {k: v for k, v in assignments.items() if k not in hidden}
        tasks['desk'] = {'assignments': assignments}
        records = []
        with desk.transaction() as conn:
            if hidden is not None or conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                for body, in conn.execute(f'SELECT {projection} FROM verdicts ORDER BY run_id DESC,attempt DESC'):
                    item = record(json.loads(body))
                    if hidden is None or item.get('lemma_id') not in hidden:
                        records.append(item)
        output[slug] = dict(overview=overview, rankings=rankings, records=records, tasks=tasks)
    return output


def bound_views(state, env, tmp):
    import admin_db
    from ops.phase1_gate import load_app
    from web import core_postgres
    from web.board import verdict_summary

    with admin_db.workspace(state, env, write=False) as root:
        work = tmp / 'work'
        work.mkdir()
        backup_pair(root / 'work', work)
        for name in ('workspace.json', 'fact-graph.sqlite'):
            shutil.copyfile(root / 'work' / name, work / name)
        ws_path = work / 'workspace.json'
        ws_doc = json.loads(ws_path.read_bytes())
        is_pg = bool(ws_doc.get('postgres_schema'))
        if is_pg:
            # Force every PG checkout inside the exporter to stay strictly read-only.
            ws_doc['postgres_preview'] = True
            ws_path.write_text(json.dumps(ws_doc, ensure_ascii=False, sort_keys=True) + '\n', encoding='utf-8')
        # The approved catalogue is immutable and checked against the binding.
        (tmp / 'catalogue').symlink_to(root / 'catalogue', target_is_directory=True)
        try:
            app = load_app(tmp, ORIGIN)
            core_file = work / 'goldbach.sqlite3'
            pg = core_postgres.connect(core_file, read_only=True)
            with contextlib.closing(pg or sqlite3.connect(core_file.as_uri() + '?mode=ro', uri=True)) as db:
                hidden = {row[0] for row in db.execute(
                    "SELECT t.id FROM tasks t LEFT JOIN desks d ON d.slug=t.desk "
                    "WHERE t.visibility IS NOT 'public' OR d.visibility IS NOT 'public'")}
            return views(app, app.DESKS, verdict_summary(manifest=False), hidden=hidden)
        finally:
            if is_pg:
                core_postgres.close_pools()


def legacy_views(source, app, tmp):
    import admin_db
    catalog_link = Path(os.environ['PRODUCTION_CATALOGUE'])
    catalogue = catalog_link.resolve(strict=True)
    desks = ['goldbach', *json.loads((catalogue / 'problems.json').read_bytes())]
    if not all(SLUG.fullmatch(s) for s in desks):
        raise ValueError('invalid desk slug')
    state, cred = tmp / 'state', tmp / 'dummy'
    state.mkdir()
    cred.mkdir()
    (cred / 'webhook').write_bytes(os.urandom(32).hex().encode())
    os.environ.update(STATE_DIRECTORY=str(state), CREDENTIALS_DIRECTORY=str(cred),
                      GOLDBACH_TEST_DATA=str(catalogue), PUBLIC_ORIGIN=ORIGIN)
    os.environ.pop('GOLDBACH_GITHUB_CLIENT_ID', None)
    for slug in [*desks, 'task-display']:
        name = ('verdicts' if slug == 'goldbach' else slug) + '.sqlite3'
        path = admin_db.legacy_path(source / name)
        if path.exists():
            with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.3)) as db:
                db.execute('PRAGMA query_only=ON')
                copy_database(db, 'main', state / name)
    spec = importlib.util.spec_from_file_location('server', app / 'server.py')
    server = importlib.util.module_from_spec(spec)
    server.DATA_SNAPSHOT = catalogue
    spec.loader.exec_module(server)
    output = views(server, desks, server.verdict_summary(manifest=False))
    if catalog_link.resolve() != catalogue or admin_db.managed(source):
        raise ValueError('catalogue or database binding changed during export')
    return output


def main():
    os.umask(0o077)
    source = Path(os.environ['PRODUCTION_STATE']).resolve(strict=True)
    app = Path(os.environ['PRODUCTION_APP']).resolve(strict=True)
    # snapshot.py deliberately launches with -I. Resolve code from the deployed
    # release, even if the snapshot runner itself lives in a different directory.
    sys.path[:0] = [str(app), str(app.parent), str(app.parent / 'ops')]
    import admin_db
    tmp_root = os.environ.get('TMPDIR') or ('/dev/shm' if Path('/dev/shm').is_dir() else None)
    with tempfile.TemporaryDirectory(prefix='gb-public-', dir=tmp_root) as tmp:
        if admin_db.managed(source):
            output = bound_views(source, 'production', Path(tmp))
        else:
            output = legacy_views(source, app, Path(tmp))
    if not output['goldbach']['records'] or not output['goldbach']['rankings']['all_time']:
        raise ValueError('empty public snapshot')
    document = {'v': 1, 'time': int(time.time()), 'desks': output}
    data = json.dumps(document, ensure_ascii=False, separators=(',', ':')).encode()
    if len(data) >= 96 * 1024**2:
        raise ValueError('public snapshot too large')
    sys.stdout.buffer.write(gzip.compress(data, compresslevel=3, mtime=0))


if __name__ == '__main__':
    main()
