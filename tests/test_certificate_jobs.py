import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, current_thread
from unittest.mock import patch

from deploy.web import certificate_jobs


class CertificateJobsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'certificates.sqlite'
        self.now = 1000
        clock = patch.object(certificate_jobs, '_now', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_enqueue_is_idempotent_and_draft_persists(self):
        def generate(statement, context):
            return {'statement_en': statement, 'value_en': context}

        jobs = certificate_jobs.CertificateJobs(self.path, generate)
        self.assertEqual(jobs.lookup('task-key'), ('missing', None))
        jobs.enqueue('task-key', 'Original statement', 'Public context')
        jobs.enqueue('task-key', 'Replacement statement', 'Replacement context')

        worker = certificate_jobs.CertificateJobs(self.path, generate)
        self.assertEqual(worker.lookup('task-key'), ('pending', None))
        self.assertTrue(worker.run_once())

        jobs = certificate_jobs.CertificateJobs(self.path, generate)
        jobs.enqueue('task-key', 'Replacement statement', 'Replacement context')
        self.assertEqual(jobs.lookup('task-key'), ('ready', {
            'statement_en': 'Original statement', 'value_en': 'Public context',
        }))
        self.assertFalse(jobs.run_once())

    def test_concurrent_instances_claim_once_and_leave_database_writable(self):
        start = Barrier(2)
        release = Event()
        calls = []

        def generate(statement, context):
            calls.append((statement, context))
            if not release.wait(10):
                raise TimeoutError
            return {'statement_en': statement}

        first = certificate_jobs.CertificateJobs(self.path, generate)
        second = certificate_jobs.CertificateJobs(self.path, generate)
        first.enqueue('task-key', 'Public statement', 'Public context')

        def tick(jobs):
            start.wait(timeout=5)
            return jobs.run_once()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(tick, jobs) for jobs in (first, second)]
            try:
                done, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                self.assertEqual(len(done), 1)
                self.assertFalse(done.pop().result())
                self.assertEqual(second.lookup('task-key'), ('running', None))
                second.enqueue('another-key', 'Another statement', 'Public context')
            finally:
                release.set()
            self.assertEqual(sorted(future.result(timeout=5) for future in futures), [False, True])

        self.assertEqual(calls, [('Public statement', 'Public context')])
        self.assertEqual(first.lookup('another-key'), ('pending', None))
        self.assertEqual(first.lookup('task-key'), ('ready', {'statement_en': 'Public statement'}))

    def test_retries_with_bounded_backoff_until_provider_recovers(self):
        def fail(statement, context):
            raise RuntimeError('provider request failed')

        jobs = certificate_jobs.CertificateJobs(self.path, fail)
        jobs.enqueue('task-key', 'Public statement', 'Public context')
        for delay in (30, 60, 120, 240, 480, 900, 900):
            jobs = certificate_jobs.CertificateJobs(self.path, fail)
            self.assertTrue(jobs.run_once())
            self.assertEqual(jobs.lookup('task-key'), ('pending', None))
            self.now += delay - 1
            jobs.enqueue('task-key', 'Public statement', 'Public context')
            self.assertFalse(jobs.run_once())
            self.now += 1
        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        self.assertTrue(jobs.run_once())
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Public statement', 'Public context']))
        self.assertFalse(jobs.run_once())

    def test_legacy_failed_job_is_retried_without_new_enqueue(self):
        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        jobs.enqueue('task-key')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE certificate_jobs SET status = 'failed', attempts = 3")
        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        self.assertEqual(jobs.lookup('task-key'), ('pending', None))
        self.assertTrue(jobs.run_once(resolve=lambda key: ('Public statement', 'Public context')))
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Public statement', 'Public context']))

    def test_expired_claim_is_reclaimed_and_stale_write_cannot_touch_new_claim(self):
        old_started, old_release = Event(), Event()
        new_started, new_release = Event(), Event()

        def old_generate(statement, context):
            old_started.set()
            if not old_release.wait(10):
                raise TimeoutError
            return {'statement_en': 'Stale draft'}

        def new_generate(statement, context):
            new_started.set()
            if not new_release.wait(10):
                raise TimeoutError
            return {'statement_en': 'Current draft'}

        old = certificate_jobs.CertificateJobs(self.path, old_generate)
        new = certificate_jobs.CertificateJobs(self.path, new_generate)
        old.enqueue('task-key', 'Public statement', 'Public context')
        with ThreadPoolExecutor(max_workers=2) as pool:
            old_tick = pool.submit(old.run_once)
            try:
                self.assertTrue(old_started.wait(5))
                self.now += 1000
                new_tick = pool.submit(new.run_once)
                self.assertTrue(new_started.wait(5))
                old_release.set()
                self.assertTrue(old_tick.result(timeout=5))
                self.assertEqual(new.lookup('task-key'), ('running', None))
            finally:
                old_release.set()
                new_release.set()
            self.assertTrue(new_tick.result(timeout=5))

        self.assertEqual(new.lookup('task-key'), ('ready', {'statement_en': 'Current draft'}))

    def test_key_only_enqueue_scrubs_legacy_text_and_resolves_current_public_values(self):
        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        jobs.enqueue('task-key', 'Old statement', 'Old context')
        jobs.enqueue('task-key')
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT statement, context FROM certificate_jobs').fetchone(), ('', ''))
        self.assertFalse(jobs.run_once())
        self.assertTrue(jobs.run_once(resolve=lambda key: ('Public statement', key)))
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Public statement', 'task-key']))

    def test_nonpublic_job_is_deleted_without_generation_and_can_be_rediscovered(self):
        calls = []
        stop = Event()
        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: calls.append((s, c)))
        self.assertFalse(jobs.run_once(resolve=lambda key: None, stop=stop))
        jobs.enqueue('task-key')
        self.assertTrue(jobs.run_once(resolve=lambda key: None, stop=stop))
        self.assertEqual(calls, [])
        self.assertEqual(jobs.lookup('task-key'), ('missing', None))
        jobs.enqueue('task-key')
        self.assertTrue(jobs.run_once(resolve=lambda key: ('Public statement', 'Public context'), stop=stop))
        self.assertEqual(calls, [('Public statement', 'Public context')])

    def test_generation_result_is_discarded_if_eligibility_changes(self):
        for replacement in (None, ('New public statement', 'New public context')):
            with self.subTest(replacement=replacement):
                key = str(replacement)
                public = {key: ('Public statement', 'Public context')}

                def generate(statement, context):
                    public[key] = replacement
                    return [statement, context]

                jobs = certificate_jobs.CertificateJobs(self.path, generate)
                jobs.enqueue(key)
                self.assertTrue(jobs.run_once(resolve=public.get))
                if replacement is None:
                    self.assertEqual(jobs.lookup(key), ('missing', None))
                else:
                    self.assertEqual(jobs.lookup(key), ('pending', None))
                    self.assertTrue(jobs.run_once(resolve=public.get))
                    self.assertEqual(jobs.lookup(key), ('ready', list(replacement)))

    def test_stop_preserves_last_inflight_attempt_and_prevents_cross_process_duplicate(self):
        started, finish, stop = Event(), Event(), Event()
        calls, blocked_thread = [], []

        def generate(statement, context):
            calls.append(statement)
            if len(calls) <= 2:
                raise TimeoutError
            blocked_thread.append(current_thread())
            started.set()
            finish.wait(10)
            return {'statement_en': 'Retired draft'}

        jobs = certificate_jobs.CertificateJobs(self.path, generate)
        resolve = lambda key: ('Current statement', 'Public context')
        jobs.enqueue('task-key')
        for _ in range(2):
            self.assertTrue(jobs.run_once(resolve=resolve, stop=stop))
            self.now += 1000
        with ThreadPoolExecutor(max_workers=1) as pool:
            tick = pool.submit(jobs.run_once, resolve=resolve, stop=stop)
            try:
                self.assertTrue(started.wait(5))
                stop.set()
                self.assertTrue(tick.result(timeout=1))
                self.assertEqual(jobs.lookup('task-key'), ('running', None))
                with closing(sqlite3.connect(self.path)) as db:
                    self.assertEqual(db.execute('SELECT attempts FROM certificate_jobs').fetchone(), (3,))
                self.assertEqual(len(calls), 3)
                subprocess.run([sys.executable, '-B', '-c', (
                    'import sys; from threading import Event; '
                    'from deploy.web import certificate_jobs; '
                    'certificate_jobs._now = lambda: int(sys.argv[2]); '
                    'jobs = certificate_jobs.CertificateJobs(sys.argv[1], lambda s, c: [s, c]); '
                    'assert not jobs.run_once(resolve=lambda k: ("New worker", "Public context"), stop=Event())'
                ), str(self.path), str(self.now)], check=True, timeout=5)
            finally:
                stop.set()
                finish.set()
                for thread in blocked_thread:
                    thread.join(timeout=5)
        self.now += certificate_jobs._LEASE_SECONDS
        successor = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        self.assertTrue(successor.run_once(resolve=resolve, stop=Event()))
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Current statement', 'Public context']))

    def test_same_process_successor_reclaims_after_lease_and_provider_threads_are_bounded(self):
        started = [Event(), Event()]
        finish = Event()
        stops = [Event(), Event()]
        provider_threads = []

        def blocked(statement, context):
            index = len(provider_threads)
            provider_threads.append(current_thread())
            started[index].set()
            finish.wait(10)
            return ['Retired draft']

        jobs = certificate_jobs.CertificateJobs(self.path, blocked)
        jobs.enqueue('task-key')
        resolve = lambda key: ('Current statement', 'Public context')
        successor = certificate_jobs.CertificateJobs(self.path, blocked)
        latest = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                for index, generation in enumerate((jobs, successor)):
                    tick = pool.submit(generation.run_once, resolve=resolve, stop=stops[index])
                    self.assertTrue(started[index].wait(2))
                    stops[index].set()
                    self.assertTrue(tick.result(timeout=1))
                    self.assertEqual(jobs.lookup('task-key'), ('running', None))
                    self.assertFalse(latest.run_once(resolve=resolve, stop=Event()))
                    self.now += certificate_jobs._LEASE_SECONDS
                self.assertFalse(latest.run_once(resolve=resolve, stop=Event()))
                self.assertEqual(len(provider_threads), 2)
            finally:
                for stop in stops:
                    stop.set()
                finish.set()
                for thread in provider_threads:
                    thread.join(timeout=5)
        self.assertTrue(latest.run_once(resolve=resolve, stop=Event()))
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Current statement', 'Public context']))

    def test_supplier_past_lease_deadline_cannot_hold_worker_or_publish(self):
        started, finish = Event(), Event()
        blocked_thread = []

        def blocked(statement, context):
            blocked_thread.append(current_thread())
            started.set()
            finish.wait(10)
            return ['Expired draft']

        old = certificate_jobs.CertificateJobs(self.path, blocked)
        new = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        old.enqueue('task-key')
        resolve = lambda key: ('Current statement', 'Public context')
        with ThreadPoolExecutor(max_workers=1) as pool:
            tick = pool.submit(old.run_once, resolve=resolve, stop=Event())
            try:
                self.assertTrue(started.wait(5))
                self.now += certificate_jobs._LEASE_SECONDS
                self.assertTrue(tick.result(timeout=1))
                self.assertEqual(old.lookup('task-key'), ('running', None))
                self.assertTrue(new.run_once(resolve=resolve, stop=Event()))
            finally:
                finish.set()
                for thread in blocked_thread:
                    thread.join(timeout=5)
        self.assertEqual(new.lookup('task-key'), ('ready', ['Current statement', 'Public context']))

    def test_stop_during_final_resolution_does_not_publish_draft(self):
        stop = Event()
        resolutions = iter((False, True))

        def resolve(key):
            if next(resolutions):
                stop.set()
            return 'Public statement', 'Public context'

        jobs = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        jobs.enqueue('task-key')
        self.assertTrue(jobs.run_once(resolve=resolve, stop=stop))
        self.assertEqual(jobs.lookup('task-key'), ('running', None))
        self.now += certificate_jobs._LEASE_SECONDS
        self.assertTrue(jobs.run_once(resolve=lambda key: ('Replacement', 'Public context')))
        self.assertEqual(jobs.lookup('task-key'), ('ready', ['Replacement', 'Public context']))

    def test_stale_nonpublic_result_cannot_delete_reclaimed_job(self):
        old_started, old_release = Event(), Event()
        old_calls = iter((('Old statement', 'Public context'), None))

        def old_generate(statement, context):
            old_started.set()
            old_release.wait(10)
            return [statement, context]

        old = certificate_jobs.CertificateJobs(self.path, old_generate)
        new = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        old.enqueue('task-key')
        with ThreadPoolExecutor(max_workers=1) as pool:
            tick = pool.submit(old.run_once, resolve=lambda key: next(old_calls))
            try:
                self.assertTrue(old_started.wait(5))
                self.now += 120
                self.assertTrue(new.run_once(resolve=lambda key: ('Current statement', 'Public context')))
            finally:
                old_release.set()
            self.assertTrue(tick.result(timeout=5))
        self.assertEqual(old.lookup('task-key'), ('ready', ['Current statement', 'Public context']))

    def test_repeated_lease_expirations_do_not_publish_stale_drafts_or_stop_retries(self):
        attempts = []

        def generate_late(statement, context):
            attempts.append(self.now)
            self.now += 1000
            return {'statement_en': 'Expired draft'}

        jobs = certificate_jobs.CertificateJobs(self.path, generate_late)
        jobs.enqueue('task-key', 'Public statement', 'Public context')
        for _ in range(4):
            self.assertTrue(jobs.run_once())
            self.assertEqual(jobs.lookup('task-key'), ('running', None))
        self.assertEqual(len(attempts), 4)
        recovered = certificate_jobs.CertificateJobs(self.path, lambda s, c: [s, c])
        self.assertTrue(recovered.run_once())
        self.assertEqual(recovered.lookup('task-key'), ('ready', ['Public statement', 'Public context']))
