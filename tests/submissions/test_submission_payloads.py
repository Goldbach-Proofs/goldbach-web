"""Regression checks for bounded uploads and admin-only precompiled bundles."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import struct
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from deploy.web.control_plane import bridge, bundles, ci_v4, policy
from deploy.web.control_plane.store import PlatformStore, StoreError


MODULE = "Conjectures.Goldbach.BundleUpload"
ENTRY = policy.module_to_relpath(MODULE)
SOURCE = f"import Mathlib\ntheorem {MODULE} : True := trivial\n".encode()


def make_archive(entries: list[tuple[str, bytes, str]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:") as archive:
        for name, content, kind in entries:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "elsewhere"
                info.size = 0
                archive.addfile(info)
            else:
                archive.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue())


class BundlePayloadTests(unittest.TestCase):
    def test_path_backed_json_preserves_base64_whitespace_and_padding(self) -> None:
        encoded = base64.b64encode(b"a" * (64 * 1024)).decode("ascii")
        variants = [
            encoded[:65535] + "\n" + encoded[65535:],
            base64.b64encode(b"a").decode("ascii") + "\n" * 65536
            + base64.b64encode(b"ignored").decode("ascii"),
        ]
        for encoded in variants:
            with self.subTest(length=len(encoded)), tempfile.TemporaryDirectory() as temp:
                body = json.dumps({"files": [{"path": ENTRY, "content_b64": encoded}]}).encode()
                _meta, files = bundles.parse_submission_payload(
                    "application/json", body, {}, limits=policy.ADMIN_BUNDLE_LIMITS,
                    temp_dir=Path(temp),
                )
                self.assertIsInstance(files[ENTRY], Path)
                self.assertEqual(files[ENTRY].read_bytes(), base64.b64decode(encoded))

    def test_bundle_dispatch_allows_time_for_large_source_audits(self) -> None:
        client = ci_v4.CiV4Client(base_url="https://ci.invalid", token="test")
        with patch.object(client, "_open", return_value=(202, {})) as send:
            client.submit_job({"kind": "prove"}, b"archive")
            self.assertEqual(send.call_args.kwargs["timeout_s"], 300.0)
            client.submit_job({"kind": "check_statement"})
            self.assertIsNone(send.call_args.kwargs["timeout_s"])

    def test_split_module_headers_receive_the_same_import_policy(self) -> None:
        source = (
            "/- outer /- nested -/ comment -/\n"
            "module\n"
            "public import Mathlib -- supported module\n"
            f"theorem {MODULE} : True := trivial\n"
        )
        report = policy.static_guard_files(
            {ENTRY: source.encode()}, entry_file=ENTRY, kind="prove",
            task_imports=[], verified_modules=set(),
        )
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["imports"], ["Mathlib"])
        imports, errors = policy.extract_imports(
            "module\npublic import Unknown.External\n"
            "theorem proof : True := trivial\npublic import Mathlib\n"
        )
        self.assertEqual(imports, ["Unknown.External"])
        self.assertEqual(errors, ["line 4: import statement must appear only in file header"])

    def test_policy_profiles_publish_and_admin_budgets(self) -> None:
        publish = policy.bundle_limits_for_scopes({"submit", "publish"})
        admin = policy.bundle_limits_for_scopes({"super_admin"})
        self.assertEqual(publish.profile, "publish")
        self.assertEqual(publish.max_file_bytes, 128 * 1024)
        self.assertEqual(publish.max_bundle_archive_bytes, 100 * 1024 * 1024)
        self.assertEqual(publish.max_source_bytes, 2 * 1024**3)
        self.assertFalse(publish.allow_precompiled)
        self.assertEqual(admin.profile, "admin")
        self.assertIsNone(admin.max_file_bytes)
        self.assertTrue(admin.allow_precompiled)
        self.assertEqual(policy.export_policy_document("0" * 64, limits=admin)["allow_precompiled"], True)

    def test_large_attachment_is_path_backed_and_tar_paths_are_strict(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            payload = make_archive([
                (ENTRY, SOURCE, "file"),
                (ENTRY[:-5] + ".olean", b"o" * (2 * 1024 * 1024), "file"),
            ])
            _meta, files = bundles.parse_submission_payload(
                "application/gzip", payload, {},
                limits=policy.ADMIN_BUNDLE_LIMITS, temp_dir=Path(temp),
            )
            self.assertIsInstance(files[ENTRY], Path)
            self.assertEqual(files[ENTRY].read_bytes(), SOURCE)
            self.assertIsInstance(files[ENTRY[:-5] + ".olean"], Path)
            self.assertEqual(files[ENTRY[:-5] + ".olean"].stat().st_size, 2 * 1024 * 1024)

            duplicate = make_archive([
                (ENTRY, SOURCE, "file"),
                ("./" + ENTRY, SOURCE, "file"),
            ])
            with self.assertRaises(StoreError) as raised:
                bundles.parse_submission_payload(
                    "application/gzip", duplicate, {}, limits=policy.ADMIN_BUNDLE_LIMITS,
                )
            self.assertEqual(raised.exception.code, "duplicate_path")

            linked = make_archive([(ENTRY, b"", "symlink")])
            with self.assertRaises(StoreError) as raised:
                bundles.parse_submission_payload(
                    "application/gzip", linked, {}, limits=policy.ADMIN_BUNDLE_LIMITS,
                )
            self.assertEqual(raised.exception.code, "invalid_bundle")

            for unsafe_path in ("../outside.lean", "/outside.lean", "C:/outside.lean"):
                with self.subTest(path=unsafe_path):
                    invalid = make_archive([(unsafe_path, SOURCE, "file")])
                    with self.assertRaises(StoreError) as raised:
                        bundles.parse_submission_payload(
                            "application/gzip", invalid, {}, limits=policy.ADMIN_BUNDLE_LIMITS,
                        )
                    self.assertEqual(raised.exception.code, "invalid_path")

    def test_non_admin_cannot_upload_precompiled_types_and_tail_is_counted(self) -> None:
        raw = make_archive([
            (ENTRY, SOURCE, "file"),
            (ENTRY[:-5] + ".olean", b"cache", "file"),
        ])
        with self.assertRaises(StoreError) as raised:
            bundles.parse_submission_payload(
                "application/gzip", raw, {}, limits=policy.PUBLISH_BUNDLE_LIMITS,
            )
        self.assertEqual(raised.exception.code, "precompiled_forbidden")

        expanded_archive = gzip.decompress(raw)
        tail = gzip.compress(b"x" * 4096)
        small_budget = replace(
            policy.ADMIN_BUNDLE_LIMITS,
            max_decompressed_bytes=len(expanded_archive) + 1024,
        )
        with self.assertRaises(StoreError) as raised:
            bundles.parse_submission_payload(
                "application/gzip", raw + tail, {}, limits=small_budget,
            )
        self.assertEqual(raised.exception.code, "decompressed_payload_too_large")

    def test_gbdl_sources_are_spooled_and_their_digests_are_checked(self) -> None:
        name = ENTRY.encode()
        envelopes = [
            (b"GBDL\x01" + struct.pack("<I", len(SOURCE)) + SOURCE, "Proof.lean"),
            (
                b"GBDL\x02" + struct.pack("<II", 1, len(name)) + name
                + hashlib.sha256(SOURCE).digest() + struct.pack("<I", len(SOURCE)) + SOURCE,
                ENTRY,
            ),
        ]
        for envelope, expected_path in envelopes:
            with self.subTest(version=envelope[4]), tempfile.TemporaryDirectory() as temp:
                _meta, files = bundles.parse_submission_payload(
                    "application/gzip", gzip.compress(envelope), {},
                    limits=policy.ADMIN_BUNDLE_LIMITS, temp_dir=Path(temp),
                )
                self.assertIsInstance(files[expected_path], Path)
                self.assertEqual(files[expected_path].read_bytes(), SOURCE)

        damaged = envelopes[1][0][:-1] + b"!"
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(StoreError) as raised:
                bundles.parse_submission_payload(
                    "application/gzip", gzip.compress(damaged), {},
                    limits=policy.ADMIN_BUNDLE_LIMITS, temp_dir=Path(temp),
                )
        self.assertEqual(raised.exception.code, "digest_mismatch")

    def test_path_backed_source_has_the_same_static_checks_as_bytes(self) -> None:
        for source in (SOURCE, SOURCE + b"macro forbidden := 0\n"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "source"
                path.write_bytes(source)
                kwargs = dict(
                    entry_file=ENTRY, kind="prove", task_imports=["Mathlib"],
                    verified_modules=set(), limits=policy.ADMIN_BUNDLE_LIMITS,
                )
                self.assertEqual(
                    policy.static_guard_files({ENTRY: path}, **kwargs),
                    policy.static_guard_files({ENTRY: source}, **kwargs),
                )

    def test_store_requires_exact_artifact_pairs_and_persists_path_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = PlatformStore(Path(temp) / "state")
            self.addCleanup(store.close)
            admin_token = store.issue_token(
                handle="bundle-admin", scopes=["admin", "submit", "publish"], issued_by="bootstrap",
            )
            submit_token = store.issue_token(
                handle="bundle-user", scopes=["submit"], issued_by="bundle-admin",
            )
            admin = store.authenticate_token(admin_token["token"])
            submitter = store.authenticate_token(submit_token["token"])
            store.create_tasks(
                desk="goldbach",
                items=[{
                    "id": "L-goldbach-bundle-upload",
                    "module": MODULE,
                    "statement": "True",
                    "plain_statement": {"zh": "上传测试", "en": "Upload test"},
                }],
                actor=admin,
                skip_lean_check=True,
            )
            olean_path = ENTRY[:-5] + ".olean"
            with self.assertRaises(StoreError) as raised:
                store.create_submission(
                    task_id="L-goldbach-bundle-upload", kind="prove",
                    files={ENTRY: SOURCE, olean_path: b"cache"}, actor=submitter,
                )
            self.assertEqual(raised.exception.code, "precompiled_forbidden")

            server_path = olean_path + ".server"
            with self.assertRaises(StoreError) as raised:
                store.create_submission(
                    task_id="L-goldbach-bundle-upload", kind="prove",
                    files={ENTRY: SOURCE, olean_path: b"cache", server_path: b"server"}, actor=admin,
                )
            self.assertEqual(raised.exception.code, "invalid_precompiled")

            with tempfile.TemporaryDirectory() as upload_dir:
                source = Path(upload_dir) / "source"
                source.write_bytes(SOURCE)
                attachment = Path(upload_dir) / "cache"
                attachment.write_bytes(b"cached olean")
                result = store.create_submission(
                    task_id="L-goldbach-bundle-upload", kind="prove",
                    files={ENTRY: source, olean_path: attachment}, actor=admin,
                )
            payload = store._conn.execute(
                "SELECT payload_json FROM jobs WHERE id = ?", (result["job_id"],),
            ).fetchone()[0]
            self.assertTrue(json.loads(payload)["precompiled"])
            self.assertEqual(store.read_submission_files(result["submission_id"])[olean_path], b"cached olean")
            self.assertIsInstance(store.read_submission_files(result["submission_id"], as_paths=True)[olean_path], Path)

            # Registration and recovery publish source modules while preserving
            # the full attachment manifest used to bind and dispatch the upload.
            event = {
                "event_id": "accepted-precompiled-upload",
                "event_type": "completed",
                "job_id": result["job_id"],
                "verdict": "accepted",
                "worker_id": "trusted-worker",
            }
            with (
                patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")),
                patch.object(Path, "read_text", side_effect=AssertionError("whole-file read")),
            ):
                accepted = store.apply_ci_v4_event(event)
            self.assertEqual(accepted["verdict"], "accepted")
            proof = store._conn.execute(
                "SELECT module, files_json, entry_sha256 FROM verified_proofs",
            ).fetchone()
            self.assertEqual(proof["module"], MODULE)
            self.assertEqual([f["path"] for f in json.loads(proof["files_json"])], [ENTRY])
            source_digest = hashlib.sha256(SOURCE).hexdigest()
            self.assertEqual(proof["entry_sha256"], source_digest)
            self.assertEqual(store._conn.execute("SELECT count(*) FROM verified_proofs").fetchone()[0], 1)
            self.assertEqual(store.read_submission_files(result["submission_id"])[olean_path], b"cached olean")
            published_source = store.proofs_dir / ENTRY
            self.assertEqual(published_source.read_bytes(), SOURCE)
            self.assertFalse((store.proofs_dir / olean_path).exists())

            published_source.unlink()
            with patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")):
                bridge._restore_proofs(store, {
                    "job_id": result["job_id"], "files": [(ENTRY, source_digest)],
                }, verified_map={})
            self.assertEqual(published_source.read_bytes(), SOURCE)
            self.assertTrue(store.apply_ci_v4_event(event)["duplicate"])

    def test_streamed_theorem_name_preserves_the_last_regex_match(self) -> None:
        sources = [
            "import Mathlib\ntheorem first : True := trivial\nprotected theorem final : True := trivial\n",
            "\nprivate\n theorem\n qualified.final' : True := trivial\n",
            "theorem\nprivate theorem hidden : True := trivial",
            "private\nprivate theorem nested : True := trivial",
            "\n\u2003protected\t theorem name : True := trivial\n",
            "import Mathlib\n" + " " * 200_000 + "theorem final : True := trivial",
            "import Mathlib\n" + "x" * 200_000 + "\ntheorem final : True := trivial",
            "import Mathlib\n",
        ]
        for source in sources:
            with self.subTest(prefix=source[:80]), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "source.lean"
                path.write_text(source, encoding="utf-8")
                names = policy.THEOREM_DECL_RE.findall(source)
                expected = names[-1] if names else MODULE
                with (
                    patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")),
                    patch.object(Path, "read_text", side_effect=AssertionError("whole-file read")),
                ):
                    self.assertEqual(policy.extract_theorem_name(path, MODULE), expected)

    def test_streamed_source_checks_whole_long_lines_and_multibyte_boundaries(self) -> None:
        cases = [
            (b"import Mathlib\n" + b" " * 200_000 + SOURCE.split(b"\n", 1)[1], False),
            (b"import Mathlib\n" + b"x" * 200_000 + b"\nmacro bad := 0\n", True),
            (b"import Mathlib\n/- " + ("\u03bb" * 70_000).encode() + b" -/\n" + SOURCE.split(b"\n", 1)[1], False),
            (b"import Mathlib\n" + b" " * 65_500 + b"so@[simp]rry\n" + SOURCE.split(b"\n", 1)[1], True),
        ]
        for source, rejected in cases:
            with self.subTest(size=len(source)), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "source.lean"
                path.write_bytes(source)
                with (
                    patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")),
                    patch.object(Path, "read_text", side_effect=AssertionError("whole-file read")),
                ):
                    result = policy.static_guard_files(
                        {ENTRY: path}, entry_file=ENTRY, kind="prove", task_imports=[],
                        verified_modules=set(), limits=policy.ADMIN_BUNDLE_LIMITS,
                    )
                self.assertEqual(bool(result["errors"]), rejected, result["errors"])

    def test_dispatch_forwards_precompiled_flag_and_all_path_backed_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = PlatformStore(Path(temp) / "state")
            self.addCleanup(store.close)
            admin_token = store.issue_token(
                handle="dispatch-admin", scopes=["admin", "submit"], issued_by="bootstrap",
            )
            admin = store.authenticate_token(admin_token["token"])
            store.create_tasks(
                desk="goldbach",
                items=[{
                    "id": "L-goldbach-bundle-upload",
                    "module": MODULE,
                    "statement": "True",
                    "plain_statement": {"zh": "上传测试", "en": "Upload test"},
                }],
                actor=admin,
                skip_lean_check=True,
            )
            with tempfile.TemporaryDirectory() as upload_dir:
                attachment = Path(upload_dir) / "cache"
                attachment.write_bytes(b"cached olean")
                result = store.create_submission(
                    task_id="L-goldbach-bundle-upload", kind="prove",
                    files={ENTRY: SOURCE, ENTRY[:-5] + ".olean": attachment}, actor=admin,
                )

            client = Mock(token="test", submit_job=Mock(return_value=(202, {})))
            with patch.object(ci_v4, "get_ci_v4_callback_base", return_value=""):
                dispatcher = ci_v4.CiV4Dispatcher(store, client=client)
                self.assertEqual(dispatcher.dispatch_pending_once(), 1)

            meta, archive = client.submit_job.call_args.args
            self.assertTrue(meta["precompiled"])
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
                self.assertEqual(set(bundle.getnames()), {ENTRY, ENTRY[:-5] + ".olean"})
                self.assertEqual(bundle.extractfile(ENTRY[:-5] + ".olean").read(), b"cached olean")
            self.assertEqual(result["state"], "queued")


if __name__ == "__main__":
    unittest.main()
