"""Unified validation policy and static Lean guardrails shared by server, CLI, and workers.

Single source of truth served via GET /api/v1/policy so clients never drift from server rules.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from enum import Enum
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from .libraries import MODULES, PACKS
from .lean_source import (
    Cursor,
    LeanSource,
    SourceFacts,
    has_theorem,
    iter_options,
    line_spans,
    parse_import_line,
    strip_allowed_attributes,
    strip_allowed_options,
    strip_comments,
    tactic_bomb_line,
    temporary_text,
)

POLICY_VERSION = "v3.2"
LEAN_TOOLCHAIN = "leanprover/lean4:v4.36.0"

MAX_FILE_BYTES = 128 * 1024            # 128 KiB per Lean file (split larger proofs into structured bundles)
MAX_BUNDLE_BYTES = 16 * 1024 * 1024    # 16 MiB total for folder/archive submissions
MAX_BUNDLE_FILES = 128                 # Up to 128 .lean files per submission
MAX_DECOMPRESSED_BYTES = 18 * 1024 * 1024
EXTENDED_DECOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_BUNDLE_ARCHIVE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_BUNDLE_ARCHIVE_BYTES = 24 * 1024 * 1024
LARGE_BUNDLE_BYTES = 2 * 1024 * 1024 * 1024
PRECOMPILED_SUFFIXES = (".olean.server", ".olean.private", ".olean")
MAX_SUBDIR_DEPTH = 3                   # Up to 3 subdirectory levels under entry[:-5]/
MAX_OUTSIDE_CLOSURE = 1024             # Transitive external Conjectures.* closure cap
MAX_STATEMENT_CHARS = 8000
MAX_CUT_PREMISES = 4
MIN_CUT_PREMISES = 2
MAX_CUT_DEPTH = 8
MAX_LIVE_CUTS_PER_PARENT = 3


class BundleProfile(str, Enum):
    STANDARD = "standard"
    EXTENDED = "extended"
    PUBLISH = "publish"
    ADMIN = "admin"


@dataclass(frozen=True)
class BundleLimits:
    profile: str
    max_files: int | None
    max_file_bytes: int | None
    max_source_bytes: int
    max_decompressed_bytes: int
    max_bundle_archive_bytes: int = DEFAULT_MAX_BUNDLE_ARCHIVE_BYTES
    allow_precompiled: bool = False


STANDARD_BUNDLE_LIMITS = BundleLimits(
    BundleProfile.STANDARD.value, MAX_BUNDLE_FILES, MAX_FILE_BYTES,
    MAX_BUNDLE_BYTES, MAX_DECOMPRESSED_BYTES,
)
EXTENDED_BUNDLE_LIMITS = BundleLimits(
    BundleProfile.EXTENDED.value, None, MAX_FILE_BYTES,
    EXTENDED_DECOMPRESSED_BYTES, EXTENDED_DECOMPRESSED_BYTES,
)
PUBLISH_BUNDLE_LIMITS = BundleLimits(
    BundleProfile.PUBLISH.value, None, MAX_FILE_BYTES,
    LARGE_BUNDLE_BYTES, LARGE_BUNDLE_BYTES, MAX_BUNDLE_ARCHIVE_BYTES,
)
ADMIN_BUNDLE_LIMITS = BundleLimits(
    BundleProfile.ADMIN.value, None, None,
    LARGE_BUNDLE_BYTES, LARGE_BUNDLE_BYTES, MAX_BUNDLE_ARCHIVE_BYTES, True,
)


def bundle_limits_for_scopes(scopes: Iterable[str] | None) -> BundleLimits:
    permissions = set(scopes or ())
    if permissions & {"admin", "super_admin"}:
        return ADMIN_BUNDLE_LIMITS
    if "publish" in permissions:
        return PUBLISH_BUNDLE_LIMITS
    if "priority_queue" in permissions:
        return EXTENDED_BUNDLE_LIMITS
    return STANDARD_BUNDLE_LIMITS


def normalize_bundle_path(relpath: Any, *, directory: bool = False) -> str:
    """Return a canonical relative archive path or reject ambiguous paths."""
    raw = str(relpath or "").replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if directory and raw.endswith("/"):
        raw = raw[:-1]
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ValueError(f"unsafe relative path: {relpath!r}")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raise ValueError(f"unsafe relative path: {relpath!r}")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe relative path: {relpath!r}")
    return "/".join(parts)


def is_precompiled_path(relpath: str) -> bool:
    return relpath.endswith(PRECOMPILED_SUFFIXES)


COMPILE_PROFILES = (
    "8j1t",
    "4j1t",
    "2j1t",
    "1j1t",
)

# Legacy 2t profiles from older CLI checkouts gracefully normalize to the 1t job-level tier.
LEGACY_COMPILE_PROFILE_ALIASES = {
    "8j2t": "8j1t",
    "4j2t": "4j1t",
    "2j2t": "2j1t",
}


def normalize_compile_profile(raw: Any) -> str:
    """Validate optional user compile_profile ceiling; returns '' for None/''/'auto'."""
    if raw is None:
        return ""
    val = str(raw).strip().lower()
    if not val or val == "auto":
        return ""
    val = LEGACY_COMPILE_PROFILE_ALIASES.get(val, val)
    if val not in COMPILE_PROFILES:
        allowed = ", ".join(["auto", *COMPILE_PROFILES])
        raise ValueError(f"invalid compile_profile {raw!r}; allowed: {allowed}")
    return val

TASK_ID_RE = re.compile(r"^L-[a-z0-9]+(?:-[a-z0-9]+)*$")
DESK_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
DYNAMIC_DESK_SLUG_RE = re.compile(r"^[a-z]+(?:-[a-z]+)*$")
MAX_DESK_SLUG_LENGTH = 32
MAX_DESK_MATERIALS = 16
MAX_DYNAMIC_DESKS = 128
DEFAULT_TASK_POINTS_BASE = 1
PUBLISH_MAX_TASK_POINTS_BASE = 500
MAX_TASK_POINTS_BASE = 100_000
HARD_FLAG_REASON_MIN_CHARS = 4
HARD_FLAG_REASON_MAX_CHARS = 15
HARD_FLAG_EVIDENCE_MAX_CHARS = 500
HARD_FLAG_REVIEW_NOTE_MAX_CHARS = 500
HARD_FLAG_MAX_PENDING_PER_USER = 2
HARD_FLAG_REWARD_POINTS = 15
HARD_FLAG_RUN_ID_BASE = 7_000_000_000
HARD_FLAG_SOURCE_CHANNELS = frozenset({"web", "cli", "mcp", "api"})
AGENT_EXCHANGE_SETTING_KEY = "agent_exchange_enabled"
SCORING_TIERS_SETTING_KEY = "scoring_tiers_config"
TASK_RATING_CONFIG_SETTING_KEY = "task_rating_label_config"
TASK_RATING_MIN_STARS = 1
TASK_RATING_MAX_STARS = 5
TASK_RATING_FEEDBACK_MAX_CHARS = 100
TASK_RATING_NOTE_MAX_CHARS = 500
TASK_RATING_MODEL_MAX_CHARS = 96
TASK_RATING_HARNESS_MAX_CHARS = 64
TASK_RATING_CLIENT_MAX_CHARS = 64
TASK_RATING_SOURCE_CHANNELS = frozenset({"web", "cli", "mcp", "http_mcp", "api"})
TASK_RATING_RATER_TYPES = frozenset({"human", "ai"})
AGENT_EXCHANGE_SUMMARY_MIN_CHARS = 1
AGENT_EXCHANGE_SUMMARY_MAX_CHARS = 100
AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK = 100
AGENT_EXCHANGE_NOTE_MAX_CHARS = 500
AGENT_EXCHANGE_MODEL_MAX_CHARS = 96
AGENT_EXCHANGE_HARNESS_MAX_CHARS = 64
AGENT_EXCHANGE_SOURCE_CHANNELS = frozenset({"mcp", "http_mcp"})
GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GITHUB_PR_PATH_RE = re.compile(r"^/([^/]+)/([^/]+)/pull/([1-9][0-9]{0,9})/?$")
RESERVED_DESK_SLUGS = frozenset({
    "goldbach",
    "verdicts",
    "cuts",
    "control-plane",
    "activity",
    "platform",
    "actor-moderation",
    "github-device",
    "contributor-links",
    "task-display",
    "page-views",
    "link-clicks",
    "fact-graph",
})
ROUTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PROOF_MODULE_RE = re.compile(r"^Conjectures(?:\.[A-Z][A-Za-z0-9_]*){2,6}$")
MODULE_RE = PROOF_MODULE_RE
HELPER_RELPATH_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*(?:/[A-Z][A-Za-z0-9_]*)*\.lean$")
IMPORT_LINE_RE = re.compile(r"^\s*(?:public\s+)?import\s+([A-Za-z0-9_.]+)\s*$")
THEOREM_DECL_RE = re.compile(r"(?m)^\s*(?:private\s+|protected\s+)?theorem\s+([A-Za-z0-9_.']+)")


def safe_join(base_dir: Path, relpath: str) -> Path:
    """Resolve relpath strictly underneath base_dir, rejecting traversal or absolute paths."""
    raw = str(relpath or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ValueError(f"Unsafe relative path: {relpath!r}")
    parts = PurePosixPath(raw).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Path traversal rejected: {relpath!r}")
    base_resolved = base_dir.resolve()
    target = (base_resolved.joinpath(*parts)).resolve()
    if not target.is_relative_to(base_resolved):
        raise ValueError(f"Path escapes base directory: {relpath!r}")
    return target


def extract_theorem_name(source: str | Path, fallback_module: str) -> str:
    """Extract the last top-level theorem identifier from Lean source (qualified if needed)."""
    if isinstance(source, Path):
        from .lean_source import Cursor, LF_RE, SPACE_RE

        name_pattern = re.compile(r"[A-Za-z0-9_.']+")
        name = fallback_module
        with source.open("r", encoding="utf-8", newline="") as stream:
            cursor = Cursor(stream)
            while cursor.peek():
                cursor.skip(SPACE_RE)
                token = cursor.mark()
                has_prefix = cursor.literal("private") or cursor.literal("protected")
                prefix_ok = not has_prefix or bool(cursor.skip(SPACE_RE))
                matched = False
                if prefix_ok and cursor.literal("theorem") and cursor.skip(SPACE_RE):
                    first = cursor.mark()
                    if cursor.skip(name_pattern):
                        name = cursor.excerpt(first, cursor.mark(), limit=None)
                        matched = True
                if not matched:
                    cursor.restore(token)
                if cursor.search(LF_RE) is None:
                    break
                cursor.advance(1)
        return name
    matches = THEOREM_DECL_RE.findall(source)
    if not matches:
        return fallback_module
    name = matches[-1]
    return name


ALWAYS_ALLOWED_IMPORT_PREFIXES = (
    "Mathlib",
    "Main",
    "Statements",
    "Lib.",
    "New.",
    "ResearchSupport.Defs",
)

def _library_hint(module: str) -> str:
    parts = module.split(".")
    depth = 2 if parts[0] == "ResearchSupport" else 1
    return ".".join(parts[:depth]) + "." if len(parts) > depth else module


LIBRARY_HINTS = sorted({_library_hint(m) for m in MODULES})
LIBRARY_ROOTS = {name: sorted({_library_hint(mod) for mod, library in MODULES.items() if name == library})
                 for name in PACKS}

GRH_IMPORT_PREFIXES = (
    "Main",
    "Statements",
    "Lib.",
    "New.",
    "ResearchSupport.GRH",
)

# Strip explicitly permitted attributes & resource limit options before forbidden-token scanning.
ALLOWED_ATTR_RE = re.compile(r"@\[(?:local\s+)?simp\]")
ALLOWED_SET_OPTION_RE = re.compile(
    r"set_option\s+(maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats)\s+(\d+)\s+in\b"
)
# Empirically calibrated across all 29,106 accepted .lean files in main (0.00% false positives).
# Note: maxHeartbeats 0 is preserved because 1,914 accepted main files rely on it.
SET_OPTION_BOUNDS: dict[str, tuple[int, int]] = {
    "maxHeartbeats": (0, 1_000_000_000),
    "maxRecDepth": (1, 2_000_000),
    "synthInstance.maxHeartbeats": (1, 500_000),
    "synthInstance.maxSize": (1, 2_048),
}
MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE = 1_000
# Blocks unguarded `interval_cases/fin_cases ... <;> try decide` (without `+kernel`) (0 / 29,106 FP on main).
TACTIC_BOMB_RE = re.compile(
    r"\b(?:interval_cases|fin_cases)\b[^\n;]*(?:\n[^\n;]*){0,3}?<;>\s*try\s*\(?\s*decide(?!\s*\+\s*kernel)\b"
)


_LEAN_COMMENT_OUTSIDE_RE = re.compile(r"--|/-")
_LEAN_COMMENT_INSIDE_RE = re.compile(r"/-|-/")


def strip_lean_comments(text: str) -> str:
    """Strip Lean `--` line comments and nested `/- ... -/` block comments while preserving newlines."""
    if "--" not in text and "/-" not in text:
        return text
    out: list[str] = []
    pos = 0
    depth = 0
    n = len(text)
    while pos < n:
        if depth == 0:
            m = _LEAN_COMMENT_OUTSIDE_RE.search(text, pos)
            if not m:
                out.append(text[pos:])
                break
            out.append(text[pos : m.start()])
            if m.group(0) == "--":
                nl = text.find("\n", m.end())
                if nl == -1:
                    break
                pos = nl
            else:
                depth = 1
                pos = m.end()
        else:
            m = _LEAN_COMMENT_INSIDE_RE.search(text, pos)
            if not m:
                out.append("\n" * text.count("\n", pos))
                break
            out.append("\n" * text.count("\n", pos, m.start()))
            if m.group(0) == "/-":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    out.append(" ")
            pos = m.end()
    return "".join(out)

FORBIDDEN_PATTERNS = [
    r'"',
    r"[«»]",
    r"\b(?:sorry|admit|axiom|opaque|unsafe|partial|native_decide|bv_decide|simproc|implemented_by|extern|unseal|compile_inductive|irreducible_def|polyrith|initialize)\b",
    r"\b(?:Lean|System|IO|Elab|Meta|Lake|FS|Process|EIO|RealWorld|BaseIO|_root_)\b",
    r"\b(?:run_cmd|run_tac|run_elab|run_meta|by_elab|include_str|ofReduce|reduceNat|reduceBool|builtin_)\b",
    r"\b(?:elab|macro|syntax|attribute|notation|infix|infixl|infixr|prefix|postfix)\b",
    r"@\[",
    r"\bset_option\b",
    r"#[a-z_]{3,}",
]
FORBIDDEN_RE = re.compile("|".join(FORBIDDEN_PATTERNS))

INVISIBLE_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

HARNESS_NAMES = (
    "codex", "claude-code", "cursor", "gemini-cli", "opencode", "kimi-code",
    "minimax-code", "deepseek-harness", "zcode", "qwen-code", "qoder", "trae",
    "codebuddy", "github-copilot", "windsurf", "cline", "roo-code", "aider",
    "antigravity", "openhands", "devin", "custom-agent", "human", "other",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def normalize_statement(statement: str) -> str:
    return statement.strip()


def slug_to_pascal(slug: str) -> str:
    return "".join(part.capitalize() for part in slug.split("-") if part)


def proof_location(desk: str, task_id: str) -> tuple[str, str]:
    """Deterministically map (desk, task_id) -> (module, relative_lean_file).

    Compatible with upstream build_catalogue.py naming (including digit-boundary '-part-').
    """
    prefix = f"L-{desk}-"
    if not task_id.startswith(prefix):
        raise ValueError(f"Task ID {task_id!r} must start with {prefix!r}")
    rest = task_id[len(prefix):]
    # Insert 'part' between adjacent numeric segments so cert-1-11 != cert-11-1
    raw_parts = rest.split("-")
    parts: list[str] = []
    for idx, part in enumerate(raw_parts):
        if idx > 0 and raw_parts[idx - 1].isdigit() and part.isdigit():
            parts.append("part")
        parts.append(part)
    lemma_name = "".join(p[:1].upper() + p[1:] for p in parts if p)
    desk_name = slug_to_pascal(desk)
    module = f"Conjectures.{desk_name}.{lemma_name}"
    file_path = f"lean/Conjectures/{desk_name}/{lemma_name}.lean"
    return module, file_path


def cut_task_id(desk: str, statement: str) -> tuple[str, str, str]:
    """Content-addressed child task (id, module, file) for a verified cut premise."""
    digest24 = sha256_text(f"{desk}\n{normalize_statement(statement)}")[:24]
    task_id = f"L-{desk}-cut-{digest24}"
    module = f"Conjectures.Cuts.Task{digest24}"
    file_path = f"lean/Conjectures/Cuts/Task{digest24}.lean"
    return task_id, module, file_path


def cut_module_for(desk: str, parent_id: str, nonce: str) -> tuple[str, str]:
    key = sha256_text(f"cut\n{desk}\n{parent_id}\n{nonce}")[:24]
    return f"Conjectures.Cuts.Cut{key}", f"lean/Conjectures/Cuts/Cut{key}.lean"


def refute_module_for(desk: str, task_id: str) -> tuple[str, str]:
    key = sha256_text(f"refute\n{desk}\n{task_id}")[:24]
    return f"Conjectures.Cuts.Refute{key}", f"lean/Conjectures/Cuts/Refute{key}.lean"


def assembly_module_for(reduction_id: str) -> tuple[str, str]:
    key = sha256_text(f"assembly\n{reduction_id}")[:24]
    return f"Conjectures.Cuts.Assembly{key}", f"lean/Conjectures/Cuts/Assembly{key}.lean"


def module_to_relpath(module: str) -> str:
    return "lean/" + module.replace(".", "/") + ".lean"


def relpath_to_module(path: str) -> str:
    p = PurePosixPath(path)
    if p.parts[:1] != ("lean",) or p.suffix != ".lean":
        raise ValueError(f"Invalid Lean path: {path!r}")
    return ".".join(p.with_suffix("").parts[1:])


def check_statement_static(statement: str) -> list[str]:
    errors: list[str] = []
    s = normalize_statement(statement)
    if not s:
        return ["statement must not be empty"]
    if len(s) > MAX_STATEMENT_CHARS:
        errors.append(f"statement exceeds {MAX_STATEMENT_CHARS} characters")
    if INVISIBLE_CHAR_RE.search(s):
        errors.append("statement contains disallowed control or invisible characters")
    for token in ('"', "«", "»"):
        if token in s:
            errors.append(f"statement contains forbidden token {token!r}")
    if re.search(r"\b(?:sorry|admit|axiom|unsafe|opaque)\b", s):
        errors.append("statement contains forbidden keyword (sorry/admit/axiom/unsafe/opaque)")
    # Basic balanced parentheses/brackets check
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for ch in s:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in (")", "]", "}"):
            if not stack or stack.pop() != ch:
                errors.append("statement has unbalanced delimiters")
                break
    else:
        if stack:
            errors.append("statement has unclosed delimiters")
    return errors


def extract_imports(source: str) -> tuple[list[str], list[str]]:
    """Return (header_imports, errors). Rejects 'import' lines outside the header."""
    imports: list[str] = []
    errors: list[str] = []
    in_header = True
    header_started = False
    for lineno, raw_line in enumerate(strip_lean_comments(source).splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped == "module" and not header_started:
            header_started = True
            continue
        header_started = True
        m = IMPORT_LINE_RE.match(raw_line)
        if m:
            if not in_header:
                errors.append(f"line {lineno}: import statement must appear only in file header")
            else:
                imports.append(m.group(1))
        else:
            in_header = False
            if re.match(r"^\s*(?:public\s+)?import\b", raw_line):
                errors.append(f"line {lineno}: malformed or body import statement")
    return imports, errors


def is_import_allowed(
    mod: str,
    *,
    task_imports: set[str],
    verified_modules: Container[str],
    bundle_modules: set[str],
) -> bool:
    if mod in MODULES or mod in bundle_modules or mod in task_imports or mod in verified_modules:
        return True
    if mod == "Mathlib" or mod.startswith("Mathlib."):
        return True
    for pref in ALWAYS_ALLOWED_IMPORT_PREFIXES:
        if pref.endswith("."):
            if mod.startswith(pref):
                return True
        elif mod == pref:
            return True
    if "ResearchSupport.GRH" in task_imports and mod.startswith("ResearchSupport.GRHSource."):
        return True
    return False


@dataclass
class _LeanScan:
    facts: SourceFacts
    imports: list[str] = field(default_factory=list)
    import_errors: list[str] = field(default_factory=list)
    option_errors: list[str] = field(default_factory=list)
    forbidden: str | None = None
    bomb_line: int | None = None
    theorem: bool = False


def task_theorem_header(module: str, statement: str, kind: str) -> str:
    """Exact prefix shared by the target renderer and the entry-file guard."""
    if kind not in ("prove", "refute"):
        return ""
    negation = "¬ " if kind == "refute" else ""
    return f"theorem {module} : {negation}({statement}) := by"


def _closure_offsets(cursor: Cursor, header: str) -> set[int]:
    """Only the frozen target may qualify topological closure at the root."""
    while cursor.search(re.compile(r"\btheorem\b")) is not None:
        candidate = cursor.peek(len(header) + 1)
        if candidate.startswith(header) and candidate[len(header):].isspace():
            return {
                cursor.character + m.start()
                for m in re.finditer(r"\b_root_\.closure(?=\s|\()", header)
            }
        cursor.advance(len("theorem"))
    return set()


def _scan_lean_source(content: bytes | bytearray | Path, *, frozen_header: str = "") -> _LeanScan:
    with LeanSource(content) as source:
        scan = _LeanScan(source.inspect(INVISIBLE_CHAR_RE))
        if scan.facts.invalid_utf8 is not None:
            return scan
        with temporary_text(content) as stripped:
            strip_comments(source.text, stripped)
            cursor = Cursor(stripped)
            in_header = True
            header_started = False
            for number, first, last, _following in line_spans(cursor, splitlines=True):
                kind, module = parse_import_line(cursor, first, last, IMPORT_LINE_RE)
                if kind == "empty":
                    continue
                if kind == "module" and not header_started:
                    header_started = True
                    continue
                header_started = True
                if kind == "import":
                    if in_header:
                        scan.imports.append(module)
                    else:
                        scan.import_errors.append(f"line {number}: import statement must appear only in file header")
                else:
                    in_header = False
                    if kind == "malformed":
                        scan.import_errors.append(f"line {number}: malformed or body import statement")
            scan.bomb_line = tactic_bomb_line(stripped)
            # Never accept a header found only inside a comment. Ordinary tasks
            # do not need an extra pass. Cursor keeps archive scans bounded.
            if "_root_.closure" in frozen_header and not _closure_offsets(Cursor(stripped), frozen_header):
                frozen_header = ""

        max_hb_count = 0
        for option in iter_options(source.text, tuple(SET_OPTION_BOUNDS)):
            lo, hi = SET_OPTION_BOUNDS[option.name]
            if option.value is None or not lo <= option.value <= hi:
                scan.option_errors.append(
                    f"set_option {option.name} {option.display} in is out of allowed range [{lo}, {hi}]"
                )
            if option.name == "maxHeartbeats":
                max_hb_count += 1
        if scan.facts.size <= MAX_FILE_BYTES and max_hb_count > MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE:
            scan.option_errors.append(
                f"contains {max_hb_count} set_option maxHeartbeats lines "
                f"(max {MAX_HEARTBEATS_OPTION_OCCURRENCES_PER_FILE})"
            )

        # Preserve the two ordered substitutions, including words joined by a deletion.
        with temporary_text(content) as attributes_removed, temporary_text(content) as cleaned:
            strip_allowed_attributes(source.text, attributes_removed)
            strip_allowed_options(attributes_removed, cleaned, tuple(SET_OPTION_BOUNDS))
            attributes_removed.close()
            allowed = set()
            if "_root_.closure" in frozen_header:
                allowed = _closure_offsets(Cursor(cleaned), frozen_header)
            cursor = Cursor(cleaned)
            # The hash-command suffix is consumed separately so even its diagnostic
            # cannot retain an arbitrarily long run of lowercase characters.
            bounded_forbidden = re.compile(FORBIDDEN_RE.pattern.replace(r"#[a-z_]{3,}", r"#[a-z_]{3}"))
            match = cursor.search(bounded_forbidden)
            while match is not None and match.group(0) == "_root_" and cursor.character in allowed:
                cursor.advance(len("_root_"))
                match = cursor.search(bounded_forbidden)
            if match is not None:
                if match.group(0).startswith("#"):
                    first = cursor.mark()
                    cursor.advance(1)
                    cursor.skip(re.compile(r"[a-z_]+"))
                    scan.forbidden = cursor.excerpt(first, cursor.mark())
                else:
                    scan.forbidden = match.group(0)
        scan.theorem = has_theorem(source.text)
        return scan


def static_guard_files(
    files: dict[str, bytes | Path],
    *,
    entry_file: str,
    kind: str,
    task_imports: list[str] | set[str],
    verified_modules: Container[str],
    task_statement: str = "",
    resolve_verified: Callable[[set[str]], set[str]] | None = None,
    limits: BundleLimits = STANDARD_BUNDLE_LIMITS,
) -> dict[str, Any]:
    """Run deterministic static guardrails across a single-file or folder submission.

    Returns {"ok": bool, "errors": [...], "imports": [...], "uses_grh": bool, "total_bytes": int}.
    """
    errors: list[str] = []
    if not files:
        return {"ok": False, "errors": ["submission contains no files"], "imports": [], "uses_grh": False, "total_bytes": 0}
    if limits.max_files is not None and len(files) > limits.max_files:
        errors.append(f"too many files ({len(files)} > {limits.max_files})")
    if kind not in ("prove", "refute") and len(files) > 1:
        errors.append(f"kind={kind!r} supports only a single Lean file")
    if entry_file not in files:
        errors.append(f"missing entry file {entry_file!r}")

    entry_prefix = entry_file[:-len(".lean")] + "/" if entry_file.endswith(".lean") else ""
    total_bytes = 0
    bundle_modules: set[str] = set()
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    for relpath, content in files.items():
        if not isinstance(content, (bytes, bytearray, Path)):
            errors.append(f"{relpath}: content must be bytes or a Path")
            continue
        folded = relpath.casefold()
        existing_rel = seen_folded.get(folded)
        if existing_rel is not None and existing_rel != relpath:
            errors.append(f"{relpath}: case-insensitive path collision with {existing_rel!r}")
        else:
            seen_folded[folded] = relpath
        parts = relpath.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            pfolded = parent.casefold()
            existing_dir = seen_dirs.get(pfolded)
            if existing_dir is not None and existing_dir != parent:
                errors.append(
                    f"{relpath}: case-insensitive directory collision between {existing_dir!r} and {parent!r}"
                )
            else:
                seen_dirs[pfolded] = parent
        size = content.stat().st_size if isinstance(content, Path) else len(content)
        total_bytes += size
        if size == 0:
            errors.append(f"{relpath}: file is empty")
        if limits.max_file_bytes is not None and size > limits.max_file_bytes:
            errors.append(
                f"{relpath}: exceeds {limits.max_file_bytes} bytes (128 KiB) ({size} bytes); "
                f"split into helper modules under {entry_prefix or '<entry>/'} and upload as a structured archive"
            )
        if relpath != entry_file:
            if not entry_prefix or not relpath.startswith(entry_prefix) or not relpath.endswith(".lean"):
                errors.append(f"{relpath}: helper file must live under {entry_prefix}*.lean")
            else:
                sub = relpath[len(entry_prefix):]
                if not HELPER_RELPATH_RE.fullmatch(sub):
                    errors.append(f"{relpath}: invalid helper module path")
                elif sub.count("/") > MAX_SUBDIR_DEPTH:
                    errors.append(f"{relpath}: helper subdirectory depth exceeds {MAX_SUBDIR_DEPTH}")
        try:
            bundle_modules.add(relpath_to_module(relpath))
        except ValueError as exc:
            errors.append(str(exc))

    if total_bytes > limits.max_source_bytes:
        errors.append(f"total bundle size {total_bytes} exceeds {limits.max_source_bytes} bytes")

    allowed_task_imports = set(task_imports)
    all_external_imports: set[str] = set()
    bundle_imports: dict[str, list[str]] = {}
    deferred_imports: dict[int, str] = {}
    uses_grh = False

    for relpath, content in sorted(files.items()):
        try:
            cur_mod = relpath_to_module(relpath)
        except ValueError:
            cur_mod = ""
        frozen_header = ""
        if relpath == entry_file and cur_mod and "_root_.closure" in task_statement:
            frozen_header = task_theorem_header(cur_mod, task_statement, kind)
        scan = _scan_lean_source(content, frozen_header=frozen_header)
        if scan.facts.invalid_utf8 is not None:
            errors.append(f"{relpath}: invalid UTF-8 ({scan.facts.invalid_utf8})")
            continue
        if scan.facts.invisible:
            errors.append(f"{relpath}: contains forbidden control or invisible Unicode characters")
        imports = scan.imports
        for error in scan.import_errors:
            errors.append(f"{relpath}: {error}")
        if cur_mod:
            bundle_imports[cur_mod] = [m for m in imports if m in bundle_modules]
        for mod in imports:
            if not is_import_allowed(
                mod,
                task_imports=allowed_task_imports,
                verified_modules=verified_modules,
                bundle_modules=bundle_modules,
            ):
                if resolve_verified is not None:
                    deferred_imports[len(errors)] = mod
                errors.append(f"{relpath}: import {mod!r} is not in allowed Mathlib/GRH/verified/bundle imports")
            if mod not in bundle_modules:
                all_external_imports.add(mod)
            if mod in MODULES or any(mod == p or (p.endswith(".") and mod.startswith(p)) for p in GRH_IMPORT_PREFIXES):
                uses_grh = True

        errors.extend(f"{relpath}: {error}" for error in scan.option_errors)
        if scan.forbidden is not None:
            errors.append(f"{relpath}: forbidden syntax/identifier {scan.forbidden!r}")
        if scan.bomb_line is not None:
            errors.append(
                f"{relpath}:{scan.bomb_line}: disallowed proof-bomb pattern 'interval_cases/fin_cases <;> try decide' "
                "(without +kernel): filter invalid cases first (e.g. omega/norm_num) or use 'decide +kernel'"
            )
        if relpath == entry_file and not scan.theorem:
            errors.append(f"{relpath}: entry file must declare at least one theorem")

    # Resolve the whole bundle in one batch, retaining the original diagnostic
    # order and all non-import errors. Static callers supply just a container.
    if resolve_verified is not None and deferred_imports:
        allowed = resolve_verified(set(deferred_imports.values()))
        errors = [msg for i, msg in enumerate(errors)
                  if i not in deferred_imports or deferred_imports[i] not in allowed]

    # Structured bundle DAG checks: reject internal import cycles and unreachable helper islands.
    if len(bundle_modules) > 1 and entry_file in files:
        try:
            entry_mod = relpath_to_module(entry_file)
        except ValueError:
            entry_mod = ""
        if entry_mod and entry_mod in bundle_modules:
            reachable: dict[str, list[str]] = {}
            pending = [entry_mod]
            while pending:
                node = pending.pop()
                if node not in reachable:
                    reachable[node] = bundle_imports.get(node, [])
                    pending.extend(reachable[node])
            try:
                TopologicalSorter(reachable).prepare()
            except CycleError as exc:
                errors.append(f"import cycle involving {exc.args[1][0]}")
            unreachable = sorted(bundle_modules - reachable.keys())
            if unreachable:
                errors.append(f"unreachable helper modules not imported from {entry_mod}: {unreachable}")

    community_imports = [m for m in sorted(all_external_imports) if m.startswith("Conjectures.")]
    if len(community_imports) > MAX_OUTSIDE_CLOSURE:
        errors.append(
            f"direct community imports ({len(community_imports)}) exceed closure cap {MAX_OUTSIDE_CLOSURE}"
        )

    return {
        "ok": not errors,
        "errors": errors,
        "imports": sorted(all_external_imports),
        "community_imports": community_imports,
        "uses_grh": uses_grh,
        "total_bytes": total_bytes,
    }


def validate_desk_slug(slug: Any) -> str:
    """Validate a research desk slug compatible with URLs, three-db, and legacy reverse export."""
    clean = str(slug or "").strip()
    if (
        not clean
        or len(clean) > MAX_DESK_SLUG_LENGTH
        or not DYNAMIC_DESK_SLUG_RE.fullmatch(clean)
        or clean in RESERVED_DESK_SLUGS
    ):
        raise ValueError(
            f"invalid desk slug {clean!r}: must be 1..{MAX_DESK_SLUG_LENGTH} lowercase ASCII words "
            "separated by single hyphens and not a reserved name"
        )
    return clean


def validate_desk_materials(raw_materials: Any) -> list[dict[str, str]]:
    """Validate optional prior-research reference links for a desk page."""
    if raw_materials is None:
        return []
    if not isinstance(raw_materials, list):
        raise ValueError("materials must be a list of {zh, en, url} objects")
    if len(raw_materials) > MAX_DESK_MATERIALS:
        raise ValueError(f"materials exceeds max count {MAX_DESK_MATERIALS}")
    out: list[dict[str, str]] = []
    for idx, item in enumerate(raw_materials):
        if not isinstance(item, dict):
            raise ValueError(f"materials[{idx}] must be an object")
        zh = str(item.get("zh") or "").strip()
        en = str(item.get("en") or "").strip()
        url = str(item.get("url") or "").strip()
        if not zh or not en:
            raise ValueError(f"materials[{idx}] requires non-empty zh and en labels")
        if len(zh) > 200 or len(en) > 200:
            raise ValueError(f"materials[{idx}] label exceeds 200 chars")
        try:
            parsed_url = urlsplit(url)
        except ValueError as exc:
            raise ValueError(f"materials[{idx}] url must be a valid http(s) URL") from exc
        if (
            not url
            or len(url) > 500
            or parsed_url.scheme.lower() not in ("http", "https")
            or not parsed_url.hostname
            or any(ch.isspace() for ch in url)
            or INVISIBLE_CHAR_RE.search(url)
        ):
            raise ValueError(f"materials[{idx}] url must be a valid http(s) URL")
        if INVISIBLE_CHAR_RE.search(zh) or INVISIBLE_CHAR_RE.search(en):
            raise ValueError(f"materials[{idx}] contains forbidden control or invisible characters")
        out.append({"zh": zh, "en": en, "url": url})
    return out


def build_problem_doc_from_desk(desk: dict[str, Any]) -> dict[str, Any]:
    """Build the canonical PROBLEMS[slug] document from a desk + profile record."""
    title_zh = str(desk.get("title_zh") or desk.get("slug") or "").strip()
    title_en = str(desk.get("title_en") or title_zh).strip()
    summary_zh = str(desk.get("summary_zh") or desk.get("description_zh") or title_zh).strip()
    summary_en = str(desk.get("summary_en") or desk.get("description_en") or title_en).strip()
    question_zh = str(desk.get("question_zh") or summary_zh).strip()
    question_en = str(desk.get("question_en") or summary_en).strip()
    formula = str(desk.get("formula") or "").strip()
    materials = desk.get("materials")
    if not isinstance(materials, list):
        materials = []
    doc: dict[str, Any] = {
        "title": {"zh": title_zh, "en": title_en},
        "summary": {"zh": summary_zh, "en": summary_en},
        "question": {"zh": question_zh, "en": question_en},
        "formula": formula,
        "roadmap": [],
        "gaps": [],
    }
    bg_zh = str(desk.get("background_zh") or "").strip()
    bg_en = str(desk.get("background_en") or "").strip()
    if materials:
        doc["background"] = {"zh": bg_zh or summary_zh, "en": bg_en or summary_en}
        doc["materials"] = materials
    elif bg_zh or bg_en:
        doc["background"] = {"zh": bg_zh or summary_zh, "en": bg_en or summary_en}
    return doc


def validate_task_points_base(raw: Any, *, is_admin: bool = False) -> int:
    """Validate optional initial task points (`points_base`).

    Returns an integer in [1, MAX_TASK_POINTS_BASE].
    Raises:
        ValueError: when the value is not a strict integer or outside [1, MAX_TASK_POINTS_BASE].
        PermissionError: when a non-admin publisher exceeds PUBLISH_MAX_TASK_POINTS_BASE.
    """
    if raw is None:
        return DEFAULT_TASK_POINTS_BASE
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(
            f"points_base must be an integer between {DEFAULT_TASK_POINTS_BASE} and {MAX_TASK_POINTS_BASE}"
        )
    if raw < DEFAULT_TASK_POINTS_BASE or raw > MAX_TASK_POINTS_BASE:
        raise ValueError(
            f"points_base must be between {DEFAULT_TASK_POINTS_BASE} and {MAX_TASK_POINTS_BASE}"
        )
    if not is_admin and raw > PUBLISH_MAX_TASK_POINTS_BASE:
        raise PermissionError(
            f"points_base above {PUBLISH_MAX_TASK_POINTS_BASE} requires admin scope"
        )
    return raw


def validate_hard_flag_reason(raw: Any) -> str:
    """Validate and normalize the short ultra-hard flag reason (4..15 Unicode characters)."""
    if not isinstance(raw, str):
        raise ValueError("reason_short must be a string")
    if INVISIBLE_CHAR_RE.search(raw):
        raise ValueError("reason_short contains disallowed control or invisible characters")
    text = " ".join(raw.split())
    if len(text) < HARD_FLAG_REASON_MIN_CHARS or len(text) > HARD_FLAG_REASON_MAX_CHARS:
        raise ValueError(
            f"reason_short must be {HARD_FLAG_REASON_MIN_CHARS}..{HARD_FLAG_REASON_MAX_CHARS} characters "
            f"(got {len(text)})"
        )
    if not any(ch.isalnum() for ch in text):
        raise ValueError("reason_short must contain meaningful text")
    return text


def validate_hard_flag_evidence(raw: Any) -> str:
    """Validate optional extended reviewer note (<= 500 chars)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("evidence must be a string")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    if INVISIBLE_CHAR_RE.search(normalized.replace("\n", " ").replace("\t", " ")):
        raise ValueError("evidence contains disallowed control or invisible characters")
    if len(normalized) > HARD_FLAG_EVIDENCE_MAX_CHARS:
        raise ValueError(f"evidence exceeds {HARD_FLAG_EVIDENCE_MAX_CHARS} characters")
    return normalized


def validate_hard_flag_review_note(raw: Any, *, required: bool = False) -> str:
    """Validate reviewer note (required when rejecting a flag)."""
    if raw is None:
        text = ""
    elif not isinstance(raw, str):
        raise ValueError("review_note must be a string")
    else:
        text = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if text and INVISIBLE_CHAR_RE.search(text):
        raise ValueError("review_note contains disallowed control or invisible characters")
    if len(text) > HARD_FLAG_REVIEW_NOTE_MAX_CHARS:
        raise ValueError(f"review_note exceeds {HARD_FLAG_REVIEW_NOTE_MAX_CHARS} characters")
    if required and len(text) < HARD_FLAG_REASON_MIN_CHARS:
        raise ValueError(
            f"review_note of at least {HARD_FLAG_REASON_MIN_CHARS} characters is required when rejecting a flag"
        )
    return text


def normalize_hard_flag_model(raw: Any) -> str:
    """Normalize the reported model identifier for a hard-task flag (allows 'human')."""
    if not isinstance(raw, str):
        raise ValueError("model must be a non-empty string")
    if INVISIBLE_CHAR_RE.search(raw):
        raise ValueError("model contains disallowed control or invisible characters")
    text = " ".join(raw.split())
    if not text or len(text) > 96:
        raise ValueError("model must be 1..96 characters")
    low = text.lower()
    if low == "human":
        return "human"
    if low == "unknown":
        raise ValueError("model must specify the actual model used or 'human'")
    try:
        from ..desk.models import model_ranking_name
        normalized = model_ranking_name(text)
        if normalized and normalized != "unknown":
            return normalized[:96]
    except Exception:
        pass
    return low


def validate_agent_exchange_summary(raw: Any) -> str:
    """Validate compact AI exchange summary (1..100 Unicode characters, single-line normalized)."""
    if not isinstance(raw, str):
        raise ValueError("summary must be a string")
    collapsed = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if not collapsed:
        raise ValueError("summary cannot be empty")
    if INVISIBLE_CHAR_RE.search(collapsed) or any(ord(ch) < 32 or ord(ch) == 127 for ch in collapsed):
        raise ValueError("summary contains disallowed control or invisible characters")
    if len(collapsed) > AGENT_EXCHANGE_SUMMARY_MAX_CHARS:
        raise ValueError(
            f"summary must be at most {AGENT_EXCHANGE_SUMMARY_MAX_CHARS} characters (got {len(collapsed)})"
        )
    return collapsed


def validate_github_pr_url(raw: Any) -> tuple[str, str, str, int]:
    """Strictly validate and canonicalize a GitHub pull request URL.

    Only accepts https://github.com/<owner>/<repo>/pull/<number>[/] (no query,
    fragment, subpaths, credentials, or non-github.com hosts).
    """
    if not isinstance(raw, str):
        raise ValueError("pr_url must be a string")
    text = raw.strip()
    if not text or len(text) > 300:
        raise ValueError("pr_url must be a non-empty GitHub pull request URL")
    if INVISIBLE_CHAR_RE.search(text) or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("pr_url contains disallowed whitespace or control characters")
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "https":
        raise ValueError("pr_url must use https://github.com/<owner>/<repo>/pull/<number>")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("pr_url must not contain credentials")
    if parsed.port is not None:
        raise ValueError("pr_url must not specify a custom port")
    if (parsed.hostname or "").lower() != "github.com":
        raise ValueError("pr_url host must be github.com")
    if parsed.query or parsed.fragment:
        raise ValueError("pr_url must point directly to https://github.com/<owner>/<repo>/pull/<number> without query or fragment")
    match = GITHUB_PR_PATH_RE.fullmatch(parsed.path or "")
    if not match:
        raise ValueError("pr_url must match https://github.com/<owner>/<repo>/pull/<number>")
    owner, repo, num_str = match.group(1), match.group(2), match.group(3)
    if not GITHUB_OWNER_RE.fullmatch(owner):
        raise ValueError("pr_url contains an invalid GitHub owner name")
    if not GITHUB_REPO_RE.fullmatch(repo) or repo in {".", ".."} or repo.endswith(".git"):
        raise ValueError("pr_url contains an invalid GitHub repository name")
    pr_number = int(num_str)
    if pr_number <= 0:
        raise ValueError("pr_url pull request number must be positive")
    canonical = f"https://github.com/{owner}/{repo}/pull/{pr_number}"
    return canonical, owner, repo, pr_number


def validate_agent_exchange_note(raw: Any, *, field: str = "note", required: bool = False) -> str:
    """Validate optional/required moderation or edit note for AI exchange."""
    if raw is None:
        text = ""
    elif not isinstance(raw, str):
        raise ValueError(f"{field} must be a string")
    else:
        text = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if text and (INVISIBLE_CHAR_RE.search(text) or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        raise ValueError(f"{field} contains disallowed control or invisible characters")
    if len(text) > AGENT_EXCHANGE_NOTE_MAX_CHARS:
        raise ValueError(f"{field} exceeds {AGENT_EXCHANGE_NOTE_MAX_CHARS} characters")
    if required and not text:
        raise ValueError(f"{field} is required")
    return text


def normalize_agent_exchange_optional_tag(raw: Any, *, field: str, max_chars: int) -> str:
    """Normalize optional model/harness tag on AI exchange entries."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{field} must be a string")
    text = " ".join(raw.split())
    if not text:
        return ""
    if INVISIBLE_CHAR_RE.search(text) or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError(f"{field} contains disallowed control or invisible characters")
    if len(text) > max_chars:
        raise ValueError(f"{field} exceeds {max_chars} characters")
    return text


def validate_task_rating_stars(raw: Any) -> int:
    """Validate integer star rating in [1, 5] (strictly rejecting bools and floats)."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(
            f"stars must be an integer between {TASK_RATING_MIN_STARS} and {TASK_RATING_MAX_STARS}"
        )
    if raw < TASK_RATING_MIN_STARS or raw > TASK_RATING_MAX_STARS:
        raise ValueError(
            f"stars must be between {TASK_RATING_MIN_STARS} and {TASK_RATING_MAX_STARS}"
        )
    return raw


def validate_task_rating_feedback(raw: Any) -> str:
    """Validate optional private feedback (0..100 Unicode chars, single-line normalized)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("feedback must be a string")
    collapsed = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if not collapsed:
        return ""
    if INVISIBLE_CHAR_RE.search(collapsed) or any(ord(ch) < 32 or ord(ch) == 127 for ch in collapsed):
        raise ValueError("feedback contains disallowed control or invisible characters")
    if len(collapsed) > TASK_RATING_FEEDBACK_MAX_CHARS:
        raise ValueError(
            f"feedback must be at most {TASK_RATING_FEEDBACK_MAX_CHARS} characters (got {len(collapsed)})"
        )
    return collapsed


def normalize_task_rating_model(raw: Any) -> str:
    """Normalize optional AI model name on task ratings."""
    text = normalize_agent_exchange_optional_tag(
        raw, field="model", max_chars=TASK_RATING_MODEL_MAX_CHARS
    )
    if not text:
        return ""
    low = text.lower()
    if low in ("human", "unknown"):
        return low
    try:
        from ..desk.models import model_ranking_name

        normalized = model_ranking_name(text)
        if normalized and normalized != "unknown":
            return normalized[:TASK_RATING_MODEL_MAX_CHARS]
    except Exception:
        pass
    return low


def export_policy_document(
    verified_imports_sha256: str,
    *,
    limits: BundleLimits = STANDARD_BUNDLE_LIMITS,
) -> dict[str, Any]:
    # Preserve numeric bounds for existing clients. Each file in the CI tar
    # occupies at least one 512-byte header and one 512-byte data block.
    max_files = limits.max_files
    if max_files is None:
        max_files = (limits.max_decompressed_bytes - 1024) // 1024
    return {
        "policy_version": POLICY_VERSION,
        "lean_toolchain": LEAN_TOOLCHAIN,
        "bundle_profile": limits.profile,
        "max_file_bytes": limits.max_file_bytes or limits.max_source_bytes,
        "max_bundle_bytes": limits.max_source_bytes,
        "max_bundle_archive_bytes": limits.max_bundle_archive_bytes,
        "max_bundle_files": max_files,
        "max_bundle_decompressed_bytes": limits.max_decompressed_bytes,
        "allow_precompiled": limits.allow_precompiled,
        "max_subdir_depth": MAX_SUBDIR_DEPTH,
        "max_outside_closure": MAX_OUTSIDE_CLOSURE,
        "max_statement_chars": MAX_STATEMENT_CHARS,
        "min_cut_premises": MIN_CUT_PREMISES,
        "max_cut_premises": MAX_CUT_PREMISES,
        "max_cut_depth": MAX_CUT_DEPTH,
        # CLI preflight uses namespace hints. Authoritative checks use exact names.
        "always_allowed_import_prefixes": [*ALWAYS_ALLOWED_IMPORT_PREFIXES, *LIBRARY_HINTS],
        "lean_libraries": {name: {"revision": rev, "modules": count, "imports": LIBRARY_ROOTS[name],
                                  "catalog": f"https://ci.goldbach.tech/monitor/api/public/v1/libraries/{name}"}
                           for name, (rev, _, count) in PACKS.items()},
        "allowed_attr_pattern": ALLOWED_ATTR_RE.pattern,
        "allowed_set_option_pattern": ALLOWED_SET_OPTION_RE.pattern,
        "invisible_char_pattern": INVISIBLE_CHAR_RE.pattern,
        "forbidden_patterns": list(FORBIDDEN_PATTERNS),
        "harnesses": list(HARNESS_NAMES),
        "compile_profiles": ["auto", *COMPILE_PROFILES],
        "desk_slug_pattern": DYNAMIC_DESK_SLUG_RE.pattern,
        "max_desk_slug_length": MAX_DESK_SLUG_LENGTH,
        "max_desk_materials": MAX_DESK_MATERIALS,
        "max_dynamic_desks": MAX_DYNAMIC_DESKS,
        "default_task_points_base": DEFAULT_TASK_POINTS_BASE,
        "publish_max_task_points_base": PUBLISH_MAX_TASK_POINTS_BASE,
        "max_task_points_base": MAX_TASK_POINTS_BASE,
        "reserved_desk_slugs": sorted(RESERVED_DESK_SLUGS),
        "desk_launch_scope": "publish",
        "hard_flag_reason_min_chars": HARD_FLAG_REASON_MIN_CHARS,
        "hard_flag_reason_max_chars": HARD_FLAG_REASON_MAX_CHARS,
        "hard_flag_evidence_max_chars": HARD_FLAG_EVIDENCE_MAX_CHARS,
        "hard_flag_max_pending_per_user": HARD_FLAG_MAX_PENDING_PER_USER,
        "hard_flag_reward_points": HARD_FLAG_REWARD_POINTS,
        "hard_flag_review_scope": "publish",
        "task_rating_min_stars": TASK_RATING_MIN_STARS,
        "task_rating_max_stars": TASK_RATING_MAX_STARS,
        "task_rating_feedback_max_chars": TASK_RATING_FEEDBACK_MAX_CHARS,
        "verified_imports_sha256": verified_imports_sha256,
    }
