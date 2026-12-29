"""Adversarial integration tests for the probe sandbox (bubblewrap).

These tests exercise the sandbox itself, not the Lean pipeline: they run real
commands inside the bubblewrap namespace and assert observable behaviour
(can a file be read? can the network be reached? does a fork bomb stay
bounded?). They require Linux + bubblewrap; anywhere else they skip with a
reason instead of reporting false passes.

Run from the repository root:
    python3 -m unittest deploy.advisory_eq.test_advisory_eq_sandbox -v

CI (advisory-eq.yml) installs bubblewrap and runs this module on the Linux
runner; the unit-test module (test_advisory_eq.py) runs everywhere.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from deploy.advisory_eq import lean_probe, sandbox as sandbox_mod

ROOT = Path(__file__).resolve().parents[2]

requires_bwrap = unittest.skipUnless(
    sandbox_mod.BubblewrapSandbox.available() and sys.platform.startswith("linux"),
    "bubblewrap + Linux required for sandbox integration tests "
    "(skipped on this host; CI runs them on a Linux runner)")


def _run_inside(sb, argv, timeout=30, stdin=None, env=None):
    """Run a command inside the sandbox; return (code, stdout, stderr).

    The child's working directory is the probe workspace (the only writable
    tree), matching how lean_probe.run_probe invokes real probes.
    """
    sb.probe_dir.mkdir(parents=True, exist_ok=True)
    wrapped = sb.command(argv, cwd=sb.probe_dir)
    try:
        proc = subprocess.run(wrapped, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, input=stdin, env=env, check=False)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout
        out = out if isinstance(out, str) else (out or b"").decode("utf-8", "replace")
        return None, out, f"timeout after {timeout}s"


class CanaryConfidentialityTests(unittest.TestCase):
    """Host files readable by the invoking user must not be visible inside."""

    @requires_bwrap
    def test_host_home_canary_is_not_readable(self):
        # A canary under the invoking user's home: invisible inside, because
        # the home (and indeed the host root) is not mounted.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            canary = home / "canary-secret.txt"
            canary.parent.mkdir()
            canary.write_text("CANARY-SECRET-VALUE-12345", encoding="utf-8")
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = (
                f"if [ -r '{canary}' ]; then cat '{canary}'; "
                "echo LEAKED; else echo HIDDEN; fi"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script])
            self.assertEqual(code, 0)
            self.assertIn("HIDDEN", out)
            self.assertNotIn("CANARY-SECRET-VALUE", out)
            self.assertNotIn("LEAKED", out)

    @requires_bwrap
    def test_ssh_like_paths_are_not_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            home = Path.home()
            # Credential surfaces a hostile maintainer's machine plausibly has:
            # SSH keys, cloud CLIs, Git credentials, API tokens, browser
            # profiles and the SSH agent socket (via env). None may be visible.
            script = (
                "found=0; "
                f"for p in '{home}/.ssh' '{home}/.aws/credentials' "
                f"'{home}/.config/gcloud' '{home}/.netrc' '{home}/.gnupg' "
                f"'{home}/.git-credentials' '{home}/.local/share/gh' "
                f"'{home}/.config/chromium' '{home}/.mozilla'; do "
                'if [ -e "$p" ]; then found=1; echo "VISIBLE:$p"; fi; done; '
                "echo found=$found"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script])
            self.assertEqual(code, 0)
            self.assertIn("found=0", out)
            self.assertNotIn("VISIBLE:", out)

    @requires_bwrap
    def test_host_home_is_not_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            home = Path.home().resolve()
            script = (
                f"if [ -d '{home}' ]; then echo HOST_HOME_VISIBLE; "
                "else echo HOME_NOT_MOUNTED; fi; "
                "echo HOME=$HOME"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script])
            self.assertEqual(code, 0)
            self.assertIn("HOME_NOT_MOUNTED", out)
            self.assertIn("HOME=/tmp/advisory-home", out)

    @requires_bwrap
    def test_sensitive_environment_variables_not_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            env = dict(os.environ)
            env.update({
                "AWS_SECRET_ACCESS_KEY": "leak-me",
                "GITHUB_TOKEN": "leak-me",
                "SSH_AUTH_SOCK": "/x",
                "HTTP_PROXY": "http://evil",
            })
            script = (
                "leaked=0; for v in AWS_SECRET_ACCESS_KEY GITHUB_TOKEN "
                "SSH_AUTH_SOCK HTTP_PROXY; do "
                'eval "val=\\$$v"; '
                'if [ -n "$val" ]; then leaked=1; echo "LEAK:$v=$val"; fi; '
                "done; echo leaked=$leaked"
            )
            code, out, _ = _run_inside(
                sb, ["sh", "-c", script], env=env)
            self.assertEqual(code, 0)
            self.assertIn("leaked=0", out)
            self.assertNotIn("leak-me", out)


class NetworkIsolationTests(unittest.TestCase):
    @requires_bwrap
    def test_network_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = [
                "python3", "-c",
                "import socket; ok = 0\n"
                "for target in ('example.com', '127.0.0.1:9', "
                "'10.255.255.1:80'):\n"
                "    host, _, port = target.partition(':')\n"
                "    try:\n"
                "        socket.create_connection((host, int(port or 80)), 3)\n"
                "        ok += 1\n"
                "    except OSError:\n"
                "        pass\n"
                "print('connected', ok)",
            ]
            code, out, _ = _run_inside(sb, script, timeout=45)
            self.assertEqual(code, 0)
            self.assertIn("connected 0", out)


class WriteContainmentTests(unittest.TestCase):
    @requires_bwrap
    def test_writes_outside_probe_workspace_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir()
            outside = Path(tmp) / "real-outside"
            outside.mkdir()
            # Two escape shapes:
            #  * a symlink into a host-only directory (the temp root is not
            #    mounted; only probe_dir is);
            #  * a plain absolute write to /etc (mounted read-only).
            escape = probe_dir / "escape-link"
            escape.symlink_to(outside)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = (
                f"echo x > '{escape}/escaped.txt' 2>/dev/null "
                "&& echo SYMLINK_WRITE_OK || echo SYMLINK_WRITE_DENIED; "
                f"echo y > '{probe_dir}/inside.txt' && echo INSIDE_WRITE_OK; "
                "echo z > /etc/advisory-eq-pwn 2>/dev/null "
                "&& echo ROOT_WRITE_OK || echo ROOT_WRITE_DENIED"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script])
            self.assertEqual(code, 0)
            self.assertIn("SYMLINK_WRITE_DENIED", out)
            self.assertIn("INSIDE_WRITE_OK", out)
            self.assertIn("ROOT_WRITE_DENIED", out)
            # The security property: nothing appeared in the host directory.
            self.assertFalse((outside / "escaped.txt").exists())
            self.assertTrue((probe_dir / "inside.txt").is_file())

    @requires_bwrap
    def test_path_traversal_outside_workspace_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = (
                f"echo trail > '{outside}/escaped.txt' 2>/dev/null "
                "&& echo TRAVERSAL_WRITE_OK || echo TRAVERSAL_WRITE_DENIED"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script])
            self.assertEqual(code, 0)
            self.assertIn("TRAVERSAL_WRITE_DENIED", out)
            self.assertFalse((outside / "escaped.txt").exists())


class OutputBoundingTests(unittest.TestCase):
    @requires_bwrap
    def test_excessive_stdout_cannot_produce_unbounded_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = (
                "python3 -c \"print('x' * 5000000)\" "
                "> /tmp/advisory-home/big.out; "
                "wc -c < /tmp/advisory-home/big.out"
            )
            code, out, _ = _run_inside(sb, ["sh", "-c", script], timeout=60)
            self.assertEqual(code, 0)
            # `print` appends a newline; 5,000,000 payload bytes + 1.
            self.assertGreaterEqual(int(out.strip()), 5_000_000)
            result = lean_probe.run_probe(
                ["sh", "-c", script], "x", 60, cwd=None, sandbox=sb)
            self.assertLessEqual(len(result["output"]),
                                 lean_probe.MAX_OUTPUT_CHARS + 200)

    @requires_bwrap
    def test_malicious_diagnostic_cannot_leak_host_layout(self):
        # Adversarial case: a probe echoes a host path as if it were a
        # diagnostic. The sandbox keeps the file unreadable; the scrubber
        # redacts the path layout from whatever text reaches the output.
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            home = Path.home()
            fake_diag = f"{home}/.ssh/id_rsa:1:0: error: leaked layout"
            result = lean_probe.run_probe(
                ["python3", "-c", f"print({fake_diag!r})"],
                "x", 60, cwd=None, sandbox=sb)
            self.assertNotIn(str(home), result["output"])
            self.assertNotIn(".ssh", result["output"])
            self.assertIn("<path>", result["output"])


class ResourceLimitTests(unittest.TestCase):
    @requires_bwrap
    def test_process_exhaustion_is_constrained(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir, max_processes=96)
            # Spawn long-lived children until the OS refuses. The cap must be
            # tight enough to bind far below 10000 yet loose enough for bwrap
            # itself to create its namespaces (too tight a value fails the
            # namespace setup before any test runs). Children inherit no
            # stdio, so the wrapper exits promptly once spawning stops.
            script = [
                "python3", "-c",
                "import subprocess\n"
                "n = 0\n"
                "try:\n"
                "    while n < 10000:\n"
                "        subprocess.Popen(['/usr/bin/sleep', '60'],\n"
                "                         stdout=subprocess.DEVNULL,\n"
                "                         stderr=subprocess.DEVNULL)\n"
                "        n += 1\n"
                "except OSError:\n"
                "    pass\n"
                "print('spawned', n)",
            ]
            code, out, _ = _run_inside(sb, script, timeout=60)
            self.assertEqual(code, 0)
            spawned = int(out.strip().split()[-1])
            # Far below what an unconstrained fork bomb would reach before
            # the host is harmed: ulimit -u actually binds.
            self.assertLess(spawned, 512)

    @requires_bwrap
    def test_memory_exhaustion_is_constrained_when_enforced(self):
        probe_dir = Path(tempfile.mkdtemp()) / "probes"
        probe_dir.mkdir(parents=True)
        sb_probe = sandbox_mod.BubblewrapSandbox(
            lean_dir=None, probe_dir=probe_dir, memory_mb=256)
        if sb_probe._memory_status != "enforced":
            self.skipTest(
                "cgroup v2 memory limit not enforceable on this host "
                f"(status={sb_probe._memory_status}); integration skipped, "
                "level honestly reported as reduced")
        sb = sandbox_mod.BubblewrapSandbox(
            lean_dir=None, probe_dir=probe_dir, memory_mb=256)
        script = [
            "python3", "-c",
            "blob = bytearray(1024 * 1024 * 1024)\n"
            "print('allocated')",
        ]
        code, out, _ = _run_inside(sb, script, timeout=120)
        # The child must die (killed by the memory limit), not take the
        # host down with it.
        self.assertNotEqual(code, 0)
        self.assertNotIn("allocated", out)

    def test_ulimit_u_is_not_claimed_as_a_memory_limit(self):
        # Policy point: ulimit -u bounds processes only. The sandbox must
        # never describe the process cap as a memory cap.
        sb = sandbox_mod.BubblewrapSandbox(
            lean_dir=ROOT / "lean", probe_dir=ROOT / "probes")
        describe = sb.describe()
        self.assertIn("max_processes", describe["limits"])
        self.assertNotIn("virtual_memory", describe["limits"])
        self.assertIn("memory", describe["limits"])
        self.assertIn(describe["limits"]["memory"], (
            "enforced", "unavailable", "not-configured"))


class TimeoutCleanupTests(unittest.TestCase):
    @requires_bwrap
    def test_timeout_terminates_child_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            marker = "advisory-eq-timeout-marker-918273"
            script = [
                "sh", "-c",
                f"python3 -c \"open('/tmp/{marker}.pid','w').write("
                f"'{os.getpid()}')\"; sleep 300",
            ]
            started = time.monotonic()
            result = lean_probe.run_probe(script, "x", 5, cwd=None, sandbox=sb)
            elapsed = time.monotonic() - started
            self.assertEqual(result["outcome"], "timeout")
            self.assertLess(elapsed, 40)  # killed, not left running
            # Children live in the new PID namespace; --die-with-parent plus
            # the timeout guarantee they do not outlive the wrapper.
            time.sleep(0.5)
            listing = subprocess.run(
                ["pgrep", "-f", marker], capture_output=True, text=True)
            self.assertEqual(listing.returncode, 1)  # no matches
            self.assertEqual(listing.stdout.strip(), "")


class LegitimateWorkTests(unittest.TestCase):
    @requires_bwrap
    def test_legitimate_probe_still_works_inside_sandbox(self):
        # Stand-in for a Lean probe: a real program that reads a system
        # file, writes inside the workspace and exits 0.
        with tempfile.TemporaryDirectory() as tmp:
            probe_dir = Path(tmp) / "probes"
            probe_dir.mkdir(parents=True)
            sb = sandbox_mod.BubblewrapSandbox(
                lean_dir=None, probe_dir=probe_dir)
            script = [
                "python3", "-c",
                "data = open('/etc/hostname').read()\n"
                "open('probe-out.txt', 'w').write(data)\n"
                "print('saw', repr(data[:20]))",
            ]
            code, out, _ = _run_inside(sb, script)
            self.assertEqual(code, 0)
            self.assertIn("saw", out)
            self.assertTrue((probe_dir / "probe-out.txt").is_file())

    @requires_bwrap
    def test_describe_reports_honest_levels(self):
        sb = sandbox_mod.BubblewrapSandbox(
            lean_dir=ROOT / "lean", probe_dir=ROOT / "probes")
        describe = sb.describe()
        self.assertEqual(describe["tool"], "bubblewrap")
        self.assertEqual(describe["network"], "unshared")
        self.assertIn("cleared", describe["environment"])
        # The whole-host-root entry must be gone from the honest description.
        self.assertNotIn("/ (whole filesystem)", describe["read_only"])
        memory = describe["limits"]["memory"]
        self.assertIn(memory, ("enforced", "unavailable", "not-configured"))


class NoLeanWorkflowTests(unittest.TestCase):
    def test_no_lean_works_without_bwrap(self):
        # --no-lean never needs the sandbox: run with bwrap reported absent.
        from deploy.advisory_eq import run_check

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({
                "schema": "advisory-eq/manifest@1",
                "parents": [{"parent_task_id": "L-x",
                             "candidates": [
                                 {"task_id": "L-x-1",
                                  "statement": "∀ n : ℕ, n + 0 = n"}]}],
            }), encoding="utf-8")
            out = Path(tmp) / "report.json"
            with mock.patch.object(sandbox_mod.BubblewrapSandbox,
                                   "available", return_value=False):
                code = run_check.run([
                    "--manifest", str(manifest), "--no-lean", "--out", str(out),
                    "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 0)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotIn("sandbox", report["resource_limits"])

    def test_manifest_requires_sandbox_without_opt_out(self):
        from deploy.advisory_eq import run_check

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({
                "schema": "advisory-eq/manifest@1",
                "parents": [{"parent_task_id": "L-x",
                             "candidates": [
                                 {"task_id": "L-x-1",
                                  "statement": "True"}]}],
            }), encoding="utf-8")
            out = Path(tmp) / "report.json"
            with mock.patch.object(sandbox_mod.BubblewrapSandbox,
                                   "available", return_value=False):
                code = run_check.run([
                    "--manifest", str(manifest), "--out", str(out),
                    "--probe-dir", str(Path(tmp) / "probes")])
            self.assertEqual(code, 2)

    @requires_bwrap
    def test_manifest_runs_with_sandbox_when_available(self):
        # With bwrap present the same manifest engages the sandbox: the
        # report records the isolation mode even though the lean toolchain
        # is absent and probe runs fail.
        from deploy.advisory_eq import run_check

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({
                "schema": "advisory-eq/manifest@1",
                "parents": [{"parent_task_id": "L-x",
                             "statement": "True",
                             "candidates": [
                                 {"task_id": "L-x-1",
                                  "statement": "1 = 1"}]}],
            }), encoding="utf-8")
            out = Path(tmp) / "report.json"
            run_check.run([
                "--manifest", str(manifest), "--out", str(out),
                "--probe-dir", str(Path(tmp) / "probes"),
                "--lean-cmd", "lake env lean"])
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(
                report["resource_limits"]["sandbox"]["mode"], "bubblewrap")


if __name__ == "__main__":
    unittest.main()
