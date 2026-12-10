"""Read frozen snapshots only. Publish a complete, private directory in one rename."""
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager

from . import schema


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def require_no_sidecars(path):
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError(f"{path.name} 兼容空表或占位文件存在旁文件")


def empty_placeholders(state, platform):
    """Accept only the two known inactive root files beside the actual platform DB."""
    found = {}
    for name in ("platform.sqlite3", "control_plane.sqlite3"):
        path = state / name
        if path == platform:
            continue
        require_no_sidecars(path)
        if not os.path.lexists(path):
            continue
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"{name} 占位文件不是独立普通文件")
        if name == "platform.sqlite3":
            if path.stat().st_size:
                raise ValueError("state/platform.sqlite3 占位文件非空")
        else:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                schema.validate_empty_control_plane(db)
        found["state/" + name] = path
    return found


def inputs(state, platform, graph):
    paths = {name: state / (name + ".sqlite3") for name in schema.source_names(state)}
    paths.update(platform=platform, **{"fact-graph": graph})
    audited = {**paths, **empty_placeholders(state, platform)}
    # Known snapshot layout only. Archives in other subdirectories are never imported.
    for directory in {state, state / "control-plane", platform.parent}:
        if not directory.exists():
            continue
        for path in directory.iterdir():
            if path.suffix.lower() in {".sqlite", ".sqlite3", ".db"} and path not in audited.values():
                raise ValueError(f"未知源库 {path}")
    seen = set()
    hashes = {}
    for name, path in audited.items():
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"缺少源库或文件为符号链接 {path}")
        stat = path.stat()
        identity = stat.st_dev, stat.st_ino
        if identity in seen:
            raise ValueError(f"重复的源文件 {path}")
        seen.add(identity)
        hashes[name] = digest(path)
        # immutable=1 ignores WAL. Never open SQLite on a live DB or silently
        # discard committed frames. Even empty sidecars are part of the audit.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.is_symlink():
                raise ValueError(f"拒绝旁文件链接 {sidecar}")
            if sidecar.exists():
                if not sidecar.is_file() or (suffix != "-shm" and sidecar.stat().st_size):
                    raise ValueError(f"存在未合并日志 {sidecar}，请停写后用 SQLite backup 重新取快照")
                hashes[name + suffix] = digest(sidecar)
        # Comparison and benchmark entry points also use this inventory independently.
        if name in schema.SHARED_STORES:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if schema.validate(db, name):
                    require_no_sidecars(path)
    return paths, hashes


def safe_output(output, protected):
    if os.path.lexists(output):
        raise FileExistsError(f"输出路径已存在 {output}")
    # Resolve the parent, never follow a dangling symlink at the leaf.
    parent = output.parent.resolve(strict=True)
    if not parent.is_dir() or output.name in ("", ".", ".."):
        raise ValueError("请指定现有父目录下的全新批次名")
    for source in protected:
        source = source.resolve(strict=True)
        if any(ancestor.samefile(source) for ancestor in (parent, *parent.parents)):
            raise ValueError(f"输出目录必须与源目录隔离 {source}")
    return parent / output.name


def publish(staging, output):
    # os.rename can overwrite a concurrently created empty directory on POSIX.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(staging), os.fsencode(output)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError("此系统不支持排他目录重命名，请使用 macOS 或支持 renameat2 的 Linux")
    if result != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), output)


@contextmanager
def batch(output):
    staging = Path(tempfile.mkdtemp(dir=output.parent, prefix=".3db-"))
    try:
        yield staging
        for path in staging.iterdir():
            path.chmod(0o400 if path.name == "fact-graph.sqlite" else 0o600)
            with path.open("rb") as f:
                os.fsync(f.fileno())
        publish(staging, output)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
