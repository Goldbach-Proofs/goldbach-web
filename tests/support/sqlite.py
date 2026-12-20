"""Synthetic desk state for lifecycle, read-path and benchmark tests."""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from deploy.web.desk.three_db_lifecycle import ACTIVITY, CORE, initialize_working_copy
from ops.sqlite_3db import convert, schema

G = ("goldbach", "g")
H = ("erdos", "h")
CLOSE = dict(event_id="e1", expected_rev=1, now=3601)
REOPEN = dict(event_id="e2", expected_rev=2, now=3602)
CUT = "L-goldbach-cut-" + hashlib.sha256(b"goldbach\nchild").hexdigest()[:24]
CUT_SHA = hashlib.sha256(b"child").hexdigest()


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db


def _build_raw(root):
    with database(root / CORE) as db:
        schema.create_empty(db, "platform")
        schema.create_empty(db, "actor-moderation")
        db.executescript(Path(convert.__file__).with_name("desks.sql").read_text(encoding="utf-8"))
        db.executescript(convert.OUTBOX.format(name="core_outbox"))
        for desk, gap in (G, H):
            db.execute("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES(?,'','',0)", (desk,))
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                         opened_at,created_at,updated_at) VALUES(?,?,?,?,?,?,0,0,0)""",
                       (gap, desk, gap, gap, gap, "sha-" + gap))
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,?,0)", (desk, gap))
        db.execute("INSERT INTO goldbach_task_openings VALUES('goldbach',?,0)", (CUT,))
        db.execute("INSERT INTO desk_reductions VALUES('goldbach',11,'g','m','live',NULL)")
        db.execute("INSERT INTO cut_premises VALUES('goldbach',11,1,?)", (CUT,))
        db.execute("INSERT INTO cut_tasks VALUES('goldbach',?,?)",
                   (CUT, json.dumps(dict(id=CUT, statement="child"))))
        db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                      handle,ip_key,claimed_at,expires_at,absolute_expires_at)
                      VALUES('goldbach',20,'old','g','sha-g','a','ip',0,8000,8000),
                            ('erdos',20,'old','g','sha-g','a','ip',0,8000,8000)""")
    with database(root / ACTIVITY) as db:
        schema.create_empty(db, "task-display")
        db.executescript(convert.RECEIPTS + convert.OUTBOX.format(name="activity_outbox"))
        db.execute("""INSERT INTO task_display_leases(lease_id,github_uid,desk,gap,statement_sha256,
                      created_at,renewed_at,expires_at,handle)
                      VALUES(10,1,'goldbach','g','sha-g',0,3540,3720,'a'),
                            (11,2,'goldbach','g','sha-g',0,3540,3720,'b'),
                            (12,3,'erdos','g','sha-g',0,3540,3720,'c')""")
        db.execute("""INSERT INTO display_heartbeat_credits(desk,lease_id,hour_index,github_uid,
                      handle,gap,points,credited_at) VALUES('goldbach',5,1,1,'a','old',1,0)""")


_raw_init = Lock()


@cache
def _raw_images():
    # Stop before bootstrap so each test creates its own workspace identity,
    # WAL files, lifecycle guards and migration history.
    with TemporaryDirectory() as folder:
        root = Path(folder)
        _build_raw(root)
        return tuple((name, (root / name).read_bytes()) for name in (CORE, ACTIVITY))


def raw_copy(root):
    with _raw_init:
        images = _raw_images()
    for name, image in images:
        with (root / name).open("xb") as output:
            output.write(image)


def bootstrap(root):
    result = initialize_working_copy(root, confirm_working_copy=True)
    for name in (CORE, ACTIVITY):
        with database(root / name) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    return result


def claim(db, rev=1, seq=21, desk="goldbach", gap="g", sha="sha-g"):
    db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                 handle,ip_key,claimed_at,expires_at,absolute_expires_at,task_rev)
                 VALUES(?,?,?,?,?,'a','ip',0,8000,8000,?)""", (desk, seq, str(seq), gap, sha, rev))


def renew(svc, now=3600):
    return svc.display("renew", uid=1, handle="a", desk="goldbach", lease_id=10, now=now)


def register(svc, desk="goldbach", gap="g", uid=1, now=3603, **kwargs):
    return svc.display("register", uid=uid, handle="a", desk=desk, gap=gap, now=now, **kwargs)
