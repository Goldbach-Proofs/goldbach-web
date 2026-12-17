"""Offline checks for the external files used by a phase-one writer."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from deploy.web.dep_overlay import empty_overlay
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
            CREATE TABLE verified_proofs(entry_file, entry_sha256, files_json);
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
            self.db.execute("INSERT INTO verified_proofs VALUES ('lean/X.lean',?,?)", (sha(b'x'), self.manifest))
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
