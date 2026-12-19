"""A locally generated, accepted submission and its bound desk lease."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from deploy.desk import Desk
from deploy.web.control_plane import bridge
from deploy.web.desk.three_db_lifecycle import CORE
from tests.support.sqlite import bootstrap, database, raw_copy

HEAD = "a" * 40
SHA = "b" * 64
COMMIT = "c" * 40
FINISHED = 1_700_000_000
M = "Conjectures.Test"
ENTRY = "lean/Conjectures/Test.lean"
FILES = [dict(path=ENTRY, sha256=SHA, bytes=3)]
ARCHIVE = dict(module=M, commit_sha=COMMIT)


class BridgeFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        raw_copy(self.root)
        with database(self.root / CORE) as db:
            # Same head on another desk and another accepted proof in the same gap.
            db.execute("""UPDATE goldbach_leases SET pr=0,head=?,submitted_at=1,received_at=2,
                          target_module=?,source_sha256=?""", (HEAD, M, SHA))
            db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                target_module,run_id,verdict,finished_at)
                VALUES('goldbach',30,'other','g','sha-other','z','ip',0,1,1,0,'other',1,
                       'Other',99,'ACCEPTED',2)""")
        bootstrap(self.root)
        self.desk = Desk.from_three_db(self.root, [dict(id="g", statement="g", module=M)], b"local")
        self.app = SimpleNamespace(DESKS={"goldbach": self.desk}, GAP_DESKS={"g": "goldbach"},
                                   TASK_ROUTE={"g": "route"}, GAPS=[dict(id="g")])
        db = sqlite3.connect(self.root / CORE, isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        self.db = db
        self.store = SimpleNamespace(_conn=db, _lock=RLock())
        self.payload = dict(desk="goldbach", task_id="g", statement_sha256="sha-g", kind="prove",
                            desk_submission_id=HEAD, submission_id="s", module=M, entry_file=ENTRY, files=FILES)
        db.execute("INSERT INTO actors(id,handle,created_at) VALUES(1,'a',0)")
        db.execute("""INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
            handle,bundle_sha256,file_count,total_bytes,files_json,state,diagnostic,created_at,finished_at)
            VALUES('s','goldbach','g','prove',?,?,1,'a','digest',1,3,?,'accepted','test',1,?)""",
            (M, ENTRY, json.dumps(FILES), FINISHED))
        db.execute("""INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,
            stage,result_json,created_at,finished_at)
            VALUES('j','verify','goldbach','s',1,?,'completed','accepted',?,1,?)""",
            (json.dumps(self.payload), json.dumps({"verdict": "accepted"}), FINISHED))
        db.execute("""UPDATE tasks SET status='proved',canonical_submission_id='s',
            resolved_module=?,resolved_sha256=? WHERE id='g'""", (M, SHA))
        db.execute("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,
            entry_file,entry_sha256,files_json,verified_at,archived_commit_sha,archived_at)
            VALUES(?,'goldbach','g','s',?,?,?,2,?,3)""", (M, ENTRY, SHA, json.dumps(FILES), COMMIT))

    def verified(self):
        return bridge.sync_verified_to_desk(self.app, self.store, "j", {"verdict": "accepted"})

    def archived(self, *entries):
        return bridge.sync_archived_to_desk(self.app, self.store, list(entries) or [ARCHIVE])

    def lease(self):
        return self.db.execute("SELECT * FROM goldbach_leases WHERE desk='goldbach' AND token_hash='old'").fetchone()

    def verdict_count(self):
        return self.db.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
