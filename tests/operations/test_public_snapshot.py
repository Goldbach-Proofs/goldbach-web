import gzip
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ops.snapshots.snapshot import activate, build, rollback


class SnapshotSwitch(unittest.TestCase):
    def test_corruption_retention_and_rollback(self):
        with tempfile.TemporaryDirectory() as path:
            root=Path(path)
            for epoch in range(1000000000,1000000004):
                with tempfile.TemporaryDirectory(dir=root) as folder:
                    tmp=Path(folder)
                    data=tmp/"public.sqlite"
                    build({"time":epoch,"desks":{"goldbach":{"overview":{}, "rankings":{},
                          "tasks":{},"records":[{"run_id":1,"run_attempt":1}]}}},data)
                    packed=gzip.compress(data.read_bytes())
                    digest=hashlib.sha256(packed).hexdigest()
                    activate(root,tmp,digest,packed)
            live=root/"active.sqlite"
            before=live.readlink()
            self.assertEqual(len(list(root.glob("[0-9]*.sqlite"))),3)
            with tempfile.TemporaryDirectory(dir=root) as folder:
                tmp=Path(folder)
                with self.assertRaisesRegex(ValueError,"SHA-256"):
                    activate(root,tmp,digest,packed[:-1])
                bad=gzip.compress(b"corrupt sqlite")
                with self.assertRaises(sqlite3.DatabaseError):
                    activate(root,tmp,hashlib.sha256(bad).hexdigest(),bad)
                self.assertEqual(before,live.readlink())
                rollback(root,tmp)
                self.assertTrue(live.readlink().name.startswith("1000000002-"))

    def test_changed_pages_growth_and_shrink(self):
        from ops.snapshots.snapshot import apply_delta, make_delta
        original = b"a" * 6144 + b"b" * 4096
        for changed in (original, original[:5100], original + b"c" * 199, b"z" * 10000):
            self.assertEqual(apply_delta(original,make_delta(original,changed)),changed)
