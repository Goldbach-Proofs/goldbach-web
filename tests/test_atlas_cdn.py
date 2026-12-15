"""Exercise the real public overview path with in-memory OSS/CDN objects."""
import base64
import gzip
import hashlib
import json
import os
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web import atlas_cdn, board


def gap(key, **extra):
    return dict({"id": key, "track": "math", "route_id": "math", "proved": False,
                 "role": "lemma", "statement": "not public in atlas", "resolved": False,
                 "plain_statement": {"zh": "命题" + key, "en": "Lemma " + key}}, **extra)


class AtlasTest(unittest.TestCase):
    def setUp(self):
        self.cache = board.BoardCache()
        self.desk = object()
        self.app = SimpleNamespace(BOARD_CACHE=self.cache, DESK=self.desk)
        self.stop = Event()
        self.publisher = atlas_cdn.Publisher(self.app, self.stop, "production")
        self.upload = self.enterContext(patch.object(atlas_cdn.oss_cdn, "publish_atlas"))
        self.objects = {}

        def publish(key, body, origin):
            digest = hashlib.sha256(body).hexdigest()
            self.assertEqual(key, "assets/site/prod/atlas/v1/" + digest + ".gz")
            self.assertEqual(origin, "https://www.goldbach.tech")
            self.objects[digest] = json.loads(gzip.decompress(body))

        self.upload.side_effect = publish

    def install(self, gaps, *, expires=60):
        data = {"gaps": gaps, "catalogue_revision": "fixed", "desk": {"assignments": {"secret": "working"}},
                "counts": {"published": len(gaps), "accepted": sum(g["proved"] for g in gaps)}}
        self.data = data
        self.cache.snapshots[self.desk] = (time.monotonic() + expires, data, board.snapshot_meta(data))
        return data

    def overview(self, data=None):
        return board.board_overview(self.desk, self.desk, data or self.data, lang="zh",
                                    cache=self.cache, atlas=self.publisher)

    def test_only_public_graph_and_text_use_oss_and_bits_come_from_same_overview(self):
        rows = [gap(str(i), proved=i in (0, 8, 10)) for i in range(11)]
        rows[2].update(depends_on=["1"], route_parent="0", hard_flag={"private": "secret"})
        self.install(rows)
        self.assertNotIn("atlas", self.overview())
        self.upload.assert_not_called()
        self.publisher.sync()
        desc = self.overview()["atlas"]
        self.assertEqual(desc["count"], 11)
        self.assertEqual(base64.b64decode(desc["proofs"]), b"\x01\x05")
        self.assertEqual(self.objects[desc["core"]][2], dict(id="2", route="math", program="unclassified",
                                                          role="lemma", parents=["1"], originId="0"))
        self.assertEqual(self.objects[desc["en"]][0], "Lemma 0")
        self.assertEqual(self.objects[desc["zh"]][1], "命题1")
        for value in ("secret", "not public", "proved", "assignments", "hard_flag"):
            self.assertNotIn(value, json.dumps(self.objects))
        self.install([dict(g, proved=g["id"] == "3") for g in rows])
        updated = self.overview()["atlas"]
        self.assertEqual(updated["core"], desc["core"])
        self.assertEqual(base64.b64decode(updated["proofs"]), b"\x08\x00")
        self.publisher.sync()
        self.assertEqual(self.upload.call_count, 3)
        self.assertNotIn("atlas", board.board_overview(self.desk, object(), self.data,
                                                      cache=self.cache, atlas=self.publisher))

    def test_changed_translation_or_dependencies_do_not_reuse_stale_metadata(self):
        original = self.install([gap("A"), gap("B")])
        self.publisher.sync()
        first = self.overview()["atlas"]
        self.install([gap("A", plain_statement={"zh": "新版", "en": "Lemma A"}), gap("B")])
        self.assertNotIn("atlas", self.overview())
        self.publisher.next_publish = 0
        self.publisher.sync()
        second = self.overview()["atlas"]
        self.assertEqual(self.upload.call_count, 4)
        self.assertEqual((first["core"], first["en"]), (second["core"], second["en"]))
        self.assertNotEqual(first["zh"], second["zh"])
        self.install([self.data["gaps"][0], gap("B", depends_on=["A"])])
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertNotEqual(self.overview()["atlas"]["core"], second["core"])
        self.assertEqual(self.upload.call_count, 5)
        self.cache.invalidate(self.desk)
        self.assertNotIn("atlas", self.overview(original))
        self.install([gap("A")])
        self.assertNotIn("atlas", self.overview())
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertEqual([g["id"] for g in self.objects[self.overview()["atlas"]["core"]]], ["A"])

    def test_insertions_survive_publication_for_readers_already_downloading_the_base(self):
        self.install([gap("A"), gap("B")])
        self.publisher.sync()
        base = self.overview()["atlas"]
        self.publisher.next_upload = float("inf")
        self.install([gap("before"), gap("A", proved=True), gap("middle", proved=True, route_parent="A",
                      depends_on=["before", "A"]), gap("B"), gap("after")])
        self.publisher.next_publish = 0
        self.publisher.sync()
        overview = self.overview()
        self.assertNotIn("atlas", overview)
        self.assertNotIn("atlas_origin", overview)
        desc = overview["atlas_delta"]
        expected = {k: base[k] for k in ("v", "environment", "core", "zh", "en")}
        raw = self.publisher.file(desc["delta"], delta=True)
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(desc, dict(expected, base_count=2, count=5, proofs="Bg==", delta=digest))
        rows = json.loads(gzip.decompress(raw))
        self.assertEqual([(r["index"], r["id"]) for r in rows], [(0, "before"), (2, "middle"), (4, "after")])
        self.assertEqual(rows[1], dict(index=2, id="middle", route="math", program="unclassified",
                                      role="lemma", parents=["before", "A"], originId="A",
                                      zh="命题middle", en="Lemma middle"))
        self.assertIsNone(self.publisher.file(digest))
        self.assertIsNone(self.publisher.file(base["core"], delta=True))
        self.install([dict(g, proved=False) for g in self.data["gaps"]])
        self.assertEqual(self.overview()["atlas_delta"], dict(desc, proofs="AA=="))
        self.assertIs(raw, self.publisher.file(digest, delta=True))

        self.install([gap("first"), *self.data["gaps"]])
        self.assertIsNone(self.publisher.file(digest, delta=True))
        self.publisher.next_publish = 0
        self.publisher.sync()
        updated = self.overview()["atlas_delta"]
        self.assertEqual(updated["core"], base["core"])
        self.assertEqual(self.upload.call_count, 3)
        self.assertIsNone(self.publisher.file(digest, delta=True))
        body = self.publisher.file(updated["delta"], delta=True)
        self.assertEqual([r["index"] for r in json.loads(gzip.decompress(body))], [0, 1, 3, 5])
        self.publisher.next_upload = 0
        self.publisher.sync()
        self.assertEqual(self.overview()["atlas"]["count"], 6)
        self.assertNotIn("atlas_delta", self.overview())
        self.assertIs(self.publisher.file(updated["delta"], delta=True), body)
        self.install([gap("A")])
        self.assertIsNone(self.publisher.file(updated["delta"], delta=True))

    def test_no_delta_for_unverified_removed_edited_reordered_or_oversize_rows(self):
        a, b, c = gap("A"), gap("B"), gap("C")
        base = [a, b]
        self.publisher.next_upload = float("inf")
        self.install(base)
        self.publisher.sync()
        self.install([a, b, c])
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertIn("atlas_origin", self.overview())
        large = base64.b64encode(os.urandom(40000)).decode()
        for name, rows in (
            ("removed", [a, c, gap("D")]),
            ("order", [b, a, c]),
            ("zh", [gap("A", plain_statement={"zh": "new", "en": "Lemma A"}), b, c]),
            ("en", [gap("A", plain_statement={"zh": "命题A", "en": "new"}), b, c]),
            ("dependencies", [a, gap("B", depends_on=["A"]), c]),
            ("count", base + [gap(str(i)) for i in range(49)]),
            ("uncompressed", [a, b, gap("C", plain_statement="x" * 262145)]),
            ("unicode", [a, b, gap("C", plain_statement="长" * 50000)]),
            ("compressed", [a, b, gap("C", plain_statement=large)]),
        ):
            with self.subTest(name=name):
                self.install(base)
                self.publisher.next_publish = self.publisher.next_upload = 0
                self.publisher.sync()
                self.assertIn("atlas", self.overview())
                self.install(rows)
                self.publisher.next_upload = float("inf")
                self.publisher.next_publish = 0
                self.publisher.sync()
                self.assertNotIn("atlas_delta", self.overview())
                self.assertIn("atlas_origin", self.overview())

    def test_delta_is_capped_across_successive_batches_and_revoked_on_removal(self):
        base = [gap("A")]
        self.install(base)
        self.publisher.sync()
        self.publisher.next_upload = float("inf")
        self.install(base + [gap(str(i)) for i in range(48)])
        self.publisher.next_publish = 0
        self.publisher.sync()
        digest = self.overview()["atlas_delta"]["delta"]
        self.install([*self.data["gaps"], gap("extra")])
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertNotIn("atlas_delta", self.overview())
        self.assertIsNone(self.publisher.file(digest, delta=True))
        self.publisher.next_upload = 0
        self.publisher.sync()
        self.install([*self.data["gaps"], gap("new")])
        self.publisher.next_upload = float("inf")
        self.publisher.next_publish = 0
        self.publisher.sync()
        digest = self.overview()["atlas_delta"]["delta"]
        self.install([*self.data["gaps"][1:], gap("B"), gap("C")])
        self.assertIsNone(self.publisher.file(digest, delta=True))
        self.assertNotIn("atlas_delta", self.overview())
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertNotIn("atlas_delta", self.overview())
        self.assertIsNone(self.publisher.file(digest, delta=True))

    def test_partial_failure_never_advertises_and_retry_reuses_verified_objects(self):
        self.install([gap("A")])
        real = self.upload.side_effect
        self.upload.side_effect = [None, OSError("cdn")]
        with self.assertRaises(OSError):
            self.publisher.sync()
        self.assertNotIn("atlas", self.overview())
        local = self.overview()["atlas_origin"]
        for key in ("core", "zh", "en"):
            self.assertEqual(hashlib.sha256(self.publisher.file(local[key])).hexdigest(), local[key])
        self.upload.side_effect = real
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertEqual(self.overview()["atlas"], local)
        self.assertNotIn("atlas_origin", self.overview())
        self.assertEqual(self.upload.call_count, 4)

    def test_changed_snapshot_supersedes_in_flight_upload_and_coalesces(self):
        self.install([gap("A")])
        real = self.upload.side_effect

        def change(*args):
            real(*args)
            self.install([gap("B")])

        self.upload.side_effect = change
        self.publisher.sync()
        self.assertIsNone(self.publisher.ready)
        self.assertEqual(self.upload.call_count, 1)
        self.install([gap("C", proved=True)])
        self.upload.side_effect = real
        self.publisher.sync()
        self.assertNotIn("atlas", self.overview())
        self.publisher.next_publish = 0
        self.publisher.sync()
        self.assertEqual(self.objects[self.overview()["atlas"]["core"]][0]["id"], "C")

    def test_inflight_proof_updates_use_the_latest_proofs_without_restarting_upload(self):
        self.install([gap("A"), gap("B")])
        real = self.upload.side_effect

        def change(*args):
            real(*args)
            self.install([gap("A"), gap("B", proved=True)], expires=-0.1)

        self.upload.side_effect = change
        self.publisher.sync()
        self.assertEqual(self.upload.call_count, 3)
        self.assertEqual(self.overview()["atlas"]["proofs"], "Ag==")

    def test_hard_invalidation_during_oss_transfer_prevents_publication(self):
        self.install([gap("A")])
        self.upload.side_effect = lambda *args: self.cache.invalidate(self.desk)
        self.publisher.sync()
        self.assertEqual(self.upload.call_count, 1)
        self.assertIsNone(self.publisher.ready)
        self.assertNotIn("atlas", self.overview())

    def test_hidden_lemmas_and_references_are_excluded_before_encoding(self):
        source = [gap("hidden"), gap("A", route_parent="hidden", depends_on=["external", "hidden"])]
        self.install(board._public_board_rows(source, frozenset({"hidden"})))
        self.publisher.sync()
        self.assertEqual(self.overview()["atlas"]["count"], 1)
        self.assertNotIn("hidden", json.dumps(self.objects))
        self.assertIn("external", json.dumps(self.objects))
        self.assertEqual(source[1]["depends_on"], ["external", "hidden"])

    def test_empty_or_inconsistent_snapshot_is_ignored(self):
        with self.assertLogs(atlas_cdn.LOG, "WARNING"):
            for rows in ([], [gap("A"), gap("A")], [gap("A", depends_on=[""])]):
                self.install(rows)
                self.publisher.next_publish = 0
                self.publisher.sync()
                self.assertNotIn("atlas", self.overview())
        self.upload.assert_not_called()

    def test_idle_publisher_does_not_refresh_unchanged_expired_board(self):
        self.install([gap("A")])
        self.publisher.sync()
        self.install([gap("A")], expires=-1)
        with patch.object(board, "trigger_background_refresh") as refresh:
            self.publisher.sync()
            refresh.assert_not_called()
            self.cache.invalidate(self.desk)
            self.publisher.sync()
            self.publisher.sync()
            refresh.assert_called_once_with(self.app, self.desk)

    def test_worker_upload_does_not_block_reads_and_reacts_to_publication(self):
        self.install([gap("A")])
        first_upload, proceed = Event(), Event()
        real = self.upload.side_effect

        def upload(*args):
            first_upload.set()
            if not proceed.wait(3):
                raise TimeoutError("blocked in fake OSS")
            real(*args)

        def wait_for_count(count):
            deadline = time.monotonic() + 2
            while self.overview().get("atlas", {}).get("count") != count:
                if time.monotonic() >= deadline:
                    self.fail(f"missing atlas for {count} rows")
                time.sleep(0.01)

        self.upload.side_effect = upload
        with patch.object(atlas_cdn, "POLL_SECONDS", 0.01), patch.object(atlas_cdn, "MIN_PUBLISH_SECONDS", 0):
            self.publisher.thread.start()
            try:
                self.assertTrue(first_upload.wait(2))
                self.assertNotIn("atlas", self.overview())
                self.assertTrue(self.overview()["atlas_origin"]["origin"])
                proceed.set()
                wait_for_count(1)
                self.install([gap("A"), gap("B")])
                wait_for_count(2)
            finally:
                proceed.set()
                self.stop.set()
                self.publisher.thread.join(2)
        self.assertFalse(self.publisher.thread.is_alive())
        self.assertNotIn("atlas", self.overview())

    def test_new_versions_remain_available_while_oss_is_stalled_or_backing_off(self):
        self.install([gap("A")])
        started, resume = Event(), Event()

        def fail(*_):
            started.set()
            resume.wait(3)
            raise OSError("unavailable")

        self.upload.side_effect = fail
        with self.assertLogs(atlas_cdn.LOG, "WARNING"):
            self.publisher.sync(background=True)
            try:
                self.assertTrue(started.wait(2))
                original = self.overview()["atlas_origin"]
                self.install([gap("B")])
                self.assertIsNone(self.publisher.file(original["core"]))
                self.publisher.next_publish = 0
                self.publisher.sync(background=True)
                second = self.overview()["atlas_origin"]
                self.assertNotEqual(original["core"], second["core"])
            finally:
                resume.set()
                self.publisher.uploader.join(2)
        self.assertGreater(self.publisher.next_upload, time.monotonic())
        self.install([gap("C")])
        self.publisher.next_publish = 0
        self.publisher.sync(background=True)
        self.assertNotEqual(second["core"], self.overview()["atlas_origin"]["core"])
        self.assertEqual(self.upload.call_count, 1)

    def test_origin_only_never_contacts_oss_and_stops_serving_on_invalidation(self):
        self.publisher = atlas_cdn.Publisher(self.app, self.stop, "staging", upload_enabled=False)
        self.install([gap("A")])
        self.publisher.sync()
        digest = self.overview()["atlas_origin"]["core"]
        self.assertTrue(self.publisher.file(digest))
        self.install([gap("A", proved=True)])
        self.assertTrue(self.publisher.file(digest))
        self.assertEqual(self.overview()["atlas_origin"]["proofs"], "AQ==")
        self.install([gap("A")], expires=-board.SNAPSHOT_STALE_MAX - 1)
        self.assertIsNone(self.publisher.file(digest))
        self.cache.invalidate(self.desk)
        self.assertIsNone(self.publisher.file(digest))
        self.upload.assert_not_called()

    def test_opt_in_environment_and_shutdown(self):
        with patch.dict(os.environ, {"WEB_ENV": "production", "PUBLIC_ORIGIN": "https://www.goldbach.tech"}, clear=True):
            self.assertIsNone(atlas_cdn.start(self.app, self.stop))
            os.environ.update(GOLDBACH_ATLAS_CDN="1", WEB_ENV="local")
            self.assertIsNone(atlas_cdn.start(self.app, self.stop))
            os.environ.update(WEB_ENV="staging")
            with self.assertLogs(atlas_cdn.LOG, "WARNING"):
                self.assertIsNone(atlas_cdn.start(self.app, self.stop))
            os.environ.update(WEB_ENV="production")
            self.install([gap("A")])
            self.stop.set()
            worker = atlas_cdn.start(self.app, self.stop)
            worker.thread.join(2)
            self.assertFalse(worker.thread.is_alive())
            self.upload.assert_not_called()
