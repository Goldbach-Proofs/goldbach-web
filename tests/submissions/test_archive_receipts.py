"""Every archived module must match its own proof and its current submission."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web import core_postgres
from deploy.web.control_plane import bridge, policy
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk.protocol import submission_files_digest

from tests.support import archive as fixture
from tests.support import postgres as pg


class ArchiveReceiptTests(fixture.BridgeFixture):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        super().setUp()
        self.work = self.root
        self.modules = [fixture.M] + [f"{fixture.M}.Part{i}" for i in range(4)]
        self.files = [dict(path=policy.module_to_relpath(module), sha256=fixture.SHA, bytes=3)
                      for module in self.modules]
        self.payload["files"] = self.files
        self.db.execute("UPDATE jobs SET payload_json=?", (json.dumps(self.payload),))
        self.db.execute("UPDATE submissions SET files_json=?,file_count=?", (json.dumps(self.files), len(self.files)))
        self.db.execute("UPDATE goldbach_leases SET source_sha256=? WHERE desk='goldbach' AND token_hash='old'",
                        (submission_files_digest(self.files),))
        self.db.execute("UPDATE verified_proofs SET archived_commit_sha=NULL,archived_at=NULL")
        self.db.executemany("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,
            entry_file,entry_sha256,files_json,verified_at)
            VALUES(?,'goldbach','g','s',?,?,?,2)""",
            [(module, f["path"], f["sha256"], json.dumps([f])) for module, f in zip(self.modules[1:], self.files[1:])])
        self.verified()
        self.event = dict(event_id="archive", job_id="j", archive_status="archived", **fixture.ARCHIVE)
        self.workspace = self.desk.three_db_lifecycle._workspace

    def open_store(self, postgres=False):
        if postgres:
            self.db.close()
            (self.work / "workspace.json").write_text(json.dumps({"workspace_id": self.workspace}))
            creds = self.parent / "creds"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
            pg.PostgresFixture.configure_core(self, creds)
            self.addCleanup(core_postgres.close_pools)
        self.store = PlatformStore(self.parent / "vault", three_db_dir=self.work)
        self.addCleanup(self.store.close)
        self.db = self.store._conn

    def test_noncanonical_receipts_do_not_publish(self):
        self.open_store()
        epoch = self.store._write_epoch
        for status in ("alternative", "duplicate", "conflict"):
            event = dict(self.event, event_id=status, archive_status=status)
            result = self.store.apply_ci_v4_archived(event)
            self.assertEqual(result["entries"], [])
            self.assertEqual(result["archive_status"], status)
            self.assertEqual(self.store._write_epoch, epoch)
            self.assertTrue(self.store.apply_ci_v4_archived(event)["duplicate"])
        self.assertFalse(self.db.execute("SELECT 1 FROM verified_proofs WHERE archived_at IS NOT NULL").fetchone())

    def check_archive(self):
        last = self.modules[-1]
        with self.store._tx():
            self.db.execute("UPDATE verified_proofs SET entry_sha256='wrong' WHERE module=?", (last,))
        with self.assertRaises(ValueError):
            self.store.apply_ci_v4_archived(self.event)
        for query in ("SELECT 1 FROM verified_proofs WHERE archived_at IS NOT NULL",
                      "SELECT 1 FROM goldbach_leases WHERE published_sha IS NOT NULL",
                      "SELECT 1 FROM ci_v4_events WHERE event_id='archive'",
                      "SELECT 1 FROM audit_log WHERE action='proof.archived'"):
            self.assertIsNone(self.db.execute(query).fetchone())
        with self.store._tx():
            self.db.execute("UPDATE verified_proofs SET entry_sha256=? WHERE module=?", (fixture.SHA, last))
        first = fixture.FINISHED + 10
        with patch("time.time", return_value=first) as clock, \
                patch.object(bridge, "_bound_submission", wraps=bridge._bound_submission) as bind:
            self.assertEqual(self.store.apply_ci_v4_archived(self.event)["archived"], len(self.modules))
            self.assertEqual(bind.call_count, 2)  # Recheck after publishing the lease.
            bind.reset_mock()
            self.assertTrue(self.store.apply_ci_v4_archived(self.event)["duplicate"])
            bind.assert_not_called()
            clock.return_value += 60
            self.store.apply_ci_v4_archived(dict(self.event, event_id="replay"))
            bind.assert_called_once()
        archived = self.db.execute("SELECT module, archived_at FROM verified_proofs")
        self.assertEqual({r[0]: r[1] for r in archived}, dict.fromkeys(self.modules, first))
        entries = self.db.execute("SELECT target FROM audit_log WHERE action='proof.archived' ORDER BY seq")
        self.assertEqual([r[0] for r in entries], self.modules * 2)
        leases = self.db.execute("SELECT desk,published_sha FROM goldbach_leases WHERE published_sha IS NOT NULL")
        self.assertEqual([tuple(r) for r in leases], [("goldbach", fixture.COMMIT)])

    def test_sqlite_archive_rollback_and_replay(self):
        self.open_store()
        self.check_archive()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_archive_rollback_and_replay(self):
        self.open_store(postgres=True)
        self.check_archive()

    def test_every_helper_must_match_the_desk_submission_hash_and_commit(self):
        self.open_store()
        self.store.apply_ci_v4_archived(self.event)
        for field, value in (("desk", "erdos"), ("submission_id", "missing"), ("task_id", "h"),
                             ("entry_file", fixture.ENTRY), ("entry_sha256", "wrong"),
                             ("archived_commit_sha", "e" * 40), ("archived_at", None)):
            helper = dict(fixture.ARCHIVE, module=self.modules[-1])
            if field == "archived_commit_sha":
                helper["commit_sha"] = value
            with self.subTest(field=field), self.assertRaises(ValueError), self.store._tx():
                self.db.execute(f"UPDATE verified_proofs SET {field}=? WHERE module=?", (value, helper["module"]))
                bridge.apply_bound_archives_locked(self.db, [fixture.ARCHIVE, helper], {"goldbach", "erdos"})

    def test_revalidate_after_a_lease_write_or_intervening_generator(self):
        self.open_store()
        self.db.execute("""CREATE TEMP TRIGGER change_canonical AFTER UPDATE OF published_sha ON goldbach_leases
            BEGIN UPDATE verified_proofs SET entry_sha256='wrong' WHERE module='Conjectures.Test'; END""")
        with self.assertRaises(ValueError):
            self.store.apply_ci_v4_archived(self.event)
        self.db.execute("DROP TRIGGER change_canonical")
        self.store.apply_ci_v4_archived(self.event)

        def changes():
            yield fixture.ARCHIVE
            self.db.execute("UPDATE jobs SET result_json='{}' WHERE id='j'")
            yield fixture.ARCHIVE

        with self.assertRaises(ValueError), self.store._tx():
            bridge.apply_bound_archives_locked(self.db, changes(), {"goldbach"})

    def test_nonadjacent_receipts_are_rechecked_even_when_the_commit_matches(self):
        self.open_store()
        self.store.apply_ci_v4_archived(self.event)
        module = "Conjectures.Other"
        path = policy.module_to_relpath(module)
        files = [dict(path=path, sha256=fixture.SHA, bytes=3)]
        payload = dict(desk="erdos", task_id="h", statement_sha256="sha-h", kind="prove",
                       desk_submission_id="e" * 40, submission_id="s2", module=module, entry_file=path, files=files)
        with self.store._tx():
            self.db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                target_module,source_sha256,run_id,finished_at,verdict,published_sha,task_rev)
                VALUES('erdos',31,'other-archive','h','sha-h','a','ip',0,8000,8000,0,?,1,?,?,100,2,'ACCEPTED',?,1)""",
                (payload["desk_submission_id"], module, fixture.SHA, fixture.COMMIT))
            self.db.execute("""INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
                bundle_sha256,file_count,total_bytes,files_json,state,created_at,finished_at)
                VALUES('s2','erdos','h','prove',?,?,1,'a','digest2',1,3,?,'accepted',1,2)""",
                (module, path, json.dumps(files)))
            self.db.execute("""INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,
                stage,result_json,created_at,finished_at) SELECT 'j2','verify','erdos','s2',1,?,'completed',
                'accepted',result_json,1,2 FROM jobs WHERE id='j'""", (json.dumps(payload),))
            self.db.execute("""UPDATE tasks SET status='proved',canonical_submission_id='s2',
                resolved_module=?,resolved_sha256=? WHERE id='h'""", (module, fixture.SHA))
            self.db.execute("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,
                entry_file,entry_sha256,files_json,verified_at,archived_commit_sha,archived_at)
                VALUES(?,'erdos','h','s2',?,?,?,2,?,3)""", (module, path, fixture.SHA, json.dumps(files), fixture.COMMIT))
            a, b = fixture.ARCHIVE, dict(fixture.ARCHIVE, module=module)
            with patch.object(bridge, "_bound_submission", wraps=bridge._bound_submission) as bind:
                n = bridge.apply_bound_archives_locked(self.db, [a, a, b, b, a], {"goldbach", "erdos"})
            self.assertEqual(n, 0)
            self.assertEqual([call.args[1] for call in bind.call_args_list], ["j", "j2", "j"])
