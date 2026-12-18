import base64
from email.message import Message
import gzip
import hashlib
import unittest
from unittest.mock import MagicMock, patch

import alibabacloud_oss_v2 as oss

from deploy.web import oss_cdn


class AtlasOSSTests(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(patch.object(oss_cdn, "oss_client"))
        self.opener = self.enterContext(patch.object(oss_cdn, "build_opener"))
        self.open = self.opener.return_value.open
        self.body = gzip.compress(b'{"nodes":[]}', mtime=0)
        self.key = "assets/site/prod/atlas/v1/" + hashlib.sha256(self.body).hexdigest() + ".gz"
        self.origin = "https://www.goldbach.tech"

    def response(self, key, origin):
        response = MagicMock(status=200, headers=Message())
        response.geturl.return_value = "https://static.goldbach.tech/" + key
        response.read.return_value = self.body
        response.headers["Content-Type"] = "application/octet-stream"
        response.headers["Cache-Control"] = "immutable, public, max-age=31536000"
        response.headers["Access-Control-Allow-Origin"] = origin
        self.open.return_value.__enter__.return_value = response
        return response

    def test_immutable_upload_then_exact_origin_readback(self):
        for folder, origin in (("prod", self.origin), ("staging", "https://staging.goldbach.tech")):
            key = self.key.replace("/prod/", f"/{folder}/")
            response = self.response(key, "*" if folder == "staging" else origin)
            oss_cdn.publish_atlas(key, self.body, origin)
            self.client.assert_called_with("atlas")
            put = self.client.return_value.put_object.call_args.args[0]
            self.assertEqual((put.bucket, put.key, put.body), ("goldbach-web", key, self.body))
            self.assertEqual(put.content_type, "application/octet-stream")
            self.assertIsNone(put.content_encoding)
            self.assertTrue(put.forbid_overwrite)
            self.assertEqual(put.cache_control, oss_cdn.ASSET_CACHE)
            self.assertEqual(base64.b64decode(put.content_md5), hashlib.md5(self.body, usedforsecurity=False).digest())
            request = self.open.call_args.args[0]
            self.assertEqual(request.full_url, response.geturl.return_value)
            self.assertEqual(request.get_header("Origin"), origin)
            self.assertEqual(request.get_header("Accept-encoding"), "identity")
            response.read.assert_called_once_with(len(self.body) + 1)

    def test_reject_invalid_destination_or_digest_before_upload(self):
        for key, origin, body in (
            (self.key, "https://staging.goldbach.tech", self.body),
            (self.key, "https://example.com", self.body),
            (self.key + "/more", self.origin, self.body),
            (self.key.replace("atlas", "site"), self.origin, self.body),
            (self.key.replace("/prod/", "/production/"), self.origin, self.body),
            (self.key.replace("/prod/", "/staging/"), self.origin, self.body),
            (self.key.replace("site/prod/atlas/v1", "atlas/v1/production"), self.origin, self.body),
            (self.key, self.origin, self.body + b"change"),
            ("assets/site/prod/atlas/v1/" + hashlib.sha256(b"raw").hexdigest() + ".gz", self.origin, b"raw"),
        ):
            with self.subTest(key=key, origin=origin), self.assertRaises(ValueError):
                oss_cdn.publish_atlas(key, body, origin)
        for immutable in (True, False):
            with self.assertRaises(ValueError):
                oss_cdn.put(self.key, self.body, oss_cdn.ATLAS_MIME, immutable=immutable)
        self.client.assert_not_called()
        self.open.assert_not_called()

    def test_only_an_exact_duplicate_can_proceed_to_verification(self):
        def failure(status, code):
            return oss.exceptions.ServiceError(
                status_code=status, code=code, request_id="", message="private", ec="", timestamp="", request_target="")

        upload = self.client.return_value.put_object
        for error in (failure(403, "FileAlreadyExists"), failure(409, "Other"), ValueError("private")):
            upload.side_effect = error
            with self.assertRaisesRegex(RuntimeError, "^Atlas OSS upload failed$"):
                oss_cdn.publish_atlas(self.key, self.body, self.origin)
        self.open.assert_not_called()
        duplicate = failure(409, "FileAlreadyExists")
        self.response(self.key, self.origin)
        upload.side_effect = duplicate
        oss_cdn.publish_atlas(self.key, self.body, self.origin)
        self.open.assert_called_once()
        upload.side_effect = oss.exceptions.OperationError(name="PutObject", error=duplicate)
        self.response(self.key, self.origin).read.return_value = b"wrong"
        with self.assertRaisesRegex(ValueError, "CDN verification"):
            oss_cdn.publish_atlas(self.key, self.body, self.origin)

    def test_reject_redirect_or_unusable_cdn_response(self):
        for name, value in (
            ("Content-Type", "text/html"), ("Content-Encoding", "gzip"),
            ("Access-Control-Allow-Origin", "https://example.com"), ("Access-Control-Allow-Origin", None),
            ("Cache-Control", "max-age=30"), ("Cache-Control", oss_cdn.ASSET_CACHE + ", private"),
        ):
            response = self.response(self.key, self.origin)
            del response.headers[name]
            if value:
                response.headers[name] = value
            with self.subTest(header=name, value=value), self.assertRaises(ValueError):
                oss_cdn.publish_atlas(self.key, self.body, self.origin)
        self.response(self.key, self.origin).status = 302
        with self.assertRaises(ValueError):
            oss_cdn.publish_atlas(self.key, self.body, self.origin)
        self.response(self.key, self.origin).geturl.return_value = "https://example.com"
        with self.assertRaises(ValueError):
            oss_cdn.publish_atlas(self.key, self.body, self.origin)
        self.assertIsNone(self.opener.call_args.args[0]().redirect_request())

    def test_transport_failure_does_not_expose_proxy_details(self):
        self.open.side_effect = OSError("private")
        with self.assertRaisesRegex(RuntimeError, "^Atlas CDN read failed$"):
            oss_cdn.publish_atlas(self.key, self.body, self.origin)
