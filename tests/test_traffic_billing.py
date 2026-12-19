"""Unit tests for ops/traffic_billing_collector.py and admin-only GET /api/v1/console/traffic."""

from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

from ops import traffic_billing_collector as collector
from web.control_plane.router import ControlPlane
from web.control_plane.store import PlatformStore


class _FakeHandler:
    def __init__(self, path: str, headers: dict[str, str] | None = None):
        self.path = path
        self.headers = headers or {}
        self.status: int | None = None
        self.body: bytes = b""

    def reply(self, status: int, body: bytes, content_type: str = "application/json", **kwargs) -> None:
        self.status = status
        self.body = body


class TrafficCollectorTests(unittest.TestCase):
    def test_normalize_uri_distinguishes_catalogue_bare_and_collapses_ids(self) -> None:
        self.assertEqual(collector.normalize_uri("/api/catalogue-status?view=compact", known=0), "/api/catalogue-status (bare)")
        self.assertEqual(
            collector.normalize_uri("/goldbach/api/catalogue-status?view=compact&known_manifest=abc", known=1),
            "/api/catalogue-status (known_manifest)",
        )
        self.assertEqual(collector.normalize_uri("/api/v1/tasks/L-goldbach-123"), "/api/v1/tasks/{id}")
        self.assertEqual(collector.normalize_uri("/goldbach/api/v1/tasks/L-goldbach-123/exchange"), "/api/v1/tasks/{id}/exchange")
        self.assertEqual(collector.normalize_uri("/api/v1/submissions/sub_999"), "/api/v1/submissions/{id}")

    def test_incremental_cursor_gzip_archive_and_nic_delta_with_cross_hour_split(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_dir = root / "logs"
            log_dir.mkdir()
            state_file = root / "state.json"
            out_file = root / "traffic-billing-hourly.json"
            vi_file = root / "vi-state.json"
            vi_file.write_text(json.dumps({"gz_bytes": 500000}), encoding="utf-8")
            proc_net = root / "proc_net_dev"

            base_h = 1797670800  # exact hour boundary
            # Archived gzipped hour (h - 2)
            gz_path = log_dir / "goldbach-bandwidth.log-20261218.gz"
            with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": base_h - 7000,
                    "uri": "/api/catalogue-status",
                    "ip": "203.0.113.10",
                    "ua": "Python-urllib/3.13",
                    "bytes": 600000,
                    "status": 200,
                    "ce": "gzip",
                    "known": 0,
                }) + "\n")

            # Active log file with hour (h - 1) and current hour h + trailing partial line
            active_log = log_dir / "goldbach-bandwidth.log"
            rec1 = json.dumps({
                "ts": base_h - 120,
                "uri": "/verified-imports.json",
                "ip": "198.51.100.2",
                "ua": "goldbach-proofs-cli-v3/2.11.1",
                "bytes": 400,
                "status": 302,
                "ce": "",
                "known": 0,
            })
            rec2 = json.dumps({
                "ts": base_h + 120,
                "uri": "/api/v1/tasks/L-goldbach-1",
                "ip": "198.51.100.3",
                "ua": "goldbach-proofs-cli-v3/2.11.1",
                "bytes": 1048576,
                "status": 200,
                "ce": "gzip",
                "known": 0,
            })
            partial = '{"ts":'
            active_log.write_text(rec1 + "\n" + rec2 + "\n" + partial, encoding="utf-8")

            # Tick 1 at base_h - 30 (establishes NIC baseline)
            proc_net.write_text(
                "Inter-| Receive | Transmit\n"
                "  eth0: 1000 10 0 0 0 0 0 0 10000000 10 0 0 0 0 0 0\n",
                encoding="utf-8",
            )
            r1 = collector.collect_once(
                log_dir=log_dir, state_file=state_file, output_file=out_file, vi_state_file=vi_file,
                proc_net_dev=proc_net, iface="eth0", now=base_h - 30,
            )
            self.assertEqual(r1["lines_read"], 3)

            # Complete partial line + append a 429 line, advance clock across hour boundary to base_h + 30
            with active_log.open("a", encoding="utf-8") as fh:
                fh.write(f'{base_h + 25},"uri":"/api/catalogue-status","ip":"203.0.113.10","ua":"bot","bytes":500,"status":429,"ce":"","known":0}}\n')
            proc_net.write_text(
                "Inter-| Receive | Transmit\n"
                "  eth0: 2000 20 0 0 0 0 0 0 16000000 20 0 0 0 0 0 0\n",
                encoding="utf-8",
            )
            r2 = collector.collect_once(
                log_dir=log_dir, state_file=state_file, output_file=out_file, vi_state_file=vi_file,
                proc_net_dev=proc_net, iface="eth0", now=base_h + 30,
            )
            # Only the 1 newly completed line should be ingested; gz archive not re-read
            self.assertEqual(r2["lines_read"], 1)

            snap = json.loads(out_file.read_text(encoding="utf-8"))
            by_ts = {h["ts"]: h for h in snap["hours"]}
            h_prev = by_ts[base_h - 3600]
            h_cur = by_ts[base_h]
            # 6,000,000 TX bytes split evenly 30s/30s across the hour boundary
            self.assertEqual(h_prev["ecs_tx_bytes"], 3000000)
            self.assertEqual(h_cur["ecs_tx_bytes"], 3000000)
            self.assertEqual(h_prev["vi_302"], 1)
            self.assertEqual(h_prev["cdn_est_bytes"], 500000)
            self.assertEqual(h_cur["codes"]["429"], 1)
            self.assertEqual(h_cur["requests"], 2)

    def test_iptables_public_tx_parser_excludes_private_cidrs(self) -> None:
        sample = (
            "Chain GB_PUBLIC_TX (1 references)\n"
            "    pkts      bytes target     prot opt in     out     source               destination\n"
            "     120     980000 RETURN     0    --  *      *       0.0.0.0/0            100.64.0.0/10\n"
            "    5400  123456789 RETURN     0    --  *      *       0.0.0.0/0            0.0.0.0/0            /* gb_public_tx_v4 */\n"
        )
        self.assertEqual(collector._parse_iptables_counter(sample, "gb_public_tx_v4"), 123456789)
        self.assertIsNone(collector._parse_iptables_counter(sample, "gb_public_tx_v6"))


class ConsoleTrafficApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = PlatformStore(self.tmp.name)
        self.addCleanup(self.store.close)
        self.super_tok = self.store.issue_token("root-op", ["super_admin", "admin", "publish"])["token"]
        self.admin_tok = self.store.issue_token("admin-u", ["admin"])["token"]
        self.pub_tok = self.store.issue_token("pub-u", ["publish"])["token"]
        self.sub_tok = self.store.issue_token("sub-u", ["submit"])["token"]
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
        )
        self.addCleanup(self.router.close)

    def _get(self, path: str, token: str = "") -> _FakeHandler:
        hdrs = {"Authorization": f"Bearer {token}"} if token else {}
        h = _FakeHandler(path, hdrs)
        self.router.handle_request(h, "GET")
        return h

    def test_console_traffic_is_strictly_admin_only(self) -> None:
        self.assertEqual(self._get("/api/v1/console/traffic").status, 401)
        self.assertEqual(self._get("/api/v1/console/traffic", self.sub_tok).status, 403)
        self.assertEqual(self._get("/api/v1/console/traffic", self.pub_tok).status, 403)

        # Without snapshot file, admin gets graceful available=False (200)
        with patch.dict(os.environ, {"GOLDBACH_TRAFFIC_REPORT_FILE": str(Path(self.tmp.name) / "missing.json")}, clear=False):
            h_admin = self._get("/api/v1/console/traffic?range=24h", self.admin_tok)
            self.assertEqual(h_admin.status, 200)
            body = json.loads(h_admin.body)
            self.assertFalse(body["available"])
            self.assertEqual(body["reason"], "snapshot_missing")

            # Invalid range -> 400
            h_bad = self._get("/api/v1/console/traffic?range=99d", self.admin_tok)
            self.assertEqual(h_bad.status, 400)

    def test_console_traffic_aggregates_dense_hours_billing_and_redacts_secrets(self) -> None:
        end_h = 1797678000  # 2026-12-19 19:00 CST (exact hour)
        snap_path = Path(self.tmp.name) / "traffic-billing-hourly.json"
        snap = {
            "schema_version": 1,
            "collected_at": end_h + 1800,
            "host": "prod-ecs-1",
            "iface": "eth0",
            "pricing": {
                "currency": "CNY",
                "ecs_cny_per_gib": 0.80,
                "cdn_cny_per_gib": 0.24,
                "tls_overhead_factor": 1.08,
                "daily_budget_cny": 20.0,
                "reference_balance_cny": 1000.0,
            },
            "hours": [
                {
                    "ts": end_h - 86400,  # yesterday CST
                    "nginx_bytes": 1024 ** 3,
                    "ecs_tx_bytes": None,
                    "ecs_rx_bytes": None,
                    "ecs_samples": 0,
                    "billable_bytes": int(1.08 * (1024 ** 3)),
                    "billable_source": "nginx_estimated",
                    "ecs_cost_cny": 0.864,
                    "cdn_est_bytes": 0,
                    "cdn_est_cost_cny": 0.0,
                    "cdn_saved_cny": 0.0,
                    "requests": 1000,
                    "status": {"2xx": 900, "3xx": 50, "4xx": 50, "5xx": 0},
                    "codes": {"304": 40, "406": 10, "410": 20, "426": 0, "429": 5},
                    "vi_302": 0,
                    "vi_304": 10,
                    "top_endpoint": {"path": "/api/catalogue-status (bare)", "bytes": 500000000},
                    "endpoints": [{"path": "/api/catalogue-status (bare)", "bytes": 500000000, "requests": 100, "s2xx": 90, "s3xx": 0, "s4xx": 10, "s5xx": 0}],
                    "clients": [{"ip": "203.0.113.5", "ua": "ua with gb_" + "a" * 40, "bytes": 500000000, "requests": 100, "blocked": 10}],
                },
                {
                    "ts": end_h,  # today CST current hour (half elapsed: 1800s)
                    "nginx_bytes": 512 * 1024 * 1024,
                    "ecs_tx_bytes": 600 * 1024 * 1024,
                    "ecs_rx_bytes": 100 * 1024 * 1024,
                    "ecs_samples": 30,
                    "billable_bytes": 600 * 1024 * 1024,
                    "billable_source": "ecs_nic",
                    "ecs_cost_cny": round((600 / 1024) * 0.80, 4),
                    "cdn_est_bytes": 100 * 1024 * 1024,
                    "cdn_est_cost_cny": round((100 / 1024) * 0.24, 4),
                    "cdn_saved_cny": round((100 / 1024) * 0.56, 4),
                    "requests": 500,
                    "status": {"2xx": 400, "3xx": 60, "4xx": 39, "5xx": 1},
                    "codes": {"304": 50, "406": 5, "410": 15, "426": 1, "429": 12},
                    "vi_302": 20,
                    "vi_304": 50,
                    "top_endpoint": {"path": "/api/v1/tasks", "bytes": 200000000},
                    "endpoints": [{"path": "/api/v1/tasks", "bytes": 200000000, "requests": 200, "s2xx": 180, "s3xx": 10, "s4xx": 10, "s5xx": 0}],
                    "clients": [{"ip": "203.0.113.5", "ua": "token gb_" + "z" * 40, "bytes": 200000000, "requests": 200, "blocked": 12}],
                },
            ],
        }
        snap_path.write_text(json.dumps(snap), encoding="utf-8")

        with patch.dict(os.environ, {"GOLDBACH_TRAFFIC_REPORT_FILE": str(snap_path)}, clear=False):
            h24 = self._get("/api/v1/console/traffic?range=24h", self.super_tok)
            self.assertEqual(h24.status, 200)
            d24 = json.loads(h24.body)
            self.assertTrue(d24["available"])
            self.assertEqual(len(d24["hours"]), 24)
            self.assertEqual(d24["summary"]["ecs_nic_hours"], 1)
            self.assertEqual(d24["summary"]["requests"], 500)
            self.assertGreater(d24["calendar"]["today_cst"]["billable_bytes"], 0)
            self.assertGreater(d24["calendar"]["yesterday_cst"]["billable_bytes"], 0)
            # Secret token in UA must be redacted
            self.assertNotIn("gb_" + "z" * 40, d24["clients"][0]["ua"])
            self.assertIn("[redacted]", d24["clients"][0]["ua"])

            h72 = self._get("/api/v1/console/traffic?range=72h", self.admin_tok)
            self.assertEqual(h72.status, 200)
            d72 = json.loads(h72.body)
            self.assertEqual(len(d72["hours"]), 72)
            self.assertEqual(d72["summary"]["requests"], 1500)


if __name__ == "__main__":
    unittest.main()
