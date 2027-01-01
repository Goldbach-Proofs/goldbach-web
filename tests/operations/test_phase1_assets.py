"""Offline checks for the external files used by a phase-one writer."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from deploy.web import core_postgres, dep_overlay
from deploy.web.dep_overlay import empty_overlay
from ops import phase1_assets
from ops.phase1_assets import validate_assets


def sha(data):
    return hashlib.sha256(data).hexdigest()


class WriterAssetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.work = self.state / 'work'
        self.catalogue = self.state / 'catalogue'
        self.work.mkdir()
        self.catalogue.mkdir()
        imports = json.dumps({'Conjectures.X': sha(b'x')})
        revision = 'b' * 40
        for name, value in {
            'revision': revision, 'openings.json': '{"x":12}', 'verified-imports.json': imports,
            'proof-base-revision': sha(imports.encode())[:16],
            'dependency-overlay.json': json.dumps(empty_overlay(revision)),
        }.items():
            (self.catalogue / name).write_text(value)
        self.core = self.work / 'goldbach.sqlite3'
        self.db = sqlite3.connect(self.core)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE verified_proofs(entry_file, entry_sha256, files_json,
                submission_id DEFAULT 'sub_demo', module, desk, task_id, decl_name DEFAULT '', ci_backend,
                manifest_json, archived_commit_sha, archived_pr_url, verified_at, archived_at);
            CREATE TABLE submissions(id, state, entry_file, files_json, file_count, total_bytes, bundle_sha256);
            CREATE TABLE jobs(kind, target_id, state);
            INSERT INTO jobs VALUES ('assembly','asm','running'),('verify','old','completed');
            INSERT INTO submissions(id,state) VALUES ('old','accepted');
        """)
        self.cp = self.state / 'control-plane'
        self.proof = self.cp / 'proofs/lean/X.lean'
        self.sub = self.cp / 'submissions/sub_1/lean/X.lean'
        for path in (self.proof, self.sub):
            path.parent.mkdir(parents=True)
            path.write_bytes(b'x')
        self.manifest = json.dumps([dict(path='lean/X.lean', bytes=1, sha256=sha(b'x'))])
        self.bundle = sha(('lean/X.lean\0' + sha(b'x') + '\n').encode())
        with self.db:
            self.db.execute("INSERT INTO verified_proofs(entry_file,entry_sha256,files_json) VALUES ('lean/X.lean',?,?)",
                            (sha(b'x'), self.manifest))
            self.db.execute("INSERT INTO submissions VALUES ('sub_1','running','lean/X.lean',?,1,1,?)",
                            (self.manifest, self.bundle))

    def check(self, env='production'):
        validate_assets(env, self.state, self.work, self.catalogue)

    def test_reads_uncheckpointed_wal_without_changing_data(self):
        wal = self.work / 'goldbach.sqlite3-wal'
        before = self.core.read_bytes(), wal.read_bytes()
        self.check()
        self.check('staging')
        self.assertEqual(before, (self.core.read_bytes(), wal.read_bytes()))
        with self.db:
            self.db.execute("UPDATE verified_proofs SET entry_sha256='bad'")
        with self.assertRaisesRegex(ValueError, 'entry digest'):
            self.check()

    def test_missing_catalogue_inputs_only_allowed_for_local(self):
        for name in ('verified-imports.json', 'openings.json', 'dependency-overlay.json', 'proof-base-revision'):
            with self.subTest(name=name):
                path = self.catalogue / name
                raw = path.read_bytes()
                path.unlink()
                self.check('local')
                for env in ('production', 'staging'):
                    with self.assertRaises(FileNotFoundError):
                        self.check(env)
                path.write_bytes(raw)

    def test_mixed_baselines_and_invalid_metadata_are_rejected(self):
        for name, text in [('verified-imports.json', '{}'), ('openings.json', '{"x":true}'),
                           ('dependency-overlay.json', json.dumps(empty_overlay('f' * 40)))]:
            with self.subTest(name=name):
                path = self.catalogue / name
                original = path.read_bytes()
                path.write_text(text)
                with self.assertRaises(ValueError):
                    self.check()
                path.write_bytes(original)

    def test_missing_and_tampered_files(self):
        for path in (self.proof, self.sub):
            with self.subTest(path=path):
                path.unlink()
                with self.assertRaises(FileNotFoundError):
                    self.check()
                path.write_bytes(b'y')
                with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                    self.check()
                path.write_bytes(b'x')

    def test_assembly_index_never_exempts_local_or_pending_files(self):
        from ops import import_assembly

        root = 'Conjectures.Goldbach.Assembly'
        doc = dict(repo=import_assembly.REPO, owner=103875245, pr=123, approval_id=42,
                   base='a' * 40, head='b' * 40, merge='c' * 40, audit_sha256='d' * 64,
                   assembly_root=root, exports={root + '.Demo': sha(b'demo')}, support={})
        with self.db:
            import_assembly.insert(self.db, doc, doc['exports'] | doc['support'], 123)
            self.db.execute("UPDATE verified_proofs SET manifest_json='not JSON' WHERE submission_id='sub_demo'")
        self.check()
        for path in (self.proof, self.sub):
            path.write_bytes(b'y')
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                self.check()
            path.write_bytes(b'x')
        with self.db:
            self.db.execute("UPDATE submissions SET id=?,files_json=? WHERE id='sub_1'",
                            (f"lib:assembly:{doc['pr']}:{doc['head']}",
                             json.dumps([dict(path='lean/X.lean', sha256=sha(b'x'))])))
        with self.assertRaisesRegex(ValueError, 'manifest entry'):
            self.check()

    def test_rejects_links_and_traversal(self):
        folder = self.proof.parent
        actual = folder.rename(self.state / 'actual')
        folder.symlink_to(actual, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Unsafe asset directory'):
            self.check()
        folder.unlink()
        actual.rename(folder)
        with self.db:
            self.db.execute("UPDATE verified_proofs SET files_json=?",
                            (self.manifest.replace('lean/X.lean', 'lean/../lean/X.lean'),))
        with self.assertRaisesRegex(ValueError, 'Unsafe asset path'):
            self.check()

    def test_pending_precompiled_companions(self):
        def install(*names):
            paths = sorted(['lean/X.lean', *names])
            for name in names:
                (self.sub.parent.parent / name).write_bytes(b'x')
            manifest = json.dumps([dict(path=name, bytes=1, sha256=sha(b'x')) for name in paths])
            bundle = sha(''.join(name + '\0' + sha(b'x') + '\n' for name in paths).encode())
            with self.db:
                self.db.execute("UPDATE submissions SET files_json=?,file_count=?,total_bytes=?,bundle_sha256=? "
                                "WHERE id='sub_1'", (manifest, len(paths), len(paths), bundle))
            return manifest

        base = 'lean/X.olean'
        manifest = install(base)
        self.check()
        self.sub.with_suffix('.olean').write_bytes(b'y')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.check()
        install(base, base + '.private', base + '.server')
        self.check('staging')
        for names in [(base, base + '.server'), ('lean/Y.olean',), (base, 'lean/X.ilean'),
                      (base + '.private', base + '.server'), (base, 'lean/Y.lean')]:
            with self.subTest(names=names), self.assertRaises(ValueError):
                install(*names)
                self.check()
        install(base)
        with self.db:
            self.db.execute("UPDATE submissions SET entry_file=? WHERE id='sub_1'", (base,))
        with self.assertRaisesRegex(ValueError, 'Lean entry'):
            self.check()
        with self.db:
            self.db.execute("UPDATE verified_proofs SET files_json=?", (manifest,))
        with self.assertRaisesRegex(ValueError, 'manifest entry'):
            self.check()

    def test_pending_jobs_and_bundle_metadata(self):
        with self.db:
            self.db.execute("UPDATE submissions SET state='accepted',bundle_sha256='bad' WHERE id='sub_1'")
        self.check()
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES ('verify','sub_1','queued')")
        with self.assertRaisesRegex(ValueError, 'bundle mismatch'):
            self.check()
        with self.db:
            self.db.execute("UPDATE jobs SET target_id='unknown' WHERE state='queued'")
        with self.assertRaisesRegex(ValueError, 'pending submission'):
            self.check()

    def test_racy_recent_files_are_never_cached(self):
        dep_overlay.clear_runtime_proof_imports_cache()
        self.addCleanup(dep_overlay.clear_runtime_proof_imports_cache)
        cache = {}
        # Files just written in setUp are within the 2-second racy window.
        validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
        self.assertEqual(cache, {})

    def test_asset_cache_reuses_non_racy_proofs_and_rejects_mutations(self):
        dep_overlay.clear_runtime_proof_imports_cache()
        self.addCleanup(dep_overlay.clear_runtime_proof_imports_cache)
        conj = self.cp / 'proofs/lean/Conjectures/Goldbach/Cached.lean'
        conj.parent.mkdir(parents=True)
        body = b'import Conjectures.Goldbach.Helper\ntheorem ok : True := trivial\n'
        conj.write_bytes(body)
        manifest = json.dumps([dict(path='lean/Conjectures/Goldbach/Cached.lean', bytes=len(body), sha256=sha(body))])
        with self.db:
            self.db.execute(
                "INSERT INTO verified_proofs(entry_file,entry_sha256,files_json) VALUES ('lean/Conjectures/Goldbach/Cached.lean',?,?)",
                (sha(body), manifest),
            )

        future_ns = time.time_ns() + 10_000_000_000
        cache = {}
        with patch('ops.phase1_assets.time.time_ns', return_value=future_ns):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)

        cached_rels = {rel for (_root, rel) in cache}
        self.assertIn('control-plane/proofs/lean/X.lean', cached_rels)
        self.assertIn('control-plane/proofs/lean/Conjectures/Goldbach/Cached.lean', cached_rels)
        # Pending submission files must never be cached.
        self.assertFalse(any(rel.startswith('control-plane/submissions/') for rel in cached_rels))

        # Second pass with warm cache must skip opening verified proofs while still reading pending submissions.
        opened = []
        orig_open = os.open

        def _spy_open(path, *args, **kwargs):
            opened.append(str(path))
            return orig_open(path, *args, **kwargs)

        with patch('ops.phase1_assets.time.time_ns', return_value=future_ns), \
             patch('ops.phase1_assets.os.open', side_effect=_spy_open):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)

        self.assertFalse(any(p.endswith('Cached.lean') for p in opened))
        self.assertFalse(any(p.endswith('proofs/lean/X.lean') for p in opened))
        self.assertTrue(any('submissions/sub_1/lean/X.lean' in p for p in opened))

        # Warm cache must still reject deletion, tampering, symlinks, and hardlinks immediately.
        conj.unlink()
        with self.assertRaises(FileNotFoundError):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)

        conj.write_bytes(body.replace(b'trivial', b'rfl    '))
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)

        # Symlink parent directory must be rejected even with a warm cache.
        conj.write_bytes(body)
        folder = conj.parent
        moved = folder.rename(self.state / 'moved-goldbach')
        folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Unsafe asset directory'):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
        folder.unlink()
        moved.rename(folder)

        # Hardlink leaf file (st_nlink > 1) must be rejected even with a warm cache.
        hard = self.state / 'hardlink.lean'
        os.link(conj, hard)
        try:
            with self.assertRaisesRegex(ValueError, 'Unsafe asset file'):
                validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
        finally:
            hard.unlink()

        # Symlink leaf file must be rejected even with a warm cache.
        moved_file = conj.rename(self.state / 'moved-cached.lean')
        conj.symlink_to(moved_file)
        with self.assertRaisesRegex(ValueError, 'Unsafe asset file'):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
        conj.unlink()
        moved_file.rename(conj)

    def test_manifest_batches_share_files_and_close_the_snapshot_before_io(self):
        limit = phase1_assets._ASSET_BATCH_SIZE
        shared = json.loads(self.manifest)[0]
        rows = []
        for i in range(limit):
            name = f'lean/Part{i}.lean'
            (self.cp / 'proofs' / name).write_bytes(b'x')
            rows.append((name, sha(b'x'), json.dumps([shared, dict(shared, path=name)])))
        with self.db:
            self.db.executemany('INSERT INTO verified_proofs(entry_file,entry_sha256,files_json) VALUES (?,?,?)', rows)

        # Exercise the PG adapter's cursor contract against the same offline snapshot.
        source = sqlite3.connect(self.core.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(source.close)
        cursors = []

        def execute(sql):
            if cursors:
                cursors[-1].close.assert_called_once()
            raw = source.execute(sql)
            if raw.description is None:
                return raw

            cursor = Mock(wraps=raw, spec=['fetchmany', 'close'])
            cursors.append(cursor)
            return cursor

        db = Mock(wraps=source)
        db.execute.side_effect = execute
        verify_path = phase1_assets._DirChecker.verify_path

        def after_close(checker, relative):
            db.close.assert_called_once()
            return verify_path(checker, relative)

        with patch.object(core_postgres, 'connect', return_value=db) as connect, \
             patch.object(phase1_assets._DirChecker, 'verify_path', after_close), \
             patch.object(phase1_assets, '_verify_file', wraps=phase1_assets._verify_file) as verify:
            self.check()
        connect.assert_called_once_with(self.core, read_only=True)
        self.assertEqual(len(cursors), 2)
        cursors[-1].close.assert_called_once()
        for cursor in cursors:
            for call in cursor.fetchmany.call_args_list:
                self.assertTrue(0 < call.args[0] <= limit)
        # X is shared across proof manifests, but the pending X has its own root.
        self.assertCountEqual([call.args[0] for call in verify.call_args_list], [
            'control-plane/proofs/lean/X.lean', 'control-plane/submissions/sub_1/lean/X.lean',
            *('control-plane/proofs/' + name for name, _, _ in rows),
        ])

        # A conflicting reference in the next batch must not be hidden by deduplication.
        name, _, manifest = rows[-1]
        for change in ({'bytes': 2}, {'sha256': sha(b'y')}):
            with self.subTest(change=change):
                files = json.loads(manifest)
                files[0].update(change)
                with self.db:
                    self.db.execute('UPDATE verified_proofs SET files_json=? WHERE entry_file=?',
                                    (json.dumps(files), name))
                with self.assertRaisesRegex(ValueError, 'digest mismatch: .*X[.]lean'):
                    self.check()

    def test_parallel_batches_bound_outstanding_files_and_publish_only_on_success(self):
        limit = phase1_assets._ASSET_BATCH_SIZE
        folder = self.cp / 'proofs/lean/Conjectures'
        folder.mkdir()
        files = json.loads(self.manifest)
        for i in range(2 * limit):
            path = folder / f'Part{i}.lean'
            path.write_bytes(b'x')
            files.append(dict(path='lean/Conjectures/' + path.name, bytes=1, sha256=sha(b'x')))
        with self.db:
            self.db.execute('UPDATE verified_proofs SET files_json=?', (json.dumps(files),))

        # Count submitted results not yet consumed, even if a worker finishes immediately.
        submitted = consumed = peak = 0

        def consume(results):
            nonlocal consumed
            for result in results:
                consumed += 1
                yield result

        class MeasuredPool(phase1_assets.ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                nonlocal submitted, peak
                submitted += 1
                peak = max(peak, submitted - consumed)
                return super().submit(*args, **kwargs)

            def map(self, *args, **kwargs):
                return consume(super().map(*args, **kwargs))

        # A same-size failure in the final pending file must discard both staged caches.
        self.sub.write_bytes(b'y')
        cache = {('other', 'untouched'): None}
        future_ns = time.time_ns() + 10_000_000_000
        with patch.object(phase1_assets, 'ThreadPoolExecutor', MeasuredPool), \
             patch('ops.phase1_assets.time.time_ns', return_value=future_ns), \
             patch.object(dep_overlay, 'cache_runtime_proof_imports_batch') as publish:
            with self.assertRaisesRegex(ValueError, 'digest mismatch: .*submissions/sub_1/'):
                validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
            self.assertEqual(cache, {('other', 'untouched'): None})
            publish.assert_not_called()
        self.assertEqual(consumed, len(files))
        self.assertLessEqual(peak, limit)

    def test_parallel_asset_validation_and_dep_overlay_priming(self):
        from types import SimpleNamespace

        dep_overlay.clear_runtime_proof_imports_cache()
        self.addCleanup(dep_overlay.clear_runtime_proof_imports_cache)
        proofs_root = self.cp / 'proofs'
        gb_dir = proofs_root / 'lean/Conjectures/Goldbach'
        gb_dir.mkdir(parents=True)

        desks = {'goldbach': SimpleNamespace(gaps={
            'L-base': {'id': 'L-base', 'module': 'Conjectures.Goldbach.Base', 'depends_on': []},
        })}
        rows = []
        for idx in range(40):
            mod = f'P{idx:02d}'
            rel = f'lean/Conjectures/Goldbach/{mod}.lean'
            content = f'import Conjectures.Goldbach.Base\ntheorem t{idx} : True := trivial\n'.encode('utf-8')
            (proofs_root / rel).write_bytes(content)
            manifest = json.dumps([dict(path=rel, bytes=len(content), sha256=sha(content))])
            rows.append((rel, sha(content), manifest))
            desks['goldbach'].gaps[f'L-{mod}'] = {
                'id': f'L-{mod}', 'module': f'Conjectures.Goldbach.{mod}', 'depends_on': [],
            }
        with self.db:
            self.db.executemany('INSERT INTO verified_proofs(entry_file,entry_sha256,files_json) VALUES (?,?,?)', rows)

        future_ns = time.time_ns() + 10_000_000_000
        cache = {}
        with patch('ops.phase1_assets.time.time_ns', return_value=future_ns):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)

        self.assertGreaterEqual(len(cache), 41)

        # dep_overlay must consume the primed header imports without re-opening any of the 40 proofs.
        with patch.object(dep_overlay, 'parse_lean_imports_file', side_effect=AssertionError('unexpected disk read')):
            touched = dep_overlay.apply_runtime_proof_imports(desks, proofs_root)
        self.assertEqual(len(touched['goldbach']), 40)
        self.assertEqual(desks['goldbach'].gaps['L-P39']['depends_on'], ['L-base'])

        # Parallel cache-hit path skips opening all 40 verified proofs.
        opened = []
        orig_open = os.open

        def _spy_open(path, *args, **kwargs):
            opened.append(str(path))
            return orig_open(path, *args, **kwargs)

        with patch('ops.phase1_assets.time.time_ns', return_value=future_ns), \
             patch('ops.phase1_assets.os.open', side_effect=_spy_open):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
        self.assertFalse(any('Conjectures/Goldbach/P' in p for p in opened))

        # Tampering with one of the 40 proofs is still detected under parallel validation.
        (gb_dir / 'P39.lean').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            validate_assets('production', self.state, self.work, self.catalogue, asset_cache=cache)
