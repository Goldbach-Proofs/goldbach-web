"""Peer resolution reads can be shared before taking a local transaction."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy.desk import Desk
from deploy.web import board, core_postgres

from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, raw_copy


class PeerPrefetchTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.gaps = [{"id": "g", "statement": "g", "role": "lemma"}]
        self.cache = board.BoardCache()

    def bind(self, desk, peer):
        self.desk, self.peer = desk, peer
        desks = {desk.slug: desk, peer.slug: peer}
        board.bind_dependencies(self.cache, desks, desk)

    def sqlite_desks(self):
        self.bind(Desk(self.parent / "a.sqlite3", self.gaps, b"test"),
                  Desk(self.parent / "b.sqlite3", [], b"test", slug="erdos"))

    @contextmanager
    def overlap(self, read, resolve):
        entered, release, joined = Event(), Event(), Event()

        class Pending(Event):
            def wait(self):
                joined.set()
                if not super().wait(10):
                    raise AssertionError("peer reader was never notified")

        def delayed(conn):
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise AssertionError("peer read was not released")
            return resolve(conn)

        with patch.object(board, "Event", Pending), patch.object(self.peer, "resolution_sets", delayed), \
                ThreadPoolExecutor(3) as pool:
            try:
                owner = pool.submit(read)
                self.assertTrue(entered.wait(5))
                follower = pool.submit(read)
                self.assertTrue(joined.wait(5))
                yield owner, follower, pool
            finally:
                release.set()
        self.assertEqual(self.cache.resolution_reads, {})

    def test_explicit_prefetch_shares_both_sets_and_returns_private_results(self):
        self.sqlite_desks()
        resolve = Mock(return_value=({"proved", "refuted"}, {"refuted"}))
        with self.overlap(self.desk.prefetch_external_state, resolve) as (owner, follower, _):
            self.assertFalse(follower.done())
        resolve.assert_called_once()
        first, second = owner.result(), follower.result()
        self.assertEqual(first[:2], ({"proved", "refuted"}, {"refuted"}))
        first[0].clear()
        first[1].clear()
        self.assertEqual(second[:2], ({"proved", "refuted"}, {"refuted"}))

    def test_error_wakes_follower_to_retry(self):
        self.sqlite_desks()
        resolve = Mock(side_effect=[sqlite3.OperationalError("test failure"), ({"retry"}, set())])
        with self.overlap(self.desk.prefetch_external_state, resolve) as (owner, follower, _):
            self.assertFalse(follower.done())
        with self.assertRaisesRegex(sqlite3.OperationalError, "test failure"):
            owner.result()
        self.assertEqual(follower.result()[0], {"retry"})
        self.assertEqual(resolve.call_count, 2)

    def test_persistent_failure_does_not_serialize_follower_retries(self):
        self.sqlite_desks()
        first = Event()
        joined, retries = Barrier(3, timeout=5), Barrier(2, timeout=5)

        class Pending(Event):
            def wait(self):
                joined.wait()
                if not super().wait(5):
                    raise AssertionError("peer reader was never notified")

        def fail(conn):
            if not first.is_set():
                first.set()
                joined.wait()  # Both followers are waiting for this read.
            else:
                retries.wait()  # Both followers must be able to retry independently.
            raise sqlite3.OperationalError("persistent failure")

        with patch.object(board, "Event", Pending), patch.object(self.peer, "resolution_sets", fail), \
                ThreadPoolExecutor(3) as pool:
            results = [pool.submit(self.desk.prefetch_external_state) for _ in range(3)]
            for result in results:
                with self.assertRaisesRegex(sqlite3.OperationalError, "persistent failure"):
                    result.result(timeout=10)
        self.assertEqual(self.cache.resolution_reads, {})

    def test_follower_does_not_reuse_an_expired_result(self):
        self.sqlite_desks()
        resolve = Mock(side_effect=[({"expired"}, set()), ({"fresh"}, set())])
        with patch.object(board, "RESOLVED_CACHE_TTL", 0):
            with self.overlap(self.desk.prefetch_resolved_fn, resolve) as (owner, follower, _):
                self.assertFalse(follower.done())
        self.assertEqual(owner.result(), {"expired"})
        self.assertEqual(follower.result(), {"fresh"})
        self.assertEqual(resolve.call_count, 2)

    def test_hard_invalidation_starts_a_new_read_and_old_waiter_rechecks(self):
        self.sqlite_desks()
        # The old read is held at the barrier while the next generation finishes first.
        resolve = Mock(side_effect=[({"new"}, {"refuted"}), ({"old"}, set())])
        read = self.desk.prefetch_external_state
        with self.overlap(read, resolve) as (owner, follower, pool):
            self.cache.invalidate(self.peer, verdicts=True)
            self.assertEqual(pool.submit(read).result(timeout=5)[:2], ({"new"}, {"refuted"}))
        self.assertEqual(owner.result()[0], {"old"})
        self.assertEqual(follower.result()[:2], ({"new"}, {"refuted"}))
        self.assertEqual(read()[:2], ({"new"}, {"refuted"}))
        self.assertEqual(resolve.call_count, 2)

    def test_claim_fallback_inside_writer_does_not_join_prefetch(self):
        self.sqlite_desks()
        self.desk.prefetch_resolved_fn = Mock(side_effect=AssertionError("nested prefetch"))
        with self.desk.transaction(write=True) as conn:
            self.assertEqual(self.desk._single_claim_context(conn, "g", None), (set(), False))
        self.desk.prefetch_resolved_fn.assert_not_called()

    def test_board_reuses_peer_for_one_non_sliding_ttl_but_claims_do_not(self):
        self.sqlite_desks()
        self.peer.resolution_sets = Mock(side_effect=[
            ({"old"}, {"ref"}), ({"fresh"}, set()), ({"writer"}, set()), ({"changed"}, set()),
        ])
        with patch.object(board.time, 'monotonic', return_value=100) as clock:
            self.assertEqual(self.desk.board_external_state()[:2], ({"old"}, {"ref"}))
            for age in (6, 12, 18, 24):
                clock.return_value = 100 + age
                self.assertEqual(self.desk.board_external_state()[:2], ({"old"}, {"ref"}))
            self.peer.resolution_sets.assert_called_once()
            clock.return_value = 100 + board.SNAPSHOT_TTL
            self.assertEqual(self.desk.board_external_state()[:2], ({"fresh"}, set()))
            clock.return_value += board.RESOLVED_CACHE_TTL + 1
            self.assertEqual(self.desk.prefetch_external_state()[0], {"writer"})
            self.cache.invalidate(self.peer, verdicts=True)
            self.assertEqual(self.desk.board_external_state()[0], {"changed"})
        self.assertEqual(self.peer.resolution_sets.call_count, 4)

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_two_board_reads_share_the_peer_before_checkout_on_a_one_slot_pool(self):
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        core_postgres.close_pools()
        self.addCleanup(core_postgres.close_pools)
        self.bind(Desk.from_three_db(self.work, self.gaps, b"test"),
                  Desk.from_three_db(self.work, [], b"test", slug="erdos"))
        app = SimpleNamespace(DESK=None, DESKS={"goldbach": self.desk, "erdos": self.peer},
                              RELEASE_SHA="test", TASK_ROUTE={}, BOARD_CACHE=self.cache,
                              ZHIHU=SimpleNamespace(public_profiles=lambda _: {}))
        resolve = Mock(wraps=self.peer.resolution_sets)

        def read():
            return board.research_status(app, self.desk, compact=True, board=True, index=True)

        with self.overlap(read, resolve) as (owner, follower, _):
            self.assertEqual(core_postgres.pool_stats()["busy"], 1)
        self.assertEqual(owner.result()["gaps"], follower.result()["gaps"])
        resolve.assert_called_once()
        stats = core_postgres.pool_stats()
        self.assertEqual((stats["limit"], stats["busy"], stats["timeouts"]), (1, 0, 0))
