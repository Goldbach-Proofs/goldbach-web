"""Layer 2/3: generated Lean probe files, run and classified.

Mechanics. For one pair of premises (S_i, S_j) the writer emits two files:

  pair-<key>-defeq.lean                 layer 2
    import <imports>
    set_option maxHeartbeats <hb>
    set_option maxRecDepth <rd>
    def adv_left : Prop := (S_i)        (verbatim text, see below)
    def adv_right : Prop := (S_j)
    theorem adv_defeq : adv_left <-> adv_right := Iff.rfl

  pair-<key>-iff.lean                   layer 3
    same prelude, then
    theorem adv_iff : adv_left <-> adv_right := by
      constructor
      . intro h; first | exact h | simp_all [adv_left, adv_right]
      . intro h; first | exact h | simp_all [adv_left, adv_right]

`Iff.rfl` elaborates exactly when the two elaborated expressions are
definitionally equal (Lean.Meta.isDefEq semantics: same environment, same
context, both statements elaborated as standalone Props), and because the
resulting term is then kernel-checked it is a certified defeq witness, not
merely a meta answer. The layer 3 script is the whole bounded searcher: any
proof it finds is compiled to a term and kernel-checked by `lean` itself, and
the file ends with `#print axioms adv_iff`, so a proof whose compiled axiom
set contains `sorryAx` (e.g. via `admit`) is rejected as `sorry-detected`.
The axiom set, not the warning wording, is the authoritative check (Lean
4.36 formats the `admit` warning with backticks). `iff-proved` therefore
always carries a replayable artifact and a sorry-free axiom set.

Input contract: each side is a **closed** proposition. Probe files set
`autoImplicit false` and `relaxedAutoImplicit false`, so an unknown
identifier cannot silently become an implicitly quantified variable: it is an
elaboration error (`parse-failed`) instead of a different proposition. There
are no local hypotheses, section variables or free universe parameters to
carry over; both sides are elaborated in the same fixed environment (the
parent's import list, Mathlib by default). Statements are embedded verbatim,
never rewritten: no normalization, no skolemization, no binder lifting, so
quantifier scope, implicit arguments and hypothesis ranges stay exactly as
submitted. The embedding rules are defense in depth, not a security boundary:
statements must be single-line, may not carry comment markers, `sorry`,
attributes or any known Lean command keyword as a token, and are wrapped in
parentheses in the generated `def`. Text that fails these checks is reported
as `unknown` with reason `unsafe-embedding` rather than executed or repaired.
Because term elaboration, macros and syntax extensions can still execute
code, untrusted manifests additionally require the OS sandbox (sandbox.py);
see sandbox.resolve_probe_policy.

A probe file whose statement lines fail to elaborate yields `parse-failed`;
that is an `unknown` subclass, not a non-equivalence verdict. A layer-2 probe
whose *statements* elaborate but whose `Iff.rfl` check fails yields
`not-defeq`: the premises are not definitionally equal, which says nothing
about logical equivalence. There is no outcome anywhere in this module that
reports statements as not equivalent; `not-defeq`, `probe-failed`,
`resource-limit` and the timeout/infrastructure reasons are reasons, never
levels.
"""

import hashlib
import re
import subprocess
import time
from pathlib import Path

from . import PROBE_VERSION

DEFAULT_MAX_HEARTBEATS = 400000
DEFAULT_MAX_REC_DEPTH = 512

# Text that must never reach a probe file. `--`/`/-` start comments (they
# would silently drop the rest of a line/block), `sorry` would let a probe
# pass without a proof, and the rest are known code-execution / unsafe
# attribute surfaces. Statements carrying any of these stay `unknown`.
# This list is advisory: it is kept for stable diagnostics, but the real
# input checks are the token scan below and the OS sandbox.
BANNED_SUBSTRINGS = (
    "--", "/-", "sorry", "native_decide", "implemented_by",
    "unsafe", "run_cmd", "run_tac", "run_elab", "run_meta",
    "macro_rules", "#eval", "#check", "@[",
)

# Lean command keywords. A proposition cannot legally contain any of these as
# a bare token, so rejecting them costs no true positives while stopping
# same-line command injection (`True run_elab do ...`) that the comment and
# newline checks cannot see. Imported modules may still add new command
# syntax; the sandbox remains the boundary for that case.
BANNED_TOKENS = frozenset({
    "attribute", "axiom", "builtin_initialize", "class", "command_elab",
    "constant", "constants", "declare_syntax_cat", "def", "delab",
    "delab_to", "deriving", "elab", "elab_rules", "end", "example", "export",
    "extends", "import", "inductive", "infix", "infixl", "infixr",
    "initialize", "instance", "lemma", "local", "macro", "macro_rules",
    "mutual", "namespace", "noncomputable", "notation", "open", "partial",
    "postfix", "prefix", "private", "protected", "run_cmd", "run_elab",
    "run_meta", "run_tac", "scoped", "section", "set_option", "structure",
    "syntax", "term_elab", "theorem", "universe", "variable", "variables",
    "where",
})

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_']*|#[A-Za-z_][A-Za-z0-9_]*")

# Lean prints diagnostics as `<file>:<line>:<col>: severity: ...` on stdout
# (stderr stays empty on the platforms we target). The file may be an absolute
# Windows path, so the match must tolerate `D:` before the location. Only
# `error` diagnostics count for classification: a warning on a statement line
# (e.g. `declaration uses 'sorry'`) must not turn a post-statement failure
# into `parse-failed`.
_DIAG_LOC = re.compile(r"^.*?:(\d+):\d+: error", re.MULTILINE)

# Output cap for one probe result. Lean diagnostics are bounded by this; a
# huge output is truncated with a marker so a probe cannot make the report
# unbounded.
MAX_OUTPUT_CHARS = 4000

# Lean messages for budget exhaustion. They are checked before line-based
# classification: a heartbeat/recursion stop is a resource verdict, not a
# parse failure, and never an equivalence conclusion.
RESOURCE_MARKERS = (
    "maximum heartbeats",
    "maximum recursion depth",
)

# Exit code used by the sandbox wrapper when it cannot apply a limit. It is
# an infrastructure failure, not a Lean verdict.
SANDBOX_FAILURE_CODE = 125

# Lean 4.36 prints `declaration uses `sorry`` with backticks; older releases
# used ASCII quotes. The axiom-set check below is the authoritative detector
# (it also catches `admit`), this regex keeps the historical warning path.
SORRY_WARNING = re.compile(r"declaration uses [`']sorry[`']")


def sanitize_output(output, max_chars=MAX_OUTPUT_CHARS):
    """Bound and scrub a probe's captured output before it reaches a report.

    Two jobs:

    * **Bound**: output is capped at `max_chars` and marked with a truncation
      note, so a probe cannot grow the report arbitrarily.
    * **Scrub**: host-side absolute paths that could reveal the invoking
      user's layout are redacted (they carry no diagnostic value for a reader
      and would leak the host environment). Path traversal sequences are
      flattened as well.

    This is defense in depth: the sandbox already keeps host files
    unreadable, so a probe cannot emit a host secret in the first place.
    Sanitizing here guarantees that even a misconfigured or unsandboxed run
    cannot quietly copy host paths into the report.
    """
    if not output:
        return ""
    scrubbed = re.sub(r"(?:\.{2,}[/\\])+", "/", output)
    scrubbed = re.sub(r"(?:[/\\][A-Za-z0-9_.-]+){3}", "/<path>", scrubbed)
    if len(scrubbed) > max_chars:
        scrubbed = scrubbed[:max_chars] + f"\n... [truncated: {len(output)} chars total]"
    return scrubbed


class UnsafeEmbedding(ValueError):
    """The statement text cannot be embedded verbatim in a probe file."""


def pair_key(stmt_i, stmt_j):
    """Stable, content-derived key for a pair; safe as a file-name stem."""
    digest = hashlib.sha256(
        (stmt_i + "\x00" + stmt_j).encode("utf-8")
    ).hexdigest()[:20]
    return f"pair-{digest}"


def check_embeddable(statement):
    """Refuse text that could change the probe file's command structure.

    Defense in depth only: the OS sandbox (sandbox.py) is what contains
    elaboration-time code execution. The checks here keep the generated file
    a single `def` per statement and give stable `unsafe-embedding` reasons.
    """
    if not statement.strip():
        raise UnsafeEmbedding("blank")
    if "\n" in statement or "\r" in statement:
        raise UnsafeEmbedding("contains a newline (multi-line statements are not supported)")
    if any(ord(char) < 0x20 and char != "\t" for char in statement):
        raise UnsafeEmbedding("contains a control character")
    for banned in BANNED_SUBSTRINGS:
        if banned in statement:
            raise UnsafeEmbedding(f"contains {banned!r}")
    for token in _TOKEN_RE.findall(statement):
        if token.startswith("#"):
            raise UnsafeEmbedding(f"contains the command token {token!r}")
        if token in BANNED_TOKENS:
            raise UnsafeEmbedding(f"contains the command keyword {token!r}")
    return statement


def check_proof_embeddable(proof):
    """Checks for a user-supplied iff proof (a tactic script, not a term).

    Proof scripts are deliberately code (that is what a proof is) and are
    multi-line; they are allowed only because manifest probes require the OS
    sandbox. Comment markers are refused so a proof cannot hide the rest of
    the generated file, `sorry` because the syntax linter would not see it
    through macros, and the native evaluation oracles because they are not
    plain kernel proofs (the production guard bans them too). `admit` is
    deliberately not banned here: it does emit a sorry warning, but the
    wording/quoting of that warning has changed between Lean releases, so the
    generated file also runs `#print axioms adv_iff` and any proof depending
    on `sorryAx` is rejected as sorry-detected regardless of the message.
    """
    if not proof.strip():
        raise UnsafeEmbedding("blank")
    for banned in ("--", "/-", "sorry", "native_decide", "bv_decide"):
        if banned in proof:
            raise UnsafeEmbedding(f"contains {banned!r}")
    return proof


def _prelude(imports, max_heartbeats, max_rec_depth, tag):
    """Returns (lines, physical_line_count). Statements are single-line, so
    list length and physical line count always agree."""
    lines = [f"-- advisory-eq {PROBE_VERSION} {tag} (generated; do not edit)"]
    lines += [f"import {module}" for module in imports] or ["import Mathlib"]
    lines += [
        f"set_option maxHeartbeats {max_heartbeats}",
        f"set_option maxRecDepth {max_rec_depth}",
        # Closed-proposition contract: an unknown identifier must be an
        # elaboration error, never an implicitly quantified variable. Without
        # these two options a typo or a free variable can silently change the
        # proposition that is compared.
        "set_option autoImplicit false",
        "set_option relaxedAutoImplicit false",
        "",
    ]
    return lines, len(lines)


def _statement_blocks(lines, physical, statement_i, statement_j):
    """Append the two verbatim premise defs. Returns (spans, physical).

    The parentheses are part of the embedding rule: the statement must be one
    complete term, and a stray `:=`/command keyword cannot retarget the def.
    """
    spans = []
    for name, text in (("adv_left", statement_i), ("adv_right", statement_j)):
        start = physical + 1
        lines.append(f"def {name} : Prop := ({text})")
        physical += 1
        spans.append((start, physical))
    return spans, physical


def _defeq_probe(imports, statement_i, statement_j, max_heartbeats, max_rec_depth):
    lines, physical = _prelude(imports, max_heartbeats, max_rec_depth, "layer-2 defeq probe")
    spans, physical = _statement_blocks(lines, physical, statement_i, statement_j)
    lines += ["", "theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl"]
    probe_line = physical + 2
    return "\n".join(lines) + "\n", spans, probe_line


def _iff_probe(imports, statement_i, statement_j, max_heartbeats, max_rec_depth):
    lines, physical = _prelude(imports, max_heartbeats, max_rec_depth, "layer-3 iff probe")
    spans, physical = _statement_blocks(lines, physical, statement_i, statement_j)
    lines += [
        "",
        "theorem adv_iff : adv_left ↔ adv_right := by",
        "  constructor",
        "  · intro h",
        "    first",
        "    | exact h",
        "    | simp_all [adv_left, adv_right]",
        "  · intro h",
        "    first",
        "    | exact h",
        "    | simp_all [adv_left, adv_right]",
        "",
        "#print axioms adv_iff",
    ]
    probe_line = physical + 2  # the `theorem adv_iff ...` line
    return "\n".join(lines) + "\n", spans, probe_line


def write_probes(directory, imports, statement_i, statement_j,
                 max_heartbeats=DEFAULT_MAX_HEARTBEATS,
                 max_rec_depth=DEFAULT_MAX_REC_DEPTH):
    """Write both probe files for a pair. Returns a dict of file info."""
    check_embeddable(statement_i)
    check_embeddable(statement_j)
    key = pair_key(statement_i, statement_j)
    directory = Path(directory).resolve()
    out = {"key": key, "imports": list(imports) or ["Mathlib"]}
    for side, builder in (("defeq", _defeq_probe), ("iff", _iff_probe)):
        text, spans, probe_line = builder(
            imports, statement_i, statement_j, max_heartbeats, max_rec_depth)
        path = directory / f"{key}-{side}.lean"
        # Defense in depth: generated names are fixed hex, but never write
        # through a path that resolves outside the designated probe dir.
        if path.resolve().parent != directory:
            raise UnsafeEmbedding("generated probe path escapes the probe directory")
        path.write_text(text, encoding="utf-8", newline="\n")
        out[side] = {"path": path, "statement_spans": spans, "probe_line": probe_line}
    return out


def classify_output(output, spans, probe_line, kind="iff"):
    """Map lean diagnostics onto a reason for a failed probe.

    Returns one of:

    * ``resource-limit`` — maxHeartbeats/maxRecDepth budget exhausted;
    * ``parse-failed`` — an error at or before the statement lines (bad
      premise text, unknown identifier, missing import, type error while
      elaborating the proposition);
    * ``not-defeq`` — only for a layer-2 probe: both statements elaborated but
      ``Iff.rfl`` failed, i.e. the elaborated propositions are not
      definitionally equal. This is **not** a non-equivalence verdict;
    * ``probe-failed`` — for a layer-3 probe, errors only in the theorem/tactic
      part (the bounded searcher found nothing);
    * ``timeout`` — deterministic timeout message (the subprocess timeout is
      classified by the caller from the process outcome).

    ``probe_line`` is accepted for call-site compatibility; classification is
    based on the statement spans and the error text.
    """
    for marker in RESOURCE_MARKERS:
        if marker in output:
            return "resource-limit"
    if "deterministic timeout" in output:
        return "timeout"
    error_lines = {int(m.group(1)) for m in _DIAG_LOC.finditer(output)}
    last_statement_line = max(end for _, end in spans)
    if any(n <= last_statement_line for n in error_lines):
        return "parse-failed"
    return "not-defeq" if kind == "defeq" else "probe-failed"


# Historical name kept as an alias so callers reading the API surface stay honest
# about what is inspected (stdout+stderr combined, see run_probe).
classify_stderr = classify_output


def run_probe(lean_cmd, probe_path, timeout_seconds, cwd=None, sandbox=None):
    """Run one probe file. Returns a result dict; never raises on lean failure.

    `sandbox` is a sandbox.BubblewrapSandbox (or None). It wraps the command
    with namespaces and rlimits; the result records which mode was used.
    Captured output is bounded and scrubbed (sanitize_output) before it can
    reach a report.
    """
    started = time.monotonic()
    sandbox_mode = sandbox.name if sandbox is not None else "none"
    argv = [*lean_cmd, str(probe_path)]
    if sandbox is not None:
        try:
            argv = sandbox.command(argv, cwd=cwd, cpu_seconds=timeout_seconds)
        except (OSError, RuntimeError) as exc:
            # sandbox.SandboxUnavailable is a RuntimeError: a missing mount or
            # an unusable toolchain is an infrastructure failure, never a
            # Lean verdict.
            return {"outcome": "failed", "reason": "sandbox-failed",
                    "exit_code": None,
                    "output": sanitize_output(f"{exc.__class__.__name__}: {exc}"),
                    "sandbox": sandbox_mode,
                    "duration_s": round(time.monotonic() - started, 2)}
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout_seconds, check=False,
        )
        code = proc.returncode
        # Lean writes diagnostics on stdout and keeps stderr for its own noise;
        # classification looks at both.
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or b"") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        partial_text = partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial
        return {"outcome": "timeout", "reason": "subprocess-timeout",
                "exit_code": None, "output": sanitize_output(partial_text),
                "sandbox": sandbox_mode,
                "duration_s": round(time.monotonic() - started, 2)}
    except OSError as exc:
        # The probe command itself could not be started (missing lean/lake,
        # missing shell). Report it as infrastructure, never as a verdict.
        return {"outcome": "failed", "reason": "tool-unavailable",
                "exit_code": None,
                "output": sanitize_output(f"{exc.__class__.__name__}: {exc}"),
                "sandbox": sandbox_mode,
                "duration_s": round(time.monotonic() - started, 2)}
    duration = round(time.monotonic() - started, 2)
    if code == SANDBOX_FAILURE_CODE and sandbox is not None \
            and "advisory-eq:" in output:
        # The rlimit/cgroup wrapper failed closed: no Lean verdict exists.
        return {"outcome": "failed", "reason": "sandbox-failed", "exit_code": code,
                "output": sanitize_output(output), "sandbox": sandbox_mode,
                "duration_s": duration}
    if code == 0:
        # `#print axioms adv_iff` makes the compiled proof's axiom set
        # observable. `sorryAx` there means the goal was closed by
        # sorry/admit even when Lean's syntax-based linter stayed silent.
        if "sorryAx" in output or SORRY_WARNING.search(output):
            return {"outcome": "sorry", "reason": "sorry-detected", "exit_code": 0,
                    "output": sanitize_output(output), "sandbox": sandbox_mode,
                    "duration_s": duration}
        return {"outcome": "ok", "reason": None, "exit_code": 0,
                "output": sanitize_output(output), "sandbox": sandbox_mode,
                "duration_s": duration}
    if code < 0:  # killed by signal (external timeout/kill)
        return {"outcome": "timeout", "reason": "signal-kill", "exit_code": code,
                "output": sanitize_output(output), "sandbox": sandbox_mode,
                "duration_s": duration}
    return {"outcome": "failed", "exit_code": code, "output": sanitize_output(output),
            "sandbox": sandbox_mode, "duration_s": duration}
