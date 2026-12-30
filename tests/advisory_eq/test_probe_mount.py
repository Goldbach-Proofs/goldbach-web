"""Per-file probe mounts and artifact isolation.

The artifact directory (`probe_dir`) is shared by every concurrent task, so
`BubblewrapSandbox.command()`'s writable directory bind lets one probe read or
overwrite another task's artifacts. `probe_command()` is the narrower entry
point for the real Lean call on a generated input: `argv[-1]` — and nothing
else from the artifact directory — is mounted, read-only.

Two layers of coverage, matching how the rest of the suite splits:

* `ProbeInputContractTests`: pure argv construction and fail-closed validation,
  runnable anywhere (this host included). No child processes.
* `ProbeMountIntegrationTests`: the observable namespace behaviour, run with
  real bubblewrap; skipped elsewhere exactly like test_advisory_eq_sandbox.py.

These are configuration assertions and normal-input checks, not offensive
probes: every case reads files the test itself created.

Run from the repository root:
    python -m unittest tests.advisory_eq.test_probe_mount -v
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy.advisory_eq import sandbox as sandbox_mod

ROOT = Path(__file__).resolve().parents[2]

requires_bwrap = unittest.skipUnless(
    sandbox_mod.BubblewrapSandbox.available() and sys.platform.startswith("linux"),
    "bubblewrap + Linux required for mount integration tests "
    "(skipped on this host; CI runs them on a Linux runner)")


def _can_symlink(directory):
    """Whether this host lets the test create a symlink (Windows needs a
    privilege or developer mode); used to skip, never to fake, a case."""
    probe = Path(directory) / ".symlink-probe"
    target = Path(directory) / ".symlink-target"
    try:
        target.write_text("t", encoding="utf-8")
        probe.symlink_to(target)
        return True
    except OSError:
        return False
    finally:
        for path in (probe, target):
            try:
                path.unlink()
            except OSError:
                pass


class _ArtifactFixture(unittest.TestCase):
    """Shared scratch layout: one artifact dir with a real generated input."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.probe_dir = base / "probes"
        self.probe_dir.mkdir()
        self.other_dir = base / "elsewhere"
        self.other_dir.mkdir()
        self.want = self.probe_dir / "pair-abc123-defeq.lean"
        self.want.write_text("theorem adv_defeq : True := trivial\n", encoding="utf-8")
        self.sibling = self.probe_dir / "pair-deadbeef-iff.lean"
        self.sibling.write_text("theorem adv_iff : True := trivial\n", encoding="utf-8")
        self.outside = self.other_dir / "other-task.lean"
        self.outside.write_text("theorem other : True := trivial\n", encoding="utf-8")
        self.sb = sandbox_mod.BubblewrapSandbox(
            lean_dir=None, probe_dir=self.probe_dir)


def _binds(argv):
    """The --bind / --ro-bind triples of a wrapped argv, in order."""
    out = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--bind", "--ro-bind") and i + 2 < len(argv):
            out.append((argv[i], argv[i + 1], argv[i + 2]))
            i += 3
        else:
            i += 1
    return out


def _non_bind_tokens(argv):
    """Every token that is not part of a bind triple (flags, env, payload)."""
    out = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--bind", "--ro-bind") and i + 2 < len(argv):
            i += 3
        else:
            out.append(argv[i])
            i += 1
    return out


class ProbeInputContractTests(_ArtifactFixture):
    """`probe_command` argv shape and fail-closed input validation."""

    def test_only_the_single_input_file_is_mounted(self):
        argv = self.sb.probe_command(["lean", str(self.want)])
        binds = _binds(argv)
        # The generated input appears exactly once, read-only, same path in
        # and out (that is the path Lean is handed, so it must resolve).
        self.assertEqual(
            [b for b in binds if b[1] == str(self.want)],
            [("--ro-bind", str(self.want), str(self.want))])
        # The artifact directory itself is not mounted at all, in any mode.
        for mode, source, dest in binds:
            self.assertNotEqual(Path(source), self.sb.probe_dir)
            self.assertNotEqual(Path(dest), self.sb.probe_dir)
        # Nor anything else that lives in it or outside it.
        sources = {b[1] for b in binds}
        self.assertNotIn(str(self.sibling), sources)
        self.assertNotIn(str(self.outside), sources)

    def test_no_writable_bind_survives_in_the_probe_command(self):
        argv = self.sb.probe_command(["lake", "env", "lean", str(self.want)])
        self.assertEqual([b for b in _binds(argv) if b[0] == "--bind"], [])
        self.assertNotIn(f"--bind {self.sb.probe_dir}", " ".join(argv))

    def test_read_only_mount_set_is_command_plus_the_one_input(self):
        # The isolation-critical invariant: probe_command keeps every
        # read-only mount the workspace form has (system trees, extra_ro,
        # toolchain) and adds exactly the single input file, while the
        # writable directory bind is gone.
        probe_binds = _binds(self.sb.probe_command(["lean", str(self.want)]))
        workspace_binds = _binds(self.sb.command(["lean", str(self.want)]))
        probe_ro = {b for b in probe_binds if b[0] == "--ro-bind"}
        workspace_ro = {b for b in workspace_binds if b[0] == "--ro-bind"}
        self.assertEqual(probe_ro - workspace_ro,
                         {("--ro-bind", str(self.want), str(self.want))})
        self.assertTrue(workspace_ro.issubset(probe_ro))
        self.assertEqual(
            [b for b in workspace_binds if b[0] == "--bind"],
            [("--bind", str(self.sb.probe_dir), str(self.sb.probe_dir))])

    def test_isolation_flags_and_limits_are_identical_to_the_workspace_form(self):
        # Same wrapper, same flags, same rlimit script: the two entry points
        # cannot drift apart on anything except the mount list.
        argv = self.sb.probe_command(["lean", str(self.want)], cwd=ROOT, cpu_seconds=77)
        generic = self.sb.command(["lean", str(self.want)], cwd=ROOT, cpu_seconds=77)
        self.assertEqual(_non_bind_tokens(argv), _non_bind_tokens(generic))
        self.assertEqual(argv[1], "-c")
        self.assertIn("ulimit -t 107", argv[2])  # 77 + CPU_GRACE_SECONDS
        self.assertNotIn("ulimit -v", argv[2])
        for flag in ("--unshare-all", "--die-with-parent", "--new-session",
                     "--clearenv", "--tmpfs /tmp", "--proc /proc", "--dev /dev",
                     f"--chdir {ROOT}"):
            self.assertIn(flag, " ".join(argv))
        self.assertEqual(argv[-3:], ["--", "lean", str(self.want)])

    def test_environment_allowlist_is_reused(self):
        argv = self.sb.probe_command(["lean", str(self.want)])
        joined = " ".join(argv)
        self.assertIn("--setenv HOME /tmp/advisory-home", joined)
        self.assertIn("--setenv TMPDIR /tmp/advisory-home", joined)
        self.assertNotIn("GITHUB_TOKEN", joined)

    def test_missing_input_fails_closed(self):
        gone = self.probe_dir / "pair-missing-defeq.lean"
        with self.assertRaises(sandbox_mod.SandboxUnavailable) as ctx:
            self.sb.probe_command(["lean", str(gone)])
        self.assertIn("refusing", str(ctx.exception).lower())

    def test_relative_input_fails_closed(self):
        with self.assertRaises(sandbox_mod.SandboxUnavailable) as ctx:
            self.sb.probe_command(["lean", "pair-abc123-defeq.lean"])
        self.assertIn("not an absolute path", str(ctx.exception))

    def test_directory_as_input_fails_closed(self):
        with self.assertRaises(sandbox_mod.SandboxUnavailable) as ctx:
            self.sb.probe_command(["lean", str(self.probe_dir)])
        self.assertIn("not a regular file", str(ctx.exception))

    def test_input_outside_the_artifact_dir_fails_closed(self):
        with self.assertRaises(sandbox_mod.SandboxUnavailable) as ctx:
            self.sb.probe_command(["lean", str(self.outside)])
        self.assertIn("outside the artifact", str(ctx.exception))

    def test_traversal_out_of_the_artifact_dir_fails_closed(self):
        sneaky = self.probe_dir / ".." / "elsewhere" / "other-task.lean"
        self.assertTrue(sneaky.exists())  # the file is real; only the route is
        with self.assertRaises(sandbox_mod.SandboxUnavailable):
            self.sb.probe_command(["lean", str(sneaky)])

    def test_blank_and_empty_argv_fail_closed(self):
        with self.assertRaises(sandbox_mod.SandboxUnavailable):
            self.sb.probe_command([])
        with self.assertRaises(sandbox_mod.SandboxUnavailable):
            self.sb.probe_command(["lean", "   "])

    def test_symlinked_input_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _can_symlink(tmp):
                self.skipTest("cannot create symlinks for this host user")
            link = Path(tmp) / "linked.lean"
            link.symlink_to(self.want)
            with self.assertRaises(sandbox_mod.SandboxUnavailable) as ctx:
                self.sb.probe_command(["lean", str(link)])
            self.assertIn("symlink", str(ctx.exception))

    def test_symlinked_parent_escaping_the_artifact_dir_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _can_symlink(tmp):
                self.skipTest("cannot create symlinks for this host user")
            escape = Path(tmp) / "escape"
            escape.symlink_to(self.other_dir)
            with self.assertRaises(sandbox_mod.SandboxUnavailable):
                self.sb.probe_command(["lean", str(escape / "other-task.lean")])

    def test_missing_lean_dir_still_fails_closed(self):
        # The toolchain guard is shared by both entry points: moving it into
        # the read-only mount helper must not have dropped it.
        broken = sandbox_mod.BubblewrapSandbox(
            lean_dir=ROOT / "definitely-not-a-checkout",
            probe_dir=self.probe_dir)
        with self.assertRaises(sandbox_mod.SandboxUnavailable):
            broken.probe_command(["lean", str(self.want)])
        with self.assertRaises(sandbox_mod.SandboxUnavailable):
            broken.command(["lean", str(self.want)])

    def test_non_normalised_but_contained_path_is_accepted(self):
        # A `.` segment is not an escape: the resolved file is the designated
        # input, and it must still mount (mount target = the token Lean gets).
        argv = self.sb.probe_command(
            ["lean", str(self.probe_dir / "." / self.want.name)])
        self.assertTrue(any(b[1].endswith(self.want.name) for b in _binds(argv)))


class DescribeContractTests(_ArtifactFixture):
    """`describe()` must state the mount shape it is being asked about."""

    def test_default_describe_is_unchanged(self):
        describe = self.sb.describe()
        self.assertEqual(describe["read_write"], [str(self.sb.probe_dir)])
        self.assertEqual(describe["tool"], "bubblewrap")
        self.assertNotIn("probe_input", describe)

    def test_input_only_describe_drops_the_directory_claim(self):
        describe = self.sb.describe(input_only=True)
        self.assertEqual(describe["read_write"], [])
        self.assertNotIn(str(self.probe_dir), describe["read_only"])
        self.assertNotIn("probe_dir", describe)

    def test_input_only_describe_states_the_single_file_rule(self):
        note = self.sb.describe(input_only=True)["probe_input"]
        self.assertIsInstance(note, str)
        lowered = note.lower()
        for claim in ("single", "read-only", "not mounted"):
            self.assertIn(claim, lowered)

    def test_limits_block_is_identical_across_shapes(self):
        self.assertEqual(self.sb.describe()["limits"],
                         self.sb.describe(input_only=True)["limits"])


@requires_bwrap
class ProbeMountIntegrationTests(_ArtifactFixture):
    """Observable namespace behaviour: the input is readable, the rest isn't."""

    # Lean lives in a mounted tree in real use; stand in for that with an
    # extra_ro directory holding the script that inspects its own namespace.
    def setUp(self):
        super().setUp()
        base = Path(self._tmp.name)
        self.toolbin = base / "toolbin"
        self.toolbin.mkdir()
        script = self.toolbin / "fake-lean.sh"
        script.write_text(
            "#!/bin/sh\n"
            'echo "INPUT:[$(cat "$1" 2>&1)]"\n'
            f'ls "{self.probe_dir}" >/dev/null 2>&1 && echo DIR_VISIBLE || echo DIR_ABSENT\n'
            f'cat "{self.sibling}" >/dev/null 2>&1 && echo SIBLING_LEAK || echo SIBLING_ABSENT\n'
            f'cat "{self.outside}" >/dev/null 2>&1 && echo OUTSIDE_LEAK || echo OUTSIDE_ABSENT\n'
            f'echo x > "$1" 2>/dev/null && echo INPUT_WRITABLE || echo INPUT_READONLY\n',
            encoding="utf-8")
        script.chmod(0o755)
        self.script = script
        self.sb = sandbox_mod.BubblewrapSandbox(
            lean_dir=None, probe_dir=self.probe_dir, extra_ro=[self.toolbin])
        self._run = lambda argv: subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=90, check=False)

    def test_probe_command_reads_only_its_own_input(self):
        proc = self._run(self.sb.probe_command(["sh", str(self.script), str(self.want)]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("INPUT:[theorem adv_defeq : True := trivial]", proc.stdout)
        self.assertIn("SIBLING_ABSENT", proc.stdout)
        self.assertIn("OUTSIDE_ABSENT", proc.stdout)
        self.assertIn("INPUT_READONLY", proc.stdout)
        self.assertNotIn("adv_iff", proc.stdout)

    def test_generic_command_still_offers_the_writable_workspace(self):
        # Control: the old entry point keeps its purpose (regression guard for
        # the refactor), so H narrows the real Lean path without taking the
        # shared workspace away from anything that still needs it.
        proc = self._run(self.sb.command(
            ["sh", str(self.script), str(self.want)], cwd=self.probe_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("INPUT:[theorem adv_defeq : True := trivial]", proc.stdout)
        self.assertIn("SIBLING_LEAK", proc.stdout)
        self.assertIn("DIR_VISIBLE", proc.stdout)
        self.assertIn("INPUT_WRITABLE", proc.stdout)

    def test_probe_command_input_is_not_modified_by_the_run(self):
        before = self.want.read_text(encoding="utf-8")
        self._run(self.sb.probe_command(["sh", str(self.script), str(self.want)]))
        self.assertEqual(self.want.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
