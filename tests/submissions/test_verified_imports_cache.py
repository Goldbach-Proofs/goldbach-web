"""Public index representations belong to one immutable catalogue and one live overlay."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from deploy.web.control_plane.store import PlatformStore, policy
from deploy.web.verified_imports import VerifiedImports


class VerifiedImportsTests(unittest.TestCase):
    def assert_representation(self, response, expected, *, compressed=False):
        raw, etag = response
        self.assertEqual(etag, '"' + hashlib.sha256(raw).hexdigest() + '"')
        self.assertEqual(gzip.decompress(raw) if compressed else raw, expected)

    def test_preserve_snapshot_without_overlay(self):
        for snapshot in (None, b'{ "Old": "base" }\n'):
            cache = VerifiedImports(snapshot)
            store = Mock()
            store.get_verified_imports_bytes.return_value = b"{}\n"
            for service in (None, store):
                for compress in (False, True):
                    self.assert_representation(cache.response(service, compress=compress),
                                               snapshot or b"{}", compressed=compress)
            store.overview.assert_not_called()

    def test_replacement_and_removal_refresh_gzip_and_raw_immediately(self):
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            base = b'{"A":"s","X":"initial"}'
            cache = VerifiedImports(base)
            self.assert_representation(cache.response(store, compress=False), base)
            for number, value in enumerate(("abc", "different")):
                overlay = {"X": value, "Y": str(number)}
                expected = (json.dumps({"A": "s", **overlay}, sort_keys=True, indent=2) + "\n").encode()
                replacement = Path(tmp) / "overlay.next"
                replacement.write_text(json.dumps(overlay), encoding="utf-8")
                replacement.replace(store.verified_index_path)
                zipped = cache.response(store, compress=True)
                self.assert_representation(zipped, expected, compressed=True)
                self.assertIs(zipped, cache.response(store, compress=True))
                plain = cache.response(store, compress=False)
                self.assert_representation(plain, expected)
                self.assertNotEqual(plain[1], zipped[1])
            store._rebuild_verified_index()
            self.assert_representation(cache.response(store, compress=True), base, compressed=True)

    def test_generations_and_error_fallback_do_not_leak_or_pin_stale_entries(self):
        left, right = VerifiedImports(b'{"L":"a"}'), VerifiedImports(b'{"R":"b"}')
        store = Mock()
        read = store.get_verified_imports_bytes
        read.side_effect = [b'{"X":"1"}', b'{"X":"1"}', b'{"X":"2"}', OSError(), b"{", b'{"X":"3"}']
        results = [json.loads(site.response(store, compress=False)[0])
                   for site in [left, right, left, left, left, left]]
        self.assertEqual(results, [{"L": "a", "X": "1"}, {"R": "b", "X": "1"},
                                   {"L": "a", "X": "2"}, {"L": "a"}, {"L": "a"}, {"L": "a", "X": "3"}])

    def test_atomic_replace_with_equal_size_and_mtime_changes_version(self):
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            index = store.verified_index_path
            cache = VerifiedImports(None)
            index.write_bytes(b'{"X":"A"}')
            old = cache.response(store, compress=True)
            version = index.stat()
            other = index.with_name("replacement")
            other.write_bytes(b'{"X":"B"}')
            os.utime(other, ns=(version.st_atime_ns, version.st_mtime_ns))
            other.replace(index)
            fresh = cache.response(store, compress=True)
            self.assertNotEqual(fresh[1], old[1])
            self.assertEqual(json.loads(gzip.decompress(fresh[0])), {"X": "B"})

    def test_replacement_during_hash_never_binds_old_bytes_to_new_file(self):
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            path = store.verified_index_path
            path.write_bytes(b'{"X":"old"}')
            new = b'{"X":"published"}'

            def replace_after_read(data):
                other = path.with_name("replacement")
                other.write_bytes(new)
                other.replace(path)
                return hashlib.sha256(data).hexdigest()

            with patch.object(policy, "sha256_bytes", side_effect=replace_after_read):
                self.assertEqual(store.get_verified_imports_bytes(), b'{"X":"old"}')
            self.assertEqual(store.get_verified_imports_bytes(), new)
            self.assertEqual(store.verified_imports_sha256(), hashlib.sha256(new).hexdigest())

    def test_rebuilt_bytes_and_digest_are_independent_of_database_order(self):
        mapping = {"LS.Z": "a" * 64, "LS.a": "b" * 64, "LS.Ω": "c" * 64, "LS.A": "d" * 64}
        expected = (json.dumps(mapping, indent=2, sort_keys=True) + "\n").encode()
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            with store._tx():
                store._conn.executemany("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,
                    entry_file,entry_sha256,files_json,verified_at) VALUES(?,'goldbach','g','s','a.lean',?,'[]',1)""",
                    mapping.items())
            for order in ("ON", "OFF"):
                store._conn.execute("PRAGMA reverse_unordered_selects=" + order)
                store._rebuild_verified_index()
                self.assertEqual(store.get_verified_imports_bytes(), expected)
                self.assertEqual(store.verified_imports_sha256(), hashlib.sha256(expected).hexdigest())

    def test_missing_index_in_rolled_back_writer_never_publishes(self):
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            store.verified_index_path.unlink()
            cache = store._verified_index_cache
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with store._tx():
                    store._conn.execute("""INSERT INTO verified_proofs(
                        module,desk,task_id,submission_id,entry_file,entry_sha256,files_json,verified_at
                    ) VALUES ('Draft','d','t','s','Draft.lean','abc','[]',1)""")
                    self.assertEqual(store.get_verified_imports_map(), {"Draft": "abc"})
                    self.assertFalse(store.verified_index_path.exists())
                    self.assertIs(store._verified_index_cache, cache)
                    raise RuntimeError("rollback")
            self.assertEqual(store.get_verified_imports_map(), {})
            self.assertEqual(json.loads(store.verified_index_path.read_bytes()), {})

    def test_concurrent_readers_share_only_one_encode_per_version(self):
        cache = VerifiedImports(b'{"B":"baseline"}')
        store = Mock()
        with patch("deploy.web.verified_imports.gzip.compress", wraps=gzip.compress) as encode:
            with ThreadPoolExecutor(12) as pool:
                for i in range(3):
                    store.get_verified_imports_bytes.return_value = json.dumps({"K": str(i)}).encode()
                    results = list(pool.map(lambda _: cache.response(store, compress=True), range(36)))
                    self.assertTrue(all(r is results[0] for r in results))
                    self.assertEqual(encode.call_count, i + 1)
                    self.assertEqual(json.loads(gzip.decompress(results[0][0])), {"K": str(i), "B": "baseline"})
        self.assertEqual(store.get_verified_imports_bytes.call_count, 108)

    def test_incremental_publish_skips_db_scan_and_lock_and_matches_canonical_bytes(self):
        with TemporaryDirectory() as tmp, closing(PlatformStore(Path(tmp))) as store:
            initial = {"Conjectures.Z": "1" * 64, "Conjectures.A": "2" * 64}
            with store._tx():
                store._conn.executemany(
                    """INSERT INTO verified_proofs(module,desk,task_id,submission_id,
                       entry_file,entry_sha256,files_json,verified_at)
                       VALUES(?,'goldbach','g','s','a.lean',?,'[]',1)""",
                    initial.items(),
                )
            store._rebuild_verified_index()

            # Incremental publish must NOT scan verified_proofs or acquire self._lock.
            added = {"Conjectures.Ω.Mid": "3" * 64, "Conjectures.A": "4" * 64}
            with patch.object(
                store, "_verified_imports_map_from_db_locked",
                side_effect=AssertionError("must not full-scan verified_proofs"),
            ):
                store._publish_verified_index_updates(added)

            expected = (json.dumps({**initial, **added}, indent=2, sort_keys=True) + "\n").encode("utf-8")
            self.assertEqual(store.verified_index_path.read_bytes(), expected)
            self.assertEqual(store.get_verified_imports_bytes(), expected)
            self.assertEqual(store.verified_imports_sha256(), hashlib.sha256(expected).hexdigest())

            # External replacement of verified-imports.json falls back cleanly to DB rebuild.
            other = store.verified_index_path.with_name("external.next")
            other.write_bytes(b'{"External":"stale"}\n')
            other.replace(store.verified_index_path)
            with patch.object(
                store, "_rebuild_verified_index_under_vault_lock",
                wraps=store._rebuild_verified_index_under_vault_lock,
            ) as fallback:
                store._publish_verified_index_updates({"Conjectures.New": "5" * 64})
            fallback.assert_called_once()
