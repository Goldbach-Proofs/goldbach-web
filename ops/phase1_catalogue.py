"""Append a validated proof snapshot to an unpublished, offline phase-one candidate.

Only phase1_recovery owns the writer lock, lineage and atomic publication. A
failed candidate is disposable. Never run this function against a bound batch.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time

if __package__:
    from . import phase1_assets as assets
    from .sqlite_3db import convert, files, schema
    from deploy.web import dep_overlay, graph
    from deploy.web.control_plane import policy, three_db
    from deploy.web.desk.three_db_lifecycle import Lifecycle
else:
    import phase1_assets as assets
    from sqlite_3db import convert, files, schema
    from web import dep_overlay, graph
    from web.control_plane import policy, three_db
    from web.desk.three_db_lifecycle import Lifecycle


def require(ok, message):
    if not ok:
        raise ValueError(message)


def _object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, '题库 JSON 含重复字段: ' + key)
        result[key] = value
    return result


def _load(folder, name):
    return json.loads(assets._regular(folder, name).read_bytes(), object_pairs_hook=_object)


def _snapshot(source, temp):
    """Pin all inputs before opening either writable database."""
    target = temp / 'catalogue'
    target.mkdir(mode=0o700)
    names = ['revision', 'gaps.json', 'problems.json', 'history.json', 'openings.json',
             'dependency-overlay.json', 'verified-imports.json', 'proof-base-revision', convert.GRAPH]
    if os.path.lexists(source / 'ROADMAP.md'):
        names.append('ROADMAP.md')
    files.require_no_sidecars(source / convert.GRAPH)
    hashes = {n: files.digest(assets._regular(source, n)) for n in names}
    for name, digest in hashes.items():
        dest = (temp if name == convert.GRAPH else target) / name
        shutil.copyfile(assets._regular(source, name), dest)
        require(files.digest(dest) == digest, '复制期间题库发生变化: ' + name)
    files.require_no_sidecars(source / convert.GRAPH)
    require(hashes == {n: files.digest(assets._regular(source, n)) for n in names},
            '复制期间题库发生变化')
    assets._check_catalogue(target)
    return target, hashes[convert.GRAPH]


def _documents(folder):
    gold = _load(folder, 'gaps.json')
    problems = _load(folder, 'problems.json')
    require(isinstance(problems, dict) and 'goldbach' not in problems, '子桌列表无效')
    docs = {'goldbach': gold, **problems}
    seen = set()
    for slug, doc in docs.items():
        require(isinstance(doc, dict) and isinstance(doc.get('gaps'), list), '研究桌格式无效: ' + slug)
        for gap in doc['gaps']:
            key = gap.get('id') if isinstance(gap, dict) else None
            require(isinstance(key, str) and key.strip() and key not in seen, '任务 ID 无效或重复: ' + str(key))
            seen.add(key)
    return docs


def _preserve_dependencies(previous, old, overlay):
    # A matching rebuilt graph alone would also accept a newly edited overlay.
    # Existing task dependencies are immutable in this append-only operation.
    prior = _load(previous, 'dependency-overlay.json') if (previous / 'dependency-overlay.json').exists() else {}
    old_ids = {g['id'] for doc in old.values() for g in doc['gaps']}
    for field in ('extra_depends_on', 'static_reductions', 'cut_imports', 'extra_track_feeds'):
        keys = {r['id'] for r in old['goldbach'].get('tracks', [])} if field == 'extra_track_feeds' else old_ids
        current, before = overlay.get(field, {}), prior.get(field, {})
        require(isinstance(current, dict) and all(isinstance(v, list) for v in current.values()),
                '依赖层格式无效: ' + field)
        require(all(current.get(key, []) == before.get(key, []) for key in keys), '禁止改写已有依赖层: ' + field)


def _graph(temp, docs, verified, overlay):
    """The graph must describe this exact catalogue, including the overlay."""
    expected = temp / 'expected.sqlite'
    problems = {s: d for s, d in docs.items() if s != 'goldbach'}
    graph.build_fact_graph_db(expected, docs['goldbach'], problems, verified, overlay=overlay)
    with convert.reader(temp / convert.GRAPH) as live, convert.reader(expected) as check:
        schema.validate(live, 'fact-graph')
        convert.check(live, 'fact-graph')
        for query in ('SELECT * FROM nodes ORDER BY id', 'SELECT * FROM edges ORDER BY src,dst,kind',
                      "SELECT * FROM meta WHERE key!='built_at' ORDER BY key"):
            require(live.execute(query).fetchall() == check.execute(query).fetchall(),
                    '图谱与题库或依赖层不一致')
    gold, problems = dep_overlay.apply_dependency_overlay(docs['goldbach'], problems, overlay)
    return {'goldbach': gold, **problems}


def _bilingual(field, label):
    require(isinstance(field, dict) and all(isinstance(field.get(lang), str) and field[lang].strip()
                                           for lang in ('zh', 'en')), '缺少双语内容: ' + label)
    return field['zh'], field['en']


def _routes(slug, doc):
    if slug == 'goldbach':
        return {track['id']: track for track in doc.get('tracks', [])}
    return {s.get('route_id') or s.get('route_source') or f'stage-{i+1}': s
            for i, s in enumerate(doc.get('roadmap', []))}


def _add_routes(db, slug, old, doc, new_ids, now):
    before, routes = _routes(slug, old), _routes(slug, doc)
    primary = slug == 'goldbach'
    require(len(routes) == len(doc.get('tracks' if primary else 'roadmap', []))
            and list(routes)[:len(before)] == list(before), '路线重复、被删除或重排: ' + slug)
    memberships = {}
    added = 0
    referenced = {g.get('track') or g.get('route') for g in doc['gaps'] if g['id'] in new_ids}
    for rid, route in routes.items():
        prior = before.get(rid)
        if prior is not None:
            require({k: v for k, v in route.items() if k != 'tasks'} ==
                    {k: v for k, v in prior.items() if k != 'tasks'}, '禁止改写旧路线: ' + rid)
        if not primary:
            old_tasks = (prior or {}).get('tasks', [])
            tasks = route['tasks']
            require(isinstance(tasks, list) and tasks[:len(old_tasks)] == old_tasks, '禁止改写原路线任务')
            for item in tasks[len(old_tasks):]:
                key = item['id']
                _bilingual(item, key)
                require(key in new_ids and key not in memberships, '路线中有未知、重复或历史任务: ' + key)
                memberships[key] = rid
        if prior is not None and rid not in referenced and rid not in memberships.values():
            continue
        registered = db.execute('SELECT status FROM routes WHERE desk=? AND id=?', (slug, rid)).fetchone()
        if registered:
            require(prior is not None and registered[0] == 'approved', '路线与控制面冲突: ' + rid)
            continue
        # Older subdesks only registered their roadmap in JSON. A newly attached
        # task needs this same route in the control-plane API too.
        require(policy.ROUTE_ID_RE.fullmatch(rid), '新增路线 ID 无效: ' + rid)
        if primary:
            zh, en = _bilingual(route['title'], rid)
            desc_zh, desc_en = _bilingual(route['description'], rid)
        else:
            for lang in ('zh', 'en'):
                require(isinstance(route[lang], list) and len(route[lang]) == 2 and
                        all(isinstance(v, str) and v.strip() for v in route[lang]), '路线标题或描述无效')
            (zh, desc_zh), (en, desc_en) = route['zh'], route['en']
        feeds = route.get('feeds') or []
        require(isinstance(feeds, list) and all(k in routes and k != rid for k in feeds), '路线引用无效')
        db.execute("""INSERT INTO routes(desk,id,title_zh,title_en,description_zh,description_en,
                      feeds_json,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                   (slug, rid, zh, en, desc_zh, desc_en, json.dumps(feeds), now))
        added += 1
    return added, routes, memberships


def _add_desk(db, slug, doc, now):
    reserved = (set(schema.SOURCES) - set(schema.DESKS)) | set(policy.RESERVED_DESK_SLUGS)
    require(policy.DESK_SLUG_RE.fullmatch(slug) and re.fullmatch('[a-z]+(?:-[a-z]+)*', slug)
            and slug not in reserved
            and doc['gaps'] and doc.get('roadmap'), '新研究桌名称或任务、路线无效: ' + slug)
    title = _bilingual(doc['title'], slug)
    summary = _bilingual(doc['summary'], slug)
    _bilingual(doc['question'], slug)
    require(isinstance(doc['formula'], str) and doc['formula'].strip(), '新研究桌缺少公式')
    if doc.get('materials'):
        _bilingual(doc.get('background'), slug)
        require(isinstance(doc['materials'], list), '新桌材料格式无效')
        for item in doc['materials']:
            _bilingual(item, slug)
            require(isinstance(item.get('url'), str) and item['url'].strip(), '新桌材料链接无效')
    visibility = doc.get('visibility', 'public')
    require(visibility in ('public', 'reserve'), '研究桌可见性无效')
    db.execute("""INSERT INTO desks(slug,title_zh,title_en,description_zh,description_en,
                  visibility,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
               (slug, *title, *summary, visibility, now, now))
    db.executemany("INSERT INTO desk_sequences(desk,entity,last_id) VALUES(?,?,0)",
                   [(slug, entity) for entity in convert.DESK_KEYS])

def _insert_task(db, slug, gap, route, opened, verified, now):
    key, module, stmt = gap['id'], gap['module'], gap['statement']
    require(policy.TASK_ID_RE.fullmatch(key) and key.startswith('L-' + slug + '-')
            and policy.PROOF_MODULE_RE.fullmatch(module)
            and gap['file'] == policy.module_to_relpath(module),
            '新任务 ID、模块或文件名无效: ' + key)
    require(isinstance(stmt, str) and stmt.strip() and len(stmt) <= policy.MAX_STATEMENT_CHARS
            and '\x00' not in stmt, '任务声明无效: ' + key)
    _bilingual(gap.get('plain_statement'), key)
    require(not db.execute("""SELECT 1 FROM tasks WHERE id=? OR module=? OR file=?
                              UNION ALL SELECT 1 FROM goldbach_task_openings WHERE gap=?
                              UNION ALL SELECT 1 FROM cut_tasks WHERE id=? LIMIT 1""",
                           (key, module, gap['file'], key, key)).fetchone(),
            '与现有任务、历史开题或拆题冲突: ' + key)
    imports = gap.get('imports', [])
    require(isinstance(imports, list) and all(isinstance(s, str) and s.strip() for s in imports),
            '任务 imports 无效: ' + key)
    require(type(gap.get('claims_closed', False)) is bool
            and type(gap.get('challenge_only', False)) is bool
            and type(gap.get('depth', 0)) is int and gap.get('depth', 0) >= 0
            and gap.get('role') in (None, 'lemma', 'target', 'conditional', 'endpoint'),
            '任务状态或角色无效: ' + key)
    try:
        points_base = policy.validate_task_points_base(gap.get('points_base'), is_admin=True)
    except (ValueError, PermissionError) as exc:
        raise ValueError(f'任务初始积分无效: {key}: {exc}') from exc
    require(not gap.get('proved') or module in verified, '任务缺少验证证据: ' + key)
    require(not gap.get('refutation'), '新增题库不接受直接导入反证: ' + key)
    status = 'proved' if module in verified else 'closed' if gap.get('claims_closed') else 'open'
    meta = {k: gap[k] for k in ('plain_statement', 'brief', 'source', 'program', 'role') if k in gap}
    if gap.get('challenge_only'):
        meta['challenge_only'] = True
    resolution = (module, verified[module], 'seed') if status == 'proved' else (None, None, None)
    db.execute("""INSERT INTO tasks(
        id,desk,route_id,module,file,statement,statement_sha256,origin,depth,status,closed_reason,
        points_base,opened_at,depends_on_json,imports_json,metadata_json,author_handle,
        lean_checked_at,resolved_module,resolved_sha256,canonical_submission_id,created_at,updated_at
    ) VALUES(?,?,?,?,?,?,?,'seed',?,?,?,?,?,?,?,?,'seed-import',?,?,?,?,?,?)""",
               (key, slug, route, module, gap['file'], stmt, hashlib.sha256(stmt.encode()).hexdigest(),
                gap.get('depth', 0), status, 'seed_claims_closed' if status == 'closed' else '',
                points_base, opened, json.dumps(gap.get('depends_on', [])), json.dumps(imports), json.dumps(meta),
                now, *resolution, now, now))


def _append(db, old, raw, enriched, openings, verified):
    from graphlib import TopologicalSorter

    now = int(time.time())
    states = dict(db.execute('SELECT slug,visibility FROM desks'))
    has_profiles = bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_profiles'").fetchone()
    )
    dynamic_desks = (
        {row[0] for row in db.execute("SELECT slug FROM desk_profiles WHERE origin='dynamic'")}
        if has_profiles
        else set()
    )
    public_static = {s for s, v in states.items() if v == 'public' and s not in dynamic_desks}
    require(public_static <= old.keys() <= states.keys(),
            '现有题库与控制面桌列表不一致')
    require(list(raw)[:len(old)] == list(old), '禁止删除或重排已有研究桌')
    added = []
    new_tasks = {}
    route_count = 0
    for slug, doc in raw.items():
        prior = old.get(slug, {})
        previous = prior.get('gaps', [])
        require(doc['gaps'][:len(previous)] == previous, '禁止改写、删除或重排历史任务: ' + slug)
        if slug not in old:
            require(slug not in states, '新增研究桌与保留桌冲突: ' + slug)
            _add_desk(db, slug, doc, now)
            added.append(slug)
        else:
            def header(d):
                return {k: v for k, v in d.items() if k not in ('gaps', 'roadmap', 'tracks')}
            require(header(prior) == header(doc), '禁止改写已有研究桌信息: ' + slug)
        pending = enriched[slug]['gaps'][len(previous):]
        count, routes, memberships = _add_routes(db, slug, prior, doc, {g['id'] for g in pending}, now)
        route_count += count
        for gap in pending:
            key = gap['id']
            route = gap.get('track') or gap.get('route') or memberships.get(key)
            require(route in routes and (slug == 'goldbach' or memberships.get(key) == route),
                    '新增任务缺少匹配的路线: ' + key)
            require(key in openings and 0 <= openings[key] <= now, '新增任务缺少有效开题时间: ' + key)
            new_tasks[key] = (slug, route, gap)
    if new_tasks:
        # Some historical IDs have a lease or reward but no surviving task row.
        for sql in ('SELECT gap FROM goldbach_leases', 'SELECT id FROM dynamic_tasks',
                    'SELECT gap FROM additional_proofs', 'SELECT target FROM reward_pools'):
            require(not any(row[0] in new_tasks for row in db.execute(sql)), '新增任务复用了历史记录的 ID')
    known = {r[0] for r in db.execute('SELECT id FROM lifecycle_tasks')}
    dependencies = TopologicalSorter()
    for key, (slug, route, gap) in new_tasks.items():
        deps = gap.get('depends_on', [])
        require(isinstance(deps, list) and all(isinstance(d, str) and (d in known or d in new_tasks)
                                                for d in deps), '任务依赖不存在: ' + key)
        dependencies.add(key, *deps)
        _insert_task(db, slug, gap, route, openings[key], verified, now)
    dependencies.prepare()  # raises CycleError before the transaction commits
    return dict(desks_added=added, tasks_added=len(new_tasks), routes_added=route_count)


def stage_catalogue(root: Path, source: Path) -> dict:
    """Apply only to a private clone made under the phase1_recovery maintenance lock."""
    require(not root.is_symlink() and not source.is_symlink(), '禁止通过链接操作候选批次或源题库')
    root, source = root.resolve(strict=True), source.resolve(strict=True)
    require(not root.is_relative_to(source) and not source.is_relative_to(root)
            and {p.name for p in root.iterdir()} == {'work', 'catalogue'},
            '只接受未绑定的新候选批次，且源题库必须独立')
    work, previous = root / 'work', root / 'catalogue'
    meta = _load(work, 'workspace.json')
    baseline = assets._regular(previous, 'revision').read_text(encoding='ascii').strip()
    old_graph = assets._regular(work, convert.GRAPH)
    files.require_no_sidecars(old_graph)
    require(files.digest(old_graph) == meta['source_sha256'][convert.GRAPH], '候选批次原图谱不符')
    with TemporaryDirectory(dir=root) as folder:
        temp = Path(folder)
        cat, digest = _snapshot(source, temp)
        revision = (cat / 'revision').read_text(encoding='ascii').strip()
        history = _load(cat, 'history.json')
        require(revision != baseline and isinstance(history, list) and history
                and history[-1]['sha'] == revision, '题库版本重复或与发布历史不符')
        old, docs = _documents(previous), _documents(cat)
        openings = _load(cat, 'openings.json')
        verified = _load(cat, 'verified-imports.json')
        overlay = _load(cat, 'dependency-overlay.json')
        for name, incoming in (('openings.json', openings), ('verified-imports.json', verified)):
            if os.path.lexists(previous / name):
                require(_load(previous, name).items() <= incoming.items(), '禁止改写原有开题时间或验证证据')
        _preserve_dependencies(previous, old, overlay)
        enriched = _graph(temp, docs, verified, overlay)
        service = Lifecycle(work)
        require(service._workspace == meta['workspace_id'], '候选批次身份不符')
        with closing(three_db.connect_store(service)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                report = _append(db, old, docs, enriched, openings, verified)
            three_db.sync_task_fences(db, service)
        for path in (service.core_path, service.activity_path):
            with service._db(path) as db:
                db.row_factory = None
                convert.check(db, path.name)
        # No reference to this clone is published until its caller checks the
        # complete pair, loads the site, fsyncs and atomically switches the pin.
        meta.setdefault('initial_graph_sha256', meta['source_sha256'][convert.GRAPH])
        meta['source_sha256'][convert.GRAPH] = digest
        meta['catalogue_revision'] = revision
        metadata = temp / 'workspace.json'
        metadata.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        (temp / convert.GRAPH).chmod(0o400)
        previous.rename(temp / 'old')
        cat.rename(previous)
        (temp / convert.GRAPH).replace(old_graph)
        metadata.replace(work / 'workspace.json')
    return dict(report, revision=revision, previous_revision=baseline, graph_sha256=digest)
