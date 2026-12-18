"""Stop legacy startup before it creates or migrates files in a three-DB batch."""
from pathlib import Path
import sqlite3


def connect_service(path, *, timeout=10, read_only=False, pooled_read=False, pooled_write=False):
    """Open a shared service DB without recreating missing managed files."""
    if pooled_write and (read_only or pooled_read):
        raise ValueError('pooled_write cannot be combined with read_only or pooled_read')
    file = Path(path)
    if file.name not in ('goldbach.sqlite3', 'activity.sqlite3'):
        if read_only:
            return sqlite3.connect(file.absolute().as_uri() + '?mode=ro', uri=True, timeout=timeout)
        return sqlite3.connect(path, timeout=timeout)
    directory = file.parent
    if (directory / 'report.json').is_file() and not (directory / 'workspace.json').exists():
        # Audits use the same reporting queries against a frozen, self-contained batch.
        return sqlite3.connect(file.absolute().as_uri() + '?mode=ro&immutable=1', uri=True, timeout=timeout)
    if (not (directory / 'workspace.json').is_file() or (directory / 'report.json').exists()
            or file.is_symlink() or file.stat().st_nlink != 1):
        raise ValueError('需要已验证的三库工作副本')
    from . import core_postgres
    if pooled_read:
        # Use the same PostgreSQL reader (including its timeout) as Lifecycle.
        # Preserve the caller's authority check and the existing SQLite mode.
        pg = core_postgres.connect(file, read_only=True, pooled=True, require_active=not read_only)
    elif pooled_write:
        # Share the bounded PostgreSQL write session pool with Desk transactions.
        # Callers must open explicit transactions (BEGIN IMMEDIATE) for writes.
        pg = core_postgres.connect(file, read_only=False, pooled=True, implicit=False)
    else:
        pg = core_postgres.connect(file, read_only=read_only, implicit=not read_only, timeout=timeout)
    if pg is not None:
        return pg
    mode = 'ro' if read_only else 'rw'
    db = sqlite3.connect(file.absolute().as_uri() + f'?mode={mode}', uri=True, timeout=timeout)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        if read_only:
            db.execute('PRAGMA query_only=ON')
        else:
            db.execute('PRAGMA synchronous=FULL')
        return db
    except Exception:
        db.close()
        raise


def reject_three_db_target(db_path):
    path = Path(db_path).absolute()
    for parent in {path.parent.resolve(), path.resolve().parent}:
        # Check the parent as well for control-plane/platform.sqlite3.
        for root in (parent, parent.parent) if parent.name == 'control-plane' else (parent,):
            if ((root / 'goldbach.sqlite3').exists() or (root / 'activity.sqlite3').exists()) and (
                    (root / 'report.json').exists() or (root / 'workspace.json').exists()):
                raise ValueError('旧服务禁止初始化三库目录，请在独立工作副本使用三库入口')
