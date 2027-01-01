"""Operator assembly receipts: no live access, credentials, task closures or score writes."""

import hashlib
import hmac
import io
import json
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from deploy.web.control_plane import PlatformStore
from deploy.web.desk.three_db_lifecycle import Lifecycle
from deploy.web.verified_imports import VerifiedImports
from ops import import_assembly as cli
from ops.phase1_assets import _load_targets
from tests.support.http_site import ThreeDatabaseHTTPFixture
from tests.support.postgres import TEST_DSN, PostgresFixture
from tests.support.sqlite import bootstrap, raw_copy

ROOT = "Conjectures.LanglandsBridges.Assembly"
MODULE = ROOT + ".FiberTransfer"
SHA = "1" * 64
KEY = secrets.token_bytes(32)


def receipt(**changes):
    doc = {
        "repo": cli.REPO,
        "owner": 103875245,
        "pr": 16514,
        "base": "a" * 40,
        "head": "b" * 40,
        "merge": "c" * 40,
        "approval_id": 42,
        "assembly_root": ROOT,
        "audit_sha256": "f" * 64,
        "exports": {MODULE: SHA},
        "support": {"Conjectures.Liuxiv.Support": "3" * 64},
    }
    return doc | changes


def sign(doc, domain=b"goldbach-assembly-v1\0"):
    body = doc if isinstance(doc, bytes) else json.dumps(doc, sort_keys=True).encode()
    return hmac.new(KEY, domain + body, "sha256").hexdigest().encode() + b"\n" + body + b"\n"


class SignatureTests(unittest.TestCase):
    def test_strict_fields_domain_and_types(self):
        doc = receipt()
        self.assertEqual(cli.validate(sign(doc), KEY), doc)
        for raw in (
            sign(doc, b"goldbach-owner-proof-v1\0"),
            sign(doc).replace(b"Fiber", b"Other"),
            sign(b'{"a":1,"a":2}'),
            sign(b'{"a":{"b":1,"b":1}}'),
            b"bad",
        ):
            with self.assertRaises(ValueError):
                cli.validate(raw, KEY)
        for change in (
            {"owner": 1},
            {"pr": True},
            {"owner": 103875245.0},
            {"approval_id": 0},
            {"approval_id": True},
            {"head": "a" * 40},
            {"merge": "x" * 40},
            {"task": "absent"},
            {"audit_sha256": ""},
            {"repo": "unrelated"},
            {"assembly_root": "Conjectures.X"},
            {"exports": {}},
            {"exports": {MODULE: "A" * 64}},
            {"support": {MODULE: SHA}},
            {"support": {"Main": SHA}},
            {"support": {"Conjectures.X../escape": SHA}},
            {"exports": {"Conjectures.Other.Assembly.Test": SHA}},
            {"exports": {ROOT + "2.X": SHA}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cli.validate(sign(receipt(**change)), KEY)


class AssemblyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.work = self.state / "work"
        self.work.mkdir()
        raw_copy(self.work)
        bootstrap(self.work)
        self.store = PlatformStore(self.state / "control-plane", three_db_dir=self.work)
        self.addCleanup(self.store.close)
        self.index = self.store.verified_index_path
        self.service = self.store.three_db_lifecycle

    def intake(self, doc, apply=True, baseline=None, check=lambda: None):
        return cli.run(
            self.service, cli.validate(sign(doc), KEY), baseline or {}, self.index, check, apply=apply
        )

    def unrelated(self):
        tables = ("tasks", "jobs", "actors", "submissions", "goldbach_leases", "core_outbox", "reductions")
        return {t: [tuple(row) for row in self.store._conn.execute("SELECT * FROM " + t)] for t in tables}

    def test_initial_and_repeated_import_preserve_existing_attribution(self):
        before = self.unrelated()
        self.intake(receipt(pr=100, head="d" * 40, support={}))
        old = tuple(
            self.store._conn.execute("SELECT * FROM verified_proofs WHERE module=?", (MODULE,)).fetchone()
        )
        support = {f"Conjectures.Liuxiv.Legacy{i}": SHA for i in range(15)}
        support.update({f"Conjectures.Ember.Nyll.More.Sub.Other.Site.Node{i}": SHA for i in range(709)})
        exports = {MODULE: SHA, **{ROOT + f".Core.Example{i}": SHA for i in range(474)}}
        doc = receipt(exports=exports, support=support)
        baseline = {k: v for k, v in support.items() if ".Ember." in k}
        old_index = self.index.read_bytes()
        self.assertEqual(self.intake(doc, False, baseline)["new_support"], 15)
        self.assertEqual(self.index.read_bytes(), old_index)
        self.assertEqual(self.store.get_verified_imports_map(), {MODULE: SHA})
        result = self.intake(doc, baseline=baseline)
        self.assertEqual((result["new_exports"], result["new_support"], result["reused"]), (474, 15, 710))
        self.assertEqual(self.intake(doc, baseline=baseline)["reused"], 1199)
        self.assertEqual(
            old,
            tuple(
                self.store._conn.execute("SELECT * FROM verified_proofs WHERE module=?", (MODULE,)).fetchone()
            ),
        )
        public = VerifiedImports(json.dumps(baseline).encode()).response(self.store, compress=False)[0]
        self.assertEqual(json.loads(public), support | exports)
        self.assertEqual(self.store._verified_modules(set(exports)), set(exports))
        row = self.store._conn.execute(
            "SELECT * FROM verified_proofs WHERE module=?", ("Conjectures.Liuxiv.Legacy2",)
        ).fetchone()
        self.assertTrue(row["submission_id"].startswith("lib:"))
        self.assertEqual(row["archived_commit_sha"], doc["merge"])
        self.assertEqual(json.loads(row["manifest_json"])["role"], "support")
        self.assertEqual(self.unrelated(), before)
        # Crosses the asset read batch boundary. No fake local proof files are needed.
        self.assertEqual(_load_targets(self.store._conn), {})

    def test_release_rejects_partial_or_inconsistent_index_rows(self):
        self.intake(receipt())
        db = self.store._conn
        row = dict(db.execute("SELECT * FROM verified_proofs WHERE module=?", (MODULE,)).fetchone())
        manifest = json.loads(row["manifest_json"])
        file = json.loads(row["files_json"])[0]

        def rejected(field, value):
            with self.subTest(field=field, value=value):
                db.execute(f"UPDATE verified_proofs SET {field}=? WHERE module=?", (value, MODULE))
                try:
                    with self.assertRaises(ValueError):
                        _load_targets(db)
                finally:
                    db.execute(f"UPDATE verified_proofs SET {field}=? WHERE module=?", (row[field], MODULE))

        for field, value in (
            ("submission_id", "sub_ordinary"), ("submission_id", "lib:other"),
            ("submission_id", row["submission_id"] + "0"), ("task_id", "g"), ("desk", "goldbach"),
            ("decl_name", "solved"), ("ci_backend", "v3"), ("archived_at", None), ("verified_at", 0),
            ("archived_commit_sha", "d" * 40), ("archived_pr_url", row["archived_pr_url"] + "0"),
            ("entry_file", "lean/../X.lean"), ("entry_sha256", "d" * 64),
            ("manifest_json", "{}"), ("manifest_json", '{"role":"export",' + row["manifest_json"][1:]),
            ("files_json", '[{"path":"different",' + row["files_json"][2:]),
        ):
            rejected(field, value)
        for files in ([], [file, file], [file | {"path": "lean/X.lean"}], [file | {"sha256": "d" * 64}],
                      [file | {"bytes": 0}]):
            rejected("files_json", json.dumps(files))
        for change in (
            {"repo": "unrelated"}, {"owner": 1}, {"pr": 16515}, {"head": "d" * 40},
            {"merge": "e" * 40}, {"base": manifest["head"]}, {"approval_id": True}, {"audit_sha256": ""},
            {"assembly_root": "Conjectures.Other.Assembly"}, {"kind": "other"}, {"role": "support"},
            {"role": "other"}, {"module": MODULE + "X"}, {"entry_sha256": "e" * 64}, {"extra": 1},
        ):
            rejected("manifest_json", json.dumps(manifest | change))
        self.assertEqual(_load_targets(db), {})

    def test_conflict_unarchived_and_reserved(self):
        doc = receipt(support={})
        self.intake(doc)
        with self.assertRaisesRegex(ValueError, "catalogue source conflict"):
            self.intake(doc, baseline={MODULE: "2" * 64})
        with self.assertRaisesRegex(ValueError, "registered source conflict"):
            self.intake(receipt(exports={MODULE: "2" * 64}))
        self.store._conn.execute("UPDATE verified_proofs SET archived_commit_sha=NULL")
        with self.assertRaisesRegex(ValueError, "not archived"):
            self.intake(receipt())
        self.store._conn.execute("UPDATE tasks SET module=? WHERE id='g'", (ROOT + ".Reserved",))
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.intake(receipt(exports={ROOT + ".Reserved": SHA}))
        self.assertEqual(self.store.get_verified_imports_map(), {MODULE: SHA})

    def test_writer_change_rolls_back_and_index_failure_is_repairable(self):
        doc = receipt()
        checks = iter([True, False])
        with self.assertRaisesRegex(ValueError, "changed"):
            self.intake(doc, check=lambda: cli.require(next(checks), "writer changed"))
        self.assertEqual(self.store._verified_modules(set(doc["exports"])), set())
        before = self.index.read_bytes()
        with (
            patch.object(cli.vault, "atomic_write_bytes", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.intake(doc)
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(self.intake(doc)["reused"], 2)
        self.assertEqual(self.store.get_verified_imports_map(), doc["exports"] | doc["support"])

    def test_parallel_same_and_distinct_receipts(self):
        docs = [receipt(exports={ROOT + f".Batch{n}": SHA}) for n in (1, 1, 2, 2)]
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.intake, docs))
        self.assertEqual(sum(r["new_exports"] for r in results), 2)
        self.assertEqual(sum(r["new_support"] for r in results), 1)
        self.assertEqual(len(self.store.get_verified_imports_map()), 3)

    def test_concurrent_conflict_never_replaces_the_winner(self):
        def attempt(sha):
            try:
                self.intake(receipt(exports={MODULE: sha}, support={}))
            except ValueError as exc:
                self.assertIn("source conflict", str(exc))
                return None
            return sha

        with ThreadPoolExecutor(2) as pool:
            winners = [s for s in pool.map(attempt, [SHA, "d" * 64]) if s]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.get_verified_imports_map(), {MODULE: winners[0]})

    def test_old_rebuild_loses_race_and_retries_from_database(self):
        atomic = cli.vault.atomic_write_bytes
        later = receipt(exports={ROOT + ".Later": SHA}, support={})

        def write(path, raw):
            if later["exports"].keys().isdisjoint(json.loads(raw)):
                with self.service._db(self.service.core_path, "concurrent") as db:
                    cli.insert(db, later, later["exports"], 1)
            return atomic(path, raw)

        with patch.object(cli.vault, "atomic_write_bytes", side_effect=write) as writes:
            self.intake(receipt(support={}))
        self.assertEqual(writes.call_count, 2)
        self.assertEqual(self.store.get_verified_imports_map(), {MODULE: SHA, **later["exports"]})

    def test_production_cli_default_read_only_and_binding_check(self):
        catalogue = self.state / "catalogue"
        catalogue.mkdir()
        (catalogue / "verified-imports.json").write_bytes(b"{}")
        binding = {
            "enabled": True,
            "hashes": {"catalogue/verified-imports.json": hashlib.sha256(b"{}").hexdigest()},
        }
        token = secrets.token_hex(32)
        self.enterContext(patch.object(cli.phase1_writer, "read_binding", return_value=binding))
        self.enterContext(patch.object(cli.phase1_writer, "working_root", return_value=self.state))
        self.enterContext(patch.object(cli.ci_v4, "get_ci_v4_token", return_value=token))
        self.enterContext(patch.dict(cli.os.environ, {"STATE_DIRECTORY": str(self.state)}))
        with patch(__name__ + ".KEY", token.encode()):
            raw = sign(receipt())

        def invoke(*flags):
            out = io.StringIO()
            with (
                patch.object(cli.sys, "argv", ["import_assembly", *flags]),
                patch.object(cli.sys, "stdin") as stdin,
                redirect_stdout(out),
            ):
                stdin.buffer = io.BytesIO(raw)
                cli.main()
            self.assertNotIn(token, out.getvalue())
            return json.loads(out.getvalue())

        self.assertEqual(invoke()["mode"], "dry-run")
        self.assertEqual(self.store.get_verified_imports_map(), {})
        self.assertEqual(invoke("--apply")["new_exports"], 1)
        binding["enabled"] = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            invoke("--apply")


@unittest.skipUnless(TEST_DSN, "requires isolated PostgreSQL test DSN")
class AssemblyPostgresTests(PostgresFixture, ThreeDatabaseHTTPFixture):
    def test_postgres_commit_and_reimport(self):
        service = Lifecycle(self.work)
        index = self.state_dir / "control-plane" / "verified-imports.json"
        doc = receipt()
        for count in (1, 0):
            result = cli.run(service, doc, {}, index, lambda: None, apply=True)
            self.assertEqual(result["new_exports"], count)
        self.assertEqual(json.loads(index.read_bytes())[MODULE], SHA)
        with service._db(service.core_path) as db:
            self.assertEqual(_load_targets(db), {})
