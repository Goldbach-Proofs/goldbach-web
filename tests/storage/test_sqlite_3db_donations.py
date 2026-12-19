"""Donation reconciliation on a generated, migrated three-database workspace."""
from contextlib import closing
import sqlite3

from deploy import donations
from ops.prepare_sqlite_3db import prepare

from tests.storage.test_sqlite_3db_migration import SnapshotFixture


class DonationSyncTests(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.migrate()
        work = self.parent / 'work'
        prepare(self.out, work)
        self.path = work / 'goldbach.sqlite3'
        self.pages = []
        self.failure = None

    def call(self, endpoint, user_id, token, params):
        # A second connection must be able to write during every API call.
        with closing(sqlite3.connect(self.path, timeout=0)) as db, db:
            db.execute('BEGIN IMMEDIATE')
        if endpoint == 'query-sponsor':
            return dict(list=[], total_page=1)
        self.assertEqual(endpoint, 'query-order')
        page = params['page']
        self.pages.append(page)
        if page == 2 and self.failure is not None:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        order = dict(out_trade_no=f'20261208090000{page:06}', user_id='a' * 32,
                     total_amount=f'{page}.00', status=2)
        return dict(list=[order], total_page=2)

    def sync(self, now):
        return donations.sync(self.path, 'fake', 'fake', call=self.call, now=now)

    def incomplete(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM afdian_sync WHERE key='orders_incomplete'").fetchone() is not None

    def test_timeout_then_retry_past_unchanged_first_page(self):
        self.failure = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.sync(100)
        self.assertTrue(self.incomplete())
        self.assertEqual(donations.sync_state(self.path)['orders'], 1)
        self.assertIsNone(donations.sync_state(self.path)['last_sync_at'])
        self.failure = None
        self.assertEqual(self.sync(101)['inserted'], 1)
        self.assertFalse(self.incomplete())
        self.assertEqual(self.sync(102)['inserted'], 0)
        self.assertEqual(self.pages, [1, 2, 1, 2, 1])
        state = donations.sync_state(self.path)
        self.assertEqual((state['orders'], state['total_cents'], state['last_sync_at']), (2, 300, 102))

    def test_invalid_followup_page_does_not_clear_retry_marker(self):
        for response in ({}, dict(list=[{}]), dict(list=[], total_page=2),
                         dict(list=[], total_page=donations.MAX_PAGES + 1)):
            self.failure = response
            with self.assertRaisesRegex(RuntimeError, 'incomplete pagination'):
                self.sync(100)
            self.assertTrue(self.incomplete())
            self.assertIsNone(donations.sync_state(self.path)['last_sync_at'])
        self.failure = None
        self.assertEqual(self.sync(101)['inserted'], 1)
        self.assertFalse(self.incomplete())

    def test_marker_failure_rolls_back_its_page(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_progress BEFORE INSERT ON afdian_sync
                          WHEN NEW.key='orders_incomplete'
                          BEGIN SELECT RAISE(ABORT, 'cannot mark progress'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'cannot mark progress'):
            self.sync(100)
        self.assertEqual(donations.sync_state(self.path)['orders'], 0)
        self.assertFalse(self.incomplete())
