"""Atomic proof publication, verified import index and archive records."""
from __future__ import annotations

import bisect
from contextlib import closing
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any

from .. import _queue_reads, policy, verification
from ..errors import StoreError


_FileVersion = tuple[int, int, int, int]


def _file_version(st: os.stat_result) -> _FileVersion:
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def atomic_write_bytes(path: Path, data: bytes) -> _FileVersion:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            version = _file_version(os.fstat(f.fileno()))
        os.replace(tmp_name, path)
        return version
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def atomic_copy_path(path: Path, source: Path) -> _FileVersion:
    """Atomically copy a large input file without loading it into memory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            while chunk := inp.read(1024 * 1024):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
            version = _file_version(os.fstat(out.fileno()))
        os.replace(tmp_name, path)
        return version
    finally:
        Path(tmp_name).unlink(missing_ok=True)


class VaultMixin:
    def verified_proof_count(self) -> int:
        """Read graph metadata without aggregating workers, tasks or queues."""
        def count():
            with self._read_core() as db:
                return {"verified_imports_count": _queue_reads.verified_proof_count(db)}

        return self._cached_counts("proofs", count, catalogue_only=True)["verified_imports_count"]

    def _verified_imports_map_from_db_locked(self) -> dict[str, str]:
        # Let the driver decode rows in batches without retaining a second
        # copy of the catalogue. The canonical encoder sorts the module keys.
        mapping = {}
        with closing(self._conn.execute("SELECT module, entry_sha256 FROM verified_proofs")) as cursor:
            while batch := cursor.fetchmany(256):
                mapping.update(batch)
        return mapping

    def _verified_modules(self, names: set[str], *, archived_only: bool = True) -> set[str]:
        """Resolve only referenced modules. CI v4 permits archived overlays only."""
        if not names:
            return set()
        # Bind one collection per bundle, including very large bundles. Both
        # branches can use the primary-key index and only return matching names.
        with self._read_core(short=True) as db:
            if hasattr(db, "pg"):
                predicate = "module = ANY(?::text[])"
                values: Any = [name for name in names if "\0" not in name]
            else:
                predicate = "module IN (SELECT value FROM json_each(?))"
                values = json.dumps(list(names))
            if archived_only:
                predicate += " AND COALESCE(archived_commit_sha, '') != ''"
            rows = db.execute(f"SELECT module FROM verified_proofs WHERE {predicate}", (values,))
            return {row[0] for row in rows}

    def _verification_baseline_modules(self, baseline_id: str) -> frozenset[str]:
        try:
            return verification.baseline_modules(self.state_dir, baseline_id)
        except (FileNotFoundError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise StoreError(
                "verification_baseline_unavailable",
                "required verification baseline manifest is missing or invalid",
                status=503,
            ) from exc

    def _unverified_task_imports(self, names: set[str]) -> set[str]:
        # Task authors may reference verified proofs before archival, unlike
        # submitters sending a bundle for compilation on the main branch.
        missing = {m for m in names if m not in self._baseline_verified_imports
                   and not m.startswith(("ResearchSupport.", "Lib."))}
        return missing - self._verified_modules(missing, archived_only=False)

    def _verified_index_stat(self) -> _FileVersion | None:
        try:
            return _file_version(self.verified_index_path.stat())
        except FileNotFoundError:
            return None

    @staticmethod
    def _encode_verified_index_parts(
        mapping: dict[str, str],
    ) -> tuple[list[str], list[bytes], bytes, str]:
        keys = sorted(mapping)
        lines = [f"  {json.dumps(k)}: {json.dumps(mapping[k])}".encode("utf-8") for k in keys]
        data = (b"{\n" + b",\n".join(lines) + b"\n}\n") if lines else b"{}\n"
        return keys, lines, data, policy.sha256_bytes(data)

    @staticmethod
    def _encode_verified_index(mapping: dict[str, str]) -> tuple[bytes, str]:
        _, _, data, sha = VaultMixin._encode_verified_index_parts(mapping)
        return data, sha

    def _rebuild_verified_index_under_vault_lock(self) -> tuple[bytes, str]:
        with self._lock:
            mapping = self._verified_imports_map_from_db_locked()
        keys, lines, data, sha = self._encode_verified_index_parts(mapping)
        version = atomic_write_bytes(self.verified_index_path, data)
        self._verified_index_cache = (version, data, sha)
        self._verified_index_state = (version, keys, lines)
        return data, sha

    def _rebuild_verified_index(self) -> None:
        with self._vault_lock:
            self._rebuild_verified_index_under_vault_lock()

    def _publish_verified_index_updates(self, added: dict[str, str]) -> None:
        """Incrementally splice newly committed proofs without scanning verified_proofs or taking self._lock."""
        if not added:
            return
        with self._vault_lock:
            state = getattr(self, "_verified_index_state", None)
            cur_stat = self._verified_index_stat()
            if state is not None and cur_stat is not None and state[0] == cur_stat:
                keys = list(state[1])
                lines = list(state[2])
                for mod, sha_hex in added.items():
                    idx = bisect.bisect_left(keys, mod)
                    line = f"  {json.dumps(mod)}: {json.dumps(sha_hex)}".encode("utf-8")
                    if idx < len(keys) and keys[idx] == mod:
                        lines[idx] = line
                    else:
                        keys.insert(idx, mod)
                        lines.insert(idx, line)
                data = (b"{\n" + b",\n".join(lines) + b"\n}\n") if lines else b"{}\n"
                sha = policy.sha256_bytes(data)
                version = atomic_write_bytes(self.verified_index_path, data)
                self._verified_index_cache = (version, data, sha)
                self._verified_index_state = (version, keys, lines)
                return
            self._rebuild_verified_index_under_vault_lock()

    def _verified_index_bytes_and_sha(self) -> tuple[bytes, str]:
        if self._tx_thread == threading.get_ident():
            # The vault publisher takes the vault lock before the writer lock.
            # Do not invert this order or publish uncommitted proofs on a miss.
            return self._encode_verified_index(self._verified_imports_map_from_db_locked())
        cached = self._verified_index_cache
        cur_stat = self._verified_index_stat()
        if cached is not None and cur_stat is not None and cached[0] == cur_stat:
            return cached[1], cached[2]
        with self._vault_lock:
            cached = self._verified_index_cache
            cur_stat = self._verified_index_stat()
            if cached is not None and cur_stat is not None and cached[0] == cur_stat:
                return cached[1], cached[2]
            try:
                with self.verified_index_path.open("rb") as stream:
                    # Bind bytes to their open file even if another process
                    # atomically replaces the path before the read finishes.
                    version = _file_version(os.fstat(stream.fileno()))
                    data = stream.read()
            except FileNotFoundError:
                return self._rebuild_verified_index_under_vault_lock()
            sha = policy.sha256_bytes(data)
            self._verified_index_cache = (version, data, sha)
            return data, sha

    def get_verified_imports_bytes(self) -> bytes:
        return self._verified_index_bytes_and_sha()[0]

    def get_verified_imports_map(self) -> dict[str, str]:
        return json.loads(self.get_verified_imports_bytes().decode("utf-8"))

    def verified_imports_sha256(self) -> str:
        return self._verified_index_bytes_and_sha()[1]

    def read_verified_proof_file(self, module: str) -> tuple[str, bytes]:
        with self._read_core(short=True) as db:
            row = db.execute(
                "SELECT entry_file, entry_sha256 FROM verified_proofs WHERE module = ?", (module,)
            ).fetchone()
        if not row:
            raise StoreError("proof_not_found", f"verified proof {module!r} not found", status=404)
        entry_file = str(row["entry_file"])
        expected_sha = str(row["entry_sha256"])
        p = policy.safe_join(self.proofs_dir, entry_file)
        if not p.is_file():
            raise StoreError("proof_blob_missing", f"proof file missing on disk for {module!r}", status=404)
        raw = p.read_bytes()
        if policy.sha256_bytes(raw) != expected_sha:
            raise StoreError("proof_digest_mismatch", f"on-disk proof digest mismatch for {module!r}", status=500)
        return entry_file, raw

    def mark_proofs_archived(
        self,
        entries: list[dict[str, Any]],
        *,
        actor_handle: str = "merge-train",
    ) -> dict[str, Any]:
        """Record archive metadata, keeping the first archive time for the same commit."""
        if not isinstance(entries, list) or not entries:
            raise StoreError("invalid_entries", "archived entries list is required")
        now = int(time.time())
        updated_modules: list[str] = []
        with self._tx():
            for item in entries:
                if not isinstance(item, dict):
                    raise StoreError("invalid_entry", "each archive entry must be an object")
                mod = str(item.get("module") or "").strip()
                sha = str(item.get("commit_sha") or "").strip().lower()
                pr_url = str(item.get("pr_url") or "").strip()
                if not mod or not re.fullmatch(r"[0-9a-f]{40}", sha):
                    raise StoreError("invalid_entry", f"invalid module or 40-hex commit_sha for {mod!r}")
                cur = self._conn.execute(
                    """
                    UPDATE verified_proofs
                    SET archived_commit_sha = ?, archived_pr_url = ?,
                        archived_at = COALESCE(CASE WHEN archived_commit_sha = ? THEN archived_at END, ?)
                    WHERE module = ?
                    """,
                    (sha, pr_url, sha, now, mod),
                )
                if cur.rowcount:
                    updated_modules.append(mod)
                    self._audit_locked(
                        "proof.archived",
                        actor_handle,
                        mod,
                        {"commit_sha": sha, "pr_url": pr_url},
                    )
        return {"archived": len(updated_modules), "modules": updated_modules}
