"""Unit tests for ops/gb_admin.py, control_plane/local_tokens.py, and control_plane/admin.py."""

from __future__ import annotations

from tests import DEPLOY
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from deploy.web.control_plane import admin as cp_admin
from deploy.web.control_plane.local_tokens import open_core_db
from deploy.web.control_plane.store import PlatformStore, SCHEMA_SQL
from deploy.web.desk.protocol import fleet_pass
from ops import gb_admin


def _make_three_db_state(tmp: Path, *, env: str = "local") -> tuple[Path, Path]:
    state = tmp / "state"
    owner = "a" * 40
    batch = "b" * 32
    work = state / f"phase1-{env}-{owner}" / batch / "work"
    work.mkdir(parents=True)
    core = work / "goldbach.sqlite3"
    conn = sqlite3.connect(core)
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()
    (work / "workspace.json").write_text(
        json.dumps({"workspace_id": "ws-test-1234"}),
        encoding="utf-8",
    )
    (work / "activity.sqlite3").write_bytes(b"sqlite-placeholder")
    (state / f"phase1-{env}-writer.json").write_text(
        json.dumps({"version": 2, "environment": env, "owner": owner, "batch": batch, "enabled": True}),
        encoding="utf-8",
    )
    return state, work


class GbAdminDirectTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state, self.work = _make_three_db_state(self.tmp)
        self.audit_log = self.tmp / "local-cli-audit.jsonl"
        self._orig_audit = os.environ.get("GOLDBACH_LOCAL_CLI_AUDIT_LOG")
        os.environ["GOLDBACH_LOCAL_CLI_AUDIT_LOG"] = str(self.audit_log)

    def tearDown(self) -> None:
        if self._orig_audit is None:
            os.environ.pop("GOLDBACH_LOCAL_CLI_AUDIT_LOG", None)
        else:
            os.environ["GOLDBACH_LOCAL_CLI_AUDIT_LOG"] = self._orig_audit
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        base = ["--in-container", "--state-dir", str(self.state), "--env", "local", "--operator", "ops-tester"]
        with redirect_stdout(out), redirect_stderr(err):
            if stdin_text is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin_text)):
                    rc = gb_admin.main(base + argv)
            else:
                rc = gb_admin.main(base + argv)
        return rc, out.getvalue(), err.getvalue()

    def test_token_lifecycle_and_audit_redaction(self) -> None:
        # 1. Issue super_admin token
        rc, out, err = self._run_cli(
            ["token", "issue", "--handle", "Alice", "--scopes", "super_admin", "--ttl-days", "7", "--label", "breakglass", "--json"]
        )
        self.assertEqual(rc, 0, err)
        issued = json.loads(out)
        self.assertTrue(issued["token"].startswith("gb_"))
        self.assertTrue(issued["token_id"].startswith("tok_"))
        self.assertIn("super_admin", issued["scopes"])
        self.assertIn("admin", issued["scopes"])
        self.assertIsNotNone(issued["expires_at"])

        # No sidecar verified-imports.json created on disk.
        self.assertFalse((self.state / "control-plane" / "verified-imports.json").exists())

        # Local audit log recorded event WITHOUT leaking raw secret token.
        audit_text = self.audit_log.read_text(encoding="utf-8")
        self.assertIn("token.issue", audit_text)
        self.assertIn("ops-tester", audit_text)
        self.assertNotIn(issued["token"], audit_text)

        # DB audit_log also recorded local-cli:ops-tester.
        conn, backend, _ = open_core_db(self.work, read_only=True)
        try:
            self.assertEqual(backend, "sqlite")
            row = conn.execute("SELECT action, actor_handle, target FROM audit_log").fetchone()
            self.assertEqual((row["action"], row["actor_handle"], row["target"]), ("token.issue", "local-cli:ops-tester", issued["token_id"]))
        finally:
            conn.close()

        # 2. List active tokens filtered by handle (case-insensitive)
        rc, out, _ = self._run_cli(["token", "list", "--handle", "alice", "--active-only", "--json"])
        self.assertEqual(rc, 0)
        tokens = json.loads(out)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["id"], issued["token_id"])
        self.assertTrue(tokens[0]["active"])

        # 3. Last super_admin protection blocks downgrade and revoke unless --force
        rc, out, _ = self._run_cli(["token", "set-scopes", issued["token_id"], "--scopes", "submit", "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("last active super_admin", out)

        rc, out, _ = self._run_cli(["token", "revoke", issued["token_id"], "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("last active super_admin", out)

        # Issue a second non-super token for Alice, then test bulk revoke with --force
        rc, out, _ = self._run_cli(["token", "issue", "--handle", "alice", "--scopes", "submit", "--json"])
        self.assertEqual(rc, 0)
        second = json.loads(out)

        rc, out, _ = self._run_cli(["token", "set-scopes", second["token_id"], "--scopes", "submit,publish", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["scopes"], ["publish", "submit"])

        rc, out, _ = self._run_cli(["token", "revoke", "--handle", "alice", "--all", "--force", "--json"])
        self.assertEqual(rc, 0)
        rev = json.loads(out)
        self.assertEqual(rev["revoked_count"], 2)

        rc, out, _ = self._run_cli(["token", "list", "--active-only", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), [])

    def test_db_info_sql_and_builtin_repl(self) -> None:
        rc, out, err = self._run_cli(["db", "info", "--json"])
        self.assertEqual(rc, 0, err)
        info = json.loads(out)
        self.assertEqual(info["backend"], "sqlite")
        self.assertEqual(info["workspace_id"], "ws-test-1234")
        self.assertIn("goldbach.sqlite3", info["local_files"])

        # Read-only sql blocks writes
        rc, out, _ = self._run_cli(
            ["db", "sql", "INSERT INTO actors(handle, display_name, created_at) VALUES('bob','bob',1)", "--json"]
        )
        self.assertEqual(rc, 1)

        # --write commits and returns rowcount
        rc, out, err = self._run_cli(
            ["db", "sql", "INSERT INTO actors(handle, display_name, created_at) VALUES('bob','bob',1)", "--write", "--json"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["rowcount"], 1)

        # Read back via db sql
        rc, out, err = self._run_cli(["db", "sql", "SELECT handle FROM actors ORDER BY id", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["rows"], [{"handle": "bob"}])

        # Built-in REPL handles \dt, \d actors, SELECT, \q
        rc, out, err = self._run_cli(
            ["db", "psql", "--builtin-repl"],
            stdin_text="\\dt\n\\d actors\nSELECT handle FROM actors;\n\\q\n",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("api_tokens", out)
        self.assertIn("bob", out)

        # Overview command
        rc, out, err = self._run_cli(["overview", "--json"])
        self.assertEqual(rc, 0, err)
        ov = json.loads(out)
        self.assertEqual(ov["actors"], 1)

    def test_fleet_pass_issue(self) -> None:
        cred_dir = self.tmp / "credentials"
        cred_dir.mkdir()
        secret = b"test-webhook-secret-bytes"
        (cred_dir / "webhook").write_bytes(secret)

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = gb_admin.main([
                "--in-container",
                "--credentials-dir", str(cred_dir),
                "fleet-pass", "issue", "--handle", "Alice-Dev", "--days", "7", "--json",
            ])
        self.assertEqual(rc, 0, err.getvalue())
        res = json.loads(out.getvalue())
        self.assertEqual(res["handle"], "alice-dev")
        expected = fleet_pass(secret, "alice-dev", res["expires_at"])
        self.assertEqual(res["ticket"], expected)

        # Saving to file
        target = self.tmp / "fleet.pass"
        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = gb_admin.main([
                "--in-container",
                "--credentials-dir", str(cred_dir),
                "fleet-pass", "issue", "--handle", "alice-dev", "--output", str(target),
            ])
        self.assertEqual(rc2, 0)
        self.assertTrue(target.is_file())
        self.assertTrue(target.read_text(encoding="ascii").strip())

    def test_control_plane_admin_supports_three_db_and_legacy(self) -> None:
        # Three-DB state dir (auto-detected)
        out = io.StringIO()
        with redirect_stdout(out):
            cp_admin.main([
                "--state", str(self.state),
                "token", "issue", "--handle", "charlie", "--scopes", "admin",
            ])
        issued = json.loads(out.getvalue())
        self.assertTrue(issued["token"].startswith("gb_"))

        out_list = io.StringIO()
        with redirect_stdout(out_list):
            cp_admin.main(["--state", str(self.state), "token", "list", "--active-only"])
        listed = json.loads(out_list.getvalue())
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["handle"], "charlie")

        # Legacy SQLite directory still works
        legacy_dir = self.tmp / "legacy-v3"
        out_leg = io.StringIO()
        with redirect_stdout(out_leg):
            cp_admin.main([
                "--state", str(legacy_dir),
                "token", "issue", "--handle", "dana", "--scopes", "submit",
            ])
        leg_issued = json.loads(out_leg.getvalue())
        self.assertTrue(leg_issued["token"].startswith("gb_"))
        store = PlatformStore(legacy_dir)
        try:
            authed = store.authenticate_token(leg_issued["token"], "submit")
            self.assertEqual(authed["handle"], "dana")
        finally:
            store.close()


class _FakePgInfo:
    host = "pgm-test.rds.internal"
    port = 5432
    dbname = "goldbach_core"
    user = "goldbach_prod_web"


class _FakePgCursor:
    def __init__(self, rows: list[tuple], desc: list[str] | None = None, rowcount: int = 0) -> None:
        self._rows = list(rows)
        self.description = [type("Col", (), {"name": n})() for n in (desc or [])] if desc else None
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def fetchmany(self, n: int):
        return self._rows[:n]


class _FakePgConn:
    info = _FakePgInfo()

    def __init__(self) -> None:
        self.queries: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()):
        self.queries.append((sql, params))
        low = sql.lower()
        if "from core_authority" in low:
            return _FakePgCursor([(True, 7)], ["writable", "generation"], 1)
        if "information_schema.schemata" in low:
            active = "core_" + "a" * 32
            return _FakePgCursor([(active,), ("core_old1",), ("public",), ("scope_" + "a" * 32,)], ["schema_name"], 4)
        if "information_schema.tables" in low:
            return _FakePgCursor([("BASE TABLE", 58), ("VIEW", 4)], ["table_type", "count"], 2)
        if "pg_stat_activity" in low:
            return _FakePgCursor(
                [(4242, "goldbach_prod_web", "web", "active", "Lock", "relation", 12.5, [1001], "SELECT * FROM jobs")],
                ["pid", "usename", "application_name", "state", "wait_event_type", "wait_event", "duration_s", "blocked_by", "query"],
                1,
            )
        if "pg_cancel_backend" in low or "pg_terminate_backend" in low:
            return _FakePgCursor([(True,)], ["ok"], 1)
        return _FakePgCursor([], None, 0)

    def close(self) -> None:
        pass


class GbAdminPostgresAndHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state, self.work = _make_three_db_state(self.tmp, env="production")
        ws = json.loads((self.work / "workspace.json").read_text(encoding="utf-8"))
        ws["postgres_schema"] = "core_" + "a" * 32
        (self.work / "workspace.json").write_text(json.dumps(ws), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pg_db_info_locks_and_kill(self) -> None:
        fake_pg = _FakePgConn()
        schema = "core_" + "a" * 32
        with mock.patch("deploy.web.core_postgres.binding", return_value=(schema, "ws-test-1234")), \
             mock.patch("deploy.web.core_postgres.raw_connection", return_value=fake_pg):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gb_admin.main([
                    "--in-container", "--state-dir", str(self.state), "--env", "production",
                    "db", "info", "--json",
                ])
            self.assertEqual(rc, 0)
            info = json.loads(out.getvalue())
            self.assertEqual(info["backend"], "postgresql")
            self.assertEqual(info["core_authority"], {"writable": True, "generation": 7})
            self.assertEqual(info["retired_core_schemas"], ["core_old1"])

            out_locks = io.StringIO()
            with redirect_stdout(out_locks):
                rc = gb_admin.main([
                    "--in-container", "--state-dir", str(self.state), "--env", "production",
                    "db", "locks", "--json",
                ])
            self.assertEqual(rc, 0)
            locks = json.loads(out_locks.getvalue())
            self.assertEqual(locks[0]["pid"], 4242)
            self.assertEqual(locks[0]["blocked_by"], [1001])

            out_kill = io.StringIO()
            with redirect_stdout(out_kill):
                rc = gb_admin.main([
                    "--in-container", "--state-dir", str(self.state), "--env", "production",
                    "db", "kill", "4242", "--terminate", "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out_kill.getvalue()), {"pid": 4242, "method": "pg_terminate_backend", "ok": True})

    def test_host_mode_dispatches_token_to_operator_container(self) -> None:
        fake_site = {
            "environment": "production",
            "base": Path("/opt/goldbach-web-compose"),
            "socket": Path("/opt/goldbach-web-compose/active.sock"),
            "slot": "green",
            "standby_slot": "blue",
            "active_container": "goldbach-prod-green-web-1",
            "active_running": True,
            "active_status": "running",
            "standby_container": "goldbach-prod-blue-web-1",
            "standby_present": False,
            "standby_running": False,
            "standby_status": "absent",
            "sha": "1" * 40,
            "image": "sha256:pinned-image",
            "user": "1001:1001",
            "network": "host",
            "app_path": Path("/opt/goldbach-web-compose/releases/" + "1" * 40),
            "state_path": Path("/var/lib/private/goldbach-web"),
            "credentials_path": Path("/etc/goldbach-web-compose/credentials"),
        }
        fake_proc = mock.Mock(returncode=0)
        with mock.patch.object(gb_admin, "detect_host_env", return_value="production"), \
             mock.patch.object(gb_admin, "inspect_host_site", return_value=fake_site), \
             mock.patch.object(gb_admin, "_write_local_audit"), \
             mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
            rc = gb_admin.main([
                "--env", "prod", "--operator", "kings",
                "token", "issue", "--handle", "alice", "--scopes", "admin", "--ttl-days", "1", "--json",
            ])
        self.assertEqual(rc, 0)
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[:3], ["docker", "run", "--rm"])
        self.assertNotIn(fake_site["active_container"], cmd)
        self.assertIn("--memory=1g", cmd)
        self.assertIn("--network=host", cmd)
        self.assertIn(f'type=bind,src={fake_site["credentials_path"]},dst=/credentials,readonly', cmd)
        image = cmd.index(fake_site["image"])
        self.assertEqual(cmd[image + 1:image + 4], ["-B", "/app/ops/gb_admin.py", "--in-container"])
        self.assertIn("--operator", cmd)
        self.assertIn("kings", cmd)
        self.assertIn("--scopes", cmd)

    def test_host_site_open_requires_confirm_flag(self) -> None:
        fake_site = {"slot": "green", "active_container": "goldbach-prod-green-web-1", "app_path": None}
        with mock.patch.object(gb_admin, "detect_host_env", return_value="production"), \
             mock.patch.object(gb_admin, "inspect_host_site", return_value=fake_site):
            with self.assertRaises(SystemExit) as ctx:
                gb_admin.main(["--env", "prod", "site", "open"])
            self.assertIn("--confirm-writers-stopped", str(ctx.exception))

    def test_connect_service_read_only_and_sync_state(self) -> None:
        from deploy.web import three_db_guard

        sentinel = object()
        with mock.patch("deploy.web.core_postgres.connect", return_value=sentinel) as pg_conn:
            got = three_db_guard.connect_service(self.work / "goldbach.sqlite3", timeout=12, read_only=True)
        self.assertIs(got, sentinel)
        pg_conn.assert_called_once_with(self.work / "goldbach.sqlite3", read_only=True, implicit=False, timeout=12)

    def test_export_public_bound_views_uses_pg_read_only_and_closes_pools(self) -> None:
        from contextlib import contextmanager
        from ops.snapshots import export_public

        # Prepare minimal SQLite files for backup_pair
        act = self.work / "activity.sqlite3"
        act.unlink(missing_ok=True)
        con = sqlite3.connect(act)
        try:
            con.execute("CREATE TABLE t (x INTEGER)")
            con.commit()
        finally:
            con.close()
        (self.work / "fact-graph.sqlite").write_bytes(b"graph")
        cat = self.work.parent / "catalogue"
        cat.mkdir()

        @contextmanager
        def _fake_workspace(state, env, *, write):
            self.assertFalse(write)
            yield self.work.parent

        class _FakeHiddenDb:
            def __init__(self):
                self.closed = False

            def execute(self, sql, params=()):
                self.sql = sql
                return [("hidden-task-1",)]

            def close(self):
                self.closed = True

        fake_db = _FakeHiddenDb()
        fake_app = mock.Mock(DESKS={"goldbach": mock.Mock()})
        seen_hidden = {}

        def _fake_views(app, desks, projection, *, hidden=None):
            seen_hidden["value"] = hidden
            return {"goldbach": {"ok": True}}

        tmp_out = self.tmp / "exp"
        tmp_out.mkdir()
        # export_public imports `admin_db` and `web.*` directly from deploy/
        import sys
        import types
        deploy_dir = str(DEPLOY)
        if deploy_dir not in sys.path:
            sys.path.insert(0, deploy_dir)
        fake_gate = types.SimpleNamespace(load_app=mock.Mock(return_value=fake_app))
        with mock.patch.dict(sys.modules, {"ops.phase1_gate": fake_gate}), \
             mock.patch("admin_db.workspace", side_effect=_fake_workspace), \
             mock.patch("web.core_postgres.connect", return_value=fake_db) as pg_conn, \
             mock.patch("web.core_postgres.close_pools") as close_pools, \
             mock.patch.object(export_public, "views", side_effect=_fake_views):
            res = export_public.bound_views(self.state, "production", tmp_out)

        self.assertEqual(res, {"goldbach": {"ok": True}})
        self.assertEqual(seen_hidden["value"], {"hidden-task-1"})
        self.assertTrue(fake_db.closed)
        pg_conn.assert_called_once()
        self.assertTrue(pg_conn.call_args.kwargs.get("read_only"))
        close_pools.assert_called_once()
        ws_copied = json.loads((tmp_out / "work" / "workspace.json").read_text(encoding="utf-8"))
        self.assertTrue(ws_copied.get("postgres_preview"))


if __name__ == "__main__":
    unittest.main()
