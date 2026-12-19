"""Run a signed test site on a migrated database snapshot."""
import base64
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import threading
from unittest.mock import patch

from ops.prepare_sqlite_3db import prepare
from ops.sqlite_3db import files
from tests import FIXTURES
from tests.support.runtime import SignedRequests, _load_runtime_module
from tests.support.snapshots import SnapshotFixture


class ThreeDatabaseHTTPFixture(SignedRequests, SnapshotFixture):
    expected_state_databases = set()

    def problem_fixture(self):
        return {}

    def setUp(self):
        super().setUp()
        self.work = self.parent / "work"
        self.state_dir = self.parent / "live-state"
        self.state_dir.mkdir()
        (self.state_dir / "ip-count.key").write_bytes(b"k" * 32)
        creds = self.parent / "credentials"
        creds.mkdir()
        (creds / "webhook").write_bytes(b"test-webhook-secret")
        (creds / "staging-basic").write_bytes(b"stage:pass123")
        self.basic_header = "Basic " + base64.b64encode(b"stage:pass123").decode()
        self._ci_v4_token = "test-ci-v4-secret-token"
        self._v4_evt_seq = 0
        self.events = []
        self.seed_mod = "Conjectures.Goldbach.SnapshotExisting"
        self.seed_sha = "1" * 64
        snapshot = self.graph.parent
        gap = json.loads((FIXTURES / "gaps.json").read_bytes())["gaps"][0]
        (snapshot / "gaps.json").write_text(json.dumps({"gaps": [gap]}))
        (snapshot / "problems.json").write_text(json.dumps(self.problem_fixture()))
        (snapshot / "history.json").write_text("[]")
        (snapshot / "revision").write_text("a" * 40)
        (snapshot / "verified-imports.json").write_text(json.dumps({self.seed_mod: self.seed_sha}))
        with closing(sqlite3.connect(self.platform)) as db, db:
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug!='goldbach'")
            db.execute("""INSERT INTO routes(desk,id,title_zh,title_en,created_at)
                          VALUES('goldbach','correlation','相关','Correlation',1)""")
            db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                             origin,opened_at,created_at,updated_at)
                          VALUES(?,'goldbach',?,?,?,?,'seed',1,1,1)""",
                       (gap["id"], gap["module"], gap["file"], gap["statement"],
                        hashlib.sha256(gap["statement"].encode()).hexdigest()))
        with closing(sqlite3.connect(self.paths["verdicts"])) as db, db:
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,1)", (gap["id"],))
        self.migrate()
        self.before = self.snapshot()
        prepare(self.out, self.work)

        env = patch.dict(os.environ, {
            "DATA_ROOT": str(snapshot.parent), "STATE_DIRECTORY": str(self.state_dir),
            "CREDENTIALS_DIRECTORY": str(creds), "RELEASE_ROOT": str(self.parent),
            "WEB_ENV": "staging", "SITE_SHA": "b" * 40, "PUBLIC_ORIGIN": "http://127.0.0.1",
            "GOLDBACH_STATIC_CDN": "0", "GOLDBACH_IMAGE_CDN": "0",
            "GOLDBACH_CI_V4_TOKEN": self._ci_v4_token, "GOLDBACH_CI_V4_URL": "http://127.0.0.1:1",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.configure_core(creds)
        self.rt = _load_runtime_module()
        handler = self.rt._load_site(snapshot, self.work)
        self.addCleanup(self.rt.current_app.stop_background_threads)
        # The tests deliver signed worker responses directly over HTTP.
        self.rt.current_app.CONTROL_PLANE.ci_v4_dispatcher.stop()
        self.rt.request_handler = lambda: handler
        server = self.rt.Server(("127.0.0.1", 0), None)
        self.addCleanup(server.server_close)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)

    def configure_core(self, creds):
        pass

    def _post_v4_webhook(self, path, payload):
        payload = dict(payload, event_id=f"three-db-{len(self.events)}")
        self.events.append((path, payload))
        return super()._post_v4_webhook(path, payload)

    def tearDown(self):
        self.assertEqual(self.before, self.snapshot())
        self.assertEqual(files.digest(self.graph), files.digest(self.work / "fact-graph.sqlite"))
        self.assertEqual({path.name for path in self.state_dir.rglob("*.sqlite3")}, self.expected_state_databases)
        self.assertEqual((self.state_dir / "ip-count.key").read_bytes(), b"k" * 32)
        for filename in ("goldbach.sqlite3", "activity.sqlite3"):
            with self.connection(filename) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def connection(self, filename, *, write=False):
        mode = 'rw' if write else 'ro'
        return closing(sqlite3.connect((self.work / filename).as_uri() + f"?mode={mode}", uri=True))
