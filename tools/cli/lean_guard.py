"""Lean 证明本地静态守卫、保密包上传与防泄露钩子。

【设计意图】
在证明上传到核验服务器前先于本地拦截 `sorry`、禁用公理、双引号、非法导入与控制字符，避免贡献者误触封号红线，并将打包上传和 Git 防误推逻辑独立隔离。

【核心实现】
- `local_check_proof()`：执行与服务端一致的静态规则预检，提前暴露违规语法与超限体积。
- `write_bundle_gzip()`、`upload_private_bundle()`、`install_pre_push_hook()`：打包上传保密证明，并安装 pre-push 钩子防止未过审分支被意外推到公开仓。
"""

import gzip
import json
import re
import struct
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from .config import SITE
from .http_auth import NoRedirect, staging_auth_header


_GUARD_BOUND_L = r"(?<![A-Za-z0-9_])"


_GUARD_BOUND_R = r"(?![A-Za-z0-9_])"


_GUARD_FORBIDDEN = re.compile("".join([
    r'"|[«»]|simproc|builtin_|native|bv_decide|ofReduce|reduceNat|reduceBool',
    r"|" + _GUARD_BOUND_L + r"(?:Lean|System|IO|Elab|Meta|Lake|FS|Process|EIO)" + _GUARD_BOUND_R,
    r"|_root_" + _GUARD_BOUND_R + r"|RealWorld|BaseIO|include_str|notation|[A-Za-z0-9_]%|polyrith|initialize|run_cmd|run_tac|run_elab|run_meta|by_elab",
    r"|" + _GUARD_BOUND_L + r"elab|" + _GUARD_BOUND_L + r"macro|" + _GUARD_BOUND_L + r"syntax" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_L + r"attribute" + _GUARD_BOUND_R,
    r"|" + _GUARD_BOUND_L + r"axiom" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_R[:0] + _GUARD_BOUND_L + r"opaque" + _GUARD_BOUND_R + r"|unsafe|" + _GUARD_BOUND_L + r"partial" + _GUARD_BOUND_R + r"|sorry|" + _GUARD_BOUND_L + r"admit" + _GUARD_BOUND_R,
    r"|#[a-z_][a-z_]{2,}|implemented_by|extern",
    r"|`\([a-z]+\||\$\(|%\[|@\[|register_|declare_|lcProof|lcUnreachable|" + _GUARD_BOUND_L + r"infix|" + _GUARD_BOUND_L + r"prefix" + _GUARD_BOUND_R + r"|" + _GUARD_BOUND_L + r"postfix" + _GUARD_BOUND_R,
    r"|set_option|binder_predicate|unif_hint|^\s*add_\w+|unseal|compile_inductive|irreducible_def",
]), re.MULTILINE)


_GUARD_LIMIT_OPTION = re.compile(
    r"set_option (?:maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats) [0-9]+ in(?![A-Za-z0-9_])"
)


_GUARD_SIMP_ATTR = re.compile(r"@\[(?:local )?simp\]")


_GUARD_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


_GUARD_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


_GUARD_IMPORT_LINE = re.compile(r"^import ([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*)[ \t]*$")


_GUARD_IMPORT_WORD = re.compile(r"(?:^|[^A-Za-z0-9_])import(?:[^A-Za-z0-9_]|$)")


_GUARD_THEOREM_LINE = re.compile(r"^\s*(?:@\[(?:local )?simp\] )?(?:(?:private|protected) )?theorem ")


_COMMUNITY_MODULE = re.compile(r"Conjectures(?:\.[A-Z][A-Za-z0-9]*){2,}")


BUNDLE_MAGIC = b"GBDL\x01"


MAX_PROOF_BYTES = 128 * 1024
MAX_SUBDIR_DEPTH = 3


def local_check_proof(lean_bytes, gap, repo_root, *, bundle_modules=(), require_theorem=True):
    if not lean_bytes:
        raise SystemExit("REFUSED: the proof file is empty.")
    if len(lean_bytes) > MAX_PROOF_BYTES:
        raise SystemExit(
            f"REFUSED: the proof file exceeds {MAX_PROOF_BYTES} bytes (128 KiB). "
            "Split larger proofs into helper modules under <entry>/ and upload as a structured archive."
        )
    try:
        text = lean_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise SystemExit("REFUSED: the proof file is not valid UTF-8 text.") from None
    if "\0" in text:
        raise SystemExit("REFUSED: the proof file holds a NUL byte.")
    if _GUARD_CONTROL.search(text.replace("\r\n", "\n").replace("\n", "")):
        raise SystemExit("REFUSED: the proof file holds control characters.")
    if _GUARD_INVISIBLE.search(text):
        raise SystemExit("REFUSED: the proof file holds invisible or direction-changing characters.")

    allowed = set(gap.get("imports") or ())
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.strip() == "":
            idx += 1
            continue
        match = _GUARD_IMPORT_LINE.match(line)
        if not match:
            break
        mod = match.group(1)
        # These grh_show_term namespaces are part of the pinned package, like Mathlib.
        base_ok = mod in {"Mathlib", "Main", "Statements"} or mod.startswith(("Mathlib.", "Lib.", "New."))
        listed_ok = mod in allowed or (
            "ResearchSupport.GRH" in allowed and mod.startswith("ResearchSupport.GRHSource.")
        )
        community_ok = (
            bool(_COMMUNITY_MODULE.fullmatch(mod))
            and mod != gap.get("module")
            and not (bundle_modules and mod.startswith(gap["module"] + "."))
            and (repo_root / "lean" / Path(*mod.split("."))).with_suffix(".lean").is_file()
        )
        if not (mod in bundle_modules or base_ok or listed_ok or community_ok):
            raise SystemExit(
                f"REFUSED: line {idx + 1}: import {mod} is not allowed "
                "(use Mathlib, the pinned GRH modules, modules permitted by gap.imports, "
                "or verified community modules on main)."
            )
        idx += 1

    for rest_idx in range(idx, len(lines)):
        if _GUARD_IMPORT_WORD.search(lines[rest_idx]):
            raise SystemExit(
                f'REFUSED: line {rest_idx + 1}: the word "import" appears after the import header lines.'
            )

    theorems = 0
    for line_no, line in enumerate(lines, 1):
        cleaned = _GUARD_SIMP_ATTR.sub("", _GUARD_LIMIT_OPTION.sub("", line))
        bad = _GUARD_FORBIDDEN.search(cleaned)
        if bad:
            token = bad.group(0).strip()
            hint = " (use Nat.mod x y instead of %)" if re.match(r"^[A-Za-z0-9_]%$", token) else ""
            raise SystemExit(
                f'REFUSED: line {line_no}: "{token}" is not allowed in a proof file (code or comment){hint}.'
            )
        if _GUARD_THEOREM_LINE.match(line):
            theorems += 1
    if require_theorem and theorems == 0:
        raise SystemExit("REFUSED: the file holds no theorem declaration.")


def read_submission_sources(repo_root, base, head, gap, kind):
    raw = subprocess.check_output([
        "git", "diff", "--raw", "--no-renames", "--no-abbrev", "--ignore-submodules=none",
        "-z", base, head, "--",
    ], cwd=repo_root)
    fields = raw.decode("utf-8", "surrogateescape").split("\0")[:-1]
    changes = {path: meta.split() for meta, path in zip(fields[::2], fields[1::2])}
    entry = gap["file"]
    if len(changes) == 1 and entry in changes and changes[entry][-1] == "A":
        source = (repo_root / entry).read_bytes()
        local_check_proof(source, gap, repo_root)
        return {entry: source}
    if kind != "prove" or entry not in changes or not 2 <= len(changes) <= 64:
        raise SystemExit("The task branch must add the assigned Lean file and up to 63 helper files.")
    prefix = entry.removesuffix(".lean") + "/"
    for path, (_, mode, _, _, status) in changes.items():
        if (mode != "100644" or status != "A" or (path != entry and not path.startswith(prefix))
                or not re.fullmatch(r"lean/(?:[A-Z][A-Za-z0-9]*/)*[A-Z][A-Za-z0-9]*\.lean", path)):
            raise SystemExit(f"Unexpected change in proof folder submission: {path!r}")
        if path != entry and path[len(prefix):].count("/") > MAX_SUBDIR_DEPTH:
            raise SystemExit(f"Helper subdirectory depth exceeds {MAX_SUBDIR_DEPTH}: {path!r}")

    modules = {path.removeprefix("lean/").removesuffix(".lean").replace("/", ".") for path in changes}
    sources = {}
    imports_map = {}
    total = 0
    for path in sorted(changes):
        blob = changes[path][3]
        size = int(subprocess.check_output(["git", "cat-file", "-s", blob], cwd=repo_root))
        total += size
        if not 1 <= size <= MAX_PROOF_BYTES or total > 8 * 1024 * 1024:
            raise SystemExit(
                f"Proof folder exceeds source size limits (128 KiB/file, 8 MiB total) or contains an empty file: {path}"
            )
        source = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=repo_root)
        local_check_proof(source, gap, repo_root, bundle_modules=modules, require_theorem=path == entry)
        mod = path.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
        local_imps = []
        for raw_line in source.decode("utf-8").splitlines():
            if raw_line.strip() == "":
                continue
            m = _GUARD_IMPORT_LINE.match(raw_line)
            if not m:
                break
            if m.group(1) in modules:
                local_imps.append(m.group(1))
        imports_map[mod] = local_imps
        sources[path] = source

    entry_mod = entry.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
    visiting = set()
    done = set()

    def _visit(mod):
        if mod in visiting:
            raise SystemExit(f"REFUSED: import cycle involving {mod} in structured proof bundle.")
        if mod in done:
            return
        visiting.add(mod)
        for dep in imports_map.get(mod, ()):
            _visit(dep)
        visiting.remove(mod)
        done.add(mod)

    _visit(entry_mod)
    unreachable = sorted(modules - done)
    if unreachable:
        raise SystemExit(f"REFUSED: unreachable helper modules not imported from {entry_mod}: {unreachable}")
    return sources


def write_bundle_gzip(dest_gz, lean_bytes, *, files=(), sources=None):
    with dest_gz.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0) as gz:
            if files:
                gz.write(b"GBDL\x02" + struct.pack("<I", len(files)))
                for item in files:
                    path = item["path"].encode("utf-8")
                    gz.write(struct.pack("<I", len(path)) + path)
                    gz.write(bytes.fromhex(item["sha256"]) + struct.pack("<I", item["bytes"]))
                    gz.write(sources[item["path"]])
                return
            gz.write(BUNDLE_MAGIC)
            gz.write(struct.pack("<I", len(lean_bytes)))
            gz.write(lean_bytes)
            gz.write(struct.pack("<I", 0))


def upload_private_bundle(upload_url, upload_ticket, bundle_gz_path):
    total_size = bundle_gz_path.stat().st_size
    if total_size > 128 * 1024 * 1024:
        raise SystemExit(
            f"Compressed submission bundle ({total_size / (1024 * 1024):.1f} MiB) exceeds the 128 MiB upload limit."
        )
    headers = {
        "Content-Type": "application/gzip",
        "Content-Length": str(total_size),
        "X-Goldbach-Upload-Ticket": upload_ticket,
    }
    staging_auth = staging_auth_header()
    if staging_auth and isinstance(upload_url, str) and upload_url.startswith(SITE + "/"):
        headers["X-Goldbach-Staging-Auth"] = staging_auth
    with bundle_gz_path.open("rb") as body_stream:
        request = urllib.request.Request(
            upload_url,
            data=body_stream,
            method="PUT",
            headers=headers,
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=300) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                detail = json.loads(error.read(4096)).get("error", "upload_failed")
            except Exception:
                detail = f"HTTP {error.code}"
            raise SystemExit(f"Private bundle upload failed ({error.code}): {detail}") from None
        except (urllib.error.URLError, TimeoutError) as error:
            reason = getattr(error, "reason", error)
            raise SystemExit(f"Could not upload proof bundle to verification server: {reason}") from None


def install_pre_push_hook(git_dir):
    hooks_dir = git_dir / "hooks"
    hook_path = hooks_dir / "pre-push"
    if hook_path.exists():
        return
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(
            "#!/bin/sh\n"
            "# Installed by goldbach.py claim to keep unaccepted proofs confidential.\n"
            "if [ \"${GOLDBACH_ALLOW_PUBLIC_PUSH:-0}\" = \"1\" ]; then exit 0; fi\n"
            "remote_url=\"$2\"\n"
            "case \"$remote_url\" in\n"
            "  *github.com*)\n"
            "    while read local_ref local_sha remote_ref remote_sha; do\n"
            "      case \"$local_ref\" in\n"
            "        refs/heads/goldbach/*)\n"
            "          echo \"Blocked push of unverified proof branch '$local_ref' to GitHub.\" >&2\n"
            "          echo \"Submit confidentially with: python tools/goldbach.py submit --model <MODEL> --harness <HARNESS>\" >&2\n"
            "          echo \"(Set GOLDBACH_ALLOW_PUBLIC_PUSH=1 only if intentionally opening a public PR.)\" >&2\n"
            "          exit 1\n"
            "          ;;\n"
            "      esac\n"
            "    done\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n",
            encoding="utf-8",
        )
        hook_path.chmod(0o755)
    except OSError:
        pass
