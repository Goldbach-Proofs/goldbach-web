"""A failed background thread must not strand a desk's stale rankings."""
import time
import unittest
from unittest.mock import Mock, patch

from deploy.web import board, share


class RankingsRefreshTests(unittest.TestCase):
    def setUp(self):
        self.cache = board.BoardCache()
        self.desk = Mock(slug="goldbach")
        self.old = ({"all_time": [{"handle": "old"}]}, {})
        self.new = ({"all_time": [{"handle": "new"}]}, {})
        self.desk.public_status.return_value = {"rankings": self.new[0], "agent_rankings": self.new[1]}
        self.cache.rankings_snapshots[self.desk] = (time.monotonic() - 1, self.old)

    def read(self):
        return share.rankings_snapshot(self.cache, self.desk)

    def test_failed_start_returns_expired_value_and_next_reader_retries(self):
        entry = self.cache.rankings_snapshots[self.desk]
        with patch.object(share, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("thread unavailable")
            self.assertIs(self.read(), self.old)
            self.assertNotIn(self.desk, self.cache.rankings_refreshing)
            self.assertIs(self.cache.rankings_snapshots[self.desk], entry)
            self.desk.public_status.assert_not_called()

            thread.return_value.start.side_effect = None
            self.assertIs(self.read(), self.old)
            self.assertEqual(thread.return_value.start.call_count, 2)
            self.assertIn(self.desk, self.cache.rankings_refreshing)
            thread.call_args.kwargs["target"]()
            self.assertNotIn(self.desk, self.cache.rankings_refreshing)
            self.assertEqual(self.read(), self.new)
            self.desk.public_status.assert_called_once_with()

    def test_soft_invalidation_keeps_stale_deadline_on_failure(self):
        self.cache.invalidate(self.desk, soft=True)
        stale = self.cache.rankings_snapshots_stale
        entry = stale[self.desk]
        with patch.object(share, "Thread", side_effect=RuntimeError) as thread:
            self.assertIs(self.read(), self.old)
            self.assertIs(stale[self.desk], entry)
            self.assertNotIn(self.desk, self.cache.rankings_refreshing)
            self.desk.public_status.assert_not_called()

            stale[self.desk] = (time.monotonic() - share.RANKINGS_STALE_MAX - 1, self.old)
            self.assertEqual(self.read(), self.new)
            thread.assert_called_once()
            self.desk.public_status.assert_called_once_with()

    def test_hard_invalidation_during_failed_start_drops_stale_value(self):
        def fail():
            self.cache.invalidate(self.desk, soft=False)
            raise RuntimeError("thread unavailable")

        with patch.object(share, "Thread") as thread:
            thread.return_value.start.side_effect = fail
            self.assertEqual(self.read(), self.new)
        self.assertNotIn(self.desk, self.cache.rankings_refreshing)
        self.desk.public_status.assert_called_once_with()

    def test_concurrent_replacement_is_returned_without_another_query(self):
        def replace():
            self.cache.rankings_snapshots[self.desk] = (time.monotonic() + 10, self.new)
            raise RuntimeError("thread unavailable")

        with patch.object(share, "Thread") as thread:
            thread.return_value.start.side_effect = replace
            self.assertIs(self.read(), self.new)
        self.assertNotIn(self.desk, self.cache.rankings_refreshing)
        self.desk.public_status.assert_not_called()

    def test_stale_window_ends_during_failed_start(self):
        self.cache.rankings_snapshots[self.desk] = (100, self.old)
        expired_at = 100 + share.RANKINGS_STALE_MAX + 40
        with patch.object(share, "Thread", side_effect=RuntimeError), patch.object(share, "time") as clock:
            clock.monotonic.side_effect = [101, expired_at, expired_at + 1, expired_at + 2]
            self.assertEqual(self.read(), self.new)
        self.assertNotIn(self.desk, self.cache.rankings_refreshing)
        self.desk.public_status.assert_called_once_with()

    def test_soft_invalidation_does_not_revive_already_expired_rankings(self):
        self.cache.rankings_snapshots[self.desk] = (time.monotonic() - share.RANKINGS_STALE_MAX - 5, self.old)
        self.cache.invalidate(self.desk, soft=True)
        with patch.object(share, "Thread") as thread:
            self.assertEqual(self.read(), self.new)
        thread.assert_not_called()
        self.desk.public_status.assert_called_once_with()

    def test_non_runtime_exception_releases_refreshing_flag(self):
        with patch.object(share, "Thread", side_effect=MemoryError("oom")):
            with self.assertRaises(MemoryError):
                self.read()
        self.assertNotIn(self.desk, self.cache.rankings_refreshing)
