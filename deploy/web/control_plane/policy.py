"""Unified validation policy and static Lean guardrails shared by server, CLI, and workers.

Single source of truth served via GET /api/v1/policy so clients never drift from server rules.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any

POLICY_VERSION = "v3.2"
LEAN_TOOLCHAIN = "leanprover/lean4:v4.36.0"

MAX_FILE_BYTES = 128 * 1024            # 128 KiB per Lean file (split larger proofs into structured bundles)
MAX_BUNDLE_BYTES = 16 * 1024 * 1024    # 16 MiB total for folder/archive submissions
MAX_BUNDLE_FILES = 128                 # Up to 128 .lean files per submission
MAX_SUBDIR_DEPTH = 3                   # Up to 3 subdirectory levels under entry[:-5]/
MAX_OUTSIDE_CLOSURE = 128              # Transitive external Conjectures.* closure cap
MAX_STATEMENT_CHARS = 8000
MAX_CUT_PREMISES = 4
MIN_CUT_PREMISES = 2
MAX_CUT_DEPTH = 8
MAX_LIVE_CUTS_PER_PARENT = 3

COMPILE_PROFILES = (
    "8j4t",
    "8j2t",
    "8j1t",
    "4j4t",
    "4j2t",
    "4j1t",
    "2j2t",
    "2j1t",
    "1j1t",
)


def normalize_compile_profile(raw: Any) -> str:
    """Validate optional user compile_profile ceiling; returns '' for None/''/'auto'."""
    if raw is None:
        return ""
    val = str(raw).strip().lower()
    if not val or val == "auto":
        return ""
    if val not in COMPILE_PROFILES:
        allowed = ", ".join(["auto", *COMPILE_PROFILES])
        raise ValueError(f"invalid compile_profile {raw!r}; allowed: {allowed}")
    return val

TASK_ID_RE = re.compile(r"^L-[a-z0-9]+(?:-[a-z0-9]+)*$")
DESK_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
ROUTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PROOF_MODULE_RE = re.compile(r"^Conjectures(?:\.[A-Z][A-Za-z0-9_]*){2,6}$")
MODULE_RE = PROOF_MODULE_RE
HELPER_RELPATH_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*(?:/[A-Z][A-Za-z0-9_]*)*\.lean$")
IMPORT_LINE_RE = re.compile(r"^\s*import\s+([A-Za-z0-9_.]+)\s*$")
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


def extract_theorem_name(source: str, fallback_module: str) -> str:
    """Extract the last top-level theorem identifier from Lean source (qualified if needed)."""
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
    r"set_option\s+(?:maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats)\s+\d+\s+in\b"
)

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
    in_block_comment = False
    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        stripped = raw_line.strip()
        if in_block_comment:
            if "-/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/-"):
            if "-/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("--"):
            continue
        m = IMPORT_LINE_RE.match(raw_line)
        if m:
            if not in_header:
                errors.append(f"line {lineno}: import statement must appear only in file header")
            else:
                imports.append(m.group(1))
        else:
            in_header = False
            if re.match(r"^\s*import\b", raw_line):
                errors.append(f"line {lineno}: malformed or body import statement")
    return imports, errors


def is_import_allowed(
    mod: str,
    *,
    task_imports: set[str],
    verified_modules: set[str],
    bundle_modules: set[str],
) -> bool:
    if mod in bundle_modules or mod in task_imports or mod in verified_modules:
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


def static_guard_files(
    files: dict[str, bytes],
    *,
    entry_file: str,
    kind: str,
    task_imports: list[str] | set[str],
    verified_modules: set[str],
) -> dict[str, Any]:
    """Run deterministic static guardrails across a single-file or folder submission.

    Returns {"ok": bool, "errors": [...], "imports": [...], "uses_grh": bool, "total_bytes": int}.
    """
    errors: list[str] = []
    if not files:
        return {"ok": False, "errors": ["submission contains no files"], "imports": [], "uses_grh": False, "total_bytes": 0}
    if len(files) > MAX_BUNDLE_FILES:
        errors.append(f"too many files ({len(files)} > {MAX_BUNDLE_FILES})")
    if kind not in ("prove", "refute") and len(files) > 1:
        errors.append(f"kind={kind!r} supports only a single Lean file")
    if entry_file not in files:
        errors.append(f"missing entry file {entry_file!r}")

    entry_prefix = entry_file[:-len(".lean")] + "/" if entry_file.endswith(".lean") else ""
    total_bytes = 0
    bundle_modules: set[str] = set()
    for relpath, content in files.items():
        if not isinstance(content, (bytes, bytearray)):
            errors.append(f"{relpath}: content must be bytes")
            continue
        size = len(content)
        total_bytes += size
        if size == 0:
            errors.append(f"{relpath}: file is empty")
        if size > MAX_FILE_BYTES:
            errors.append(
                f"{relpath}: exceeds {MAX_FILE_BYTES} bytes (128 KiB) ({size} bytes); "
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

    if total_bytes > MAX_BUNDLE_BYTES:
        errors.append(f"total bundle size {total_bytes} exceeds {MAX_BUNDLE_BYTES} bytes")

    allowed_task_imports = set(task_imports)
    all_external_imports: set[str] = set()
    bundle_imports: dict[str, list[str]] = {}
    uses_grh = False

    for relpath, raw in sorted(files.items()):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{relpath}: invalid UTF-8 ({exc})")
            continue
        if INVISIBLE_CHAR_RE.search(text):
            errors.append(f"{relpath}: contains forbidden control or invisible Unicode characters")
        imports, imp_errors = extract_imports(text)
        for e in imp_errors:
            errors.append(f"{relpath}: {e}")
        try:
            cur_mod = relpath_to_module(relpath)
        except ValueError:
            cur_mod = ""
        if cur_mod:
            bundle_imports[cur_mod] = [m for m in imports if m in bundle_modules]
        for mod in imports:
            if not is_import_allowed(
                mod,
                task_imports=allowed_task_imports,
                verified_modules=verified_modules,
                bundle_modules=bundle_modules,
            ):
                errors.append(f"{relpath}: import {mod!r} is not in allowed Mathlib/GRH/verified/bundle imports")
            if mod not in bundle_modules:
                all_external_imports.add(mod)
            if any(mod == p or (p.endswith(".") and mod.startswith(p)) for p in GRH_IMPORT_PREFIXES):
                uses_grh = True

        cleaned = ALLOWED_SET_OPTION_RE.sub("", ALLOWED_ATTR_RE.sub("", text))
        match = FORBIDDEN_RE.search(cleaned)
        if match:
            errors.append(f"{relpath}: forbidden syntax/identifier {match.group(0)!r}")

        if relpath == entry_file and not THEOREM_DECL_RE.search(text):
            errors.append(f"{relpath}: entry file must declare at least one theorem")

    # Structured bundle DAG checks: reject internal import cycles and unreachable helper islands.
    if len(bundle_modules) > 1 and entry_file in files:
        try:
            entry_mod = relpath_to_module(entry_file)
        except ValueError:
            entry_mod = ""
        if entry_mod and entry_mod in bundle_modules:
            visiting: set[str] = set()
            done: set[str] = set()

            def _visit_local(node: str) -> None:
                if node in visiting:
                    errors.append(f"import cycle involving {node}")
                    return
                if node in done:
                    return
                visiting.add(node)
                for dep in bundle_imports.get(node, ()):
                    _visit_local(dep)
                visiting.remove(node)
                done.add(node)

            _visit_local(entry_mod)
            unreachable = sorted(bundle_modules - done)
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


def export_policy_document(verified_imports_sha256: str) -> dict[str, Any]:
    return {
        "policy_version": POLICY_VERSION,
        "lean_toolchain": LEAN_TOOLCHAIN,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_bundle_bytes": MAX_BUNDLE_BYTES,
        "max_bundle_files": MAX_BUNDLE_FILES,
        "max_subdir_depth": MAX_SUBDIR_DEPTH,
        "max_outside_closure": MAX_OUTSIDE_CLOSURE,
        "max_statement_chars": MAX_STATEMENT_CHARS,
        "min_cut_premises": MIN_CUT_PREMISES,
        "max_cut_premises": MAX_CUT_PREMISES,
        "max_cut_depth": MAX_CUT_DEPTH,
        "always_allowed_import_prefixes": list(ALWAYS_ALLOWED_IMPORT_PREFIXES),
        "allowed_attr_pattern": ALLOWED_ATTR_RE.pattern,
        "allowed_set_option_pattern": ALLOWED_SET_OPTION_RE.pattern,
        "invisible_char_pattern": INVISIBLE_CHAR_RE.pattern,
        "forbidden_patterns": list(FORBIDDEN_PATTERNS),
        "harnesses": list(HARNESS_NAMES),
        "compile_profiles": ["auto", *COMPILE_PROFILES],
        "verified_imports_sha256": verified_imports_sha256,
    }
