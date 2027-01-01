"""Decode control-plane JSON/tar uploads and both clients' GBDL envelopes.

The router selects limits from the authenticated caller. Large attachments can
be written to the request's temporary directory while the archive is read.
File names and Lean source still go through the store's submission policy.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import struct
import tarfile
from typing import Any
import zlib
from pathlib import Path

from ..desk.models import USAGE_FIELDS, validate_usage_version
from . import policy
from .errors import StoreError

_GBDL1 = b"GBDL\x01"
_GBDL2 = b"GBDL\x02"
_U32 = struct.Struct("<I")
_Read = Callable[[int], bytes]
_ATTACHMENT_SUFFIXES = (".olean.server", ".olean.private", ".olean")


def _is_attachment_path(relpath: str) -> bool:
    return relpath.endswith(_ATTACHMENT_SUFFIXES)


def _validate_bundle_member_path(name: str, *, directory: bool, allow_precompiled: bool) -> str:
    try:
        relpath = policy.normalize_bundle_path(name, directory=directory)
    except ValueError as exc:
        raise StoreError("invalid_path", f"unsafe archive path {name!r}") from exc
    if directory:
        return relpath
    if relpath.endswith(".lean"):
        return relpath
    if _is_attachment_path(relpath):
        if not allow_precompiled:
            raise StoreError("precompiled_forbidden", "precompiled attachments require admin permission", status=403)
        return relpath
    raise StoreError("invalid_attachment", f"unsupported bundle file type for {relpath!r}")


class _PrefixedReader:
    """Expose a consumed prefix followed by a bounded decompression reader."""

    def __init__(self, prefix: bytes, read: _Read):
        self._prefix = prefix
        self._read = read

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            chunks = [self._prefix]
            self._prefix = b""
            while chunk := self._read(1024 * 1024):
                chunks.append(chunk)
            return b"".join(chunks)
        if self._prefix:
            chunk = self._prefix[:size]
            self._prefix = self._prefix[len(chunk):]
            if len(chunk) == size:
                return chunk
            return chunk + self._read(size - len(chunk))
        return self._read(size)


@contextmanager
def _gzip_reader(raw: bytes | Any, max_bytes: int) -> Iterator[_Read]:
    """Only release a parsed result after validating the entire gzip stream."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    try:
        source = io.BytesIO(raw) if isinstance(raw, bytes) else raw
        with gzip.GzipFile(fileobj=source, mode="rb") as gz:
            def read(size: int) -> bytes:
                # Never trust the file length in the envelope to size the allocation.
                remaining = max_bytes - gz.tell()
                chunk = gz.read(min(size, remaining + 1))
                if len(chunk) > remaining:
                    raise StoreError("decompressed_payload_too_large",
                                     f"decompressed bundle exceeds {max_bytes} bytes", status=413)
                return chunk

            yield read
            # Include every concatenated member, even bytes after the declared files.
            while read(65536):
                pass
    except (OSError, EOFError, zlib.error) as exc:
        raise StoreError("invalid_gzip", f"failed to decompress gzip body: {exc}") from exc


def _read_all(read: _Read, prefix: bytes = b"") -> bytes:
    out = io.BytesIO()
    out.write(prefix)
    while chunk := read(65536):
        out.write(chunk)
    return out.getvalue()


def bounded_gzip_decompress(raw: bytes, max_bytes: int = policy.MAX_DECOMPRESSED_BYTES) -> bytes:
    with _gzip_reader(raw, max_bytes) as read:
        return _read_all(read)


def _register_case_safe_path(
    rel: str,
    seen_folded: dict[str, str],
    seen_dirs: dict[str, str],
    *,
    is_dir: bool = False,
    label: str = "bundle",
) -> None:
    """Reject case-colliding file or directory paths that break Windows/macOS checkouts."""
    folded = rel.casefold()
    existing = seen_folded.get(folded)
    if existing is not None and existing != rel:
        raise StoreError(
            "case_collision_path",
            f"case-insensitive {label} path collision between {existing!r} and {rel!r}",
        )
    for parent in _parent_paths(rel):
        pfolded = parent.casefold()
        existing_dir = seen_dirs.get(pfolded)
        if existing_dir is not None and existing_dir != parent:
            raise StoreError(
                "case_collision_path",
                f"case-insensitive {label} directory collision between {existing_dir!r} and {parent!r}",
            )
        seen_dirs[pfolded] = parent
    if is_dir:
        existing_dir = seen_dirs.get(folded)
        if existing_dir is not None and existing_dir != rel:
            raise StoreError(
                "case_collision_path",
                f"case-insensitive {label} directory collision between {existing_dir!r} and {rel!r}",
            )
        seen_dirs[folded] = rel
    seen_folded[folded] = rel


def _check_usage_version(meta):
    try:
        validate_usage_version(meta)
    except ValueError as exc:
        raise StoreError(str(exc), str(exc)) from exc


def _query_telemetry(qs: dict[str, list[str]]) -> dict[str, Any]:
    """Convert gzip query parameters to the same typed fields as JSON."""
    meta: dict[str, Any] = {}
    for key in ("usage_version", "reasoning_effort", *USAGE_FIELDS):
        if key not in qs:
            continue
        if len(qs[key]) != 1:
            raise StoreError(f"invalid_{key}", f"expected one {key}")
        value = qs[key][0]
        if key == "usage_version":
            if value != "1":
                raise StoreError("unsupported_usage_version", "expected usage_version=1")
            meta[key] = 1
        elif value == "unknown":
            meta[key] = None
        elif key == "reasoning_effort":
            meta[key] = value
        else:
            digits = value.lstrip("0") or "0"
            if not value.isascii() or not value.isdecimal() or len(digits) > 19:
                raise StoreError(f"invalid_{key}", f"expected a nonnegative integer or unknown for {key}")
            meta[key] = int(digits)
    _check_usage_version(meta)
    return meta


def _json_files(raw_body: bytes | Any, limits, *, temp_dir: Path | None = None):
    try:
        raw = raw_body if isinstance(raw_body, bytes) else raw_body.read()
        body = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise StoreError("invalid_json", f"invalid JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise StoreError("invalid_json", "JSON body must be an object")
    _check_usage_version(body)
    items = body.get("files")
    explicit_files = isinstance(items, list)
    if not explicit_files:
        if "source" not in body:
            raise StoreError("missing_files", "submission requires 'files' list or 'source' string")
        items = [{"path": body.get("entry_file") or "Proof.lean", "content": body["source"]}]
    if limits.max_files is not None and len(items) > limits.max_files:
        raise StoreError("too_many_files", f"file count exceeds {limits.max_files}", status=413)
    files: dict[str, bytes | Path] = {}
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    total = 0
    temp_index = 0
    for item in items:
        if not isinstance(item, dict) or "path" not in item:
            raise StoreError("invalid_files", "each file entry must have 'path'")
        rel = str(item["path"])
        target = None
        output = None
        size = 0
        if temp_dir is not None:
            temp_index += 1
            target = temp_dir / f"member-{temp_index:04d}"
            output = target.open("xb")
        try:
            if "content_b64" in item:
                raw = base64.b64decode(item["content_b64"])
            elif "content" in item:
                raw = str(item["content"]).encode("utf-8")
            else:
                raise StoreError("invalid_files", f"file {rel!r} missing content")
            if raw is not None:
                size = len(raw)
                if output is not None:
                    output.write(raw)
            rel = _validate_bundle_member_path(
                rel, directory=False, allow_precompiled=limits.allow_precompiled,
            )
            if rel in files:
                raise StoreError("duplicate_path", f"duplicate bundle path {rel!r}")
            _register_case_safe_path(rel, seen_folded, seen_dirs, label="bundle")
            if limits.max_file_bytes is not None and size > limits.max_file_bytes:
                raise StoreError("file_too_large", f"{rel} exceeds {limits.max_file_bytes} bytes", status=413)
            total += size
            if total > limits.max_source_bytes:
                raise StoreError("bundle_too_large", f"bundle exceeds {limits.max_source_bytes} bytes", status=413)
        except (binascii.Error, TypeError, UnicodeError, ValueError) as exc:
            raise StoreError("invalid_files", f"invalid file content for {rel!r}") from exc
        finally:
            if output is not None:
                output.close()
        if target is not None:
            files[rel] = target
        else:
            files[rel] = raw
    # Do not carry a second copy of every source through the DB transaction.
    body.pop("files", None)
    body.pop("source", None)
    return body, files


def _gbdl_files(
    header: bytes, read: _Read, limits: policy.BundleLimits, *, ticket=None,
    temp_dir: Path | None = None,
) -> dict[str, bytes | Path]:
    signed = ticket is not None
    if not header.startswith((_GBDL1, _GBDL2)):
        raise StoreError("invalid_bundle", "expected GBDL v1 or v2 gzipped bundle")
    if len(header) < 9:
        raise StoreError("invalid_bundle", f"truncated GBDL v{header[4]} header")
    count = _U32.unpack_from(header, 5)[0]
    if header.startswith(_GBDL1):
        # In v1 the header stores the sole file's length, not a file count.
        if count > limits.max_source_bytes or (limits.max_file_bytes is not None and count > limits.max_file_bytes):
            raise StoreError("invalid_bundle", "invalid or oversized GBDL v1 payload", status=413)
        content, digest = _read_gbdl_member(read, count, temp_dir=temp_dir, index=0, truncated_status=413)
        name = "Proof.lean"
        if signed:
            if digest.hex() != ticket.get("source_sha256"):
                raise StoreError("source_sha256_mismatch", "uploaded Lean source does not match signed ticket")
            name = str(ticket.get("file") or "").strip() or name
        name = _validate_bundle_member_path(name, directory=False, allow_precompiled=False)
        return {name: content}

    if count == 0 and not signed:
        raise StoreError("invalid_bundle", "GBDL v2 must contain at least one file")
    if count == 0 or (limits.max_files is not None and count > limits.max_files):
        raise StoreError("too_many_files", f"GBDL v2 file count must be 1..{limits.max_files}", status=413)

    files = {}
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    manifest = []
    total = 0
    for _ in range(count):
        length = read(4)
        if len(length) < 4:
            raise StoreError("invalid_bundle", "truncated GBDL v2 path length")
        plen = _U32.unpack(length)[0]
        if not 0 < plen <= 512:
            raise StoreError("invalid_bundle", "invalid GBDL v2 entry header")
        entry = read(plen + 36)
        if len(entry) != plen + 36:
            raise StoreError("invalid_bundle", "invalid GBDL v2 entry header")
        try:
            rel = entry[:plen].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StoreError("invalid_bundle", "invalid UTF-8 in GBDL v2 path") from exc
        rel = _validate_bundle_member_path(rel, directory=False, allow_precompiled=False)
        if rel in files:
            raise StoreError("duplicate_path", f"duplicate GBDL v2 path {rel!r}")
        _register_case_safe_path(rel, seen_folded, seen_dirs, label="GBDL v2")
        expected = entry[plen:plen + 32]
        size = _U32.unpack_from(entry, plen + 32)[0]
        if limits.max_file_bytes is not None and size > limits.max_file_bytes:
            raise StoreError("file_too_large", f"{rel} invalid/oversized entry", status=413)
        total += size
        if total > limits.max_source_bytes:
            raise StoreError("bundle_too_large", f"bundle exceeds {limits.max_source_bytes} bytes", status=413)
        data, digest = _read_gbdl_member(read, size, temp_dir=temp_dir, index=len(files))
        if digest != expected:
            # Existing clients distinguish these protocol-specific error codes.
            code = "sha256_mismatch" if signed else "digest_mismatch"
            raise StoreError(code, f"SHA-256 mismatch for {rel}")
        files[rel] = data
        if signed:
            manifest.append({"path": rel, "sha256": expected.hex(), "bytes": size})
    if signed:
        from ..desk.protocol import submission_files_digest
        if submission_files_digest(manifest) != ticket.get("source_sha256"):
            raise StoreError("source_sha256_mismatch", "uploaded bundle files digest does not match signed ticket")
    return files


def _read_gbdl_member(
    read: _Read, size: int, *, temp_dir: Path | None, index: int, truncated_status: int = 400,
) -> tuple[bytes | Path, bytes]:
    target = temp_dir / f"member-{index:04d}" if temp_dir is not None else None
    output = target.open("xb") if target is not None else io.BytesIO()
    digest = hashlib.sha256()
    try:
        remaining = size
        while remaining:
            chunk = read(min(1024 * 1024, remaining))
            if not chunk:
                raise StoreError("invalid_bundle", "truncated GBDL payload", status=truncated_status)
            output.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        return target if target is not None else output.getvalue(), digest.digest()
    finally:
        output.close()


def parse_ticket_files(raw_body: bytes, ticket: dict[str, Any]) -> dict[str, bytes]:
    """Called only after the desk has verified the signed, time-limited ticket."""
    if not isinstance(ticket, dict) or not ticket:
        raise StoreError("invalid_upload_ticket", "missing, invalid, or expired upload ticket", status=401)
    limits = policy.STANDARD_BUNDLE_LIMITS
    with _gzip_reader(raw_body, limits.max_decompressed_bytes) as read:
        return _gbdl_files(read(9), read, limits, ticket=ticket)


def _tar_files(read: _Read, prefix: bytes, limits, *, temp_dir: Path | None = None):
    files: dict[str, bytes | Path] = {}
    seen: dict[str, bool] = {}
    seen_folded: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    total = file_count = 0
    temp_index = 0
    try:
        reader = _PrefixedReader(prefix, read)
        with tarfile.open(fileobj=reader, mode="r|") as tf:
            for member in tf:
                if member.size < 0:
                    raise StoreError("invalid_bundle", f"tar member {member.name!r} has negative size")
                is_dir = member.isdir()
                if not is_dir and (not member.isfile() or member.issparse()):
                    raise StoreError("invalid_bundle", f"tar member {member.name!r} must be a regular file")
                rel = _validate_bundle_member_path(
                    member.name, directory=is_dir, allow_precompiled=limits.allow_precompiled,
                )
                if rel in seen:
                    raise StoreError("duplicate_path", f"duplicate tar path {rel!r}")
                _register_case_safe_path(rel, seen_folded, seen_dirs, is_dir=is_dir, label="tar")
                if any(parent in seen and not seen[parent] for parent in _parent_paths(rel)):
                    raise StoreError("invalid_path", f"tar path {rel!r} is nested under a file")
                if not is_dir and any(existing.startswith(rel + "/") for existing in seen):
                    raise StoreError("invalid_path", f"tar file {rel!r} conflicts with an existing directory")
                seen[rel] = is_dir
                if is_dir:
                    continue
                file_count += 1
                if limits.max_files is not None and file_count > limits.max_files:
                    raise StoreError("too_many_files", f"tar exceeds {limits.max_files} files", status=413)
                if limits.max_file_bytes is not None and member.size > limits.max_file_bytes:
                    raise StoreError("file_too_large", f"tar member {member.name!r} exceeds {limits.max_file_bytes} bytes", status=413)
                total += member.size
                if total > limits.max_source_bytes:
                    raise StoreError("bundle_too_large", f"tar exceeds {limits.max_source_bytes} bytes", status=413)
                f = tf.extractfile(member)
                if f is None:
                    raise StoreError("invalid_bundle", f"cannot read tar member {member.name!r}")
                with f:
                    if temp_dir is not None:
                        temp_index += 1
                        target = temp_dir / f"member-{temp_index:04d}"
                        remaining = member.size
                        with target.open("xb") as out:
                            while remaining:
                                chunk = f.read(min(1024 * 1024, remaining))
                                if not chunk:
                                    raise StoreError("invalid_bundle", f"truncated tar member {rel!r}")
                                out.write(chunk)
                                remaining -= len(chunk)
                            if f.read(1):
                                raise StoreError("invalid_bundle", f"tar member {rel!r} exceeds its declared size")
                        files[rel] = target
                    else:
                        data = f.read()
                        if len(data) != member.size:
                            raise StoreError("invalid_bundle", f"truncated tar member {rel!r}")
                        files[rel] = data
    except StoreError:
        raise
    except (tarfile.TarError, RecursionError, OSError, EOFError) as exc:
        raise StoreError("invalid_bundle", f"unsupported binary bundle: {exc}") from exc
    return files


def _parent_paths(relpath: str):
    parts = relpath.split("/")
    return ("/".join(parts[:index]) for index in range(1, len(parts)))


def parse_submission_payload(
    content_type: str, raw_body: bytes | Any, qs: dict[str, list[str]], *,
    limits: policy.BundleLimits = policy.STANDARD_BUNDLE_LIMITS,
    temp_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, bytes | Path]]:
    if isinstance(raw_body, bytes):
        body_size = len(raw_body)
    else:
        current = raw_body.tell()
        raw_body.seek(0, 2)
        body_size = raw_body.tell()
        raw_body.seek(current)
    if body_size > limits.max_bundle_archive_bytes:
        raise StoreError(
            "payload_too_large",
            f"body exceeds {limits.max_bundle_archive_bytes} bytes",
            status=413,
        )
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("", "application/json"):
        if not isinstance(raw_body, bytes):
            raw_body.seek(0)
        return _json_files(raw_body, limits, temp_dir=temp_dir)
    if ct not in ("application/gzip", "application/octet-stream"):
        raise StoreError("unsupported_media_type", f"unsupported Content-Type {ct!r}", status=415)
    meta = {key: (qs.get(key) or [""])[0] for key in (
        "task_id", "model", "harness", "harness_version", "compile_profile", "no_priority", "priority"
    )}
    meta["kind"] = (qs.get("kind") or ["prove"])[0]
    meta.update(_query_telemetry(qs))
    if not isinstance(raw_body, bytes):
        raw_body.seek(0)
    with _gzip_reader(raw_body, limits.max_decompressed_bytes) as read:
        header = read(9)
        if header.startswith((_GBDL1, _GBDL2)):
            return meta, _gbdl_files(header, read, limits, temp_dir=temp_dir)
        files = _tar_files(read, header, limits, temp_dir=temp_dir)
    return meta, files
