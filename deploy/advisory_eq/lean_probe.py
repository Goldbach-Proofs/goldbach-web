"""Layer 2/3: generated Lean probe files, run and classified.

Mechanics. For one pair of premises (S_i, S_j) the writer emits two files:

  pair-<key>-defeq.lean                 layer 2
    import <imports>
    set_option maxHeartbeats <hb>
    set_option maxRecDepth <rd>
    def adv_left : Prop := (S_i)        (verbatim text, see below)
    def adv_right : Prop := (S_j)
    theorem adv_defeq : adv_left <-> adv_right := Iff.rfl
    #print axioms adv_defeq

  pair-<key>-iff.lean                   layer 3
    same prelude, then
    theorem adv_iff : adv_left <-> adv_right := by
      constructor
      . intro h; first | exact h | simp_all [adv_left, adv_right]
      . intro h; first | exact h | simp_all [adv_left, adv_right]
    #print axioms adv_iff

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

Axiom audit (all three generated shapes). Every probe file ends by printing
the kernel axiom set of its one fixed theorem -- `adv_defeq` for a `-defeq.lean`
file, `adv_iff` for a `-iff.lean` / `-user-iff.lean` file -- and an exit code of
0 is only accepted when `audit_axioms` reads exactly one complete, unambiguous
message for that theorem whose axiom set is a subset of `ALLOWED_AXIOMS`
(`propext`, `Classical.choice`, `Quot.sound`), the empty set included. A missing
message, several messages, a message about a different declaration, a malformed
list or any other axiom means no certified proof was observed, so the probe is
reported as `unknown` with a specific axiom-evidence reason. Without that
rule a `defeq` row could be printed with no evidence at
all, and a manifest-supplied `import` declaring an unsound axiom (statements may
not declare one, but they may refer to one from an imported module) would make
both layers "pass" on an assumption nobody agreed to. The audit reads the raw
combined output, never the sanitized/truncated copy, so a probe cannot be judged
from a cut-off diagnostic. A user-supplied `iff_proof` is tactic code and can in
principle log a forged message; that fails closed rather than passing, because
the fixed trailing `#print axioms adv_iff` line is always there too and two
messages are ambiguous by construction.

Input contract: each side is a **closed** proposition. Probe files set
`autoImplicit false` and `relaxedAutoImplicit false`, so an unknown
identifier cannot silently become an implicitly quantified variable: it is an
elaboration error (`parse-failed`) instead of a different proposition. There
are no local hypotheses, section variables or free universe parameters to
carry over; both sides are elaborated in the same fixed environment (the
parent's import list, Mathlib by default). Statements are embedded verbatim,
never rewritten: no normalization, no skolemization, no binder lifting, so
quantifier scope, implicit arguments and hypothesis ranges stay exactly as
submitted. A statement that mentions one of the names the probe itself
declares (`GENERATED_NAMES`) is refused as `unsafe-embedding`: it would be
elaborated against the generated `def`s or against the very theorem under proof,
so the pair being compared would no longer be the pair that was submitted. The embedding rules are defense in depth, not a security boundary:
statements must be single-line, may not carry comment markers, `sorry`,
attributes or any known Lean command keyword as a token, and are wrapped in
parentheses in the generated `def`. Text that fails these checks is reported
as `unknown` with reason `unsafe-embedding` rather than executed or repaired.
Because term elaboration, macros and syntax extensions can still execute
code, untrusted manifests additionally require the OS sandbox (sandbox.py);
see sandbox.resolve_probe_policy.

A probe file whose statement lines fail to elaborate yields `parse-failed`;
that is an `unknown` subclass, not a non-equivalence verdict. A layer-2 probe
yields `not-defeq` only for the calibrated `Iff.rfl` type mismatch at the
`theorem adv_defeq` line, optionally followed by the generated `#print`
reporting that exact declaration missing. This says nothing about logical
equivalence. Any other layer-2 failure shape (empty output, an unrelated or
mislocated error, ambiguous multiple errors, unparseable or truncated text) is
`probe-failed`: a failed probe is never a mathematical conclusion. There is no
outcome anywhere in this module that reports statements as not equivalent;
`not-defeq`, `probe-failed`, `resource-limit` and the timeout/infrastructure
reasons are reasons, never levels.
"""

import hashlib
import json
import os
import re
import secrets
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

# Declarations every generated probe file introduces. A statement that mentions
# one of them is refused (`unsafe-embedding`): `def adv_right : Prop := (adv_left)`
# elaborates against the *generated* def, not against the submitted premise, so
# the probe would silently compare a different pair than the one reported.
GENERATED_NAMES = frozenset({"adv_left", "adv_right", "adv_defeq", "adv_iff"})

# Theorems whose axiom set each probe shape audits, and the only axioms a
# verified row may depend on — the three Lean kernel axioms every ordinary
# Mathlib proof uses. `sorryAx` is caught by the sorry detector below; anything
# else (including an unsound axiom brought in by a manifest `import`) is not a
# kernel-checked equivalence and the probe degrades to `unknown`.
DEFEQ_THEOREM = "adv_defeq"
IFF_THEOREM = "adv_iff"
ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})

# Lean 4.36 `#print axioms` wording (src/Lean/Elab/Print.lean, printAxiomsOf):
#   '<name>' does not depend on any axioms
#   '<name>' depends on axioms: [propext, Classical.choice, Quot.sound]
# One complete message for one declaration is the only acceptable evidence.
# A missing message, more than one, a message naming another declaration, or a
# list that is truncated or not of this shape fails the audit — the probe never
# passes on text that merely looks like an axiom set.
_AXIOM_REPORT = re.compile(
    r"'(?P<const>[A-Za-z_][A-Za-z0-9_.']*)'"
    r"(?: does not depend on any axioms"
    r"| depends on axioms:\s*\[(?P<axioms>[^\]\[\n]*)\])"
)
_AXIOM_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.']*")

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

# Lean 4.36: one metavariable on both sides, and exactly the generated goal.
_DEFEQ_MISMATCH = re.compile(
    r"error(?:\([^)]*\))?:\s*Type mismatch\s*\n"
    r"\s*Iff\.rfl\s*\nhas type\s*\n"
    r"\s*\?m\.(\d+) ↔ \?m\.\1\s*\nbut is expected to have type\s*\n"
    r"\s*adv_left ↔ adv_right\s*(?:\n|\Z)"
)


def _has_defeq_evidence(output, probe_line):
    """Require the calibrated mismatch, allowing only its own print fallout.

    When Lean omits the failed declaration, the generated `#print axioms`
    two lines below can itself report that exact name as unknown. Match the
    same file, position and declaration; no other second error is explained.
    """
    errors = list(_DIAG_LOC.finditer(output))
    if not errors or len(errors) > 2 or int(errors[0][1]) != probe_line:
        return False
    error = errors[0]
    mismatch = _DEFEQ_MISMATCH.match(output, error.end() - len("error"))
    if not mismatch:
        return False
    if len(errors) == 2:
        filename = error[0].rsplit(":", 3)[0]
        companion = (re.escape(filename) + f":{probe_line + 2}:14: "
                     r"error(?:\(lean\.unknown(?:Constant|Identifier)\))?: "
                     r"[Uu]nknown (?:constant|identifier) (?:'adv_defeq'|`adv_defeq`)\s*")
        if not re.fullmatch(companion, output[mismatch.end():]):
            return False
        rest = output[:error.start()]
    else:
        rest = output[:error.start()] + "\n" + output[mismatch.end():]
    return all(not line.strip() or re.fullmatch(
        r"(?:.*?:\d+:\d+: warning: .+|(?:.*?:\d+:\d+: info: )?"
        r"'adv_defeq' depends on axioms: \[[^\]]*\])", line)
        for line in rest.splitlines())


def sanitize_output(output, max_chars=MAX_OUTPUT_CHARS):
    """Bound and scrub a probe's captured output before it reaches a report.

    Two jobs:

    * **Bound**: output is capped at `max_chars` and marked with a truncation
      note, so a probe cannot grow the report arbitrarily.
    * **Scrub**: host-side absolute paths that could reveal the invoking
      user's layout are redacted (they carry no diagnostic value for a reader
      and would leak the host environment). Path traversal sequences are
      flattened as well.

    Each distinct path keeps its own identity: the first path seen becomes
    ``/<path>``, the next new one ``/<path_2>``, then ``/<path_3>`` and so on,
    and one path always maps to the same placeholder within a call. Collapsing
    every path onto ``/<path>`` would merge two different files into one token,
    which is exactly what the defeq evidence gate must not lose — it compares
    diagnostic locations to tell the generated `#print axioms adv_defeq`
    fallout (same file) from an unrelated second error in another file. The
    placeholders carry no path segment of their own, so nothing is revealed
    that the single-placeholder form hid.

    This is defense in depth: the sandbox already keeps host files
    unreadable, so a probe cannot emit a host secret in the first place.
    The scrub is a best-effort prefix redaction, not a guarantee: it matches
    exactly three consecutive ``[A-Za-z0-9_.-]`` segments, so a longer path
    keeps its tail (``/<path>/probes/pair-x.lean``) and segments with spaces
    or non-ASCII characters do not match at all. It hides the common shape of
    a host layout in a diagnostic line; it does not make an unsandboxed
    probe's output safe to publish.
    """
    if not output:
        return ""
    scrubbed = re.sub(r"(?:\.{2,}[/\\])+", "/", output)
    placeholders = {}

    def _placeholder(match):
        raw = match.group(0)
        if raw not in placeholders:
            index = len(placeholders) + 1
            placeholders[raw] = "/<path>" if index == 1 else f"/<path_{index}>"
        return placeholders[raw]

    scrubbed = re.sub(r"(?:[/\\][A-Za-z0-9_.-]+){3}", _placeholder, scrubbed)
    if len(scrubbed) > max_chars:
        scrubbed = scrubbed[:max_chars] + f"\n... [truncated: {len(output)} chars total]"
    return scrubbed


class UnsafeEmbedding(ValueError):
    """The statement text cannot be embedded verbatim in a probe file."""


def _canonical_imports(imports):
    """The effective import list: empty means Mathlib (see _prelude)."""
    return list(imports) or ["Mathlib"]


def pair_key(stmt_i, stmt_j, imports=(), max_heartbeats=None, max_rec_depth=None,
             iff_proof=None):
    """Stable content-derived stem for a probe; the file-name base.

    Everything that changes the generated Lean file or its environment is part
    of the digest: probe version, the ordered import list (empty == Mathlib),
    both effective budgets, both verbatim statements and any user-supplied iff
    proof. Two statement texts alone no longer identify a file: the same pair
    probed under different imports or budgets is a different Lean file and must
    never share an artifact. The probe kind is *not* hashed in; it is appended
    as the file-name suffix by `write_probe_file`, so `...-defeq` and `...-iff`
    share one digest and only the suffix distinguishes them.
    """
    blob = json.dumps([
        PROBE_VERSION, _canonical_imports(imports),
        {"max_heartbeats": max_heartbeats or DEFAULT_MAX_HEARTBEATS,
         "max_rec_depth": max_rec_depth or DEFAULT_MAX_REC_DEPTH},
        stmt_i, stmt_j, iff_proof,
    ], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "pair-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def write_probe_file(directory, key, kind, text):
    """Create one exclusive, replayable probe file and return its path.

    The name is ``<key>-<kind>.lean`` (so it always ends in the kind suffix a
    reader keys on, e.g. ``-defeq.lean``). Every caller reserves its own
    physical file: ``O_CREAT|O_EXCL`` is atomic across threads and processes, a
    pre-existing file or an out-of-directory symlink is never written through,
    and on collision a fresh random token is inserted *before* the kind suffix
    (``<key>-<token>-<kind>.lean``) so the ending is preserved. The first writer
    keeps the plain default name.
    """
    directory = Path(directory).resolve()
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))

    def create(name):
        path = directory / name
        try:
            # Never treat a name that resolves outside the probe dir (an
            # escaping symlink) as a validated destination.
            if path.resolve(strict=False).parent != directory:
                return None
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            return None
        except OSError as exc:
            raise UnsafeEmbedding(f"cannot create probe file {name!r}: {exc}") from exc
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    path = create(f"{key}-{kind}.lean")
    if path is not None:
        return path
    for _ in range(100):
        path = create(f"{key}-{secrets.token_hex(4)}-{kind}.lean")
        if path is not None:
            return path
    raise UnsafeEmbedding("too many probe file collisions for the same key")


def theorem_for_probe(path):
    """The fixed theorem whose axiom set one probe file audits.

    The generated file name records the shape it was written with:
    `pair-<key>-defeq.lean` proves `adv_defeq`, `pair-<key>-iff.lean` and
    `pair-<key>-user-iff.lean` prove `adv_iff`. Anything else is audited as the
    `adv_iff` shape — `run_probe` is only ever handed files this module wrote,
    and the legacy placeholder paths in the unit suite name no theorem, so the
    audit still has to read an `adv_iff` report to accept them. Either way the
    rule is fail-closed: no readable report about the audited theorem means no
    verified proof.
    """
    if Path(path).name.endswith("-defeq.lean"):
        return DEFEQ_THEOREM
    return IFF_THEOREM


def audit_axioms(output, theorem):
    """Read the `#print axioms <theorem>` evidence out of a probe's output.

    Returns `(axioms, None)` when the output carries exactly one complete
    message about `theorem` and its set fits `ALLOWED_AXIOMS` (the empty set
    included), and `(None, reason)` otherwise. `reason` is a stable code:

    * ``axiom-report-missing`` — no message about `theorem` (the `#print axioms`
      line never ran, or it named another declaration: only an exact name match
      counts, because a message about `Foo.adv_iff` says nothing about the
      theorem that was just proved);
    * ``axiom-report-ambiguous`` — more than one message about `theorem`, which
      is how a user-supplied tactic log that fabricates the message shows up;
    * ``axiom-list-malformed`` — a matched message whose list is truncated or is
      not a comma-separated list of plain names;
    * ``unexpected-axiom`` — a named axiom outside the whitelist.

    The audit runs on the raw combined output, never on the sanitized and
    truncated copy, so no verdict is ever read out of cut-off text. Every reason
    is a refusal: an exit code of 0 alone is not evidence of a kernel-checked
    proof.
    """
    if re.search(r"(?:^|:\s*)error(?:\([^)]*\))?:|uncaught exception|^PANIC", output, re.MULTILINE):
        return None, "tool-failed"
    records = [line.strip() for line in output.splitlines()
               if "depends on axioms" in line or "does not depend on any axioms" in line]
    if not records:
        return None, "axiom-report-missing"
    if len(records) != 1:
        return None, "axiom-report-ambiguous"
    record = re.sub(r"^.*?:\d+:\d+: info: ", "", records[0])
    if record.endswith(" depends on axioms"):
        return None, "axiom-report-missing"
    match = _AXIOM_REPORT.fullmatch(record)
    if not match:
        return None, "axiom-list-malformed"
    if match.group("const") != theorem:
        return None, "axiom-report-missing"
    inner = match.group("axioms")
    if inner is None:  # "does not depend on any axioms"
        return [], None
    names = [item.strip() for item in inner.split(",")]
    if names == [""]:
        return [], None
    for name in names:
        if not _AXIOM_NAME_RE.fullmatch(name):
            return None, "axiom-list-malformed"
    if len(names) != len(set(names)):
        return None, "axiom-list-malformed"
    if not set(names) <= ALLOWED_AXIOMS:
        return None, "unexpected-axiom"
    return names, None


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
        if token in GENERATED_NAMES:
            # Isolation: the name belongs to the probe's own declarations, so
            # the embedded premise would be elaborated against them instead of
            # being the proposition the report says was compared.
            raise UnsafeEmbedding(f"refers to the generated declaration {token!r}")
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
    # The `#print axioms` line is what turns "lean exited 0" into evidence: it
    # names the theorem the report claims was kernel-checked, so a passing
    # exit code with no readable axiom set for adv_defeq cannot be `defeq`.
    lines += [
        "",
        "theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl",
        "",
        f"#print axioms {DEFEQ_THEOREM}",
    ]
    probe_line = physical + 2  # the `theorem adv_defeq ...` line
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
        f"#print axioms {IFF_THEOREM}",
    ]
    probe_line = physical + 2  # the `theorem adv_iff ...` line
    return "\n".join(lines) + "\n", spans, probe_line


def write_probes(directory, imports, statement_i, statement_j,
                 max_heartbeats=DEFAULT_MAX_HEARTBEATS,
                 max_rec_depth=DEFAULT_MAX_REC_DEPTH):
    """Write both probe files for a pair. Returns a dict of file info.

    Each call creates fresh, exclusively-owned files whose names end in
    `-defeq.lean` / `-iff.lean` (a collision inserts a random token before the
    kind suffix), so concurrent same-key writers cannot clobber each other's
    artifacts. `out["key"]` is the shared content-derived stem and
    `out[side]["path"]` is the exclusive physical file.
    """
    check_embeddable(statement_i)
    check_embeddable(statement_j)
    key = pair_key(statement_i, statement_j, imports,
                   max_heartbeats, max_rec_depth)
    out = {"key": key, "imports": _canonical_imports(imports)}
    for side, builder in (("defeq", _defeq_probe), ("iff", _iff_probe)):
        text, spans, probe_line = builder(
            imports, statement_i, statement_j, max_heartbeats, max_rec_depth)
        path = write_probe_file(directory, key, side, text)
        out[side] = {"path": path, "statement_spans": spans, "probe_line": probe_line,
                     "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    return out


def classify_output(output, spans, probe_line, kind="iff"):
    """Map lean diagnostics onto a reason for a failed probe.

    Returns one of:

    * ``resource-limit`` — maxHeartbeats/maxRecDepth budget exhausted;
    * ``parse-failed`` — an error at or before the statement lines (bad
      premise text, unknown identifier, missing import, type error while
      elaborating the proposition);
    * ``not-defeq`` — only for a layer-2 probe, and only on positive
      evidence: the sole post-statement error sits on ``probe_line`` and its
      body is the calibrated Lean 4.36 ``Iff.rfl`` type-mismatch shape with
      expected type ``adv_left ↔ adv_right`` (see _DEFEQ_MISMATCH). That is
      the exact observation "both statements elaborated, ``Iff.rfl`` failed",
      i.e. the elaborated propositions are not definitionally equal. This is
      still **not** a non-equivalence verdict;
    * ``probe-failed`` — every other failure shape: for layer 3, errors in
      the theorem/tactic part (the bounded searcher found nothing); for
      layer 2, anything short of the calibrated evidence — empty output, an
      unrelated or mislocated error, several post-statement errors,
      unparseable or truncated text, a tool exception. A failed probe says
      nothing about the pair, so the conservative reason is used;
    * ``timeout`` — deterministic timeout message (the subprocess timeout is
      classified by the caller from the process outcome).

    ``probe_line`` designates the ``theorem adv_defeq``/``theorem adv_iff``
    line in the generated file. For layer 3 it stays compatibility-only (the
    searcher's own error lines are not pinned to it); for layer 2 it is part
    of the not-defeq evidence, so a call site that passes the wrong line
    loses the observation rather than inventing one.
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
    if kind == "defeq":
        # Absence of a statement-line error is *not* defeq evidence; require
        # the exact calibrated mismatch on the probe line, else the probe
        # simply failed. (An accompanying `#print axioms adv_defeq` line —
        # e.g. one naming sorryAx — is info/warning text and changes nothing.)
        return "not-defeq" if _has_defeq_evidence(output, probe_line) else "probe-failed"
    return "probe-failed"


# Historical name kept as an alias so callers reading the API surface stay honest
# about what is inspected (stdout+stderr combined, see run_probe).
classify_stderr = classify_output


def run_probe(lean_cmd, probe_path, timeout_seconds, cwd=None, sandbox=None):
    """Run one probe file. Returns a result dict; never raises on lean failure.

    `sandbox` is a sandbox.BubblewrapSandbox (or None). It wraps the command
    with namespaces and rlimits; the result records which mode was used.
    Captured output is bounded and scrubbed (sanitize_output) before it can
    reach a report.

    A zero exit code is not yet a verdict: the probe's axiom set is audited
    first (audit_axioms, on the raw output), and the audited theorem is derived
    from the probe file name (theorem_for_probe). An `ok` result therefore
    always carries the `theorem` and `axioms` that were actually checked.
    """
    started = time.monotonic()
    theorem = theorem_for_probe(probe_path)
    sandbox_mode = sandbox.name if sandbox is not None else "none"
    argv = [*lean_cmd, str(probe_path)]
    if sandbox is not None:
        try:
            # Real probes share no writable artifact directory. Generic commands
            # used by the sandbox's own integration tests have no Lean input.
            wrap = sandbox.probe_command if str(probe_path).endswith(".lean") else sandbox.command
            argv = wrap(argv, cwd=cwd, cpu_seconds=timeout_seconds)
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
        # `#print axioms <theorem>` makes the compiled proof's axiom set
        # observable. `sorryAx` there means the goal was closed by
        # sorry/admit even when Lean's syntax-based linter stayed silent.
        if "sorryAx" in output or SORRY_WARNING.search(output):
            return {"outcome": "sorry", "reason": "sorry-detected", "exit_code": 0,
                    "theorem": theorem, "axioms": None,
                    "output": sanitize_output(output), "sandbox": sandbox_mode,
                    "duration_s": duration}
        # The exit code only says lean did not report an error. What was proved
        # is read off the axiom report for this file's fixed theorem: without
        # exactly one clear, whitelisted report there is no certified proof, so
        # the probe fails closed and the pair stays `unknown`.
        axioms, audit_reason = audit_axioms(output, theorem)
        if audit_reason is not None:
            return {"outcome": "failed", "reason": audit_reason, "exit_code": 0,
                    "theorem": theorem, "axioms": None,
                    "output": sanitize_output(output), "sandbox": sandbox_mode,
                    "duration_s": duration}
        return {"outcome": "ok", "reason": None, "exit_code": 0,
                "theorem": theorem, "axioms": axioms,
                "output": sanitize_output(output), "sandbox": sandbox_mode,
                "duration_s": duration}
    if code < 0:  # killed by signal (external timeout/kill)
        return {"outcome": "timeout", "reason": "signal-kill", "exit_code": code,
                "theorem": theorem, "axioms": None,
                "output": sanitize_output(output), "sandbox": sandbox_mode,
                "duration_s": duration}
    # Only Lean's diagnostic exit can be classified from a complete transcript.
    # A launcher error or a hidden second diagnostic cannot supply evidence.
    diagnostic = sanitize_output(output)
    result = {"outcome": "failed", "exit_code": code, "theorem": theorem, "axioms": None,
              "output": diagnostic, "sandbox": sandbox_mode, "duration_s": duration}
    if code == 1 and any(marker in output for marker in RESOURCE_MARKERS):
        result["reason"] = "resource-limit"
    elif code == 1 and "deterministic timeout" in output:
        result["reason"] = "timeout"
    elif code != 1 or "[truncated:" in diagnostic or not _DIAG_LOC.search(output):
        result["reason"] = "tool-failed"
    return result
