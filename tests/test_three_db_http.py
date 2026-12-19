"""Run the existing signed submission flows against the migrated Web application."""
import base64
from contextlib import closing
import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
from urllib.parse import urlencode
from unittest.mock import patch
from io import BytesIO
from zipfile import ZipFile

from ops.prepare_sqlite_3db import prepare
from ops.sqlite_3db import files

if __package__:
    from . import test_control_plane_integration as control
    from .test_sqlite_3db_migration import SnapshotFixture
else:
    import test_control_plane_integration as control
    from test_sqlite_3db_migration import SnapshotFixture


class ThreeDatabaseHTTPFixture(SnapshotFixture):
    _req = control.ControlPlaneIntegrationTests._req
    expected_state_databases = set()

    def problem_fixture(self):
        return {}

    def setUp(self):
        super().setUp()
        self.work = self.parent / "work"
        self.state_dir = self.parent / "live-state"
        self.state_dir.mkdir()
        (self.state_dir / "ip-count.key").write_bytes(b"k" * 32)
        creds = self.parent / "credentials"
        creds.mkdir()
        (creds / "webhook").write_bytes(b"test-webhook-secret")
        (creds / "staging-basic").write_bytes(b"stage:pass123")
        self.basic_header = "Basic " + base64.b64encode(b"stage:pass123").decode()
        self._ci_v4_token = "test-ci-v4-secret-token"
        self._v4_evt_seq = 0
        self.events = []
        self.seed_mod = "Conjectures.Goldbach.SnapshotExisting"
        self.seed_sha = "1" * 64
        snapshot = self.graph.parent
        gap = json.loads((control.REPO_ROOT / "tests/fixtures/gaps.json").read_bytes())["gaps"][0]
        (snapshot / "gaps.json").write_text(json.dumps({"gaps": [gap]}))
        (snapshot / "problems.json").write_text(json.dumps(self.problem_fixture()))
        (snapshot / "history.json").write_text("[]")
        (snapshot / "revision").write_text("a" * 40)
        (snapshot / "verified-imports.json").write_text(json.dumps({self.seed_mod: self.seed_sha}))
        with closing(sqlite3.connect(self.platform)) as db, db:
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug!='goldbach'")
            db.execute("""INSERT INTO routes(desk,id,title_zh,title_en,created_at)
                          VALUES('goldbach','correlation','相关','Correlation',1)""")
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                             origin,opened_at,created_at,updated_at)
                          VALUES(?,'goldbach',?,?,?,?,'seed',1,1,1)""",
                       (gap["id"], gap["module"], gap["file"], gap["statement"],
                        hashlib.sha256(gap["statement"].encode()).hexdigest()))
        with closing(sqlite3.connect(self.paths["verdicts"])) as db, db:
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,1)", (gap["id"],))
        self.migrate()
        self.before = self.snapshot()
        prepare(self.out, self.work)

        env = patch.dict(os.environ, {
            "DATA_ROOT": str(snapshot.parent), "STATE_DIRECTORY": str(self.state_dir),
            "CREDENTIALS_DIRECTORY": str(creds), "RELEASE_ROOT": str(self.parent),
            "WEB_ENV": "staging", "SITE_SHA": "b" * 40, "PUBLIC_ORIGIN": "http://127.0.0.1",
            "GOLDBACH_STATIC_CDN": "0", "GOLDBACH_IMAGE_CDN": "0",
            "GOLDBACH_CI_V4_TOKEN": self._ci_v4_token, "GOLDBACH_CI_V4_URL": "http://127.0.0.1:1",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.configure_core(creds)
        self.rt = control._load_runtime_module()
        handler = self.rt._load_site(snapshot, self.work)
        self.addCleanup(self.rt.current_app.stop_background_threads)
        # The tests deliver signed worker responses directly over HTTP.
        self.rt.current_app.CONTROL_PLANE.ci_v4_dispatcher.stop()
        self.rt.request_handler = lambda: handler
        server = self.rt.Server(("127.0.0.1", 0), None)
        self.addCleanup(server.server_close)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)

    def configure_core(self, creds):
        pass

    def _post_v4_webhook(self, path, payload):
        payload = dict(payload, event_id=f"three-db-{len(self.events)}")
        self.events.append((path, payload))
        return control.ControlPlaneIntegrationTests._post_v4_webhook(self, path, payload)

    def tearDown(self):
        self.assertEqual(self.before, self.snapshot())
        self.assertEqual(files.digest(self.graph), files.digest(self.work / "fact-graph.sqlite"))
        self.assertEqual({path.name for path in self.state_dir.rglob("*.sqlite3")}, self.expected_state_databases)
        self.assertEqual((self.state_dir / "ip-count.key").read_bytes(), b"k" * 32)
        for filename in ("goldbach.sqlite3", "activity.sqlite3"):
            with self.connection(filename) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def connection(self, filename, *, write=False):
        mode = 'rw' if write else 'ro'
        return closing(sqlite3.connect((self.work / filename).as_uri() + f"?mode={mode}", uri=True))


class ThreeDatabaseHTTPTests(ThreeDatabaseHTTPFixture):
    def replay_events(self):
        for path, payload in self.events:
            status, _, body = control.ControlPlaneIntegrationTests._post_v4_webhook(self, path, payload)
            self.assertEqual(status, 200, body)
            self.assertTrue(json.loads(body)["duplicate"])

    def check_callbacks(self, commit):
        self.replay_events()
        with self.connection("goldbach.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ci_v4_events").fetchone()[0], len(self.events))
            self.assertEqual(db.execute("SELECT desk,state FROM jobs").fetchall(), [("goldbach", "completed")])
            self.assertEqual(db.execute("SELECT desk,state FROM submissions").fetchall(), [("goldbach", "accepted")])
            self.assertEqual(db.execute("SELECT desk,status FROM tasks WHERE status='proved'").fetchall(),
                             [("goldbach", "proved")])
            self.assertEqual(db.execute("SELECT desk,archived_commit_sha FROM verified_proofs").fetchall(),
                             [("goldbach", commit)])
            self.assertEqual(db.execute("SELECT desk FROM verdicts").fetchall(), [("goldbach",)])
            entry, file_hash = db.execute("SELECT entry_file,entry_sha256 FROM verified_proofs").fetchone()
            self.assertEqual(files.digest(self.state_dir / "control-plane/proofs" / entry), file_hash)

    def test_native_submission_and_signed_completion(self):
        control.ControlPlaneIntegrationTests.test_03_pull_worker_proof_bridges_to_original_desk_and_verified_imports(self)
        self.check_callbacks("a" * 40)

    def test_dynamic_desk_upload_and_signed_completion(self):
        control.ControlPlaneIntegrationTests.test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self)
        self.check_callbacks("b" * 40)
        with self.connection("goldbach.sqlite3") as db:
            self.assertEqual(db.execute("SELECT desk,verdict,published_sha FROM goldbach_leases").fetchall(),
                             [("goldbach", "ACCEPTED", "b" * 40)])

    def test_certificate_eligibility_for_bound_native_proof(self):
        self.test_dynamic_desk_upload_and_signed_completion()
        desk = self.rt.current_app.DESKS["goldbach"]
        with desk.transaction() as conn:
            run, attempt = conn.execute("SELECT run_id, attempt FROM verdicts").fetchone()
            record = desk.certificate_record(conn, run, attempt)
            self.assertEqual(record["github_uid"], 12345)
            self.assertEqual(record["handle"], "matthew-test")
            self.assertEqual(record["gap"]["id"], record["task_id"])
            self.assertEqual(record["run"], run)
            self.assertEqual(record["attempt"], attempt)
            self.assertTrue(record["evidence_url"].endswith("/commit/" + "b" * 40))
            self.assertIsNone(desk.certificate_record(conn, run, attempt + 1))

        for query in ("", "?view=summary"):
            with self.subTest(query=query):
                status, _, raw = self._req("GET", "/api/records" + query)
                self.assertEqual(status, 200)
                result, = json.loads(raw)["results"]
                self.assertIs(result["certificate"], True)
                self.assertNotIn("github_uid", result)

        from web.certificate import ORIGIN

        path = f"/certificate?run={run}&attempt={attempt}&lang=en"
        status, headers, body = self._req("GET", path)
        self.assertEqual(status, 503, body)
        self.assertIn(b"not configured", body)
        self.assertEqual(headers["Cache-Control"], "private, no-store")

        from types import SimpleNamespace
        draft = dict(statement_zh="命题摘要", value_zh="研究价值",
                     statement_en="Verified statement", value_en="Research significance")
        queue = SimpleNamespace(lookup=lambda key: ("ready", draft))
        jobs = patch.dict(self.rt.current_app._APP._ns, CERTIFICATE_JOBS=queue)
        jobs.start()
        self.addCleanup(jobs.stop)
        status, headers, body = self._req("GET", path)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertIn(b"matthew-test", body)
        self.assertIn(f"GB-{run}-{attempt}".encode(), body)
        self.assertIn(b"&amp;download=pdf", body)
        from web import certificate

        # The dedicated renderer test checks the real PDF. Here inspect the exact HTML
        # that crosses the renderer boundary, including the chosen private signature.
        def pdf_payload(html):
            return b"%PDF-TEST\n" + html

        renderer = patch.object(certificate, "render_certificate_pdf", side_effect=pdf_payload)
        renderer.start()
        self.addCleanup(renderer.stop)
        status, headers, body = self._req("GET", path + "&download=pdf")
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Content-Type"], "application/pdf")
        self.assertEqual(headers["Content-Disposition"], f'attachment; filename="GB-{run}-{attempt}.pdf"')
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertTrue(body.startswith(b"%PDF-"))
        status, headers, body = self._req("GET", path + "&download=1")
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Content-Disposition"], f'attachment; filename="GB-{run}-{attempt}.zip"')
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        with ZipFile(BytesIO(body)) as archive:
            page = archive.read(f"GB-{run}-{attempt}.html")
            pdf = archive.read(f"GB-{run}-{attempt}.pdf")
        self.assertIn(f'href="GB-{run}-{attempt}.pdf" download'.encode(), page)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertIn(b"matthew-test", page)
        self.assertNotIn(b"<form", page)

        oauth = self.rt.current_app.ZHIHU
        def identity(headers, uid):
            if headers.get("Cookie") == "test_owner=1" and uid == 12345:
                return {"handle": "matthew-test", "name": "Unselected nickname", "csrf": "owner-token"}
            return None

        form = {"csrf": "owner-token", "signature": "real", "real_name": "Example Author", "action": "pdf"}
        req_headers = {"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded", "Cookie": "test_owner=1"}
        with patch.object(oauth, "certificate_identity", side_effect=identity):
            for overrides, fields in (({"Cookie": ""}, {}), ({"Origin": "https://example.org"}, {}),
                                      ({}, {"csrf": "wrong-token"})):
                with self.subTest(overrides=overrides, fields=fields):
                    status, headers, body = self._req("POST", path, headers={**req_headers, **overrides},
                                                      body=urlencode({**form, **fields}).encode())
                    self.assertEqual(status, 403, body)
                    self.assertIn("no-store", headers["Cache-Control"].split(", "))
            for action in ("preview", "pdf", "download"):
                with self.subTest(action=action):
                    status, headers, body = self._req("POST", path, headers=req_headers,
                                                      body=urlencode({**form, "action": action}).encode())
                    self.assertEqual(status, 200, body)
                    self.assertEqual(headers["Cache-Control"], "private, no-store")
                    self.assertEqual("Content-Disposition" in headers, action != "preview")
                    if action == "pdf":
                        self.assertEqual(headers["Content-Type"], "application/pdf")
                        self.assertEqual(headers["Content-Disposition"], f'attachment; filename="GB-{run}-{attempt}.pdf"')
                        self.assertTrue(body.startswith(b"%PDF-"))
                    elif action == "download":
                        self.assertEqual(headers["Content-Type"], "application/zip")
                        with ZipFile(BytesIO(body)) as archive:
                            self.assertIn(b"Example Author", archive.read(f"GB-{run}-{attempt}.pdf"))
                            body = archive.read(f"GB-{run}-{attempt}.html")
                    if action != "preview":
                        self.assertNotIn(b"<form", body)
                        self.assertNotIn(b"owner-token", body)
                        self.assertNotIn(b"Unselected nickname", body)
                    self.assertIn(b"Example Author", body)

        for query, expected in ((f"run={run}&attempt={attempt + 1}", 404),
                                (f"run={run}&run={run}&attempt={attempt}", 400)):
            status, headers, _ = self._req("GET", "/certificate?" + query)
            self.assertEqual(status, expected)
            self.assertEqual(headers["Cache-Control"], "private, no-store")

        with desk.transaction() as conn:
            original, = conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=?", (run, attempt)).fetchone()
        for patch_fields in ({"manifest": None}, {"kind": "refute"}, {"head_sha": "f" * 40}):
            with self.subTest(verdict_fields=patch_fields):
                with desk.transaction(write=True) as conn:
                    conn.execute("UPDATE verdicts SET body=? WHERE run_id=? AND attempt=?",
                                 (json.dumps({**json.loads(original), **patch_fields}).encode(), run, attempt))
                with desk.transaction() as conn:
                    self.assertIsNone(desk.certificate_record(conn, run, attempt))
                status, _, raw = self._req("GET", "/api/records?view=summary")
                self.assertEqual(status, 200)
                self.assertIs(json.loads(raw)["results"][0]["certificate"], False)
        with desk.transaction(write=True) as conn:
            conn.execute("UPDATE verdicts SET body=? WHERE run_id=? AND attempt=?", (original, run, attempt))
        with self.connection("goldbach.sqlite3", write=True) as db, db:
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (record["task_id"],))
        with desk.transaction() as conn:
            self.assertIsNone(desk.certificate_record(conn, run, attempt))
        status, headers, _ = self._req("GET", f"/certificate?run={run}&attempt={attempt}")
        self.assertEqual(status, 404)
        self.assertEqual(headers["Cache-Control"], "private, no-store")

    def test_signed_rejection_preserves_history(self):
        control.ControlPlaneIntegrationTests.test_v3_rejected_verdict_and_16digit_run_id_surface_in_records(self)
        self.replay_events()
        with self.connection("goldbach.sqlite3") as db:
            self.assertEqual(db.execute("SELECT desk,state FROM submissions").fetchall(), [("goldbach", "rejected")])
            self.assertEqual(db.execute("SELECT count(*) FROM verified_proofs").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM verdicts WHERE desk='goldbach'").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT count(*) FROM ci_v4_events").fetchone(), (1,))

    def test_task_edits_and_display_lease_release(self):
        control.ControlPlaneIntegrationTests.test_09_close_reopen_patch_and_hydrate_sync_to_original_desk(self)
        with self.connection("goldbach.sqlite3") as db:
            released = db.execute("SELECT count(*) FROM goldbach_leases WHERE released_at IS NOT NULL").fetchone()
            self.assertEqual(released, (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone(), (0,))
            expected = db.execute("SELECT desk,id,task_rev,status FROM tasks ORDER BY id").fetchall()
        with self.connection("activity.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_display_leases").fetchone(), (0,))
            fences = db.execute("SELECT desk,gap,task_rev,status FROM task_fences ORDER BY gap").fetchall()
            self.assertEqual(fences, expected)


class CertificateWorkerHTTPTests(ThreeDatabaseHTTPFixture):
    expected_state_databases = {"certificate-copy.sqlite3"}
    draft = dict(statement_zh="专属命题摘要", value_zh="专属研究价值",
                 statement_en="Specific verified result", value_en="Specific research value")

    second_draft = dict(statement_zh='整数自反性摘要', value_zh='整数题研究价值',
                        statement_en='Integer reflexivity', value_en='Value for the integer task')

    def configure_core(self, creds):
        from web import certificate_copy

        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []

        def generate(statement, context):
            self.calls.append((statement, context))
            self.started.set()
            if not self.release.wait(10):
                raise TimeoutError
            return self.draft if statement == '∀ n : Nat, n = n' else self.second_draft

        os.environ["MINIMAX_MPLAN_API_KEY"] = "test-only"
        provider = patch.object(certificate_copy, "generate_copy", side_effect=generate)
        provider.start()
        self.addCleanup(provider.stop)

    def test_certificate_rejects_a_statement_other_than_the_verified_one(self):
        self.addCleanup(self.release.set)
        control.ControlPlaneIntegrationTests.test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self)
        app = self.rt.current_app
        desk = app.DESKS['goldbach']
        with desk.transaction() as conn:
            run, attempt = conn.execute('SELECT run_id, attempt FROM verdicts').fetchone()
            record = desk.certificate_record(conn, run, attempt)
        key = record['copy_key']
        gap = record['gap']
        for change in ({'statement': 'theorem different_theorem : False := by'},
                       {'module': 'Conjectures.Goldbach.DifferentModule'}):
            with self.subTest(change=change), patch.dict(gap, change):
                self.assertIsNone(app.resolve_certificate_copy(key))
                self.assertEqual(self._req('GET', f'/certificate?run={run}&attempt={attempt}')[0], 404)
        self.assertEqual(app.resolve_certificate_copy(key)[0], gap['statement'])

    def test_worker_rechecks_current_public_eligibility(self):
        self.addCleanup(self.release.set)
        control.ControlPlaneIntegrationTests.test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self)
        app = self.rt.current_app
        desk = app.DESKS['goldbach']
        with desk.transaction() as conn:
            run, attempt = conn.execute('SELECT run_id, attempt FROM verdicts').fetchone()
            record = desk.certificate_record(conn, run, attempt)
        key = record['copy_key']
        self.assertEqual(app.resolve_certificate_copy(key)[0], record['gap']['statement'])
        with self.connection('goldbach.sqlite3', write=True) as db, db:
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (record['task_id'],))
        self.assertIsNone(app.resolve_certificate_copy(key))
        self.assertEqual(self._req('GET', f'/certificate?run={run}&attempt={attempt}')[0], 404)

    def test_two_verified_tasks_automatically_get_only_their_own_copy(self):
        from time import monotonic, sleep

        self.release.set()
        submit = control.ControlPlaneIntegrationTests._verify_dynamic_task_through_legacy_cli
        submit(self)
        submit(self, 'L-goldbach-certificate-integer-example', '∀ n : Int, n = n', 'u' * 43)
        app = self.rt.current_app
        desk = app.DESKS['goldbach']
        with desk.transaction() as conn:
            records = [desk.certificate_record(conn, run, attempt)
                       for run, attempt in conn.execute('SELECT run_id, attempt FROM verdicts')]
        self.assertEqual(len(records), 2)
        expected = {'∀ n : Nat, n = n': self.draft, '∀ n : Int, n = n': self.second_draft}
        deadline = monotonic() + 40
        while any(app.CERTIFICATE_JOBS.lookup(record['copy_key'])[0] != 'ready' for record in records):
            self.assertLess(monotonic(), deadline, 'Both verified proofs must be discovered without a download')
            sleep(0.05)
        self.assertCountEqual([statement for statement, _ in self.calls], expected.keys())
        for record in records:
            statement = record['gap']['statement']
            status, _, body = self._req('GET', f"/certificate?run={record['run']}&attempt={record['attempt']}")
            self.assertEqual(status, 200, body)
            self.assertIn(record['task_id'].encode(), body)
            for other_statement, draft in expected.items():
                for text in draft.values():
                    self.assertEqual(text.encode() in body, statement == other_statement, text)

    def test_discovery_error_does_not_block_other_desks_or_existing_jobs(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        app = self.rt.current_app
        app.stop_background_threads()
        self.assertFalse(app._APP._ns['_CERTIFICATE_THREAD'].is_alive())
        failed_desk, healthy_desk = object(), object()
        stop = threading.Event()
        discover = Mock(side_effect=[sqlite3.OperationalError('test discovery failure'), None])
        consume = Mock(side_effect=lambda **kwargs: stop.set() or True)
        with patch.dict(app._APP._ns, DESKS={'failed': failed_desk, 'healthy': healthy_desk},
                        discover_certificate_jobs=discover, CERTIFICATE_JOBS=SimpleNamespace(run_once=consume),
                        _PRESENCE_STOP=stop), patch.object(stop, 'wait', side_effect=stop.set):
            app._run_certificate_jobs()
        self.assertEqual([call.args for call in discover.call_args_list],
                         [(failed_desk, (0, 0)), (healthy_desk, (0, 0))])
        consume.assert_called_once()

    def test_worker_loop_survives_unexpected_exception(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        app = self.rt.current_app
        app.stop_background_threads()
        stop = threading.Event()
        calls = []

        def consume(**kwargs):
            calls.append(len(calls))
            if len(calls) == 1:
                raise RuntimeError('unexpected transient boom')
            stop.set()
            return False

        with patch.dict(app._APP._ns, DESKS={}, CERTIFICATE_JOBS=SimpleNamespace(run_once=consume),
                        _PRESENCE_STOP=stop), patch.object(stop, 'wait', return_value=False) as waiter:
            app._run_certificate_jobs()
        self.assertEqual(calls, [0, 1])
        waiter.assert_any_call(5)

    def test_updated_public_context_does_not_serve_the_previous_copy(self):
        from time import monotonic, sleep

        self.release.set()
        control.ControlPlaneIntegrationTests._verify_dynamic_task_through_legacy_cli(self)
        app = self.rt.current_app
        desk = app.DESKS['goldbach']
        with desk.transaction() as conn:
            run, attempt = conn.execute('SELECT run_id, attempt FROM verdicts').fetchone()
            record = desk.certificate_record(conn, run, attempt)
        old_key = record['copy_key']
        deadline = monotonic() + 40
        while app.CERTIFICATE_JOBS.lookup(old_key)[0] != 'ready':
            self.assertLess(monotonic(), deadline, 'The original draft did not become ready')
            sleep(0.05)
        path = f'/certificate?run={run}&attempt={attempt}'
        with patch.dict(record['gap'], {'context_en': 'Corrected public research context'}):
            self.assertIsNone(app.resolve_certificate_copy(old_key))
            self.assertEqual(self._req('GET', path)[0], 202)
            with desk.transaction() as conn:
                updated = desk.certificate_record(conn, run, attempt)
            self.assertNotEqual(updated['copy_key'], old_key)
            deadline = monotonic() + 40
            while app.CERTIFICATE_JOBS.lookup(updated['copy_key'])[0] != 'ready':
                self.assertLess(monotonic(), deadline, 'The corrected context was not picked up automatically')
                sleep(0.05)
            self.assertIn('Corrected public research context', self.calls[-1][1])
            self.assertEqual(self._req('GET', path)[0], 200)

    def test_certificate_copy_is_generated_without_a_download(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep

        self.addCleanup(self.release.set)
        control.ControlPlaneIntegrationTests.test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self)
        self.assertTrue(self.started.wait(40), "The runtime worker did not discover the verified proof")
        app = self.rt.current_app
        desk = app.DESKS["goldbach"]
        with desk.transaction() as conn:
            run, attempt = conn.execute("SELECT run_id, attempt FROM verdicts").fetchone()
            record = desk.certificate_record(conn, run, attempt)
        path = f"/certificate?run={run}&attempt={attempt}&lang=en&download=1"
        status, _, body = self._req("GET", path)
        self.assertEqual(status, 202, body)
        self.release.set()

        deadline = monotonic() + 5
        while app.CERTIFICATE_JOBS.lookup(record["copy_key"])[0] == "running" and monotonic() < deadline:
            sleep(0.05)
        from web import certificate

        with patch.object(certificate, "render_certificate_pdf", return_value=b"%PDF-TEST"), \
                ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self._req("GET", path), range(8)))
        for status, _, body in responses:
            self.assertEqual(status, 200, body)
            with ZipFile(BytesIO(body)) as archive:
                page = archive.read(f"GB-{run}-{attempt}.html")
            for text in self.draft.values():
                self.assertIn(text.encode(), page)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], record["gap"]["statement"])
        self.assertNotIn("matthew-test", repr(self.calls))


class DeskVisibilityTests(ThreeDatabaseHTTPFixture):
    tid = "L-erdos-visibility-test"

    def problem_fixture(self):
        title = {"zh": "预留测试", "en": "Reserve test"}
        gap = dict(id=self.tid, module="Conjectures.Erdos.Visibility", statement="True\n",
                   file="lean/Conjectures/Erdos/Visibility.lean", plain_statement=title,
                   imports=[], depends_on=["L-goldbach-prime-weight-extraction"], role="target", track="original")
        with closing(sqlite3.connect(self.platform)) as db, db:
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                             origin,opened_at,created_at,updated_at)
                          VALUES(?,'erdos',?,?,?,?,'seed',1,1,1)""",
                       (self.tid, gap["module"], gap["file"], "True", hashlib.sha256(b"True").hexdigest()))
            db.execute("UPDATE tasks SET metadata_json=?, route_id='original' WHERE id=?",
                       (json.dumps({"route_overridden": True}), self.tid))
        with closing(sqlite3.connect(self.paths["erdos"])) as db, db:
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,1)", (self.tid,))
        stage = dict(route_id="original", en=["Original", ""], zh=["原路线", ""],
                     tasks=[dict(id=self.tid, **title)])
        return {"erdos": dict(title=title, question=title, formula="x", summary=title, roadmap=[stage], gaps=[gap])}

    def setUp(self):
        super().setUp()
        self.app = self.rt.current_app
        self.store = self.app.CONTROL_PLANE.store
        self.tokens = {scope: self.store.issue_token("actor-" + scope, [scope])["token"]
                       for scope in ("admin", "publish", "submit")}

    def call(self, path, status=200, *, method="GET", scope=None, **payload):
        headers = {"Content-Type": "application/json"}
        if scope:
            headers["Authorization"] = "Bearer " + self.tokens[scope]
        result, _, raw = self._req(method, path, headers=headers, body=json.dumps(payload).encode() if payload else None)
        self.assertEqual(result, status, (method, path, raw[:300]))
        return raw

    def check_public(self, public):
        expected = 200 if public else 404
        self.assertEqual(b'href="erdos/' in self.call("/problems/"), public)
        self.assertEqual(b'"erdos"' in self.call("/api/v1/desks"), public)
        self.call("/api/v1/tasks?desk=erdos", 401)
        self.assertEqual(self.tid.encode() in self.call("/api/v1/tasks?desk=erdos", scope="submit"), public)
        self.assertEqual(json.loads(self.call("/api/v1/overview"))["tasks"]["open"], 1 + int(public))
        self.assertEqual(self.tid.encode() in self.call("/api/graph/summary"), public)
        self.call("/problems/erdos/", expected)
        self.call("/problems/erdos/api/tasks", 410 if public else 404)
        self.call("/problems/erdos/api/task?lemma=" + self.tid, expected)
        self.call("/api/graph/summary?desk=erdos", expected)
        self.call("/api/graph/subgraph?root=" + self.tid, expected)
        self.call("/api/v1/tasks/" + self.tid, expected)
        self.call("/api/v1/prepare", expected, method="POST", task_id=self.tid)
        self.assertEqual(self.tid in self.app.GAP_DESKS, public)
        self.assertEqual(self.tid in self.app.TASK_ROUTE, public)
        self.assertEqual("erdos" in {desk.slug for desk in self.app.PRESENCE.desks}, public)
        if public:
            self.assertEqual(self.app.TASK_ROUTE[self.tid], "original")
            self.assertEqual(self.app.DESKS["erdos"].gaps[self.tid]["role"], "target")
            self.assertEqual(self.app.DESKS["erdos"].statement_hashes[self.tid], hashlib.sha256(b"True\n").hexdigest())

    def test_compact_and_full_listings_revalidate_after_hiding_a_desk(self):
        visibility = "/api/v1/desks/erdos/visibility"
        self.call(visibility, method="POST", scope="admin", visibility="public")
        self.call("/problems/erdos/api/tasks?view=compact", 410)
        url = "/api/v1/tasks?desk=erdos&limit=200&summary=1"
        request_headers = {"Authorization": "Bearer " + self.tokens["submit"]}
        status, headers, body = self._req("GET", url, headers=request_headers)
        self.assertEqual(status, 200)
        self.assertIn("ETag", headers)
        self.assertEqual(headers["Cache-Control"], "private, no-cache")
        compact = json.loads(body)
        self.assertEqual([item["id"] for item in compact["tasks"]], [self.tid])
        self.assertNotIn("plain_statement", compact["tasks"][0])
        self.call("/api/v1/tasks?desk=erdos&limit=51", 426, scope="submit")
        full = json.loads(self.call("/api/v1/tasks?desk=erdos&limit=50", scope="submit"))
        self.assertIn("plain_statement", full["tasks"][0])
        request_headers["If-None-Match"] = headers["ETag"]
        self.assertEqual(self._req("GET", url, headers=request_headers)[0], 304)
        self.call(visibility, method="POST", scope="admin", visibility="reserve")
        status_hidden, _, body_hidden = self._req("GET", url, headers=request_headers)
        self.assertEqual(status_hidden, 200)
        self.assertEqual(json.loads(body_hidden)["tasks"], [])
        self.call("/problems/erdos/api/tasks?view=compact", 404)

    def test_promote_hide_restore_and_soft_delete(self):
        self.check_public(False)
        self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin", visibility="public")
        self.check_public(True)
        self.call("/api/v1/desks/erdos", method="PATCH", scope="admin", visibility="reserve")
        self.check_public(False)
        self.call("/api/v1/desks/erdos", method="PATCH", scope="admin", visibility="public")
        self.check_public(True)
        with self.connection("goldbach.sqlite3") as db:
            promoted_rows = db.execute("SELECT gap,opened_at FROM goldbach_task_openings WHERE desk='erdos'").fetchall()
        self.assertEqual(len(promoted_rows), 1)
        self.assertEqual(promoted_rows[0][0], self.tid)
        self.assertGreater(promoted_rows[0][1], 1)
        self.call("/api/v1/desks/erdos", method="DELETE", scope="admin", hard=True)
        self.check_public(False)
        self.call("/api/v1/prepare", 404, method="POST", scope="publish", task_id=self.tid)
        self.assertNotIn(self.tid.encode(), self.call("/api/v1/tasks?visibility=all", scope="publish"))
        self.call("/api/v1/tasks/" + self.tid, scope="admin")
        self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin", visibility="public")
        self.check_public(True)
        with self.connection("goldbach.sqlite3") as db:
            self.assertEqual(db.execute("SELECT gap,opened_at FROM goldbach_task_openings WHERE desk='erdos'").fetchall(),
                             promoted_rows)
            self.assertEqual(db.execute("SELECT id,origin FROM tasks WHERE desk='erdos'").fetchall(), [(self.tid, "seed")])

    def test_impact_rankings_separate_desks_on_a_shared_core(self):
        from ops.sqlite_3db.schema import create_agent_exchange
        from web import impact

        now = int(time.time())
        with self.connection("goldbach.sqlite3", write=True) as db, db:
            if isinstance(db, sqlite3.Connection):
                create_agent_exchange(db)  # Optional in older SQLite snapshots, installed on PostgreSQL.
        # Preview an empty ledger, then publish rewards through another checkout.
        self.assertEqual(self.app.DESK.public_status()["rankings"]["all_time"], [])
        with self.connection("goldbach.sqlite3", write=True) as db, db:
            for desk, uid, handle, points, age in (
                ("goldbach", 11, "alice", 60, 30),
                ("erdos", 11, "alice", 20, 7200),
                ("erdos", 12, "bob", 40, 60),
            ):
                task = f"T-{uid}"
                key = impact.REWARD_PREFIX + impact._sid(desk, task, "sha") + ":" + str(uid)
                reward = dict(github_uid=uid, handle=handle, numerator=points, denominator=1, credited_at=now - age)
                impact._put_setting(db, key, reward, now, f"{desk}:{task}")

        self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin", visibility="public")

        def scores(url):
            rows = json.loads(self.call(url))["items"]
            return [(row["handle"], row["points"], row["impact_points"]) for row in rows]

        self.assertEqual(scores("/api/rankings"), [("alice", 60, 60)])
        self.assertEqual(scores("/problems/erdos/api/rankings"), [("bob", 40, 40), ("alice", 20, 20)])
        self.assertEqual(scores("/problems/erdos/api/rankings?mode=hour"), [("bob", 40, 40)])
        self.assertEqual(scores("/api/rankings?scope=site"), [("alice", 80, 80), ("bob", 40, 40)])
        self.assertEqual(scores("/api/rankings?scope=site&mode=hour"), [("alice", 60, 60), ("bob", 40, 40)])

    def test_models_and_rankings_revalidate_encoded_bytes_and_hidden_desks(self):
        visibility = "/api/v1/desks/erdos/visibility"
        self.call(visibility, method="POST", scope="admin", visibility="public")
        validators = {}
        for endpoint in ("models?limit=5", "rankings?mode=models"):
            url = "/problems/erdos/api/" + endpoint
            plain = self.call(url)
            headers = {"Accept-Encoding": "gzip"}
            status, response, body = self._req("GET", url, headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(response["Cache-Control"], "public, no-cache")
            self.assertEqual(response["Vary"], "Accept-Encoding")
            self.assertEqual(response["Content-Encoding"], "gzip")
            self.assertEqual(body, gzip.compress(plain, compresslevel=3, mtime=0))
            self.assertEqual(response["ETag"], '"' + hashlib.sha256(body).hexdigest() + '"')
            headers["If-None-Match"] = response["ETag"]
            validators[url] = headers
            for method in ("GET", "HEAD"):
                self.assertEqual(self._req(method, url, headers=headers)[0], 304)
        self.call(visibility, method="POST", scope="admin", visibility="reserve")
        for url, headers in validators.items():
            for method in ("GET", "HEAD"):
                self.assertEqual(self._req(method, url, headers=headers)[0], 404)

    def test_prepare_and_detail_require_the_same_permissions(self):
        for scope in (None, "submit", "publish", "admin"):
            expected = 200 if scope in ("publish", "admin") else 404
            self.call("/api/v1/tasks/" + self.tid, expected, scope=scope)
            self.call("/api/v1/prepare", expected, method="POST", scope=scope, task_id=self.tid)
        self.call("/api/v1/desks/erdos/visibility", 403, method="POST", scope="publish", visibility="public")
        self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin", visibility="public")
        self.call("/api/v1/tasks/" + self.tid + "/visibility", method="POST", scope="admin", visibility="reserve")
        self.call("/api/v1/prepare", 404, method="POST", task_id=self.tid)
        self.call("/api/v1/prepare", method="POST", scope="publish", task_id=self.tid)
        self.call("/api/v1/tasks/batch-visibility", method="POST", scope="admin",
                  visibility="public", task_ids=[self.tid])
        self.check_public(True)

    def test_seed_hydration_keeps_frozen_dependencies_until_explicit_override(self):
        path = "/api/v1/desks/erdos/visibility"
        self.call(path, method="POST", scope="admin", visibility="public")
        self.assertEqual(self.app.DESKS["erdos"].gaps[self.tid]["depends_on"], list(self.app.DESK.gaps))
        self.tokens["editor"] = self.store.issue_token("editor", ["admin", "publish"])["token"]
        self.call("/api/v1/tasks/" + self.tid, method="PATCH", scope="editor", depends_on=[])
        self.assertEqual(self.app.DESKS["erdos"].gaps[self.tid]["depends_on"], [])
        self.call(path, method="POST", scope="admin", visibility="reserve")
        self.call(path, method="POST", scope="admin", visibility="public")
        self.assertEqual(self.app.DESKS["erdos"].gaps[self.tid]["depends_on"], [])

    def test_assembly_batch_on_scoped_desk(self):
        from deploy import reductions

        desk = self.app.DESKS["goldbach"]
        gaps = {"parent": {"statement": "True"}, "left": {}, "right": {}}
        with desk.transaction(write=True) as db:
            db.execute("INSERT INTO reductions VALUES (501,'parent','Cut','live',NULL)")
            db.execute("INSERT INTO cut_premises VALUES (501,1,'right')")
            db.execute("INSERT INTO cut_premises VALUES (501,0,'left')")
            for run, gap, kind in ((501, "parent", "cut"), (502, "right", "prove"), (503, "left", "prove")):
                body = dict(lemma_id=gap, run_id=run, kind=kind, verdict="ACCEPTED", module=gap,
                            manifest={"rests_on": [{"module": gap, "sha256": "a" * 64}]})
                db.execute("INSERT INTO verdicts VALUES(?,1,?)", (run, json.dumps(body).encode()))
        with desk.transaction() as db:
            plan, = reductions.assembly_plans(db, gaps, after=500)
            self.assertEqual(plan["run"], 501)
            self.assertEqual([p["run"] for p in plan["proof"]["premises"]], [503, 502])

    def test_public_records_keep_retired_ids_and_filter_moved_tasks_before_paging(self):
        desk = self.app.DESKS["goldbach"]
        with desk.transaction(write=True) as db:
            for run, tid in ((7, "L-retired"), (8, "L-old"), (9, self.tid)):
                body = dict(lemma_id=tid, verdict="REJECTED", kind="prove", run_id=run, run_attempt=1,
                            manifest={"task_id": tid})
                db.execute("INSERT INTO verdicts VALUES(?,1,?)", (run, json.dumps(body).encode()))
        self.app.invalidate_desk_cache(desk, verdicts=True)
        for public in (False, True, False):
            self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin",
                      visibility="public" if public else "reserve")
            page = json.loads(self.call("/api/records?view=summary&page=1&limit=1"))
            self.assertEqual((page["total"], page["pages"]), (3, 3) if public else (2, 2))
            self.assertEqual(page["results"][0]["run_id"], 9 if public else 8)
            self.assertEqual(page["next"], "9-1" if public else "8-1")
            old = json.loads(self.call("/api/records?before=" + page["next"]))
            self.assertEqual(old["results"][-1]["lemma_id"], "L-retired")
            self.assertEqual(self.tid.encode() in self.call("/api/records"), public)
            self.assertEqual(self.tid.encode() in self.call("/api/overview"), public)
            self.call("/api/record-manifest?run=9&attempt=1", 200 if public else 404)
            self.call("/api/record-manifest?run=7&attempt=1")
        with self.connection("goldbach.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM verdicts").fetchone()[0], 3)

    def test_hidden_submission_and_visibility_preserve_private_history(self):
        path = "/api/v1/desks/erdos/visibility"
        proof = dict(task_id=self.tid, source="theorem solved_demo : True := by trivial")
        hidden_sub = json.loads(self.call("/api/v1/submissions", 201, method="POST", scope="submit", **proof))
        self.call("/api/v1/submissions/" + hidden_sub["submission_id"] + "/cancel", method="POST", scope="submit")
        self.call(path, method="POST", scope="admin", visibility="public")
        sub = json.loads(self.call("/api/v1/submissions", 201, method="POST", scope="submit", **proof))
        sub_path = "/api/v1/submissions/" + sub["submission_id"]
        job_path = "/api/v1/jobs/" + sub["job_id"]
        self.call(path, 409, method="POST", scope="admin", visibility="reserve")
        self.check_public(True)
        self.call(sub_path + "/cancel", method="POST", scope="submit")
        self.call(path, method="POST", scope="admin", visibility="reserve")
        self.assertNotIn(self.tid.encode(), self.call("/api/v1/submissions"))
        for url in (sub_path, job_path):
            self.call(url, 404)
            self.call(url, scope="submit")
            self.call(url, scope="admin")
        self.call(path, method="POST", scope="admin", visibility="public")
        self.assertIn(self.tid.encode(), self.call("/api/v1/submissions"))
        self.call(sub_path)
        self.call(job_path)

    def test_token_submission_persists_validated_telemetry(self):
        path = "/api/v1/submissions"
        encoded = base64.b64encode(b"theorem solved_demo : True := by trivial").decode("ascii")
        proof = dict(task_id=self.tid, files=[{"path": "Proof.lean", "content_b64": encoded}], model="test-model")
        first = json.loads(self.call(path, 201, method="POST", scope="submit", **proof))
        for fields in ({"reasoning_effort": "private reasoning text"}, {"token_usage": -1},
                       {"token_usage": False}, {"token_usage": "1"}, {"task_time_ms": 1.5},
                       {"task_time_ms": 2**63}):
            with self.subTest(fields=fields):
                self.call(path, 400, method="POST", scope="submit", **proof, **fields)
        with self.store._lock:
            row = self.store._conn.execute("SELECT state FROM submissions WHERE id=?",
                                           (first["submission_id"],)).fetchone()
        self.assertEqual(row["state"], first["state"])
        for fields, expected in (({}, (None, None, None)),
                                 ({"reasoning_effort": "none", "token_usage": None, "task_time_ms": 0},
                                  ("none", None, 0))):
            sub = json.loads(self.call(path, 201, method="POST", scope="submit", **proof, **fields))
            with self.store._lock:
                row = self.store._conn.execute(
                    "SELECT model, reasoning_effort, token_usage, task_time_ms FROM submissions WHERE id=?",
                    (sub["submission_id"],),
                ).fetchone()
            self.assertEqual(tuple(row), ("test-model", *expected))
            self.assertTrue({"reasoning_effort", "token_usage", "task_time_ms"}.isdisjoint(sub))

    def test_submission_accepts_a_hidden_task_by_id(self):
        desk_path = "/api/v1/desks/erdos/visibility"
        task_path = "/api/v1/tasks/" + self.tid + "/visibility"
        proof = dict(task_id=self.tid, source="theorem solved_hidden : True := by trivial")

        self.call(desk_path, method="POST", scope="admin", visibility="public")
        self.call(task_path, method="POST", scope="admin", visibility="reserve")
        sub = json.loads(self.call("/api/v1/submissions", 201, method="POST", scope="submit", **proof))
        self.call("/api/v1/submissions/" + sub["submission_id"] + "/cancel", method="POST", scope="submit")

        self.call(task_path, method="POST", scope="admin", visibility="public")
        self.call(desk_path, method="POST", scope="admin", visibility="reserve")
        sub = json.loads(self.call("/api/v1/submissions", 201, method="POST", scope="submit", **proof))
        self.call("/api/v1/submissions/" + sub["submission_id"] + "/cancel", method="POST", scope="submit")

        self.call(desk_path, method="POST", scope="admin", visibility="public")
        self.call(task_path, method="POST", scope="admin", visibility="public")
        self.call("/api/v1/submissions", 401, method="POST", **proof)

    def test_failed_transaction_never_publishes_staged_view(self):
        with patch.object(self.store, "_audit_locked", side_effect=RuntimeError("rollback")), self.assertRaises(RuntimeError):
            self.store.set_desk_visibility("erdos", "public", actor_handle="admin")
        self.check_public(False)
        result = json.loads(self.call("/api/v1/desks/sieve-parity/delete", method="POST", scope="admin", hard=True))
        self.assertFalse(result["hard"])
        self.assertIn("sieve-parity", self.store.hidden_desk_slugs())

    def test_reject_missing_catalogue_and_protect_flagship(self):
        for slug, visibility in (("goldbach", "reserve"), ("goldbach", "deleted"), ("sieve-parity", "public")):
            self.call(f"/api/v1/desks/{slug}/visibility", 409, method="POST", scope="admin", visibility=visibility)
            self.call(f"/api/v1/desks/{slug}", 409, method="PATCH", scope="admin", visibility=visibility)
        self.call("/problems/twin-primes/", 404)
        self.call("/problems/twin-primes", 404)
        self.assertNotIn(b'href="twin-primes/', self.call("/problems/"))
        self.assertEqual(list(self.app.DESKS), ["goldbach"])
        self.assertEqual([desk["slug"] for desk in self.store.list_desks()], ["goldbach"])
