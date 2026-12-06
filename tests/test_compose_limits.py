import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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


if __name__ == "__main__":
    unittest.main()
