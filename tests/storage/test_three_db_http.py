"""Run the existing signed submission flows against the migrated Web application."""
import os
import sqlite3
import threading
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from tests.storage._http_contracts import SubmissionContract, VisibilityContract
from tests.support.http_site import ThreeDatabaseHTTPFixture
from tests.support.submission_flows import SubmissionFlows


class ThreeDatabaseHTTPTests(SubmissionContract, ThreeDatabaseHTTPFixture):
    """Run the shared submission contract against SQLite."""


class DeskVisibilityTests(VisibilityContract, ThreeDatabaseHTTPFixture):
    """Run the shared desk visibility contract against SQLite."""


class CertificateWorkerHTTPTests(SubmissionFlows, ThreeDatabaseHTTPFixture):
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
        self.verify_dynamic_task_through_legacy_cli()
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
        self.verify_dynamic_task_through_legacy_cli()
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
        self.verify_dynamic_task_through_legacy_cli()
        self.verify_dynamic_task_through_legacy_cli('L-goldbach-certificate-integer-example', '∀ n : Int, n = n', 'u' * 43)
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
        self.verify_dynamic_task_through_legacy_cli()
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
        self.verify_dynamic_task_through_legacy_cli()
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
