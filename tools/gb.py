#!/usr/bin/env python3
"""Goldbach v3 standalone CLI — zero external dependencies, zero legacy coupling.

Submit single-file or folder Lean 4 proofs, manage dynamic tasks/splits, and inspect
verification verdicts directly against Goldbach v3 (no gh CLI, no local git repo required).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen

DEFAULT_URL = "https://www.goldbach.tech"

IMPORT_LINE_RE = re.compile(r"^\s*import\s+([A-Za-z0-9_.]+)\s*$")
THEOREM_DECL_RE = re.compile(r"(?m)^\s*(?:private\s+|protected\s+)?theorem\s+[A-Za-z0-9_']+")
ALLOWED_ATTR_RE = re.compile(r"@\[(?:local\s+)?simp\]")
ALLOWED_SET_OPTION_RE = re.compile(
    r"set_option\s+(?:maxRecDepth|maxHeartbeats|synthInstance\.maxSize|synthInstance\.maxHeartbeats)\s+\d+\s+in\b"
)
INVISIBLE_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    d = base / "goldbach-v3"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    d = base / "goldbach-v3"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_config() -> dict[str, Any]:
    p = config_dir() / "config.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg: dict[str, Any]) -> Path:
    p = config_dir() / "config.json"
    p.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_socket: str, timeout: float = 60.0):
        super().__init__("localhost", timeout=timeout)
        self._unix_socket = unix_socket

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._unix_socket)
        self.sock = sock


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(f"HTTP {status} ({code}): {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class Client:
    def __init__(self, base_url: str, token: str = "", unix_socket: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.unix_socket = unix_socket.strip()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 60.0,
    ) -> Any:
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean_params:
                path = f"{path}?{urlencode(clean_params)}"
        headers: dict[str, str] = {"User-Agent": "gb-cli/3.0"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body: bytes | None = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif content_type:
            headers["Content-Type"] = content_type

        if self.unix_socket:
            conn = UnixHTTPConnection(self.unix_socket, timeout=timeout)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                raw = resp.read()
                ctype = resp.getheader("Content-Type") or ""
            finally:
                conn.close()
        else:
            url = self.base_url + path
            req = Request(url, data=body, headers=headers, method=method)
            host = urlparse(url).hostname or ""
            opener = build_opener(ProxyHandler({})) if host in ("127.0.0.1", "localhost", "::1") else None
            try:
                ctx = opener.open(req, timeout=timeout) if opener else urlopen(req, timeout=timeout)
                with ctx as resp:
                    status = resp.status
                    raw = resp.read()
                    ctype = resp.headers.get("Content-Type") or ""
            except HTTPError as err:
                status = err.code
                raw = err.read()
                ctype = err.headers.get("Content-Type") or ""
            except URLError as err:
                raise SystemExit(f"Connection failed ({url}): {err.reason}")

        parsed: Any = None
        if "json" in ctype or raw.startswith((b"{", b"[")):
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                parsed = None
        if status >= 400:
            if isinstance(parsed, dict):
                raise ApiError(
                    status,
                    str(parsed.get("error", "http_error")),
                    str(parsed.get("message", raw.decode("utf-8", "replace"))),
                    parsed.get("details"),
                )
            raise ApiError(status, "http_error", raw.decode("utf-8", "replace")[:400])
        return parsed if parsed is not None else raw


def build_client(args: argparse.Namespace) -> Client:
    cfg = load_config()
    url = getattr(args, "url", None) or os.environ.get("GB_URL") or cfg.get("url") or DEFAULT_URL
    token = getattr(args, "token", None) or os.environ.get("GB_TOKEN") or cfg.get("token") or ""
    sock = getattr(args, "unix_socket", None) or os.environ.get("GB_UNIX_SOCKET") or cfg.get("unix_socket") or ""
    return Client(url, token=token, unix_socket=sock)


def collect_submission_files(source_path: Path, entry_file: str) -> dict[str, bytes]:
    """Read either a single .lean file or a directory of .lean files into {relpath: bytes}."""
    p = source_path.resolve()
    if not p.exists():
        raise SystemExit(f"Path does not exist: {source_path}")
    if p.is_file():
        return {entry_file: p.read_bytes()}

    # Directory mode: support either (a) dir containing <Entry>.lean + <Entry>/*.lean,
    # or (b) dir containing root entry file matching Path(entry_file).name + sibling helper .lean files
    entry_name = Path(entry_file).name
    entry_stem = Path(entry_file).stem
    entry_prefix = entry_file[:-len(".lean")] + "/"

    lean_files = sorted(f for f in p.rglob("*.lean") if f.is_file())
    if not lean_files:
        raise SystemExit(f"No .lean files found under {source_path}")

    files: dict[str, bytes] = {}
    root_entry = p / entry_name
    if root_entry.is_file():
        files[entry_file] = root_entry.read_bytes()
        for f in lean_files:
            if f == root_entry:
                continue
            rel = f.relative_to(p).as_posix()
            if rel.startswith(entry_stem + "/"):
                rel = rel[len(entry_stem) + 1 :]
            files[entry_prefix + rel] = f.read_bytes()
    else:
        # Check if user passed a repo root containing exact entry_file
        exact = p / entry_file
        if exact.is_file():
            files[entry_file] = exact.read_bytes()
            helper_dir = exact.with_suffix("")
            if helper_dir.is_dir():
                for f in sorted(helper_dir.rglob("*.lean")):
                    if f.is_file():
                        files[f.relative_to(p).as_posix()] = f.read_bytes()
        else:
            raise SystemExit(
                f"Directory {source_path} must contain {entry_name} (entry file) or {entry_file}"
            )
    return files


def pack_gbdl_v2(files: dict[str, bytes]) -> bytes:
    buf = bytearray(b"GBDL\x02")
    buf.extend(struct.pack("<I", len(files)))
    for relpath in sorted(files.keys()):
        raw = files[relpath]
        pb = relpath.encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        buf.extend(struct.pack("<I", len(pb)))
        buf.extend(pb)
        buf.extend(digest)
        buf.extend(struct.pack("<I", len(raw)))
        buf.extend(raw)
    return gzip.compress(bytes(buf), compresslevel=6)


def local_preflight(
    files: dict[str, bytes],
    *,
    entry_file: str,
    kind: str,
    task_imports: list[str],
    policy_doc: dict[str, Any],
    verified_modules: set[str],
) -> list[str]:
    """Client-side preflight driven dynamically by GET /api/v1/policy."""
    errors: list[str] = []
    max_file = int(policy_doc.get("max_file_bytes", 128 * 1024))
    max_bundle = int(policy_doc.get("max_bundle_bytes", 8 * 1024 * 1024))
    max_files = int(policy_doc.get("max_bundle_files", 64))
    max_subdir_depth = int(policy_doc.get("max_subdir_depth", 3))
    max_closure = int(policy_doc.get("max_outside_closure", 32))
    prefixes = tuple(policy_doc.get("always_allowed_import_prefixes") or ("Mathlib", "Main", "Statements", "Lib.", "New.", "ResearchSupport.Defs"))
    forb_re = re.compile("|".join(policy_doc.get("forbidden_patterns") or [])) if policy_doc.get("forbidden_patterns") else None
    attr_re = re.compile(policy_doc["allowed_attr_pattern"]) if policy_doc.get("allowed_attr_pattern") else ALLOWED_ATTR_RE
    opt_re = re.compile(policy_doc["allowed_set_option_pattern"]) if policy_doc.get("allowed_set_option_pattern") else ALLOWED_SET_OPTION_RE
    invis_re = re.compile(policy_doc["invisible_char_pattern"]) if policy_doc.get("invisible_char_pattern") else INVISIBLE_CHAR_RE

    if len(files) > max_files:
        errors.append(f"too many files ({len(files)} > {max_files})")
    if kind != "prove" and len(files) > 1:
        errors.append(f"kind={kind} only accepts a single file")
    total = sum(len(v) for v in files.values())
    if total > max_bundle:
        errors.append(f"total size {total} exceeds {max_bundle}")

    entry_prefix = entry_file[:-len(".lean")] + "/" if entry_file.endswith(".lean") else ""
    bundle_mods = {
        ".".join(Path(p).with_suffix("").parts[1:])
        for p in files
        if Path(p).parts[:1] == ("lean",) and p.endswith(".lean")
    }
    task_imp_set = set(task_imports)
    ext_community: set[str] = set()
    local_imports: dict[str, list[str]] = {}

    for relpath, raw in sorted(files.items()):
        if not raw:
            errors.append(f"{relpath}: empty file")
            continue
        if len(raw) > max_file:
            errors.append(
                f"{relpath}: exceeds {max_file} bytes (128 KiB); split into helper modules under {entry_prefix or '<entry>/'}"
            )
        if relpath != entry_file and entry_prefix and relpath.startswith(entry_prefix):
            sub = relpath[len(entry_prefix):]
            if sub.count("/") > max_subdir_depth:
                errors.append(f"{relpath}: helper subdirectory depth exceeds {max_subdir_depth}")
        cur_mod = ".".join(Path(relpath).with_suffix("").parts[1:]) if Path(relpath).parts[:1] == ("lean",) and relpath.endswith(".lean") else ""
        if cur_mod:
            local_imports[cur_mod] = []
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{relpath}: invalid UTF-8 ({exc})")
            continue
        if invis_re.search(text):
            errors.append(f"{relpath}: contains forbidden control/invisible chars")

        in_header = True
        in_block = False
        for lineno, line in enumerate(text.splitlines(), start=1):
            st = line.strip()
            if in_block:
                if "-/" in st:
                    in_block = False
                continue
            if st.startswith("/-"):
                if "-/" not in st[2:]:
                    in_block = True
                continue
            if not st or st.startswith("--"):
                continue
            m = IMPORT_LINE_RE.match(line)
            if m:
                if not in_header:
                    errors.append(f"{relpath}:{lineno}: import must be in file header")
                else:
                    mod = m.group(1)
                    allowed = (
                        mod in bundle_mods
                        or mod in task_imp_set
                        or mod in verified_modules
                        or mod == "Mathlib"
                        or mod.startswith("Mathlib.")
                        or any((mod.startswith(p) if p.endswith(".") else mod == p) for p in prefixes)
                        or ("ResearchSupport.GRH" in task_imp_set and mod.startswith("ResearchSupport.GRHSource."))
                    )
                    if not allowed:
                        errors.append(f"{relpath}:{lineno}: import {mod!r} is not allowed")
                    if cur_mod and mod in bundle_mods:
                        local_imports[cur_mod].append(mod)
                    if mod.startswith("Conjectures.") and mod not in bundle_mods:
                        ext_community.add(mod)
            else:
                in_header = False

        if forb_re:
            cleaned = opt_re.sub("", attr_re.sub("", text))
            hit = forb_re.search(cleaned)
            if hit:
                errors.append(f"{relpath}: forbidden token {hit.group(0)!r}")
        if relpath == entry_file and not THEOREM_DECL_RE.search(text):
            errors.append(f"{relpath}: missing theorem declaration")

    if len(bundle_mods) > 1 and entry_file in files and Path(entry_file).parts[:1] == ("lean",):
        entry_mod = ".".join(Path(entry_file).with_suffix("").parts[1:])
        visiting: set[str] = set()
        done: set[str] = set()

        def _visit(node: str) -> None:
            if node in visiting:
                errors.append(f"import cycle involving {node}")
                return
            if node in done:
                return
            visiting.add(node)
            for dep in local_imports.get(node, ()):
                _visit(dep)
            visiting.remove(node)
            done.add(node)

        _visit(entry_mod)
        unreachable = sorted(bundle_mods - done)
        if unreachable:
            errors.append(f"unreachable helper modules not imported from {entry_mod}: {unreachable}")

    if len(ext_community) > max_closure:
        errors.append(f"community imports ({len(ext_community)}) exceed cap {max_closure}")
    return errors


def record_local_submission(entry: dict[str, Any]) -> None:
    p = state_dir() / "submissions.jsonl"
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------
# Subcommand handlers
# ------------------------------------------------------------------

def cmd_login(args: argparse.Namespace) -> None:
    cfg = load_config()
    url = args.url or cfg.get("url") or DEFAULT_URL
    sock = args.unix_socket or ""
    client = Client(url, token=args.token, unix_socket=sock)
    who = client.request("GET", "/api/v1/whoami")
    cfg.update({"url": url.rstrip("/"), "token": args.token.strip(), "unix_socket": sock, "handle": who["handle"]})
    path = save_config(cfg)
    print(f"Logged in as {who['handle']} (scopes={','.join(who['scopes'])}) -> saved to {path}")


def cmd_whoami(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/whoami"), indent=2, ensure_ascii=False))


def cmd_tasks(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "GET",
        "/api/v1/tasks",
        params={
            "desk": args.desk,
            "status": args.status,
            "ready_only": "1" if args.ready else "",
            "q": args.query,
            "limit": args.limit,
            "offset": args.offset,
        },
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    print(f"Tasks: {len(res['tasks'])} / {res['total']} (desk={args.desk or 'all'}, status={args.status})")
    for t in res["tasks"]:
        zh = (t.get("plain_statement") or {}).get("zh") or (t.get("plain_statement") or {}).get("en") or ""
        snippet = zh.replace("\n", " ")[:72]
        print(f"  {t['id']:42s} [{t['desk']:10s}] {t['points']:4d}pt  {t['readiness']:15s}  {snippet}")


def cmd_show(args: argparse.Namespace) -> None:
    client = build_client(args)
    t = client.request("GET", f"/api/v1/tasks/{args.task_id}")
    print(json.dumps(t, indent=2, ensure_ascii=False))


def cmd_prepare(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    if args.out:
        out_path = Path(args.out)
        if out_path.is_dir():
            out_path = out_path / Path(res["target_file"]).name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(res["template"], encoding="utf-8")
        print(f"Wrote template to {out_path} (module={res['target_module']})")
    else:
        print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_check(args: argparse.Namespace) -> None:
    client = build_client(args)
    prep = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    pol = client.request("GET", "/api/v1/policy")
    verified = set((client.request("GET", "/verified-imports.json") or {}).keys())
    files = collect_submission_files(Path(args.path), prep["target_file"])
    errs = local_preflight(
        files,
        entry_file=prep["target_file"],
        kind=args.kind,
        task_imports=prep["task"].get("imports") or [],
        policy_doc=pol,
        verified_modules=verified,
    )
    if errs:
        print("PREFLIGHT FAILED:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        raise SystemExit(1)
    print(f"PREFLIGHT OK ({len(files)} file(s), {sum(len(v) for v in files.values())} bytes, target={prep['target_module']})")


def _wait_submission(client: Client, sub_id: str, *, poll_interval: float = 2.0, as_json: bool = False) -> dict[str, Any]:
    last_state = None
    while True:
        sub = client.request("GET", f"/api/v1/submissions/{sub_id}")
        stage = (sub.get("job") or {}).get("stage", sub["state"])
        if not as_json and (sub["state"], stage) != last_state:
            print(f"  [{time.strftime('%H:%M:%S')}] {sub_id} state={sub['state']} stage={stage}", flush=True)
            last_state = (sub["state"], stage)
        if sub["state"] in ("accepted", "rejected", "error", "cancelled", "superseded"):
            return sub
        time.sleep(poll_interval)


def cmd_submit(args: argparse.Namespace) -> None:
    client = build_client(args)
    prep = client.request("POST", "/api/v1/prepare", json_body={"task_id": args.task_id, "kind": args.kind})
    pol = client.request("GET", "/api/v1/policy")
    verified = set((client.request("GET", "/verified-imports.json") or {}).keys())
    files = collect_submission_files(Path(args.path), prep["target_file"])

    if not args.skip_preflight:
        errs = local_preflight(
            files,
            entry_file=prep["target_file"],
            kind=args.kind,
            task_imports=prep["task"].get("imports") or [],
            policy_doc=pol,
            verified_modules=verified,
        )
        if errs:
            print("LOCAL PREFLIGHT FAILED:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            raise SystemExit(1)

    if len(files) > 1 or sum(len(v) for v in files.values()) > 256 * 1024:
        gz_payload = pack_gbdl_v2(files)
        res = client.request(
            "POST",
            "/api/v1/submissions",
            params={
                "task_id": args.task_id,
                "kind": args.kind,
                "model": args.model,
                "harness": args.harness,
                "harness_version": args.harness_version,
            },
            raw_body=gz_payload,
            content_type="application/gzip",
        )
    else:
        res = client.request(
            "POST",
            "/api/v1/submissions",
            json_body={
                "task_id": args.task_id,
                "kind": args.kind,
                "model": args.model,
                "harness": args.harness,
                "harness_version": args.harness_version,
                "files": [
                    {"path": rel, "content": raw.decode("utf-8")}
                    for rel, raw in sorted(files.items())
                ],
            },
        )

    record_local_submission({"submitted_at": int(time.time()), **res})
    if not args.wait:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return

    if not args.json:
        print(f"Submitted {res['submission_id']} ({res['file_count']} file(s), {res['total_bytes']} bytes) -> waiting...")
    final = _wait_submission(client, res["submission_id"], poll_interval=args.poll_interval, as_json=args.json)
    if args.json:
        print(json.dumps(final, indent=2, ensure_ascii=False))
    else:
        print(f"RESULT: {final['state'].upper()} (points={final['points_awarded']}, elapsed={final['elapsed_ms']}ms)")
        if final.get("diagnostic"):
            print(f"DIAGNOSTIC:\n{final['diagnostic']}")
    if final["state"] != "accepted":
        raise SystemExit(2)


def cmd_status(args: argparse.Namespace) -> None:
    client = build_client(args)
    if args.wait:
        sub = _wait_submission(client, args.submission_id, poll_interval=args.poll_interval, as_json=args.json)
    else:
        sub = client.request("GET", f"/api/v1/submissions/{args.submission_id}")
    print(json.dumps(sub, indent=2, ensure_ascii=False))


def cmd_cancel(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("POST", f"/api/v1/submissions/{args.submission_id}/cancel"), indent=2))


def cmd_task_add(args: argparse.Namespace) -> None:
    client = build_client(args)
    if args.file:
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        if isinstance(payload, list):
            payload = {"desk": args.desk or "goldbach", "tasks": payload}
        elif args.desk and "desk" not in payload and "problem" not in payload:
            payload["desk"] = args.desk
    else:
        if not (args.desk and args.id and args.statement):
            raise SystemExit("Either --file or (--desk, --id, --statement) is required")
        payload = {
            "desk": args.desk,
            "id": args.id,
            "route_id": args.route or "default",
            "statement": args.statement,
            "plain_statement": {"zh": args.zh or "", "en": args.en or ""},
            "brief": {"zh": args.brief_zh or "", "en": args.brief_en or ""},
            "source": args.source or "",
            "program": args.program or "",
            "depends_on": [x.strip() for x in (args.depends_on or "").split(",") if x.strip()],
            "imports": [x.strip() for x in (args.imports or "").split(",") if x.strip()],
        }

    res = client.request(
        "POST",
        "/api/v1/tasks",
        params={
            "skip_lean_check": "1" if args.skip_lean_check else "",
            "dry_run": "1" if args.dry_run else "",
        },
        json_body=payload,
    )
    if args.wait and res.get("status") == "checking" and res.get("job_id"):
        jid = res["job_id"]
        while True:
            job = client.request("GET", f"/api/v1/jobs/{jid}")
            if job["state"] in ("completed", "failed", "cancelled"):
                print(json.dumps(job, indent=2, ensure_ascii=False))
                if (job.get("result") or {}).get("verdict") != "accepted":
                    raise SystemExit(2)
                return
            time.sleep(1.5)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_task_update(args: argparse.Namespace) -> None:
    client = build_client(args)
    patch: dict[str, Any] = {}
    if args.route is not None:
        patch["route_id"] = args.route
    if args.brief_zh is not None or args.brief_en is not None:
        patch["brief"] = {"zh": args.brief_zh or "", "en": args.brief_en or ""}
    if args.imports is not None:
        patch["imports"] = [x.strip() for x in args.imports.split(",") if x.strip()]
    if args.source is not None:
        patch["source"] = args.source
    print(json.dumps(client.request("PATCH", f"/api/v1/tasks/{args.task_id}", json_body=patch), indent=2, ensure_ascii=False))


def cmd_task_close(args: argparse.Namespace) -> None:
    client = build_client(args)
    action = "close" if args.action == "close" else "reopen"
    res = client.request("POST", f"/api/v1/tasks/{args.task_id}/{action}", json_body={"reason": getattr(args, "reason", "")})
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_route_add(args: argparse.Namespace) -> None:
    client = build_client(args)
    res = client.request(
        "POST",
        "/api/v1/routes",
        json_body={
            "desk": args.desk,
            "id": args.id,
            "title_zh": args.title_zh,
            "title_en": args.title_en,
            "description_zh": args.desc_zh or "",
            "description_en": args.desc_en or "",
            "feeds": [x.strip() for x in (args.feeds or "").split(",") if x.strip()],
        },
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_workers(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/workers"), indent=2, ensure_ascii=False))


def cmd_rankings(args: argparse.Namespace) -> None:
    client = build_client(args)
    print(json.dumps(client.request("GET", "/api/v1/rankings", params={"limit": args.limit}), indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gb", description="Goldbach v3 zero-dependency submission & task CLI")
    p.add_argument("--url", help=f"Server URL (default: {DEFAULT_URL} or GB_URL)")
    p.add_argument("--token", help="Bearer API token (or GB_TOKEN)")
    p.add_argument("--unix-socket", help="Direct Unix domain socket path on server host")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Save server URL and bearer token locally")
    p_login.add_argument("--token", required=True)
    p_login.set_defaults(func=cmd_login)

    p_who = sub.add_parser("whoami", help="Verify current token & scopes")
    p_who.set_defaults(func=cmd_whoami)

    p_tasks = sub.add_parser("tasks", help="List tasks")
    p_tasks.add_argument("--desk", default="")
    p_tasks.add_argument("--status", default="open", choices=["open", "proved", "refuted", "closed", "all"])
    p_tasks.add_argument("--ready", action="store_true")
    p_tasks.add_argument("-q", "--query", default="")
    p_tasks.add_argument("--limit", type=int, default=30)
    p_tasks.add_argument("--offset", type=int, default=0)
    p_tasks.add_argument("--json", action="store_true")
    p_tasks.set_defaults(func=cmd_tasks)

    p_show = sub.add_parser("show", help="Show full detail for a task")
    p_show.add_argument("task_id")
    p_show.set_defaults(func=cmd_show)

    p_prep = sub.add_parser("prepare", help="Get target module/file and starter template")
    p_prep.add_argument("task_id")
    p_prep.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_prep.add_argument("--out", help="Write starter .lean file to path or directory")
    p_prep.set_defaults(func=cmd_prepare)

    p_chk = sub.add_parser("check", help="Run local static preflight against server policy")
    p_chk.add_argument("task_id")
    p_chk.add_argument("path", help="Single .lean file or proof directory")
    p_chk.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_chk.set_defaults(func=cmd_check)

    p_sub = sub.add_parser("submit", help="One-step submit a .lean file or proof directory")
    p_sub.add_argument("task_id")
    p_sub.add_argument("path", help="Single .lean file or proof directory")
    p_sub.add_argument("--kind", default="prove", choices=["prove", "refute", "cut"])
    p_sub.add_argument("--model", default="unknown")
    p_sub.add_argument("--harness", default="custom-agent")
    p_sub.add_argument("--harness-version", default="")
    p_sub.add_argument("--skip-preflight", action="store_true")
    p_sub.add_argument("--wait", action="store_true", help="Wait until verification finishes")
    p_sub.add_argument("--poll-interval", type=float, default=2.0)
    p_sub.add_argument("--json", action="store_true")
    p_sub.set_defaults(func=cmd_submit)

    p_st = sub.add_parser("status", help="Inspect submission status")
    p_st.add_argument("submission_id")
    p_st.add_argument("--wait", action="store_true")
    p_st.add_argument("--poll-interval", type=float, default=2.0)
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_can = sub.add_parser("cancel", help="Cancel a queued submission")
    p_can.add_argument("submission_id")
    p_can.set_defaults(func=cmd_cancel)

    p_task = sub.add_parser("task", help="Publish, update, or close tasks (zero-PR)")
    tsub = p_task.add_subparsers(dest="tcmd", required=True)

    p_tadd = tsub.add_parser("add", help="Publish one or more tasks")
    p_tadd.add_argument("--file", help="JSON file containing single task or {desk, tasks:[...]}")
    p_tadd.add_argument("--desk", default="")
    p_tadd.add_argument("--route", default="default")
    p_tadd.add_argument("--id", default="")
    p_tadd.add_argument("--statement", default="")
    p_tadd.add_argument("--zh", default="")
    p_tadd.add_argument("--en", default="")
    p_tadd.add_argument("--brief-zh", default="")
    p_tadd.add_argument("--brief-en", default="")
    p_tadd.add_argument("--source", default="")
    p_tadd.add_argument("--program", default="")
    p_tadd.add_argument("--depends-on", default="")
    p_tadd.add_argument("--imports", default="")
    p_tadd.add_argument("--skip-lean-check", action="store_true")
    p_tadd.add_argument("--dry-run", action="store_true")
    p_tadd.add_argument("--wait", action="store_true")
    p_tadd.set_defaults(func=cmd_task_add)

    p_tupd = tsub.add_parser("update", help="Update non-frozen metadata of a task")
    p_tupd.add_argument("task_id")
    p_tupd.add_argument("--route")
    p_tupd.add_argument("--brief-zh")
    p_tupd.add_argument("--brief-en")
    p_tupd.add_argument("--imports")
    p_tupd.add_argument("--source")
    p_tupd.set_defaults(func=cmd_task_update)

    p_tcls = tsub.add_parser("close", help="Close an open task")
    p_tcls.add_argument("task_id")
    p_tcls.add_argument("--reason", required=True)
    p_tcls.set_defaults(func=cmd_task_close, action="close")

    p_trop = tsub.add_parser("reopen", help="Reopen a closed task")
    p_trop.add_argument("task_id")
    p_trop.set_defaults(func=cmd_task_close, action="reopen")

    p_rt = sub.add_parser("route", help="Manage routes")
    rsub = p_rt.add_subparsers(dest="rcmd", required=True)
    p_radd = rsub.add_parser("add", help="Create or update a route")
    p_radd.add_argument("--desk", required=True)
    p_radd.add_argument("--id", required=True)
    p_radd.add_argument("--title-zh", required=True)
    p_radd.add_argument("--title-en", required=True)
    p_radd.add_argument("--desc-zh", default="")
    p_radd.add_argument("--desc-en", default="")
    p_radd.add_argument("--feeds", default="")
    p_radd.set_defaults(func=cmd_route_add)

    p_w = sub.add_parser("workers", help="List registered Pull workers")
    p_w.set_defaults(func=cmd_workers)

    p_r = sub.add_parser("rankings", help="Show leaderboard")
    p_r.add_argument("--limit", type=int, default=30)
    p_r.set_defaults(func=cmd_rankings)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except ApiError as exc:
        print(str(exc), file=sys.stderr)
        if exc.details:
            print(json.dumps(exc.details, indent=2, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
