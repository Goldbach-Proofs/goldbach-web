"""Local-only catalogue projection, private staging and fail-closed publication tests."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from deploy import reductions
from deploy.desk import Desk
from deploy.web.control_plane.store import PlatformStore
from deploy.web.dep_overlay import empty_overlay
from deploy.web.desk.three_db import DeskConnection
from deploy.web.desk.three_db_lifecycle import Lifecycle
from deploy.web.graph import build_fact_graph_db
from ops.phase1_catalogue import stage_catalogue
from ops.serve_sqlite_3db import catalogue
from ops.sqlite_3db import convert, files

from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def both(text):
    return dict(en=text, zh=text)


def gap(slug, label):
    module = 'Conjectures.Example.' + label
    return dict(id=f'L-{slug}-{label.lower()}', module=module, file='lean/' + module.replace('.', '/') + '.lean',
                statement='True\n', role='target', track='one', plain_statement=both(label), depends_on=[])


def snapshot(folder, revision, main, problems):
    folder.mkdir(exist_ok=True)
    (folder / 'revision').write_text(revision)
    write(folder / 'history.json', [dict(sha=revision)])
    write(folder / 'gaps.json', main)
    write(folder / 'problems.json', problems)
    write(folder / 'verified-imports.json', {})
    (folder / 'proof-base-revision').write_text(hashlib.sha256(b'{}').hexdigest()[:16])
    write(folder / 'openings.json', {g['id']: 100 for doc in [main, *problems.values()] for g in doc['gaps']})
    overlay = empty_overlay(revision)
    write(folder / 'dependency-overlay.json', overlay)
    build_fact_graph_db(folder / convert.GRAPH, main, problems, {}, overlay=overlay)


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / 'candidate'
        self.work = self.root / 'work'
        self.work.mkdir(parents=True)
        self.old, self.new = self.root / 'catalogue', base / 'incoming'
        raw_copy(self.work)
        info = bootstrap(self.work)
        self.main = dict(gaps=[], tracks=[])
        self.problems = dict(erdos=dict(gaps=[], roadmap=[]))
        snapshot(self.old, 'a' * 40, self.main, self.problems)
        (self.old / convert.GRAPH).rename(self.work / convert.GRAPH)
        info['source_sha256'] = {convert.GRAPH: files.digest(self.work / convert.GRAPH)}
        write(self.work / 'workspace.json', info)

        self.a, self.b = gap('goldbach', 'First'), gap('hilbert', 'Second')
        self.b['depends_on'] = [self.a['id']]
        self.main['gaps'].append(self.a)
        self.main['tracks'].append(dict(id='one', title=both('title'), description=both('summary')))
        self.problems['hilbert'] = dict(
            title=both('Hilbert'), summary=both('summary'), formula='X', question=both('Y'), gaps=[self.b],
            roadmap=[dict(route_source='one', zh=['题', '说明'], en=['Title', 'Desc'],
                          tasks=[dict(id=self.b['id'], **both('Test'))])])
        self.incoming()

    def incoming(self, revision='b'):
        snapshot(self.new, revision * 40, self.main, self.problems)

    def stage(self):
        return stage_catalogue(self.root, self.new)

    def test_incremental_release_binds_both_databases_and_preserves_online_writes(self):
        before = {p.name: files.digest(p) for p in self.new.iterdir()}
        report = self.stage()
        self.assertEqual((report['desks_added'], report['tasks_added'], report['routes_added']),
                         (['hilbert'], 2, 2))
        self.assertEqual({p.name: files.digest(p) for p in self.new.iterdir()}, before)
        self.assertEqual(files.digest(self.work / convert.GRAPH), before[convert.GRAPH])
        self.assertFalse((self.work / convert.GRAPH).stat().st_mode & 0o222)
        self.assertEqual(json.loads((self.work / 'workspace.json').read_bytes())['source_sha256'][convert.GRAPH],
                         before[convert.GRAPH])
        key = self.b['id']
        sha = hashlib.sha256(b'True\n').hexdigest()
        with database(self.work / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM desk_sequences WHERE desk='hilbert' "
                                        "AND last_id=0").fetchone(), (5,))
            self.assertEqual(db.execute("SELECT count(*) FROM goldbach_leases WHERE token_hash='old'").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT opened_at FROM goldbach_task_openings WHERE gap=?", (key,)).fetchone(), (100,))
            self.assertEqual(db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone(), (0,))
            db.row_factory = sqlite3.Row
            rendered = catalogue(db, self.old)
            self.assertEqual(rendered['hilbert']['gaps'], [self.b])
            self.assertEqual([g['id'] for g in rendered['goldbach']['gaps']], [self.a['id'], 'g'])
            db.row_factory = None
            convert.check(db, 'core')
        with database(self.work / convert.ACTIVITY) as db:
            self.assertEqual(db.execute("SELECT status,statement_sha256 FROM task_fences WHERE gap=?", (key,)).fetchone(),
                             ('open', sha))
            self.assertEqual(db.execute("SELECT count(*) FROM op_receipts WHERE kind='platform.task.v1'").fetchone(), (2,))
            convert.check(db, 'activity')
        desk = Desk.from_three_db(self.work, [self.b], b'synthetic', slug='hilbert')
        self.assertEqual(desk.claim(dict(handle='alice', gap=key, token='x'*43), '192.0.2.1', 1000)[0], 201)
        extra = gap('hilbert', 'Third')
        self.problems['hilbert']['gaps'].append(extra)
        self.problems['hilbert']['roadmap'][0]['tasks'].append(dict(id=extra['id'], **both('Third')))
        self.incoming('c')
        self.assertEqual(self.stage()['tasks_added'], 1)
        with database(self.work / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT gap FROM goldbach_leases WHERE desk='hilbert'").fetchone(), (key,))
            self.assertEqual(db.execute("SELECT last_id FROM desk_sequences WHERE desk='hilbert' "
                                        "AND entity='goldbach_leases'").fetchone(), (1,))

    def test_registers_a_reused_legacy_roadmap_route_and_keeps_online_approval(self):
        stage = dict(route_id='one', zh=['标题', '说明'], en=['Stage', 'Details'], tasks=[])
        self.problems['erdos']['roadmap'].append(stage)
        write(self.old / 'problems.json', {'erdos': self.problems['erdos']})
        added = gap('erdos', 'Extra')
        self.problems['erdos']['gaps'].append(added)
        stage['tasks'].append(dict(id=added['id'], **both('Task')))
        self.incoming()
        self.assertEqual(self.stage()['routes_added'], 3)
        with database(self.work / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT id,status FROM routes WHERE desk='erdos'").fetchone(),
                             ('one', 'approved'))

    def test_refuses_changed_or_omitted_history_and_duplicate_revision(self):
        self.stage()
        with self.assertRaisesRegex(ValueError, '版本'):
            self.stage()
        self.a['statement'] = 'False'
        self.incoming('c')
        with self.assertRaisesRegex(ValueError, '历史任务'):
            self.stage()
        del self.problems['erdos']
        self.incoming('d')
        with self.assertRaisesRegex(ValueError, '研究桌'):
            self.stage()
        self.assertEqual((self.old / 'revision').read_text(), 'b'*40)

    def test_even_a_matching_graph_cannot_rewrite_earlier_dependencies(self):
        self.stage()
        self.incoming('c')
        overlay = empty_overlay('c' * 40)
        overlay['extra_depends_on'] = {self.a['id']: [self.b['id']]}
        write(self.new / 'dependency-overlay.json', overlay)
        build_fact_graph_db(self.new / convert.GRAPH, self.main, self.problems, {}, overlay=overlay)
        with self.assertRaisesRegex(ValueError, '已有依赖层'):
            self.stage()
        self.assertEqual((self.old / 'revision').read_text(), 'b'*40)

    def test_new_reserved_desk_has_closed_fence_and_requires_explicit_preview(self):
        self.problems['hilbert']['visibility'] = 'reserve'
        self.incoming()
        self.stage()
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            self.assertNotIn('hilbert', catalogue(db, self.old))
            self.assertIn('hilbert', catalogue(db, self.old, include_desks=('hilbert',)))
        self.assertEqual(Lifecycle(self.work).ticket('hilbert', self.b['id'])['status'], 'closed')
        with database(self.work / convert.ACTIVITY) as db:
            self.assertEqual(db.execute("SELECT status FROM task_fences WHERE desk='hilbert'").fetchone(), ('closed',))

    def test_reserved_desk_names_cannot_shadow_reverse_export_files(self):
        doc = self.problems.pop('hilbert')
        for name in ('platform', 'link-clicks', 'task-display', 'verdicts', 'cuts', 'contributor-links', 'actor-moderation'):
            with self.subTest(name=name):
                self.problems[name] = doc
                self.incoming()
                with self.assertRaisesRegex(ValueError, '研究桌名称'):
                    self.stage()
                del self.problems[name]

    def test_incremental_release_succeeds_with_public_dynamic_desk(self):
        with TemporaryDirectory() as vault:
            store = PlatformStore(vault, three_db_dir=self.work)
            try:
                store.create_desk(
                    {
                        'slug': 'collatz-lab',
                        'title_zh': '考拉兹研究台',
                        'title_en': 'Collatz Research Desk',
                        'question_zh': '3n+1 问题',
                        'question_en': '3n+1 problem',
                        'summary_zh': '摘要',
                        'summary_en': 'Summary',
                        'formula': 'T(n)',
                        'visibility': 'public',
                    },
                    actor_handle='desk-publisher',
                    is_admin=False,
                )
            finally:
                store.close()
        report = self.stage()
        self.assertEqual((report['desks_added'], report['tasks_added'], report['routes_added']),
                         (['hilbert'], 2, 2))
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            docs = catalogue(db, self.old, include_desks=('hilbert',))
            self.assertIn('collatz-lab', docs)
            self.assertIn('hilbert', docs)

    def test_bad_graph_sidecar_link_or_bound_candidate_is_rejected(self):
        graph = self.new / convert.GRAPH
        with database(graph) as db:
            db.execute("DELETE FROM nodes")
        with self.assertRaisesRegex(ValueError, '图谱'):
            self.stage()
        self.incoming()
        sidecar = graph.with_name(graph.name + '-wal')
        sidecar.touch()
        with self.assertRaisesRegex(ValueError, '旁文件'):
            self.stage()
        sidecar.unlink()
        graph.unlink()
        graph.symlink_to(self.work / convert.GRAPH)
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            self.stage()
        (self.root / 'approval.json').touch()
        with self.assertRaisesRegex(ValueError, '未绑定'):
            self.stage()

    def test_rejects_bad_dependencies_collisions_and_routes_and_rolls_back_core(self):
        original = deepcopy(self.b)
        for changes in (dict(depends_on=['missing']), dict(depends_on=[self.b['id']]),
                        dict(file='lean/../outside.lean'), dict(track='missing'),
                        dict(module=self.a['module'], file=self.a['file'])):
            with self.subTest(changes=changes):
                self.b.update(changes)
                self.incoming()
                with self.assertRaises(ValueError):
                    self.stage()
                self.b.update(original)
                with database(self.work / convert.CORE) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone(), (2,))
                    self.assertEqual(db.execute('SELECT count(*) FROM desks').fetchone(), (2,))
                self.assertEqual((self.old / 'revision').read_text(), 'a'*40)

    def test_preserves_source_order_whitespace_role_and_explicit_overrides(self):
        raw = [dict(id=k, statement=k+'\n', file=k, module=k, role=None, depends_on=['original'],
                    claims_closed=True) for k in ('g', 'h')]
        write(self.old / 'gaps.json', dict(gaps=raw))
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            db.execute("UPDATE tasks SET origin='seed', desk='goldbach',status='proved',created_at=1")
            db.execute("UPDATE tasks SET metadata_json=?, depends_on_json=?,created_at=0 WHERE id='h'",
                       (json.dumps(dict(deps_overridden=True, meta_overridden=True, role='endpoint')), '["new"]'))
            result = catalogue(db, self.old)['goldbach']['gaps']
            self.assertEqual(result, [raw[0], dict(raw[1], role='endpoint', depends_on=['new'])])

    def test_moved_seed_uses_frozen_overlay_order_unless_explicitly_overridden(self):
        write(self.old / 'problems.json', dict(erdos=dict(
            gaps=[dict(id='g', file='g', module='g', statement='g', depends_on=[])])))
        overlay = empty_overlay('a' * 40)
        overlay['extra_depends_on'] = {'g': ['left', 'right']}
        write(self.old / 'dependency-overlay.json', overlay)
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            for overridden in (False, True):
                meta = dict(desk_overridden=True, deps_overridden=overridden)
                db.execute("UPDATE tasks SET origin='seed',depends_on_json=?,metadata_json=? WHERE id='g'",
                           (json.dumps(['right', 'left']), json.dumps(meta)))
                row = catalogue(db, self.old)['goldbach']['gaps'][0]
                self.assertEqual(row['depends_on'], ['right', 'left'] if overridden else ['left', 'right'])

    def test_seed_sync_keeps_only_dynamic_edges_after_static_and_overlay(self):
        write(self.old / 'gaps.json', dict(
            gaps=[dict(id='g', file='g', module='g', statement='g', depends_on=['static'])]))
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            db.execute("UPDATE tasks SET origin='seed',depends_on_json=? WHERE id='g'",
                       (json.dumps(['stale', 'h']),))
            self.assertEqual(catalogue(db, self.old)['goldbach']['gaps'][0]['depends_on'], ['static', 'h'])
            overlay = empty_overlay('a' * 40)
            overlay['extra_depends_on'] = {'g': ['extra', 'static']}
            write(self.old / 'dependency-overlay.json', overlay)
            self.assertEqual(catalogue(db, self.old)['goldbach']['gaps'][0]['depends_on'],
                             ['static', 'extra', 'h'])
            self.assertEqual(json.loads(db.execute("SELECT depends_on_json FROM tasks WHERE id='g'").fetchone()[0]),
                             ['stale', 'h'])

    def test_legacy_cut_descriptors_cannot_restore_hidden_or_moved_tasks(self):
        with database(self.work / convert.CORE) as db:
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id='g'")
            for key in ('g', 'h', 'orphan'):
                db.execute("INSERT INTO cut_tasks VALUES('goldbach',?,?)", (key, json.dumps(dict(id=key))))
        with closing(DeskConnection(sqlite3.connect(self.work / convert.CORE), 'goldbach', False)) as scoped:
            keys = reductions.catalogue(scoped, {})
            self.assertNotIn('g', keys)
            self.assertNotIn('h', keys)
            self.assertIn('orphan', keys)

    def test_cut_order_matches_legacy_scan_and_never_crosses_desks(self):
        with database(self.work / convert.CORE) as db:
            for slug, key in [('goldbach', 'z'), ('erdos', 'other'), ('goldbach', 'a')]:
                db.execute('INSERT INTO cut_tasks VALUES(?,?,?)', (slug, key, json.dumps(dict(id=key))))
        with closing(DeskConnection(sqlite3.connect(self.work / convert.CORE), 'goldbach', False)) as scoped:
            self.assertEqual(list(reductions.catalogue(scoped, {}))[-2:], ['z', 'a'])
            self.assertNotIn('other', reductions.catalogue(scoped, {}))

    def test_incremental_release_projects_optional_task_points_base(self):
        self.b['points_base'] = 80
        self.incoming()
        self.stage()
        with database(self.work / convert.CORE) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(
                db.execute("SELECT points_base FROM tasks WHERE id=?", (self.b['id'],)).fetchone()[0],
                80,
            )
            docs = catalogue(db, self.old, include_desks=('hilbert',))
            self.assertEqual(docs['hilbert']['gaps'][0].get('points_base'), 80)
            self.assertNotIn('points_base', docs['goldbach']['gaps'][0])

    def test_incremental_release_rejects_invalid_task_points_base(self):
        self.b['points_base'] = 0
        self.incoming()
        with self.assertRaisesRegex(ValueError, '初始积分'):
            self.stage()
