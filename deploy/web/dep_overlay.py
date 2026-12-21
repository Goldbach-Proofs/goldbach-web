"""Read-only cross-desk dependency overlay builder and applier for Goldbach web snapshots.

Computes ground-truth Lean import dependencies (including folder-submission helper
modules under ``lean/Conjectures/<Desk>/<Entry>/``), change-set links / static
``sufficient_reduction`` records, and acyclic Goldbach track feed projections
directly from a read-only Git mirror without mutating upstream ``gaps.json`` or
``problems.json`` (preserving 100% compatibility with CI and CLI hash checks).
"""

from concurrent.futures import ThreadPoolExecutor
from graphlib import TopologicalSorter
import io
import json
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
import time

OVERLAY_VERSION = 2
SUPPORTED_OVERLAY_VERSIONS = frozenset({1, OVERLAY_VERSION})
MAX_BLOB_BYTES = 32 * 1024 * 1024

COMMUNITY_PROOF = re.compile(r"Conjectures(?:\.[A-Z][A-Za-z0-9_]*){2,6}")
CUT_MODULE = re.compile(r"Conjectures\.Cuts\.(?:Task|Cut|Refute)[0-9a-f]{24}")
HEADER_IMPORT = re.compile(r"^\s*(?:(?:public|meta|private)\s+)*import\s+(?:all\s+)?([A-Za-z0-9_.'«»]+)")


def empty_overlay(source_sha=None):
    return {
        "version": OVERLAY_VERSION,
        "source_sha": source_sha,
        "extra_depends_on": {},
        "static_reductions": {},
        "cut_imports": {},
        "module_imports": {},
        "extra_track_feeds": {},
        "stats": {
            "lean_files_scanned": 0,
            "change_sets_scanned": 0,
            "added_edges": 0,
            "skipped_cycles": 0,
            "static_reduction_count": 0,
        },
    }


def _reaches(start, target, graph):
    if start == target:
        return True
    stack = [start]
    visited = {start}
    while stack:
        node = stack.pop()
        for nxt in graph.get(node, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                stack.append(nxt)
    return False


_RACY_FILE_WINDOW_NS = 2_000_000_000
_RUNTIME_IMPORT_CACHE_LIMIT = 250_000
_RUNTIME_IMPORT_CACHE_LOCK = Lock()
_RUNTIME_IMPORT_CACHE = {}


def _stat_identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _is_non_racy(st, now_ns):
    return (now_ns - max(st.st_mtime_ns, st.st_ctime_ns)) >= _RACY_FILE_WINDOW_NS


def _relevant_runtime_imports(imports):
    return tuple(imp for imp in imports if isinstance(imp, str) and imp.startswith("Conjectures."))


def cache_runtime_proof_imports(proofs_dir, rel, stat_info, imports, *, now_ns=None):
    """Store non-racy header imports for a verified proof file so startup avoids re-reading it."""
    return cache_runtime_proof_imports_batch(
        proofs_dir, ((rel, stat_info, imports),), now_ns=now_ns
    ) > 0


def cache_runtime_proof_imports_batch(proofs_dir, entries, *, now_ns=None):
    """Batch-store non-racy header imports for verified proof files with a single lock."""
    ts_ns = time.time_ns() if now_ns is None else now_ns
    root_key = str(Path(proofs_dir).resolve())
    staged = []
    for rel, stat_info, imports in entries:
        if not rel.startswith("lean/Conjectures/") or not rel.endswith(".lean"):
            continue
        if stat_info.st_size > MAX_BLOB_BYTES:
            continue
        if not _is_non_racy(stat_info, ts_ns):
            continue
        staged.append(((root_key, rel), (_stat_identity(stat_info), _relevant_runtime_imports(imports))))
    if not staged:
        return 0
    with _RUNTIME_IMPORT_CACHE_LOCK:
        if len(_RUNTIME_IMPORT_CACHE) + len(staged) > _RUNTIME_IMPORT_CACHE_LIMIT:
            _RUNTIME_IMPORT_CACHE.clear()
        for key, entry in staged:
            _RUNTIME_IMPORT_CACHE[key] = entry
    return len(staged)


def clear_runtime_proof_imports_cache():
    """Drop primed startup header imports once promotion completes."""
    with _RUNTIME_IMPORT_CACHE_LOCK:
        _RUNTIME_IMPORT_CACHE.clear()


def _parse_lean_imports_stream(lines):
    """Stream Lean header lines and return (imports, terminated_at_non_header)."""
    imports = []
    in_block = 0
    terminated = False
    for raw_line in lines:
        if in_block == 0 and "/-" not in raw_line:
            cleaned = raw_line.partition("--")[0].strip()
        else:
            line = []
            i = 0
            n = len(raw_line)
            while i < n:
                if in_block > 0:
                    if raw_line.startswith("/-", i):
                        in_block += 1
                        i += 2
                    elif raw_line.startswith("-/", i):
                        in_block -= 1
                        i += 2
                    else:
                        i += 1
                else:
                    if raw_line.startswith("--", i):
                        break
                    if raw_line.startswith("/-", i):
                        in_block += 1
                        i += 2
                    else:
                        line.append(raw_line[i])
                        i += 1
            cleaned = "".join(line).strip()
        if not cleaned or cleaned in {"prelude", "module"}:
            continue
        match = HEADER_IMPORT.match(cleaned)
        if not match:
            terminated = True
            break
        imports.append(match.group(1).replace("«", "").replace("»", ""))
    return imports, terminated


def _parse_lean_imports_lines(lines):
    """Stream Lean header lines and extract imported module names, skipping nested block and line comments."""
    return _parse_lean_imports_stream(lines)[0]


def parse_lean_imports(text):
    """Extract module names imported in a Lean file header, skipping nested block and line comments."""
    return _parse_lean_imports_lines(io.StringIO(text, newline=None))


def parse_lean_imports_bytes_prefix(chunk, *, complete):
    """Extract Lean imports from an already-read file prefix without re-opening the file.

    Returns ``None`` if the file is larger than ``chunk`` and the import header did not
    terminate inside ``chunk`` (caller should fall back to ``parse_lean_imports_file``).
    """
    if not complete:
        nl = chunk.rfind(b"\n")
        if nl < 0:
            return None
        chunk = chunk[: nl + 1]
    imports, terminated = _parse_lean_imports_stream(
        io.StringIO(chunk.decode("utf-8", errors="replace"), newline=None)
    )
    if complete or terminated:
        return tuple(imports)
    return None


def parse_lean_imports_file(path):
    """Read only the Lean import header from ``path`` without loading the entire proof body."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return _parse_lean_imports_lines(fh)


def _resolve_module_owner(module_name, by_module):
    """Map a Lean module (or a folder-submission helper under Entry/*) to its owning gap ID."""
    if not module_name:
        return None
    owner = by_module.get(module_name)
    if owner is not None:
        return owner
    parts = module_name.split(".")
    # Auxiliary modules live under Conjectures.<Desk>.<Entry>.<Helper...>.
    for end in range(len(parts) - 1, 2, -1):
        candidate = ".".join(parts[:end])
        owner = by_module.get(candidate)
        if owner is not None:
            return owner
    return None


def _iter_desks(gaps_doc, problems_doc):
    if isinstance(gaps_doc, dict):
        yield "goldbach", gaps_doc
    if isinstance(problems_doc, dict):
        for slug, desk in problems_doc.items():
            if isinstance(slug, str) and isinstance(desk, dict):
                yield slug, desk


def _sync_extra_track_feeds(gaps_doc, extra_depends_on):
    """Compute acyclic extra track feed edges for Goldbach tracks induced by task dependencies."""
    tracks = gaps_doc.get("tracks") if isinstance(gaps_doc, dict) else None
    if not isinstance(tracks, list) or not tracks:
        return {}
    tracks_by_id = {
        r["id"]: r for r in tracks
        if isinstance(r, dict) and isinstance(r.get("id"), str)
    }
    if not tracks_by_id:
        return {}
    goldbach_by_id = {
        g["id"]: g for g in (gaps_doc.get("gaps") or ())
        if isinstance(g, dict) and isinstance(g.get("id"), str)
    }
    feed_adj = {
        tid: {u for u in (r.get("feeds") or ()) if u in tracks_by_id}
        for tid, r in tracks_by_id.items()
    }
    try:
        tuple(TopologicalSorter({
            u: {t for t, outs in feed_adj.items() if u in outs}
            for u in tracks_by_id
        }).static_order())
    except ValueError:
        return {}

    extra_feeds = {}
    for gap in gaps_doc.get("gaps") or ():
        if not isinstance(gap, dict):
            continue
        gid = gap.get("id")
        consumer_track = gap.get("track")
        if not isinstance(gid, str) or consumer_track not in tracks_by_id:
            continue
        all_deps = [*(gap.get("depends_on") or ()), *extra_depends_on.get(gid, ())]
        for dep_id in all_deps:
            dep = goldbach_by_id.get(dep_id)
            if not dep:
                continue
            provider_track = dep.get("track")
            if (
                not provider_track
                or provider_track == consumer_track
                or provider_track not in tracks_by_id
            ):
                continue
            if consumer_track in feed_adj[provider_track]:
                continue
            if not _reaches(consumer_track, provider_track, feed_adj):
                feed_adj[provider_track].add(consumer_track)
                extra_feeds.setdefault(provider_track, []).append(consumer_track)
    return extra_feeds


def build_dependency_overlay_from_sources(
    gaps_doc,
    problems_doc,
    lean_files,
    change_sets,
    *,
    source_sha=None,
):
    """Build a read-only dependency overlay dict from in-memory Lean files and change-sets."""
    by_id = {}
    by_module = {}
    for _, doc in _iter_desks(gaps_doc, problems_doc):
        for gap in doc.get("gaps") or ():
            if not isinstance(gap, dict):
                continue
            gid = gap.get("id")
            if not isinstance(gid, str) or not gid.strip():
                continue
            by_id[gid] = gap
            module = gap.get("module")
            if isinstance(module, str) and COMMUNITY_PROOF.fullmatch(module):
                by_module[module] = gid

    adj = {}
    for gid, gap in by_id.items():
        adj[gid] = {
            dep for dep in (gap.get("depends_on") or ())
            if isinstance(dep, str) and dep in by_id and dep != gid
        }

    extra_depends_on = {}
    static_reductions = {}
    static_reduction_sigs = {}
    cut_imports = {}
    module_imports = {}
    added_edges = 0
    skipped_cycles = 0

    # Layer 2: ground-truth Lean proof imports (including folder-submission auxiliary helpers).
    lean_scanned = 0
    for path in sorted(lean_files):
        if not path.startswith("lean/") or not path.endswith(".lean"):
            continue
        raw = lean_files[path]
        lean_scanned += 1
        mod_name = path[5:-5].replace("/", ".")
        if isinstance(raw, (list, tuple)):
            imports = list(raw)
        else:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            imports = parse_lean_imports(text)
        if not imports:
            continue
        conjecture_imports = [imp for imp in imports if imp.startswith("Conjectures.")]
        if conjecture_imports:
            module_imports[mod_name] = list(dict.fromkeys(conjecture_imports))

        owner_id = _resolve_module_owner(mod_name, by_module)
        if owner_id is None:
            continue
        for imp in imports:
            if CUT_MODULE.fullmatch(imp):
                bucket = cut_imports.setdefault(owner_id, [])
                if imp not in bucket:
                    bucket.append(imp)
                continue
            dep_id = _resolve_module_owner(imp, by_module)
            if not dep_id or dep_id == owner_id:
                continue
            if dep_id in adj[owner_id]:
                continue
            if _reaches(dep_id, owner_id, adj):
                skipped_cycles += 1
                continue
            adj[owner_id].add(dep_id)
            extra_depends_on.setdefault(owner_id, []).append(dep_id)
            added_edges += 1

    # Layer 3: change-sets (version == 1) links and formal sufficient_reduction records.
    cs_scanned = 0
    for path in sorted(change_sets):
        raw = change_sets[path]
        try:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            data = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("version") != 1:
            continue
        cs_scanned += 1
        req_id = data.get("request_id") or Path(path).stem
        cs_tasks_by_id = {
            t.get("id"): t
            for t in (data.get("tasks") or ())
            if isinstance(t, dict) and isinstance(t.get("id"), str) and t.get("id").strip()
        }
        links = data.get("links")
        if not isinstance(links, list):
            continue
        for link in links:
            if not isinstance(link, dict):
                continue
            output = link.get("output")
            raw_inputs = link.get("inputs")
            if output is None and isinstance(link.get("from"), str) and isinstance(link.get("to"), str):
                if link.get("kind") in (None, "input", "depends_on"):
                    output = link["from"]
                    raw_inputs = [link["to"]]
            if not isinstance(output, str) or output not in by_id:
                continue
            if not isinstance(raw_inputs, list):
                raw_inputs = []
            all_inputs_valid = bool(raw_inputs) and all(
                isinstance(inp, str) and inp in by_id and inp != output
                for inp in raw_inputs
            )
            valid_inputs = list(dict.fromkeys(
                inp for inp in raw_inputs
                if isinstance(inp, str) and inp in by_id and inp != output
            ))
            bridge = link.get("bridge")
            has_catalog_bridge = bool(isinstance(bridge, str) and bridge in by_id and bridge != output)
            has_bundled_bridge = bool(
                not has_catalog_bridge
                and isinstance(bridge, str)
                and bridge in cs_tasks_by_id
                and bridge != output
            )
            candidates = list(dict.fromkeys([*valid_inputs, *([bridge] if has_catalog_bridge else [])]))
            accepted_all = True
            for dep in candidates:
                if dep in adj[output]:
                    continue
                if _reaches(dep, output, adj):
                    accepted_all = False
                    skipped_cycles += 1
                    continue
                adj[output].add(dep)
                extra_depends_on.setdefault(output, []).append(dep)
                added_edges += 1
            if (
                link.get("kind") == "sufficient_reduction"
                and (has_catalog_bridge or has_bundled_bridge)
                and all_inputs_valid
                and valid_inputs
                and accepted_all
            ):
                sig = (tuple(valid_inputs), bridge)
                seen_sigs = static_reduction_sigs.setdefault(output, set())
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    sr_entry = {
                        "inputs": valid_inputs,
                        "bridge": bridge,
                        "request_id": req_id,
                    }
                    if has_bundled_bridge:
                        sr_entry["bridge_verified"] = True
                        bridge_plain = cs_tasks_by_id[bridge].get("plain_statement")
                        if isinstance(bridge_plain, dict):
                            sr_entry["bridge_plain_statement"] = {
                                "zh": str(bridge_plain.get("zh") or ""),
                                "en": str(bridge_plain.get("en") or ""),
                            }
                    static_reductions.setdefault(output, []).append(sr_entry)

    # Layer 4: acyclic Goldbach track feed projections.
    extra_track_feeds = _sync_extra_track_feeds(gaps_doc, extra_depends_on)
    static_reduction_count = sum(len(items) for items in static_reductions.values())

    return {
        "version": OVERLAY_VERSION,
        "source_sha": source_sha,
        "extra_depends_on": extra_depends_on,
        "static_reductions": static_reductions,
        "cut_imports": cut_imports,
        "module_imports": module_imports,
        "extra_track_feeds": extra_track_feeds,
        "stats": {
            "lean_files_scanned": lean_scanned,
            "change_sets_scanned": cs_scanned,
            "added_edges": added_edges,
            "skipped_cycles": skipped_cycles,
            "static_reduction_count": static_reduction_count,
        },
    }


def _git_read_tree_blobs(git_dir, commit_sha):
    """Read lean/Conjectures/**/*.lean and research/change-sets/*.json in one batch pipe."""
    raw_tree = subprocess.check_output(
        [
            "git",
            "--no-replace-objects",
            "--git-dir",
            str(git_dir),
            "ls-tree",
            "-r",
            "-z",
            commit_sha,
            "--",
            "lean/Conjectures",
            "research/change-sets",
        ],
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    entries = []
    for entry in raw_tree.split(b"\0"):
        if not entry:
            continue
        header, name_bytes = entry.split(b"\t", 1)
        if not header.startswith(b"100"):
            continue
        path = os.fsdecode(name_bytes)
        if (path.startswith("lean/Conjectures/") and path.endswith(".lean")) or (
            path.startswith("research/change-sets/") and path.endswith(".json")
        ):
            oid = header.split()[2]
            entries.append((path, oid))

    lean_files = {}
    change_sets = {}
    if not entries:
        return lean_files, change_sets

    with subprocess.Popen(
        ["git", "--no-replace-objects", "--git-dir", str(git_dir), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        feed_error = []

        def _feed():
            try:
                proc.stdin.write(b"".join(oid + b"\n" for _, oid in entries))
                proc.stdin.flush()
            except OSError as exc:
                feed_error.append(exc)
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        feeder = Thread(target=_feed, daemon=True)
        feeder.start()
        try:
            for path, _ in entries:
                header_line = proc.stdout.readline()
                if not header_line:
                    raise ValueError("Unexpected EOF from git cat-file --batch")
                parts = header_line.split()
                if len(parts) < 3 or parts[1] != b"blob":
                    continue
                size = int(parts[2])
                content = proc.stdout.read(size)
                if len(content) != size or proc.stdout.read(1) != b"\n":
                    raise ValueError(f"Incomplete Git blob for {path}")
                if size > MAX_BLOB_BYTES:
                    continue
                if path.endswith(".lean"):
                    lean_files[path] = parse_lean_imports(content.decode("utf-8", errors="replace"))
                else:
                    change_sets[path] = content
        finally:
            feeder.join(timeout=5)
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
        if feed_error:
            raise feed_error[0]
    return lean_files, change_sets


def _resolve_git_dir(repo_path):
    path = Path(repo_path)
    if (path / "HEAD").is_file() and (path / "objects").is_dir():
        return path
    dot_git = path / ".git"
    if dot_git.is_dir():
        return dot_git
    return path


def build_dependency_overlay(git_dir, ref, gaps_doc, problems_doc):
    """Build a dependency overlay from a bare or working-tree Git mirror at ``ref``."""
    resolved_dir = _resolve_git_dir(git_dir)
    commit_sha = subprocess.check_output(
        [
            "git",
            "--no-replace-objects",
            "--git-dir",
            str(resolved_dir),
            "rev-parse",
            "--verify",
            f"{ref}^{{commit}}",
        ],
        stderr=subprocess.DEVNULL,
        timeout=30,
    ).decode("ascii").strip()
    lean_files, change_sets = _git_read_tree_blobs(resolved_dir, commit_sha)
    return build_dependency_overlay_from_sources(
        gaps_doc,
        problems_doc,
        lean_files,
        change_sets,
        source_sha=commit_sha,
    )


def load_dependency_overlay(snapshot_dir, *, allow_legacy=True):
    """Load dependency-overlay.json from a snapshot directory, returning None if absent or invalid."""
    path = Path(snapshot_dir) / "dependency-overlay.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    valid_versions = SUPPORTED_OVERLAY_VERSIONS if allow_legacy else frozenset({OVERLAY_VERSION})
    if not isinstance(data, dict) or data.get("version") not in valid_versions:
        return None
    return data


def _overlay_gap(gap, extra_deps_map, static_reds_map, cut_imports_map):
    if not isinstance(gap, dict):
        return gap
    gid = gap.get("id")
    if not isinstance(gid, str):
        return gap
    extra_deps = extra_deps_map.get(gid)
    extra_reds = static_reds_map.get(gid)
    extra_cuts = cut_imports_map.get(gid)
    if not extra_deps and not extra_reds and not extra_cuts:
        return gap
    updated = dict(gap)
    if extra_deps:
        merged_deps = list(dict.fromkeys([
            *(d for d in (gap.get("depends_on") or ()) if isinstance(d, str)),
            *(d for d in extra_deps if isinstance(d, str) and d != gid),
        ]))
        if merged_deps:
            updated["depends_on"] = merged_deps
    if extra_reds:
        existing = list(gap.get("static_reductions") or ())
        seen = {
            (tuple(r.get("inputs") or ()), r.get("bridge"))
            for r in existing
            if isinstance(r, dict)
        }
        for sr in extra_reds:
            if not isinstance(sr, dict):
                continue
            sig = (tuple(sr.get("inputs") or ()), sr.get("bridge"))
            if sig not in seen:
                seen.add(sig)
                existing.append(dict(sr))
        if existing:
            updated["static_reductions"] = existing
    if extra_cuts:
        merged_cuts = list(dict.fromkeys([
            *(c for c in (gap.get("cut_imports") or ()) if isinstance(c, str)),
            *(c for c in extra_cuts if isinstance(c, str)),
        ]))
        if merged_cuts:
            updated["cut_imports"] = merged_cuts
    return updated


def apply_dependency_overlay(goldbach_doc, problems_doc, overlay):
    """Return read-only enriched copies of (goldbach_doc, problems_doc) without altering statements or imports."""
    if not isinstance(overlay, dict) or overlay.get("version") not in SUPPORTED_OVERLAY_VERSIONS:
        return goldbach_doc, problems_doc
    extra_deps_map = overlay.get("extra_depends_on") or {}
    static_reds_map = overlay.get("static_reductions") or {}
    cut_imports_map = overlay.get("cut_imports") or {}
    extra_feeds_map = overlay.get("extra_track_feeds") or {}

    enriched_goldbach = goldbach_doc
    if isinstance(goldbach_doc, dict):
        enriched_goldbach = dict(goldbach_doc)
        if isinstance(goldbach_doc.get("gaps"), list):
            enriched_goldbach["gaps"] = [
                _overlay_gap(g, extra_deps_map, static_reds_map, cut_imports_map)
                for g in goldbach_doc["gaps"]
            ]
        if isinstance(goldbach_doc.get("tracks"), list) and extra_feeds_map:
            new_tracks = []
            for track in goldbach_doc["tracks"]:
                if isinstance(track, dict) and track.get("id") in extra_feeds_map:
                    tcopy = dict(track)
                    tcopy["feeds"] = list(dict.fromkeys([
                        *(tcopy.get("feeds") or ()),
                        *extra_feeds_map[track["id"]],
                    ]))
                    new_tracks.append(tcopy)
                else:
                    new_tracks.append(track)
            enriched_goldbach["tracks"] = new_tracks

    enriched_problems = problems_doc
    if isinstance(problems_doc, dict):
        enriched_problems = {}
        for slug, desk in problems_doc.items():
            if isinstance(desk, dict) and isinstance(desk.get("gaps"), list):
                dcopy = dict(desk)
                dcopy["gaps"] = [
                    _overlay_gap(g, extra_deps_map, static_reds_map, cut_imports_map)
                    for g in desk["gaps"]
                ]
                enriched_problems[slug] = dcopy
            else:
                enriched_problems[slug] = desk

    return enriched_goldbach, enriched_problems


def apply_runtime_proof_imports(desks, proofs_dir, *, relpaths=None):
    """Merge acyclic Lean import dependencies from control-plane/proofs/ into live desk.gaps.

    When ``relpaths`` is provided, only those relative proof paths (e.g. from a newly accepted
    submission) are scanned instead of walking the entire ``control-plane/proofs/`` tree.

    Returns a dict mapping touched desk slug -> set of updated task IDs.
    """
    if not desks or not proofs_dir:
        return {}
    proofs_base = Path(proofs_dir)
    conjectures_root = proofs_base / "lean" / "Conjectures"
    if not conjectures_root.is_dir():
        return {}

    if relpaths is not None:
        root_resolved = conjectures_root.resolve()
        selected = []
        seen_paths = set()
        for raw_rel in relpaths:
            rel_str = str(raw_rel or "").replace("\\", "/").lstrip("/")
            if not rel_str.startswith("lean/Conjectures/") or not rel_str.endswith(".lean"):
                continue
            candidate = proofs_base / rel_str
            try:
                resolved = candidate.resolve()
                rel_under_conjectures = resolved.relative_to(root_resolved).as_posix()
            except (OSError, ValueError):
                continue
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            selected.append((f"lean/Conjectures/{rel_under_conjectures}", candidate))
        if not selected:
            return {}
        selected.sort(key=lambda item: item[0])
    else:
        selected = None

    by_id = {}
    owner_slug_of = {}
    by_module = {}
    for slug, desk_obj in desks.items():
        gaps_map = getattr(desk_obj, "gaps", None) or {}
        for gid, gap in gaps_map.items():
            if not isinstance(gap, dict):
                continue
            by_id[gid] = gap
            owner_slug_of[gid] = slug
            mod = gap.get("module")
            if isinstance(mod, str) and COMMUNITY_PROOF.fullmatch(mod):
                by_module[mod] = gid

    if not by_module:
        return {}

    adj = {
        gid: {
            dep for dep in (gap.get("depends_on") or ())
            if isinstance(dep, str) and dep in by_id and dep != gid
        }
        for gid, gap in by_id.items()
    }

    root_key = str(proofs_base.resolve())
    candidates = []
    if selected is None:
        # Walk with os.scandir and filter by owning module BEFORE stat/open.
        stack = [("lean/Conjectures", str(conjectures_root))]
        while stack:
            rel_dir, abs_dir = stack.pop()
            try:
                with os.scandir(abs_dir) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((f"{rel_dir}/{name}", entry.path))
                            elif name.endswith(".lean") and entry.is_file(follow_symlinks=True):
                                rel = f"{rel_dir}/{name}"
                                mod_name = rel[5:-5].replace("/", ".")
                                owner_id = _resolve_module_owner(mod_name, by_module)
                                if owner_id is None:
                                    continue
                                st = entry.stat(follow_symlinks=True)
                                if st.st_size > MAX_BLOB_BYTES:
                                    continue
                                candidates.append((rel, Path(entry.path), owner_id, st))
                        except OSError:
                            continue
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0])
    else:
        for rel, lean_path in selected:
            try:
                if not rel.startswith("lean/") or not rel.endswith(".lean"):
                    continue
                mod_name = rel[5:-5].replace("/", ".")
                owner_id = _resolve_module_owner(mod_name, by_module)
                if owner_id is None:
                    continue
                if not lean_path.is_file():
                    continue
                st = lean_path.stat()
                if st.st_size > MAX_BLOB_BYTES:
                    continue
                candidates.append((rel, lean_path, owner_id, st))
            except OSError:
                continue

    if not candidates:
        return {}

    # Resolve imports: reuse primed non-racy header cache on full scans; read misses
    # in parallel while applying graph edges sequentially in deterministic sorted order.
    imports_by_index = [None] * len(candidates)
    misses = []
    if selected is None:
        with _RUNTIME_IMPORT_CACHE_LOCK:
            for idx, (rel, lean_path, _owner_id, st) in enumerate(candidates):
                cached = _RUNTIME_IMPORT_CACHE.get((root_key, rel))
                if cached is not None and cached[0] == _stat_identity(st):
                    imports_by_index[idx] = cached[1]
                else:
                    misses.append((idx, rel, lean_path, st))
    else:
        misses = [(idx, rel, lean_path, st) for idx, (rel, lean_path, _owner_id, st) in enumerate(candidates)]

    def _read_one(item):
        idx, rel, lean_path, st = item
        try:
            return idx, rel, st, parse_lean_imports_file(lean_path)
        except (OSError, ValueError):
            return idx, rel, st, None

    if len(misses) >= 32:
        workers = min(8, max(2, os.cpu_count() or 4))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            miss_results = list(pool.map(_read_one, misses))
    else:
        miss_results = [_read_one(item) for item in misses]

    now_ns = time.time_ns()
    new_cache_entries = []
    for idx, rel, st, imports in miss_results:
        if imports is not None:
            imports_by_index[idx] = imports
            if selected is None and _is_non_racy(st, now_ns):
                new_cache_entries.append(((root_key, rel), (_stat_identity(st), _relevant_runtime_imports(imports))))
    if new_cache_entries:
        with _RUNTIME_IMPORT_CACHE_LOCK:
            if len(_RUNTIME_IMPORT_CACHE) + len(new_cache_entries) > _RUNTIME_IMPORT_CACHE_LIMIT:
                _RUNTIME_IMPORT_CACHE.clear()
            for key, entry in new_cache_entries:
                _RUNTIME_IMPORT_CACHE[key] = entry

    touched = {}
    for idx, (_rel, _lean_path, owner_id, _st) in enumerate(candidates):
        imports = imports_by_index[idx]
        if not imports:
            continue

        owner_slug = owner_slug_of[owner_id]
        desk_obj = desks[owner_slug]
        owner_gap = desk_obj.gaps.get(owner_id)
        if not isinstance(owner_gap, dict):
            continue

        new_deps = []
        new_cuts = []
        existing_cuts = set(owner_gap.get("cut_imports") or ())
        for imp in imports:
            if CUT_MODULE.fullmatch(imp):
                if imp not in existing_cuts and imp not in new_cuts:
                    new_cuts.append(imp)
                continue
            dep_id = _resolve_module_owner(imp, by_module)
            if not dep_id or dep_id == owner_id or dep_id in adj[owner_id]:
                continue
            if _reaches(dep_id, owner_id, adj):
                continue
            adj[owner_id].add(dep_id)
            new_deps.append(dep_id)

        if new_deps or new_cuts:
            updated = dict(owner_gap)
            if new_deps:
                updated["depends_on"] = list(dict.fromkeys([
                    *(d for d in (owner_gap.get("depends_on") or ()) if isinstance(d, str)),
                    *new_deps,
                ]))
            if new_cuts:
                updated["cut_imports"] = list(dict.fromkeys([
                    *(c for c in (owner_gap.get("cut_imports") or ()) if isinstance(c, str)),
                    *new_cuts,
                ]))
            desk_obj.gaps[owner_id] = updated
            by_id[owner_id] = updated
            touched.setdefault(owner_slug, set()).add(owner_id)
    return touched
