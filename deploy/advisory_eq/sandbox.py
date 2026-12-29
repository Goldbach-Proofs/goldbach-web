"""OS-level isolation for generated Lean probes.

Statements come from manifests assembled from desk dumps and are explicitly
untrusted text (manifest.py). A textual filter is not a security boundary:
Lean term elaboration, macros and syntax extensions provided by imported
modules can all execute code, so the boundary is the sandbox in this module.

What the sandbox does (Linux, bubblewrap):

* new user/pid/ipc/uts/cgroup/network namespaces (`--unshare-all`), so the
  probe cannot reach the network or signal host processes;
* a **minimal** execution filesystem: only the system trees needed to run the
  binary (`/usr`, `/etc`, `/bin`, `/sbin`, `/lib`, `/lib64` — the last two
  hold the ELF interpreter), the elan toolchain, the Lean/Mathlib checkout
  and the probe directory are mounted. The host root is **not**
  bind-mounted: a read-only mount of `/` would still expose every file
  readable by the invoking user (SSH keys, cloud credentials, tokens,
  browser profiles, agent sockets), which is a confidentiality leak, not
  containment;
* a dedicated throwaway `HOME`/`TMPDIR` on tmpfs per execution; the probe can
  write only inside its designated workspace;
* the environment is built from an **allowlist** — no host variables are
  inherited, so credentials, proxy settings and agent sockets never reach
  the probe;
* privilege drop to `nobody` when the caller is root;
* POSIX resource limits on CPU time, file size, open files, core dumps and
  process count, applied by the `sh` wrapper (thread-safe, no
  `preexec_fn`). A cgroup v2 memory limit is applied when the kernel exposes
  a writable cgroup; otherwise the reduced level is recorded explicitly in
  the report — the sandbox never claims full isolation it does not have.

Availability policy (see run_check.resolve_probe_policy):

* bubblewrap available -> every Lean probe runs sandboxed;
* not available, `--fixtures` -> the repository-controlled fixture matrix may
  still run, with a recorded warning (ephemeral CI runner, no secrets);
* not available, `--manifest` -> refused unless `--allow-unisolated-lean` is
  passed explicitly; layers 0/1 (`--no-lean`) never need the sandbox.

Fail-closed: if a required mount path does not exist on the host, the
sandbox refuses to build rather than falling back to a broad mount.

The sandbox does not make the toolchain trusted: `lean_dir` (lakefile,
imports) must come from a checkout the caller trusts. It contains probe input
and probe side effects, nothing else.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_MAX_PROCESSES = 2048
DEFAULT_FILE_SIZE_MB = 64
DEFAULT_OPEN_FILES = 4096
CPU_GRACE_SECONDS = 30
SMOKE_TEST_TIMEOUT = 20

# Minimal system trees mounted read-only. `/` itself is NOT mounted: a
# read-only host root would still expose every file readable by the
# invoking user, which is a confidentiality leak rather than containment.
# /lib and /lib64 are needed because ELF interpreters live there
# (/lib64/ld-linux-x86-64.so.2); on merged-usr distributions they are
# symlinks into /usr and bwrap resolves them at mount time.
_SYSTEM_MOUNTS = (
    "/usr",
    "/etc",
    "/lib",
    "/lib64",
    "/bin",
    "/sbin",
)


class SandboxUnavailable(RuntimeError):
    """No OS-level isolation is available and the caller did not opt out."""


class ProbePolicy:
    """Resolved isolation policy for one run."""

    def __init__(self, mode, note=""):
        # mode: "bubblewrap" | "none"
        self.mode = mode
        self.note = note

    @property
    def sandboxed(self):
        return self.mode == "bubblewrap"

    def as_dict(self):
        return {"mode": self.mode, "note": self.note or None}


def resolve_probe_policy(mode, allow_unisolated=False):
    """Decide whether Lean probes may run, and under which isolation.

    mode: "fixtures" (repository-controlled matrix) or "manifest"
    (maintainer-assembled, untrusted statements). Raises SandboxUnavailable
    when a manifest would run without isolation and no explicit opt-out was
    given. Layers 0/1 callers never reach this function.
    """
    if BubblewrapSandbox.available():
        return ProbePolicy("bubblewrap")
    if mode == "fixtures":
        return ProbePolicy(
            "none",
            "bubblewrap is unavailable: the repository-controlled fixture "
            "matrix runs without OS isolation (ephemeral runner, no secrets)")
    if allow_unisolated:
        return ProbePolicy(
            "none",
            "--allow-unisolated-lean was passed: untrusted manifest statements "
            "run without OS isolation on this machine")
    raise SandboxUnavailable(
        "refusing to run Lean probes on an untrusted manifest without OS "
        "isolation: install bubblewrap (Linux) or pass "
        "--allow-unisolated-lean explicitly; --no-lean keeps layers 0/1 usable")


def build_sandbox(policy, lean_dir, probe_dir, extra_ro=(), memory_mb=None):
    """Return a sandbox instance for the policy, or None when unisolated."""
    if not policy.sandboxed:
        return None
    return BubblewrapSandbox(lean_dir=lean_dir, probe_dir=probe_dir,
                             extra_ro=extra_ro, memory_mb=memory_mb)


class BubblewrapSandbox:
    """bubblewrap + POSIX rlimits + cgroup v2 memory wrapper for one probe."""

    name = "bubblewrap"
    _available = None

    def __init__(self, lean_dir, probe_dir, extra_ro=(),
                 max_processes=DEFAULT_MAX_PROCESSES,
                 file_size_mb=DEFAULT_FILE_SIZE_MB,
                 open_files=DEFAULT_OPEN_FILES,
                 memory_mb=None):
        self.bwrap = shutil.which("bwrap") or "bwrap"
        self.lean_dir = Path(lean_dir).resolve() if lean_dir else None
        self.probe_dir = Path(probe_dir).resolve()
        self.extra_ro = [Path(path).resolve() for path in extra_ro if Path(path).exists()]
        self.max_processes = int(max_processes)
        self.file_size_mb = int(file_size_mb)
        self.open_files = int(open_files)
        self.memory_mb = int(memory_mb) if memory_mb else None
        # Whether a cgroup v2 memory limit can actually be enforced on this
        # host. Probed once; never assumed.
        self._cgroup_path = None
        self._memory_status = self._probe_memory_cgroup()
        # The rlimit wrapper needs a shell that implements every ulimit we
        # rely on. dash (Ubuntu's /bin/sh) does NOT support `ulimit -u`, and
        # silently swallowing that failure would leave the process cap
        # unenforced. Prefer bash; the script below fails closed if any
        # limit cannot be applied.
        self._shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
        # PATH inside the sandbox: standard system dirs, plus the elan bin
        # directory when the toolchain is mounted. Never inherited from the
        # host (a host PATH can be longer and can point at attacker-writable
        # or credential-bearing directories).
        self._path = "/usr/bin:/bin"
        elan_home = next((p for p in self.extra_ro if p.name == ".elan"), None)
        if elan_home:
            self._path = f"{elan_home}/bin:/usr/bin:/bin"

    # -- availability ------------------------------------------------------- #

    @classmethod
    def available(cls):
        """Cached smoke test: bwrap exists and unprivileged namespaces work."""
        if cls._available is None:
            cls._available = cls._smoke_test()
        return cls._available

    @classmethod
    def _smoke_test(cls):
        exe = shutil.which("bwrap")
        true_exe = shutil.which("true")
        if not exe or not true_exe:
            return False
        argv = [exe, "--die-with-parent", "--unshare-all"]
        for path in _SYSTEM_MOUNTS:
            if Path(path).exists():
                argv += ["--ro-bind", path, path]
        argv += ["--proc", "/proc", "--dev", "/dev", "--", true_exe]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=SMOKE_TEST_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0 and sys.platform.startswith("linux"):
            print("advisory-eq: bubblewrap smoke test failed; probes will be "
                  "treated as unisolated", file=sys.stderr)
        return proc.returncode == 0

    # -- memory cgroup ------------------------------------------------------ #

    def _probe_memory_cgroup(self):
        """Set up and report whether a cgroup v2 memory limit is enforceable.

        Returns "enforced" only when a dedicated child cgroup was created and
        memory.max written successfully; "unavailable" otherwise (no cgroup
        v2, no memory controller, read-only hierarchy). Never raises.
        """
        if self.memory_mb is None:
            return "not-configured"
        if not sys.platform.startswith("linux"):
            return "unavailable"
        try:
            controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
            if "memory" not in controllers:
                return "unavailable"
            child = Path("/sys/fs/cgroup") / f"advisory-eq-probe-{os.getpid()}-{id(self)}"
            child.mkdir()
            (child / "memory.max").write_text(str(self.memory_mb * 1024 * 1024))
            self._cgroup_path = child
            return "enforced"
        except (OSError, PermissionError):
            return "unavailable"

    def _cgroup_fragment(self):
        """Shell fragment that moves the wrapper into its memory cgroup.

        Returns "" when memory limiting is not enforced, so the wrapper
        script degrades cleanly to rlimits only. When enforcement was
        reported, failing to join the cgroup is an infrastructure error
        (exit 125), never a silent downgrade.
        """
        if self._memory_status != "enforced" or self._cgroup_path is None:
            return ""
        return (f'echo $$ > {self._cgroup_path}/cgroup.procs 2>/dev/null || '
                '{ echo "advisory-eq: cannot join memory cgroup" >&2; exit 125; }; ')

    def close(self):
        """Best-effort cleanup of the per-run memory cgroup."""
        try:
            if self._cgroup_path is not None:
                self._cgroup_path.rmdir()
                self._cgroup_path = None
        except OSError:
            pass

    # -- invocation --------------------------------------------------------- #

    def command(self, argv, cwd=None, cpu_seconds=120):
        """Wrap one probe command. Returns the argv to hand to subprocess.run."""
        bwrap = [self.bwrap, "--die-with-parent", "--new-session", "--unshare-all", "--clearenv"]
        # Mount order matters: tmpfs /tmp must be established BEFORE any bind
        # below it (the probe directory often lives under /tmp), otherwise the
        # tmpfs would shadow the probe workspace.
        bwrap += ["--proc", "/proc", "--dev", "/dev",
                  "--tmpfs", "/tmp", "--dir", "/tmp/advisory-home"]
        bwrap += self._mounts()
        # Throwaway HOME/TMPDIR: lake and Lean resolve olean lookup from
        # $HOME, so an empty HOME breaks import resolution. The directory is
        # created fresh inside the namespace; no host file is visible there.
        elan_home = next((p for p in self.extra_ro if p.name == ".elan"), None)
        # Environment from the allowlist only. --clearenv drops everything and
        # these --setenv lines rebuild it; credentials, proxy settings and
        # agent sockets on the host never reach the probe.
        env = {
            "HOME": "/tmp/advisory-home",
            "TMPDIR": "/tmp/advisory-home",
            "USER": "nobody",
            "PATH": self._path,
            "LANG": "C.UTF-8",
        }
        if elan_home:
            env["ELAN_HOME"] = str(elan_home)
        for var, value in env.items():
            bwrap += ["--setenv", var, value]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            # Root would otherwise stay root inside the (new) user namespace.
            bwrap += ["--uid", "65534", "--gid", "65534"]
        if cwd:
            bwrap += ["--chdir", str(Path(cwd).resolve())]
        bwrap += ["--", *argv]
        return [self._shell, "-c", self._limit_script(cpu_seconds), self._shell, *bwrap]

    def _limit_script(self, cpu_seconds):
        # Every limit is applied explicitly and *checked*: silently swallowing
        # a failed `ulimit` (dash does not even implement `-u`) would leave a
        # cap unenforced while the report claims otherwise. Exit 125 marks
        # "sandbox could not apply its limits", which callers surface as an
        # infrastructure failure rather than a Lean verdict.
        #
        # No `ulimit -v`: Lean mmaps a large number of Mathlib oleans and a
        # virtual-address cap breaks elaboration even when physical memory is
        # plentiful. CPU time, file size, fd count, core dumps and process
        # count remain bounded. Memory is enforced through cgroup v2 when
        # writable (see _cgroup_fragment); otherwise _memory_status records
        # the reduced level honestly.
        file_blocks = self.file_size_mb * 2048  # 512-byte blocks
        limits = [
            ("CPU time", f"ulimit -t {int(cpu_seconds) + CPU_GRACE_SECONDS}"),
            ("file size", f"ulimit -f {file_blocks}"),
            ("open files", f"ulimit -n {self.open_files}"),
            ("core dumps", "ulimit -c 0"),
            ("process count", f"ulimit -u {self.max_processes}"),
        ]
        checks = [
            f'{cmd} 2>/dev/null || '
            f'{{ echo "advisory-eq: cannot enforce {label} limit" >&2; exit 125; }}'
            for label, cmd in limits
        ]
        mem = self._cgroup_fragment()
        return f"{mem}" + "; ".join(checks) + '; exec "$@"'

    def _mounts(self):
        """Minimal read-only system mounts + writable probe dir. Never `/`."""
        if self.lean_dir is not None and not self.lean_dir.is_dir():
            # Fail closed: a lean_dir that does not exist must never silently
            # degrade to a broad mount or an unmounted run.
            raise SandboxUnavailable(
                f"sandbox requires lean_dir {self.lean_dir} to exist; "
                "refusing to run without a trusted toolchain mount")
        args = []
        for path in _SYSTEM_MOUNTS:
            if Path(path).exists():
                args += ["--ro-bind", path, path]
        for path in self.extra_ro:
            args += ["--ro-bind", str(path), str(path)]
        if self.lean_dir is not None:
            args += ["--ro-bind", str(self.lean_dir), str(self.lean_dir)]
        args += ["--bind", str(self.probe_dir), str(self.probe_dir)]
        return args

    def describe(self):
        limits = {
            "cpu_seconds_plus_grace": CPU_GRACE_SECONDS,
            "file_size_mb": self.file_size_mb,
            "open_files": self.open_files,
            "max_processes": self.max_processes,
            "memory_mb": self.memory_mb,
            "memory": self._memory_status,
        }
        ro = [str(p) for p in _SYSTEM_MOUNTS if Path(p).exists()]
        ro += [str(p) for p in self.extra_ro if p]
        if self.lean_dir is not None:
            ro.append(str(self.lean_dir))
        return {
            "tool": self.name,
            "network": "unshared",
            "environment": "cleared (allowlist only)",
            "read_only": ro,
            "read_write": [str(self.probe_dir)],
            "limits": limits,
        }
