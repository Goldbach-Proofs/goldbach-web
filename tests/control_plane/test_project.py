import concurrent.futures
import tempfile
import unittest
from unittest.mock import Mock

from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project import Project, LEASE
from deploy.web.control_plane.routes import projects
from deploy.web.control_plane.store import PlatformStore
from deploy.web.projects import PROJECTS
from deploy.web.prompts import render_join_guide, render_home_prompt


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PlatformStore(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = PROJECTS["liuxiv"]
        self.p = Project(self.store._conn, "liuxiv", self.cfg, 100)
        self.spec = dict(kind="proposal", id="T000001", dependencies=[], goal="prove", location="25.1",
                         source=self.cfg["papers"][0]["url"], acceptance="all cases")
        self.path = ["research/projects/liuxiv/tasks/T000001.json"]

    def roles(self):
        for i, role in enumerate(("architect", "developer", "reviewer"), 1):
            self.assertEqual(self.p.join(i, f"Person-{i}")["role"], role)

    def publish(self):
        self.roles()
        p = self.p
        p.register(5, "a"*40, 1, self.path, self.spec)
        with self.assertRaises(StoreError):
            p.verify(5, "a"*40, True)
        with self.assertRaises(StoreError):
            p.review(5, "a"*40, 1, "approve", "self")
        p.review(5, "a"*40, 3, "approve", "checked source")
        p.verify(5, "a"*40, True)
        p.merged(5, "a"*40, 7)
        self.assertEqual(p.work(2)["action"], "claim")

    def test_full_cycle(self):
        self.publish()
        p = self.p
        t = p.claim(2, "T000001")
        with self.assertRaises(StoreError):
            p.claim(2, "T000001")
        spec = dict(kind="implementation", id=t["id"], revision=t["revision"])
        for bad in ("../Test.lean", "A.txt", "File.lean/B.lean", "A.lean/../B.lean"):
            with self.assertRaises(StoreError):
                p.register(8, "b"*40, 2, [t["directory"]+bad], spec)
        files = [t["directory"] + "Test.lean"]
        with self.assertRaises(StoreError):
            p.register(8, "b"*40, 2, files, dict(spec, revision="0"*40))
        p.register(8, "b"*40, 2, files, spec)
        p.review(8, "b"*40, 3, "approve", "checked")
        p.register(8, "c"*40, 2, files, spec)
        for sha in ("b"*40, "c"*40):
            with self.assertRaises(StoreError):
                p.verify(8, sha, True)
        p.review(8, "c"*40, 3, "changes", "missing case")
        with self.assertRaises(StoreError):
            p.verify(8, "c"*40, True)
        p.register(8, "d"*40, 2, files, spec)
        p.review(8, "d"*40, 3, "approve", "all cases")
        p.verify(8, "d"*40, True)
        for _ in range(2):
            p.merged(8, "d"*40, 7)
        self.assertEqual(p.get("task", t["id"])["state"], "done")
        self.assertEqual(sum(c["points"] for c in p.rows("credit")), 4)

    def test_dependencies_and_expiry(self):
        self.publish()
        p = self.p
        self.assertFalse(p.ready(dict(state="published", dependencies=["T000001"])))
        t = p.claim(2, "T000001")
        p.now += LEASE + 1
        self.assertTrue(p.ready(t))
        with self.assertRaises(StoreError):
            p.renew(2)

    def test_isolation(self):
        self.roles()
        other = Project(self.store._conn, "second", self.cfg, 100)
        self.assertEqual(other.rows("member"), [])
        for lang in ("en", "zh"):
            self.assertIn("project join liuxiv", render_home_prompt(None, "liuxiv", lang))
            for role in self.cfg["weights"]:
                self.assertIn(role, render_join_guide(None, "liuxiv", lang))
            self.assertNotIn("project join", render_home_prompt(None, "langlands", lang))

    def test_identity_and_concurrent_join(self):
        def join(i):
            with self.store._tx():
                return self.p.join(42, "Agent")
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            responses = list(pool.map(join, range(8)))
        self.assertEqual(len(self.p.rows("member")), 1)
        self.assertTrue(all(r == responses[0] for r in responses))
        req = Mock(store=self.store)
        req.read_json.return_value = {"role": "reviewer"}
        req.plane._authenticate_hard_flag_user.return_value = {"github_uid": 42, "handle": "Agent"}
        with self.assertRaises(StoreError):
            projects.participant(req, "liuxiv", "join")
        req.read_json.return_value = {}
        projects.participant(req, "liuxiv", "join")
        self.assertEqual(req.send_json.call_args.args[1]["role"], "architect")
        with self.assertRaises(StoreError):
            projects.participant(req, "goldbach", "join")
