"""Exercise the independent host collector switch without live data or systemd."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ops import rollout_traffic_billing as rollout
from ops import traffic_billing_collector as collector


class TrafficRolloutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "rollout"
        self.day = datetime.now(rollout.CST).date() - timedelta(days=1)
        self.stamp = int(datetime.combine(self.day, datetime.min.time(), tzinfo=rollout.CST).timestamp())
        self.live = {name: self.root / name for name in rollout.LIVE}
        self.log = self.root / "goldbach-bandwidth.log"
        self.receipt = self.root / f"{self.day}.json"
        self.receipt.write_text('{"requests":1,"body_bytes":100}')
        self.enterContext(patch.object(rollout, "LIVE", self.live))
        self.enterContext(patch.object(rollout, "PROGRAM", self.live["program"]))
        self.enterContext(patch.object(rollout, "RECEIPTS", self.root))
        self.enterContext(patch.object(collector, "DEFAULT_LOCK_FILE", self.root / "lock"))
        self.service = self.enterContext(patch.object(rollout.subprocess, "run"))

    def _stage(self):
        self.log.write_text(json.dumps(dict(ts=self.stamp+1, status=200, bytes=100)) + "\n")
        self.live["program"].write_bytes(b"previous collector")
        self.live["snapshot"].write_text("{}")
        hour = dict(collector._empty_hour(self.stamp), requests=2, nginx_bytes=200, ecs_samples=1, ecs_tx_bytes=90)
        nic = dict(iface="test", mode="public_iptables", tx_bytes=456, ts=self.stamp+3500)
        state = dict(version=1, hours={str(self.stamp):hour}, nic=nic)
        self.live["state"].write_text(json.dumps(state))
        collect = collector.collect_once
        self.enterContext(patch.object(collector, "collect_once", side_effect=lambda **kwargs:
                                       collect(log_dir=self.root, vi_state_file=self.root / "missing", **kwargs)))
        verified = rollout.prepare(self.work, self.day, None)
        self.assertEqual(verified[str(self.day)]["requests"], 1)
        self.assertFalse(self.service.called)
        # The old timer ran while the replay was being checked.
        nic.update(tx_bytes=789, ts=self.stamp+3560)
        hour.update(ecs_samples=2, ecs_tx_bytes=423)
        self.live["state"].write_text(json.dumps(state))
        with self.log.open("a") as fh:
            fh.write(json.dumps(dict(ts=self.stamp+86400, status=200, bytes=50))+"\n")
        return {k: f.read_bytes() for k, f in self.live.items()}

    def test_receipts_validate_calendar_boundaries_and_both_fields(self):
        hours = {str(ts): dict(ts=ts, requests=1, nginx_bytes=100)
                 for ts in (self.stamp-1, self.stamp, self.stamp+86400)}
        self.assertEqual(rollout._check_days(dict(hours=hours), self.day, self.day+timedelta(days=1), self.root),
                         {str(self.day): dict(requests=1, body_bytes=100)})
        for key in ("requests", "nginx_bytes"):
            hours[str(self.stamp)][key] += 1
            with self.assertRaises(ValueError):
                rollout._check_days(dict(hours=hours), self.day, self.day+timedelta(days=1), self.root)
            hours[str(self.stamp)][key] -= 1

    @unittest.skipUnless(collector.fcntl and hasattr(os, "fchown"), "POSIX host service")
    def test_install_catches_up_preserves_latest_counters_and_rolls_back(self):
        previous = self._stage()
        rollout.switch(self.work, False)
        self.assertEqual(self.live["program"].read_bytes(), rollout.SOURCE.read_bytes())
        new = json.loads(self.live["state"].read_bytes())
        self.assertEqual(new["nic"]["tx_bytes"], 789)
        repaired = new["hours"][str(self.stamp)]
        self.assertEqual((repaired["requests"], repaired["ecs_samples"], repaired["ecs_tx_bytes"]), (1, 2, 423))
        self.assertEqual(new["hours"][str(self.stamp+86400)]["nginx_bytes"], 50)
        rollout.switch(self.work, True)
        self.assertEqual({k: f.read_bytes() for k, f in self.live.items()}, previous)
        self.service.assert_any_call(["systemctl", "start", rollout.TIMER], check=True)

    def test_reject_unpriced_redirects_even_on_current_day(self):
        h = dict(ts=self.stamp, requests=1, nginx_bytes=100)
        state = dict(hours={"a": h, "b": dict(h, ts=self.stamp+86400, vi_unpriced=1)})
        with self.assertRaisesRegex(ValueError, "CDN"):
            rollout._check_days(state, self.day, self.day+timedelta(days=1), self.root)

    @unittest.skipUnless(collector.fcntl and hasattr(os, "fchown"), "POSIX host service")
    def test_rollback_even_when_restart_failed(self):
        previous = self._stage()

        def fail_start(argv, **kwargs):
            if "start" in argv:
                raise OSError("simulated timer failure")
        self.service.side_effect = fail_start
        with self.assertRaises(OSError):
            rollout.switch(self.work, False)
        self.service.reset_mock()
        self.service.side_effect = None
        rollout.switch(self.work, True)
        self.assertEqual(self.service.call_args_list[0].args[0][1], "stop")
        self.assertEqual({k: f.read_bytes() for k, f in self.live.items()}, previous)

    @unittest.skipUnless(collector.fcntl and hasattr(os, "fchown"), "POSIX host service")
    def test_changed_receipt_aborts_and_restarts_timer(self):
        previous = self._stage()
        self.receipt.write_text('{"requests":2,"body_bytes":100}')
        with self.assertRaises(ValueError):
            rollout.switch(self.work, False)
        self.assertEqual({k: f.read_bytes() for k, f in self.live.items()}, previous)
        self.service.assert_any_call(["systemctl", "start", rollout.TIMER], check=True)

    @unittest.skipUnless(collector.fcntl and hasattr(os, "fchown"), "POSIX host service")
    def test_rollback_rejects_modified_backup(self):
        self._stage()
        rollout.switch(self.work, False)
        (self.work / "before-switch" / "state").write_text("{}")
        active = {k: f.read_bytes() for k, f in self.live.items()}
        with self.assertRaisesRegex(ValueError, "backup"):
            rollout.switch(self.work, True)
        self.assertEqual({k: f.read_bytes() for k, f in self.live.items()}, active)

    @unittest.skipUnless(collector.fcntl and hasattr(os, "fchown"), "POSIX host service")
    def test_failed_publish_restores_pre_switch_files(self):
        previous = self._stage()
        publish = rollout._publish

        def fail_snapshot(source, target):
            if source == self.work / "snapshot":
                raise OSError("simulated write failure")
            publish(source, target)

        with patch.object(rollout, "_publish", side_effect=fail_snapshot), self.assertRaises(OSError):
            rollout.switch(self.work, False)
        self.assertEqual({k: f.read_bytes() for k, f in self.live.items()}, previous)
        self.service.assert_any_call(["systemctl", "start", rollout.TIMER], check=True)
