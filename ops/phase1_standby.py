"""Check an incoming web revision on disposable copies while the current slot serves traffic."""
from contextlib import closing, contextmanager, ExitStack
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

if __package__:
    from . import phase1_writer as writer
    from .phase1_handoff import public_scope, public_responses
else:
    import phase1_writer as writer
    from phase1_handoff import public_scope, public_responses


@contextmanager
def unchanged_databases(work):
    # SQLite data_version is comparable across time on the *same* connection.
    # It detects committed DML and DDL through any connection opened by the candidate.
    with ExitStack() as stack:
        observers = []
        for name in (*writer.DATA_FILES, 'fact-graph.sqlite'):
            path = work / name
            db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)))
            observers.append((path, path.stat(), db, db.execute('PRAGMA data_version').fetchone()))
        yield
        for path, original, db, version in observers:
            if path.stat().st_ino != original.st_ino or db.execute('PRAGMA data_version').fetchone() != version:
                raise ValueError('Ordinary release modified a database during preview')


def preview(state, root, doc, scratch, origin, load_app, *, asset_cache=None):
    from web.geo import china_ip_ranges
    from web.handler_get import render_homepage

    # This immutable release asset does not depend on the live writer. Parse
    # it while the old slot still handles writes, before the promotion window.
    with writer.timed('preview_geo'):
        china_ip_ranges(Path(__file__).resolve().parents[1] / 'deploy' / 'china-apnic.txt')

    # An SQLite online backup includes committed WAL frames. The separate snapshots
    # are used only for code compatibility, never for restore or promotion.
    deadline = time.monotonic() + 90

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('Standby database copy timed out')

    with tempfile.TemporaryDirectory(prefix='.phase1-preview-', dir=scratch) as directory:
        target = Path(directory)
        work = target / 'work'
        work.mkdir()
        (target / 'catalogue').mkdir()
        for name, digest in doc['hashes'].items():
            src, dest = root / name, target / name
            if dest.parent == work and dest.name in writer.DATA_FILES:
                with closing(sqlite3.connect(src.as_uri() + '?mode=ro', uri=True)) as source, \
                     closing(sqlite3.connect(dest)) as copy:
                    source.backup(copy, pages=256, progress=progress)
            else:
                shutil.copyfile(src, dest)
                if writer.digest(dest) != digest:
                    raise ValueError('Pinned preview file changed')
        receipt = work / 'workspace.json'
        metadata = json.loads(receipt.read_bytes())
        if metadata.get('postgres_schema'):
            # The server validates a disposable SQLite clone but connects to the current PostgreSQL
            # namespace. Enforce read-only SQL even for shared service helpers used by a candidate.
            receipt.write_text(json.dumps(dict(metadata, postgres_preview=True)))
        with unchanged_databases(work):
            with writer.timed('preview_validation'):
                writer.validate_work(state, doc, target, asset_cache=asset_cache)
            with writer.timed('preview_render'):
                scope = public_scope(work)
                app = load_app(target, origin)
                for desk in app.DESKS.values():
                    app.board_snapshot(desk)
                responses = public_responses(app)
            hosts = ('localhost', 'staging.goldbach.tech', 'www.goldbach.tech', 'www.movan.tech')
            pages = {host: render_homepage(app, 'goldbach', 'zh', {'Host': host}).encode() for host in hosts}
        return app.RELEASE_SHA, pages, responses, scope
