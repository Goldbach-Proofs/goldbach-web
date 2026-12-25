import re
import unittest

from tests import ROOT
COMPOSE = ROOT / "ops" / "compose" / "compose.prod.yaml"

try:
    import yaml
except ImportError:  # PyYAML is not installed in every environment.
    yaml = None

SERVICE_RE = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*$")
KEY_RE = re.compile(r"^    ([A-Za-z0-9_.-]+):\s*(.*?)\s*$")

EXPECTED_LIMITS = {"web": {"pids_limit": "512", "mem_limit": "2048m"}}


def compose_text():
    return COMPOSE.read_text(encoding="utf-8")


def service_keys(text):
    """Map every top-level compose service to its own (4-space indented) keys.

    PyYAML is unavailable here, so the file is scanned by indentation instead.
    """
    services = {}
    current = None
    in_services = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not in_services:
            if line.rstrip() == "services:":
                in_services = True
            continue
        service = SERVICE_RE.match(line)
        if service:
            current = service.group(1)
            services.setdefault(current, {})
            continue
        key = KEY_RE.match(line)
        if key and current is not None:
            services[current][key.group(1)] = key.group(2)
    return services


def declared_limits(services):
    return {
        name: {key: keys[key] for key in ("pids_limit", "mem_limit") if key in keys}
        for name, keys in services.items()
        if "pids_limit" in keys or "mem_limit" in keys
    }


class ComposeProdLimitTests(unittest.TestCase):
    def setUp(self):
        self.text = compose_text()
        self.services = service_keys(self.text)

    def test_web_service_exists(self):
        self.assertIn("web", self.services)
        self.assertIn("assets", self.services)

    def test_web_runs_the_runner_from_the_selected_release(self):
        self.assertEqual(self.services["web"].get("entrypoint"), '["python", "-B", "/app/ops/compose/socket_server.py"]')

    def test_web_pids_limit_is_512(self):
        self.assertEqual(self.services["web"].get("pids_limit"), "512")

    def test_web_mem_limit_is_2048m(self):
        self.assertEqual(self.services["web"].get("mem_limit"), "2048m")

    def test_only_web_declares_the_expected_limits(self):
        self.assertEqual(declared_limits(self.services), EXPECTED_LIMITS)
        self.assertEqual(len(re.findall(r"^\s*pids_limit:", self.text, re.M)), 1)
        self.assertEqual(len(re.findall(r"^\s*mem_limit:", self.text, re.M)), 1)

    def test_web_hardening_is_untouched(self):
        web = self.services["web"]
        self.assertEqual(web.get("network_mode"), "host")
        self.assertEqual(web.get("read_only"), "true")
        self.assertEqual(web.get("cap_drop"), "[ALL]")
        self.assertEqual(web.get("restart"), "unless-stopped")

    def test_analytics_is_a_production_web_only_opt_in(self):
        assets, web = self.text.split("\n  web:\n", 1)
        self.assertNotRegex(assets, r"ANALYTICS_|PGPASSFILE|PGSSLROOTCERT|:/analytics-credentials:|:/routing:")
        self.assertRegex(web, r"(?m)^      GOLDBACH_ANALYTICS_DSN: \$\{PROD_ANALYTICS_DSN:-\}$")
        self.assertRegex(web, r"(?m)^      PGPASSFILE: /analytics-credentials/analytics-prod\.pgpass$")
        self.assertRegex(web, r"(?m)^      PGSSLROOTCERT: /analytics-credentials/analytics-prod-ca\.pem$")
        self.assertIn(
            "      - ${PROD_ANALYTICS_CREDENTIALS_DIRECTORY:-/run/goldbach-analytics-disabled}:/analytics-credentials:ro",
            web.splitlines(),
        )
        self.assertRegex(web, r"(?m)^      - \$\{CREDENTIALS_DIRECTORY:\?\}:/credentials:ro$")
        env = (ROOT / "ops" / "example.env").read_text(encoding="utf-8")
        self.assertRegex(env, r"(?m)^PROD_ANALYTICS_DSN=$")
        self.assertRegex(env, r"(?m)^PROD_ANALYTICS_CREDENTIALS_DIRECTORY=$")

    def test_web_mounts_the_dual_slot_root_read_only(self):
        web = self.text.split("\n  web:\n", 1)[1]
        self.assertIn(
            "      - ${COMPOSE_ROOT:-/opt/goldbach-web-compose}:/routing:ro",
            web.splitlines(),
        )

    def test_atlas_upload_is_opt_in_and_uses_separate_environments(self):
        assets, production = self.text.split("\n  web:\n", 1)
        staging = (COMPOSE.parent / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn("GOLDBACH_ATLAS_", assets)
        self.assertNotIn("STAGING_ATLAS_OSS_ENV_FILE", self.text)
        self.assertIn("path: ${STAGING_ATLAS_OSS_ENV_FILE:-/dev/null}\n        format: raw", staging)
        for service in (production, staging):
            for flag in ("GOLDBACH_ATLAS_CDN", "GOLDBACH_ATLAS_ORIGIN"):
                self.assertIn(f"      {flag}: ${{{flag}:-0}}", service.splitlines())

    def test_rate_limit_env_passthrough_in_prod_and_staging(self):
        web = self.text.split("\n  web:\n", 1)[1]
        self.assertRegex(web, r"(?m)^      GOLDBACH_RATE_LIMIT: \$\{GOLDBACH_RATE_LIMIT:-enforce\}$")
        self.assertRegex(web, r"(?m)^      GOLDBACH_RATE_LIMIT_SCALE: \$\{GOLDBACH_RATE_LIMIT_SCALE:-1\.0\}$")
        self.assertRegex(web, r"(?m)^      GOLDBACH_MAX_QUEUED: \$\{GOLDBACH_MAX_QUEUED:-256\}$")
        staging = (COMPOSE.parent / "compose.yaml").read_text(encoding="utf-8")
        self.assertRegex(staging, r"(?m)^      GOLDBACH_RATE_LIMIT: \$\{GOLDBACH_RATE_LIMIT:-enforce\}$")
        self.assertRegex(staging, r"(?m)^      GOLDBACH_MAX_QUEUED: \$\{GOLDBACH_MAX_QUEUED:-128\}$")

    def test_github_direct_fallback_env_passthrough_in_prod(self):
        web = self.text.split("\n  web:\n", 1)[1]
        self.assertRegex(web, r"(?m)^      GOLDBACH_GITHUB_DIRECT_FALLBACK: \$\{GOLDBACH_GITHUB_DIRECT_FALLBACK:-1\}$")
        self.assertRegex(web, r"(?m)^      GOLDBACH_GITHUB_PROXY_COOLDOWN_S: \$\{GOLDBACH_GITHUB_PROXY_COOLDOWN_S:-60\}$")

    def test_no_alternative_resource_limit_syntax(self):
        for key in ("deploy", "resources", "limits", "cpus"):
            self.assertEqual(
                re.findall(rf"^\s*{key}:", self.text, re.M),
                [],
                f"unexpected {key}: key in compose.prod.yaml",
            )

    @unittest.skipUnless(yaml is not None, "PyYAML is not installed")
    def test_file_is_valid_yaml(self):
        doc = yaml.safe_load(self.text)
        self.assertEqual(doc["services"]["web"]["pids_limit"], 512)
        self.assertEqual(doc["services"]["web"]["mem_limit"], "2048m")


class ComposeStagingAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.text = (COMPOSE.parent / "compose.yaml").read_text(encoding="utf-8")

    def test_analytics_requires_a_staging_specific_opt_in(self):
        self.assertRegex(self.text, r"(?m)^      WEB_ENV: staging$")
        self.assertRegex(self.text, r"(?m)^      GOLDBACH_ANALYTICS_DSN: \$\{STAGING_ANALYTICS_DSN:-\}$")
        env = (ROOT / "ops" / "example.env").read_text(encoding="utf-8")
        self.assertRegex(env, r"(?m)^STAGING_ANALYTICS_DSN=$")

    def test_password_and_ca_use_a_separate_read_only_mount(self):
        self.assertRegex(self.text, r"(?m)^      PGPASSFILE: /analytics-credentials/analytics-staging\.pgpass$")
        self.assertRegex(self.text, r"(?m)^      PGSSLROOTCERT: /analytics-credentials/analytics-staging-ca\.pem$")
        self.assertIn(
            "      - ${STAGING_ANALYTICS_CREDENTIALS_DIRECTORY:-/run/goldbach-analytics-disabled}:/analytics-credentials:ro",
            self.text.splitlines(),
        )
        self.assertRegex(self.text, r"(?m)^      - \$\{CREDENTIALS_DIRECTORY:\?\}:/credentials:ro$")
        self.assertIn("      - ${COMPOSE_ROOT:?}:/routing:ro", self.text.splitlines())
        env = (ROOT / "ops" / "example.env").read_text(encoding="utf-8")
        self.assertRegex(env, r"(?m)^STAGING_ANALYTICS_CREDENTIALS_DIRECTORY=$")


class SystemdAnalyticsRollupTests(unittest.TestCase):
    def setUp(self):
        self.unit = (ROOT / "ops" / "systemd" / "goldbach-analytics-rollup.service").read_text(encoding="utf-8")
        self.command = re.search(r"(?m)^ExecStart=(.*)$", self.unit.replace("\\\n", " ")).group(1)

    def test_dynamic_user_reads_only_the_systemd_password_credential(self):
        self.assertRegex(self.unit, r"(?m)^DynamicUser=yes$")
        self.assertRegex(self.unit, r"(?m)^LoadCredential=analytics-rollup\.pgpass:/etc/goldbach-web/analytics-rollup\.pgpass$")
        self.assertRegex(self.unit, r"(?m)^UnsetEnvironment=PGPASSWORD$")
        self.assertRegex(self.unit, r"(?m)^RuntimeDirectory=goldbach-analytics-rollup$")
        self.assertRegex(self.unit, r"(?m)^RuntimeDirectoryMode=0700$")
        self.assertRegex(self.unit, r"(?m)^ExecStartPre=/usr/bin/install -m 0600 %d/analytics-rollup\.pgpass %t/goldbach-analytics-rollup/pgpass$")
        self.assertIn("%t/goldbach-analytics-rollup/pgpass", self.command)
        self.assertIn('PGPASSFILE="$$1"', self.command)
        self.assertIn("--no-password", self.command)

    def test_rollup_pins_tls_and_allows_only_explicit_libpq_environment(self):
        self.assertIn("exec /usr/bin/env -i ", self.command)
        env = self.command.split("exec /usr/bin/env -i ", 1)[1].split("/usr/bin/psql", 1)[0]
        self.assertCountEqual(re.findall(r"\b(PG[A-Z_]+)=", env), [
            "PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGSSLROOTCERT", "PGPASSFILE",
            "PGSSLMODE", "PGGSSENCMODE", "PGCONNECT_TIMEOUT", "PGAPPNAME", "PGOPTIONS",
        ])
        self.assertIn("PGSSLMODE=verify-full", env)
        self.assertIn("PGGSSENCMODE=disable", env)
        self.assertNotIn("--dbname", self.command)

    def test_rollup_requires_a_single_tcp_host(self):
        self.assertIn('case "$${PGHOST:-}" in', self.command)
        self.assertIn('""|*[!a-zA-Z0-9.-]*)', self.command)
        self.assertRegex(self.command, r"exit [1-9][0-9]*;;\s*esac;")
        self.assertIn('PGHOST="$$PGHOST"', self.command)
        self.assertIn('case "$${PGDATABASE:-}" in', self.command)
        self.assertIn('""|*[!a-zA-Z0-9_.-]*)', self.command)
        self.assertIn('case "$$port" in', self.command)
        self.assertIn('0*|*[!0-9]*|??????*)', self.command)
        self.assertIn('[ "$$port" -le 65535 ]', self.command)
        self.assertIn('PGPORT="$$port"', self.command)

    def test_smoke_checks_open_day_against_rollup_snapshot(self):
        smoke = (ROOT / "ops" / "analytics" / "smoke.sql").read_text(encoding="utf-8")
        self.assertEqual(smoke.count("(snapshot_at AT TIME ZONE 'Asia/Shanghai')::date"), 2)
        self.assertNotIn("WHERE day = d+3 AND status = 'partial'", smoke)
        self.assertNotIn("WHERE day = d AND status = 'partial'", smoke)


if __name__ == "__main__":
    unittest.main()
