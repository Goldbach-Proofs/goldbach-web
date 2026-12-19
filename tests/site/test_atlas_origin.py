"""Regression tests for the public, snapshot-scoped wire cache and the atlas fallback."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

from deploy.web import handler_get, metrics
from tests.storage.test_three_db_http import ThreeDatabaseHTTPFixture


class EncodedBoardTest(unittest.TestCase):
    def test_cold_miss_is_coalesced_and_never_crosses_snapshot_or_encoding(self):
        meta = {}
        payload = dict(available=2, tracks=[], label="公开")
        start = Barrier(16)

        def request():
            start.wait(3)
            return handler_get._encoded_board(meta, "/api/overview", "zh", payload, True)

        original = gzip.compress
        with patch.object(handler_get.gzip, "compress", wraps=original) as encode:
            with ThreadPoolExecutor(max_workers=16) as pool:
                bodies = list(pool.map(lambda _: request(), range(16)))
            self.assertEqual(encode.call_count, 1)
            self.assertTrue(all(pair is bodies[0] for pair in bodies))
            body, etag = bodies[0]
            self.assertEqual(etag, '"' + hashlib.sha256(body).hexdigest() + '"')
            raw = handler_get._encoded_board(meta, "/api/overview", "zh", payload, False)
            self.assertEqual(raw[0], gzip.decompress(body))
            self.assertNotEqual(raw[1], etag)
            handler_get._encoded_board({}, "/api/overview", "zh", payload, True)
            self.assertEqual(encode.call_count, 2)

    def test_deadlines_and_promotion_replace_the_same_cache_slot(self):
        meta = {}
        versions = [{"available": 2}, {"available": 1},
                    {"available": 1, "atlas_origin": {"core": "v1"}},
                    {"available": 1, "atlas_delta": {"core": "v1", "delta": "d1"}},
                    {"available": 1, "atlas_delta": {"core": "v1", "delta": "d2"}},
                    {"available": 1, "atlas": {"core": "v1"}}]
        for data in versions:
            body, _ = handler_get._encoded_board(meta, "/api/overview", "zh", data, True)
            self.assertEqual(json.loads(gzip.decompress(body)), data)
        self.assertEqual(len(meta["response_encodings"]), 1)


class AtlasOriginHTTPTest(ThreeDatabaseHTTPFixture):
    def setUp(self):
        super().setUp()
        self.app = self.rt.current_app
        self.publisher = self.app._atlas_cdn.Publisher(self.app, Event(), "staging", upload_enabled=False)
        self.enterContext(patch.object(self.app, "_ATLAS_PUBLISHER", self.publisher))
        self.data = self.app.board_snapshot(self.app.DESK)
        self.publisher.sync()
        self.desc = self.overview()["atlas_origin"]

    def overview(self, query="?lang=zh"):
        code, _, raw = self._req("GET", "/api/overview" + query)
        self.assertEqual(code, 200)
        return json.loads(raw)

    def test_immutable_gzip_is_revalidated_before_304_and_after_withdrawal(self):
        digest = self.desc["core"]
        path = "/api/atlas?sha256=" + digest
        self.assertEqual(metrics.classify_route_group("/api/atlas"), "atlas")
        with patch.object(self.app, "board_snapshot", side_effect=AssertionError("unexpected board read")), \
                patch.object(self.app.DESK, "display_counts", side_effect=AssertionError("unexpected lease query")):
            code, headers, raw = self._req("GET", path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(code, 200)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            self.assertEqual(headers["Content-Type"], "application/octet-stream")
            self.assertNotIn("Content-Encoding", headers)
            self.assertIn("no-cache", headers["Cache-Control"])
            self.assertEqual(len(json.loads(gzip.decompress(raw))), self.desc["count"])
            etag = headers["ETag"]
            self.assertEqual(etag, '"' + digest + '"')
            code, head, empty = self._req("HEAD", path)
            self.assertEqual((code, int(head["Content-Length"]), empty), (200, len(raw), b""))
            conditional = {"If-None-Match": "W/" + etag}
            code, _, raw = self._req("GET", path, headers=conditional)
            self.assertEqual((code, raw), (304, b""))
            self.app.BOARD_CACHE.invalidate(self.app.DESK)
            code, headers, _ = self._req("GET", path, headers=conditional)
            self.assertEqual((code, headers["Cache-Control"]), (404, "no-store"))

    def test_only_current_known_objects_can_be_served(self):
        for query, status in [("", 400), ("?sha256=abc", 400), ("?sha256=" + "0" * 64, 404),
                              ("?sha256=" + self.desc["core"] + "&unused=1", 400)]:
            code, headers, _ = self._req("GET", "/api/atlas" + query)
            self.assertEqual((code, headers["Cache-Control"]), (status, "no-store"))

    def test_delta_is_prebuilt_and_only_valid_for_the_current_snapshot(self):
        prefix = "/api/atlas-delta"
        self.assertEqual(metrics.classify_route_group(prefix), "atlas_delta")
        # Simulate an already verified CDN and a later insertion with uploads paused.
        self.publisher.ready = self.publisher.local
        self.publisher.next_publish = 0
        gaps = [*self.data["gaps"], dict(self.data["gaps"][0], id="new", proved=False)]
        data = dict(self.data, gaps=gaps, counts=dict(self.data["counts"], published=len(gaps)))
        cache = self.app.BOARD_CACHE
        cache.snapshots[self.app.DESK] = (time.monotonic() + 60, data, self.app._board.snapshot_meta(data))
        self.assertNotIn("atlas_delta", self.overview())
        self.publisher.sync()
        desc = self.overview()["atlas_delta"]
        path = prefix + "?sha256=" + desc["delta"]
        with patch.object(self.app, "board_snapshot", side_effect=AssertionError("unexpected board read")), \
                patch.object(self.app._atlas_cdn, "_insertions", side_effect=AssertionError("rebuilt patch")), \
                patch.object(self.app._atlas_cdn, "_objects", side_effect=AssertionError("rebuilt files")):
            for suffix, status in (("", 400), ("?sha256=x", 400), ("?sha256=" + desc["delta"] + "&x=1", 400),
                                   ("?sha256=" + desc["core"], 404),
                                   ("?sha256=" + self.publisher.local.hashes["core"], 404)):
                code, headers, _ = self._req("GET", prefix + suffix)
                self.assertEqual((code, headers["Cache-Control"]), (status, "no-store"))
            self.assertEqual(self._req("GET", "/api/atlas?sha256=" + desc["delta"])[0], 404)
            code, headers, raw = self._req("GET", path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(code, 200)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), desc["delta"])
            self.assertEqual(json.loads(gzip.decompress(raw))[0]["id"], "new")
            self.assertEqual(headers["Content-Type"], "application/octet-stream")
            self.assertNotIn("Content-Encoding", headers)
            self.assertIn("no-cache", headers["Cache-Control"])
            code, head, empty = self._req("HEAD", path)
            self.assertEqual((code, int(head["Content-Length"]), empty), (200, len(raw), b""))
            conditional = {"If-None-Match": headers["ETag"]}
            self.assertEqual(self._req("GET", path, headers=conditional)[0], 304)
        self.publisher.ready = self.publisher.local
        promoted = self.overview()
        self.assertNotIn("atlas_delta", promoted)
        self.assertIn("atlas", promoted)
        self.assertEqual(self._req("GET", path)[2], raw)
        cache.invalidate(self.app.DESK)
        code, headers, _ = self._req("GET", path, headers=conditional)
        self.assertEqual((code, headers["Cache-Control"]), (404, "no-store"))

    def test_overview_and_compact_cache_keep_all_variants_separate(self):
        token = self.data.get("tracks_revision") or self.data["catalogue_revision"]
        full = self.overview()
        self.assertIn("tracks", full)
        self.assertNotIn("tracks", self.overview("?lang=zh&known_tracks=" + token))
        self.assertIn("tracks", self.overview("?lang=en"))
        self.assertIn("tracks", self.overview("?lang=zh&known_tracks=unknown"))
        base = "/api/catalogue-status?view=compact"
        code, headers, raw = self._req("GET", base)
        self.assertEqual(code, 200)
        payload = json.loads(raw)
        self.assertIn("manifest", payload)
        known = base + "&known_manifest="
        code, _, matched = self._req("GET", known + payload["manifest_sha256"])
        self.assertEqual(code, 200)
        self.assertNotIn("manifest", json.loads(matched))
        for n in range(5):
            code, _, _ = self._req("GET", known + f"{n:064x}", headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(code, 304)
        meta = self.app.BOARD_CACHE.snapshots[self.app.DESK][2]
        self.assertEqual(len(meta["response_encodings"]), 5)
        self.publisher.ready = self.publisher.local
        self.assertEqual(self.overview()["atlas"], full["atlas_origin"])
        self.assertNotIn("atlas_origin", self.overview())
        self.assertEqual(len(meta["response_encodings"]), 5)
