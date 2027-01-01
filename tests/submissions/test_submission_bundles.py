"""Submission envelopes and signed desk uploads must enforce the same byte budgets."""

from dataclasses import replace
import gzip
import hashlib
import json
import struct
import unittest

from deploy.web.control_plane import bundles, ci_v4, policy
from deploy.web.control_plane.store import StoreError
from deploy.web.desk.protocol import submission_files_digest


def gbdl2(rows):
    parts = [b"GBDL\x02", struct.pack("<I", len(rows))]
    for name, data in rows:
        path = name.encode()
        parts.extend((struct.pack("<I", len(path)), path, hashlib.sha256(data).digest(),
                      struct.pack("<I", len(data)), data))
    return b"".join(parts)


class BundleDecodingTests(unittest.TestCase):
    def assert_error(self, code, fn, *args, status=400, **kwargs):
        with self.assertRaises(StoreError) as caught:
            fn(*args, **kwargs)
        self.assertEqual((caught.exception.code, caught.exception.status), (code, status))

    def test_single_file_name_and_signed_digest(self):
        content = "theorem 测试 : True := trivial\n".encode()
        raw = gzip.compress(b"GBDL\x01" + struct.pack("<I", len(content)) + content)
        meta, files = bundles.parse_submission_payload("application/octet-stream", raw, {"task_id": ["T"]})
        self.assertEqual((meta["task_id"], meta["kind"], files), ("T", "prove", {"Proof.lean": content}))
        ticket = {"file": "lean/A.lean", "source_sha256": hashlib.sha256(content).hexdigest()}
        self.assertEqual(bundles.parse_ticket_files(raw, ticket), {"lean/A.lean": content})
        self.assert_error("source_sha256_mismatch", bundles.parse_ticket_files, raw, {"file": "B.lean"})
        self.assert_error("invalid_upload_ticket", bundles.parse_ticket_files, raw, None, status=401)

    def test_v2_signed_manifest_and_individual_hashes(self):
        rows = [("Z.lean", b"abc"), ("A.lean", b"xyz")]
        manifest = [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "bytes": len(d)} for p, d in rows]
        ticket = {"source_sha256": submission_files_digest(manifest)}
        body = gbdl2(rows)
        raw = gzip.compress(body)
        self.assertEqual(bundles.parse_ticket_files(raw, ticket), dict(rows))
        self.assertEqual(bundles.parse_submission_payload("application/gzip", raw, {})[1], dict(rows))
        query = {"usage_version": ["1"], "token_usage": ["0017"], "task_time_ms": ["unknown"]}
        meta, files = bundles.parse_submission_payload("application/octet-stream", raw, query)
        self.assertEqual((meta["token_usage"], meta["task_time_ms"], files), (17, None, dict(rows)))
        self.assert_error("source_sha256_mismatch", bundles.parse_ticket_files,
                          gzip.compress(gbdl2(rows[::-1])), ticket)
        invalid = gzip.compress(body[:-1] + b"0")
        self.assert_error("sha256_mismatch", bundles.parse_ticket_files, invalid, ticket)
        self.assert_error("digest_mismatch", bundles.parse_submission_payload, "application/gzip", invalid, {})

    def test_gzip_limit_includes_every_member_and_checksum(self):
        self.assertEqual(bundles.bounded_gzip_decompress(gzip.compress(b""), 0), b"")
        with self.assertRaises(ValueError):
            bundles.bounded_gzip_decompress(b"", -1)
        raw = gzip.compress(b"a"*65536)
        self.assertEqual(bundles.bounded_gzip_decompress(raw + gzip.compress(b""), 65536), b"a"*65536)
        self.assert_error("decompressed_payload_too_large", bundles.bounded_gzip_decompress,
                          raw+gzip.compress(b"z"), 65536, status=413)
        self.assert_error("invalid_gzip", bundles.bounded_gzip_decompress, raw[:-1], 65536)
        self.assert_error("invalid_gzip", bundles.bounded_gzip_decompress, raw+b"not-gzip", 65536)

    def test_equivalent_source_limits_across_formats(self):
        rows = [("A.lean", b"abc"), ("B.lean", b"xyz")]
        entries = [{"path": p, "content": d.decode()} for p, d in rows]
        for ct, raw in (("application/json", json.dumps({"files": entries}).encode()),
                        ("application/gzip", gzip.compress(gbdl2(rows))),
                        ("application/gzip", ci_v4.build_tar_gz(dict(rows))[0])):
            with self.subTest(ct=ct, size=len(raw)):
                limits = policy.STANDARD_BUNDLE_LIMITS
                for code, change in (("too_many_files", {"max_files": 1}),
                                     ("file_too_large", {"max_file_bytes": 2}),
                                     ("bundle_too_large", {"max_source_bytes": 5})):
                    self.assert_error(code, bundles.parse_submission_payload, ct, raw, {},
                                      status=413, limits=replace(limits, **change))
                self.assertEqual(bundles.parse_submission_payload(ct, raw, {})[1], dict(rows))

    def test_stream_checks_all_members_even_after_declared_source_ends(self):
        rows = [("证明.lean", b"a"*131072), ("B.lean", b"")]
        body = gbdl2(rows)
        limits = replace(policy.STANDARD_BUNDLE_LIMITS, max_decompressed_bytes=len(body))
        parse = bundles.parse_submission_payload
        for boundary in (1, 8, 11, 22, len(body)-1):
            with self.subTest(boundary=boundary):
                valid = gzip.compress(body[:boundary]) + gzip.compress(body[boundary:])
                self.assertEqual(parse("application/gzip", valid, {}, limits=limits)[1], dict(rows))
                self.assert_error("invalid_gzip", parse, "application/gzip", valid[:-1], {}, limits=limits)
                self.assert_error("decompressed_payload_too_large", parse, "application/gzip",
                                  valid + gzip.compress(b"x"), {}, limits=limits, status=413)
        v1 = gzip.compress(b"GBDL\x01" + struct.pack("<I", 3) + b"abc")
        ticket = {"source_sha256": hashlib.sha256(b"abc").hexdigest()}
        self.assert_error("invalid_gzip", bundles.parse_ticket_files, v1 + gzip.compress(b"x")[:-1], ticket)

    def test_stream_rejects_truncated_headers_and_bodies(self):
        body = gbdl2([("A.lean", b"abc")])
        for length in range(5, len(body)):
            with self.subTest(length=length):
                with self.assertRaises(StoreError):
                    bundles.parse_submission_payload("application/gzip", gzip.compress(body[:length]), {})
        raw = gzip.compress(b"GBDL\x01" + struct.pack("<I", 2) + b"a")
        self.assert_error("invalid_bundle", bundles.parse_submission_payload, "application/gzip", raw, {}, status=413)

    def test_metadata_releases_raw_json_without_changing_options(self):
        meta, files = bundles.parse_submission_payload("application/json; charset=utf-8",
            b'{"task_id":"T","priority":0,"source":"abc","entry_file":"A.lean"}', {})
        self.assertEqual(meta, {"task_id":"T", "priority":0, "entry_file":"A.lean"})
        self.assertEqual(files, {"A.lean": b"abc"})
        for content in ("A", 1, None):
            payload = json.dumps({"files": [{"path": "A", "content_b64": content}]}).encode()
            self.assert_error("invalid_files", bundles.parse_submission_payload, "application/json", payload, {})
        self.assert_error("invalid_bundle", bundles.parse_submission_payload, "application/gzip",
                          gzip.compress(gbdl2([("A.lean", b"text")]).replace(b"A.lean", b"\xff.lean")), {})

    def test_regular_tar_not_accepted_on_the_ticket_path(self):
        compressed, _ = ci_v4.build_tar_gz({"Proof.lean": b"ok"})
        self.assert_error("invalid_bundle", bundles.parse_ticket_files, compressed, {"file":"Proof.lean"})
