import concurrent.futures
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project import Project, LEASE
from deploy.web.control_plane.routes import projects
from deploy.web.control_plane.store import PlatformStore
from deploy.web.projects import PROJECTS
from deploy.web.prompts import render_join_guide, render_home_prompt
from tests.control_plane.project_fixtures import PLAN, REPORT


class ProjectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PlatformStore(tmp.name)
        self.addCleanup(self.store.close)
        self.cfg = PROJECTS["liuxiv"]
        self.p = Project(self.store._conn, "liuxiv", self.cfg, 100)
        self.spec = dict(kind="proposal", plan=PLAN, id="T000001", module="GlobalFunctionField", dependencies=[], goal="prove", location="25.1",
                         source=self.cfg["papers"][0]["url"], acceptance="all cases")
        self.path = ["research/projects/liuxiv/tasks/T000001.json"]

    def roles(self):
        for i in range(1, 4):
            self.assertEqual(self.p.join(i, f"Person-{i}")["roles"], ["architect", "developer", "reviewer"])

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

    def test_names_are_scoped_and_reserved_across_reviews(self):
        self.roles()
        p = self.p
        for name in (None, 1, "", "main", "Module1", "S000001", "Test", "X/Y", "X.lean", "../Field", "Contributors"):
            with self.subTest(name=name), self.assertRaisesRegex(StoreError, "invalid module"):
                p.register(5, "a"*40, 1, self.path, dict(self.spec, module=name))
        p.register(5, "a"*40, 1, self.path, self.spec)
        for merged in (False, True):
            if merged:
                p.review(5, "a"*40, 3, "approve", "source")
                p.verify(5, "a"*40, True)
                p.merged(5, "a"*40, 7)
            with self.assertRaisesRegex(StoreError, "module taken"):
                p.register(6, "b"*40, 1, [self.path[0].replace("T000001", "T000002")],
                           dict(self.spec, id="T000002", module="GlobalFunctionfield"))
        other = Project(self.store._conn, "other", dict(self.cfg, root="lean/Conjectures/Other"), 100)
        other.join(1, "Author")
        other.register(7, "c"*40, 1, [self.path[0].replace("liuxiv", "other")], self.spec)

    def test_unlimited_independent_renewal_and_legacy_claim(self):
        self.publish()
        p = self.p
        p.join(4, "Fourth")
        p.now += 360
        t = p.claim(1, "T000001")
        t.pop("claims")
        p.save("task", t["id"], t)  # previously stored singleton
        p.now += 180
        self.assertEqual(p.work(2)["ready"][0]["claim_count"], 1)
        self.assertEqual(p.claim(2, t["id"])["locked"], 3)
        with self.assertRaisesRegex(StoreError, "already busy"):
            p.claim(2, t["id"])
        p.claim(3, t["id"])
        ready, = p.work(4)["ready"]
        self.assertEqual(ready["claim_count"], 3)
        self.assertIsNone(ready["claim_limit"])
        self.assertEqual(p.claim(4, t["id"])["locked"], 3)
        self.assertFalse(p.work(4)["ready"])
        p.renew(2)
        p.now = t["until"]
        p.join(4, "Fourth")
        row, = projects.progress(self.store, p.slug, p.now)
        self.assertTrue(row["claimable"])
        self.assertEqual(row["developers"], [dict(handle="Person-2", state="claimed")])
        self.assertEqual(p.claim(4, t["id"])["locked"], 3)
        self.assertEqual(p.work(2)["task"]["owner"], 2)

    def test_board_searches_both_pr_numbers_without_duplicating_cards(self):
        from deploy.web.control_plane.project_board import page
        self.publish()
        p = self.p
        for uid in (1, 2):
            t = p.claim(uid, "T000001")
            p.register(9760 + uid, str(uid)*40, uid, [t["single_file"]],
                       dict(kind="implementation", id=t["id"], revision=t["revision"]))
        rows = projects.progress(self.store, p.slug, p.now)
        row, = rows
        self.assertEqual([c["pr"] for c in row["developers"]], [9761, 9762])
        self.assertTrue(row["claimable"])
        self.assertEqual(row["claimant"], "Person-1")
        for query in ("Person-2", "9762"):
            card, = page(rows, "list", query=query)["progress"]
            self.assertEqual(card["claim_count"], 2)
            self.assertNotIn("developers", card)

    def test_concurrent_claims_have_no_task_cap(self):
        self.publish()
        def claim(uid):
            with self.store._tx():
                p = Project(self.store._conn, "liuxiv", self.cfg, 101)
                p.join(uid, f"Claimant-{uid}")
                return p.claim(uid, "T000001")["owner"]
        accounts = range(10, 42)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            accepted = set(pool.map(claim, accounts))
        self.assertEqual(accepted, set(accounts))
        row, = projects.progress(self.store, self.p.slug, 102)
        self.assertTrue(row["claimable"])
        self.assertEqual(row["claim_count"], len(accounts))
        self.assertEqual(accepted, {c["owner"] for c in self.p.get("task", "T000001")["claims"]})

    def test_flat_module_and_imports(self):
        self.publish()
        p = self.p
        t = p.claim(2, "T000001")
        stem = "lean/Conjectures/Liuxiv/GlobalFunctionField"
        self.assertEqual(t["single_file"], stem+".lean")
        self.assertEqual(t["directory"], stem+"/")
        spec = dict(kind="implementation", id=t["id"], revision=t["revision"])
        for files in ([stem+".lean", stem+"/Extra.lean"], [stem+"Extra.lean"],
                      [stem+"/../Old.lean"], [stem.replace("Global", "User/Global")+".lean"]):
            with self.assertRaisesRegex(StoreError, "invalid path"):
                p.register(8, "b"*40, 2, files, spec)
        p.register(8, "b"*40, 2, [stem+".lean"], spec)
        self.assertEqual(p.work(1)["module_index"], [])
        self.assertNotIn("imports", projects.progress(self.store, p.slug, 100)[0])
        p.review(8, "b"*40, 3, "approve", "verified")
        p.verify(8, "b"*40, True)
        p.merged(8, "b"*40, 7)
        expected = ["import Conjectures.Liuxiv.GlobalFunctionField"]
        for uid in (1, 2, 3):
            self.assertEqual(p.work(uid)["module_index"][0]["imports"], expected)
        self.assertEqual(projects.progress(self.store, p.slug, 100)[0]["imports"], expected)
        draft = p.work(1)
        p.register(9, "c"*40, 1, [draft["path"]],
                   dict(self.spec, id=draft["template"]["id"], module="Adeles", dependencies=["T000001"]))
        p.review(9, "c"*40, 3, "approve", "checked")
        p.verify(9, "c"*40, True)
        p.merged(9, "c"*40, 10)
        p.claim(2, draft["template"]["id"])
        self.assertEqual(p.work(2)["dependency_imports"], expected)

    def test_plans_must_cover_the_paper_and_fit_the_project_runner(self):
        self.roles()
        p = self.p
        for change in (dict(paper_analysis=""), dict(paper_estimate=""), dict(statement=" "),
                       dict(lean_lines=0), dict(files=True), dict(files=101), dict(modules=1025), dict(files=6), dict(compile_minutes=46),
                       dict(replay_minutes=46)):
            with self.subTest(change=change), self.assertRaises(StoreError):
                p.register(5, "a"*40, 1, self.path, dict(self.spec, plan=dict(PLAN, **change)))
        with self.assertRaisesRegex(StoreError, "missing project plan"):
            p.register(5, "a"*40, 1, self.path, {k:v for k,v in self.spec.items() if k != "plan"})
        self.publish()
        self.assertEqual(projects.progress(self.store, p.slug, 100)[0]["plan"], PLAN)
        self.assertEqual(p.work(2)["ci_limits"]["files"], 100)
        p.claim(2, "T000001")
        self.assertIn("## Alignment", p.work(2)["required_pr_body"])

    def test_liuxiv_v4_route_and_new_proposal_citations(self):
        self.roles()
        p = self.p
        work = p.work(1)
        url = "https://jihaoliu.org/abs/2612.0205v4/"
        self.assertEqual(work["template"]["source"], url)
        self.assertEqual(work["papers"], [dict(id="2612.0205v4", url=url,
            title="Global Langlands reciprocity and functoriality over function fields")])
        for lang in ("en", "zh"):
            prompt = render_home_prompt(None, "liuxiv", lang)
            self.assertIn(url, prompt)
            for text in (work["instructions"][lang], prompt):
                for marker in ("2612.0205v4", "1.2", "1.3", "3.3", "25.7", "U = X"):
                    self.assertIn(marker, text)
                for marker in ("2612.0205v1", "2612.0205v2", "2612.0205v3", "original_spec"):
                    self.assertNotIn(marker, text)
        for suffix in ("", "v1", "v2", "v3"):
            with self.assertRaisesRegex(StoreError, "current paper url"):
                p.register(5, "a"*40, 1, self.path, dict(self.spec,
                           source=f"https://jihaoliu.org/abs/2612.0205{suffix}/"))
        with self.assertRaisesRegex(StoreError, "current paper in location"):
            p.register(5, "a"*40, 1, self.path, dict(self.spec, location="2612.0205v2 §1"))
        p.register(5, "a"*40, 1, self.path, dict(self.spec, location="2612.0205v4 §1"))

    def test_registered_v2_is_historical_without_rewriting_the_statement(self):
        from deploy.web.projects import task_view

        self.roles()
        p = self.p
        url = "https://jihaoliu.org/abs/2612.0205v2/"
        v2 = dict(self.spec, source=url, location="2612.0205v2 §1")
        legacy = Project(p.db, p.slug, dict(self.cfg, papers=[dict(url=url)]), 99)
        legacy.register(5, "a"*40, 1, self.path, v2)
        p.register(5, "b"*40, 1, self.path, v2)
        p.review(5, "b"*40, 3, "approve", "checked original")
        p.verify(5, "b"*40, True)
        p.merged(5, "b"*40, 7)
        task = p.work(2)["ready"][0]
        self.assertTrue(task["archived"])
        self.assertEqual(task["reference_url"], url)
        self.assertEqual(task["paper_id"], "2612.0205v2")
        p.claim(2, "T000001")
        self.assertEqual(p.work(2)["task"]["source"], url)
        self.assertNotIn("archived", p.get("task", "T000001"))
        self.assertEqual(task_view("second", self.cfg, v2), v2)

    def test_unversioned_v1_keeps_original_goal_and_pins_the_link(self):
        from deploy.web.projects import task_view

        p = self.p
        self.roles()
        v1 = dict(self.spec, module="GlobalFunctionFieldPlace", location="2612.0205v1 §1",
                  source="https://jihaoliu.org/abs/2612.0205/")
        legacy = Project(p.db, p.slug, dict(self.cfg, papers=[dict(url=v1["source"])]), 99)
        legacy.register(5, "a"*40, 1, self.path, v1)
        p.register(5, "b"*40, 1, self.path, v1)
        self.assertEqual(p.work(2)["pending"][0]["goal"], v1["goal"])
        p.review(5, "b"*40, 3, "approve", "checked original")
        p.verify(5, "b"*40, True)
        p.merged(5, "b"*40, 7)
        self.assertEqual(p.work(2)["ready"][0]["goal"], v1["goal"])
        self.assertEqual(p.work(2)["existing"][0]["goal"], v1["goal"])
        t = p.claim(2, "T000001")
        for viewed in (p.work(2)["task"], task_view("liuxiv", self.cfg, dict(t, state="done"))):
            for key in ("source", "location", "goal", "revision", "plan", "acceptance", "dependencies"):
                self.assertEqual(viewed[key], t[key])
            self.assertEqual(viewed["reference_url"], "https://jihaoliu.org/abs/2612.0205v1/")
            self.assertEqual(viewed["paper_id"], "2612.0205v1")
            self.assertTrue(viewed.get("archived"))
            self.assertNotIn("original_spec", viewed)
        self.assertEqual(task_view("second", self.cfg, v1), v1)

    def test_legacy_proposal_and_implementation_still_work(self):
        self.roles()
        p = self.p
        old = p.register(5, "a"*40, 1, self.path, self.spec)
        old["spec"].pop("plan")
        p.save("pr", 5, old)
        p.review(5, "a"*40, 3, "approve", "verified")
        p.verify(5, "a"*40, True)
        p.merged(5, "a"*40, 7)
        p.claim(2, "T000001")
        self.assertEqual(p.work(2)["required_pr_body"], "Task: liuxiv/T000001")

    def test_project_directory_flag_is_opt_in(self):
        from deploy.web import frontend
        from unittest.mock import patch
        app = Mock(PROBLEMS={"liuxiv": frontend.pages.GOLDBACH_PROFILE, "ordinary": frontend.pages.GOLDBACH_PROFILE})
        with patch.object(frontend.pages, "hidden_desks", return_value=set()), \
             patch.object(frontend.pages, "twin_primes_demo", return_value=False), \
             patch.object(frontend.pages, "problem_question", return_value="Question"):
            cards = frontend.problems(app, "zh")["items"]
        self.assertEqual([card["slug"] for card in cards if card.get("project")], ["liuxiv"])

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
        files = [t["directory"] + "Places/Finite.lean", t["directory"] + "Constants.lean"]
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
        self.assertEqual(p.work(2)["module_index"][0]["imports"], [
            "import Conjectures.Liuxiv.GlobalFunctionField.Constants",
            "import Conjectures.Liuxiv.GlobalFunctionField.Places.Finite"])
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

    def test_ready_clock_resumes_and_review_stops_at_submission(self):
        from deploy.web.control_plane.project_bridge import record_review
        self.publish()
        p = self.p
        p.now += 179
        self.assertEqual(p.work(2)["ready"][0]["reward"]["points"], 1)
        p.now += 1
        t = p.claim(2, "T000001")
        self.assertEqual(t["locked"], 2)
        p.now = t["until"] + 180
        for i in (1, 2, 3):
            p.join(i, f"Person-{i}")
        self.assertEqual(p.work(2)["ready"][0]["reward"]["points"], 3)
        t = p.claim(2, t["id"])
        spec = dict(kind="implementation", id=t["id"], revision=t["revision"])
        p.register(8, "b"*40, 2, [t["single_file"]], spec)
        start = p.now
        p.now += 950
        self.assertEqual(p.work(3)["review_queue"][0]["reward"]["points"], 2)
        record_review(p, 8, dict(id=9, user=dict(id=1), commit_id="b"*40, submitted=start+901,
                      state="CHANGES_REQUESTED", body="Finding: T000001 declaration misses the field hypothesis\n"
                      "Fix: restore the exact field constraint"))
        p.register(8, "c"*40, 2, [t["single_file"]], spec)
        p.now += 1801
        record_review(p, 8, dict(id=10, user=dict(id=3), commit_id="c"*40, submitted=start+950+899,
                                 state="APPROVED", body="verified correction"))
        p.verify(8, "c"*40, True)
        for _ in range(2):
            p.merged(8, "c"*40, 7)
        self.assertEqual({c["role"]: c["points"] for c in p.rows("credit") if c["pr"] == 8},
                         {"implementation": 3, "changes": 2, "review": 1})

    def test_one_proposal_one_task(self):
        self.roles()
        work = self.p.work(1)
        self.assertNotIn("split_template", work)
        with self.assertRaisesRegex(StoreError, "unsupported proposal field"):
            self.p.register(5, "a"*40, 1, self.path, dict(self.spec, split={"parent":"T000001"}))
        self.assertFalse(self.p.rows("task"))

    def test_legacy_lease_can_propose_claim_and_review_simultaneously(self):
        self.publish()
        p = self.p
        p.save("member", 1, dict(uid=1, handle="Person-1", role="architect", joined=99,
                                 expires=1000, directory="Person_1"))
        self.assertNotIn("role", p.join(1, "Person-1"))
        task = p.claim(1, "T000001")
        other = p.work(2)
        p.register(12, "b"*40, 2, [other["path"]], dict(self.spec, id=other["template"]["id"], module="Adeles"))
        work = p.work(1)
        self.assertEqual(set(work["actions"]), {"implement", "review", "propose"})
        self.assertNotIn("directory", work)
        self.assertEqual(work["task"]["id"], task["id"])
        self.assertEqual(work["review_queue"][0]["pr"], 12)
        self.assertEqual(p.work(2)["review_queue"], [])
        p.review(12, "b"*40, 1, "approve", "checked the paper")
        p.register(13, "c"*40, 1, [task["single_file"]],
                   dict(kind="implementation", id=task["id"], revision=task["revision"]))
        self.assertIsNone(p.work(1)["pr"])
        with self.assertRaisesRegex(StoreError, "self review"):
            p.review(13, "c"*40, 1, "approve", "own code")
        self.assertEqual(p.work(2)["approved_task"]["id"], task["id"])

    def test_architect_numbering_is_stable_and_separates_pending_work(self):
        self.roles()
        p = self.p
        uid = 4
        p.join(uid, "User-4")
        first = p.work(1)
        other = p.work(uid)
        self.assertEqual(first["path"], self.path[0])
        self.assertEqual(first, p.work(1))
        self.assertEqual(other["template"]["id"], "T000002")
        with self.assertRaisesRegex(StoreError, "reserved proposal"):
            p.register(5, "a"*40, uid, self.path, self.spec)
        p.register(5, "a"*40, 1, self.path, self.spec)
        self.assertEqual(p.work(1)["template"]["id"], "T000003")
        self.assertEqual(p.work(uid)["pending"][0]["goal"], self.spec["goal"])
        p.review(5, "a"*40, 3, "changes", "clarify assumptions")
        revise = p.work(1)
        self.assertEqual(revise["action"], "revise")
        self.assertEqual(revise["revise_pr"], 5)
        self.assertEqual(revise["template"], self.spec)

    def test_public_progress(self):
        self.publish()
        p = self.p
        draft = p.work(1)
        p.register(9, "b"*40, 1, [draft["path"]],
                   dict(self.spec, id=draft["template"]["id"], module="Adeles", dependencies=["T000001"]))
        self.assertEqual(projects.progress(self.store, p.slug, 100)[1]["state"], "review")
        p.review(9, "b"*40, 3, "approve", "private evidence")
        p.verify(9, "b"*40, True)
        p.merged(9, "b"*40, 10)
        p.claim(2, "T000001")
        rows = projects.progress(self.store, p.slug, 100)
        self.assertEqual([r["state"] for r in rows], ["claimed", "blocked"])
        self.assertEqual(rows[1]["waiting"], ["T000001"])
        self.assertNotIn("owner", rows[0])
        self.assertNotIn("private evidence", str(rows))
        self.assertEqual(projects.progress(self.store, p.slug, 100+LEASE)[0]["state"], "ready")
        self.assertFalse(projects.progress(self.store, "other", 100))

    def test_wallet_and_retry(self):
        from deploy.web.desk.scoring import ScoringMixin
        with sqlite3.connect(":memory:", isolation_level=None) as db:
            schema = Path(__file__).resolve().parents[1] / "fixtures" / "core-staging-schema.sql"
            db.executescript(schema.read_text(encoding="utf-8"))
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES ('liuxiv','','',1)")
            db.execute("BEGIN IMMEDIATE")
            self.p = p = Project(db, "liuxiv", dict(self.cfg, phase="active"), 100)
            self.publish()
            db.commit()
            self.assertEqual(len(ScoringMixin()._site_credits(db, 100, 1).fetchall()), 1)
            self.assertEqual(len(ScoringMixin()._site_credits(db, 100, 3).fetchall()), 1)
            with self.assertRaises(StoreError):
                p.merged(5, "a"*40, 7)
            db.execute("BEGIN IMMEDIATE")
            t = p.claim(2, "T000001")
            p.register(8, "b"*40, 2, [t["directory"]+"Main.lean"],
                       dict(kind="implementation", id=t["id"], revision=t["revision"]))
            p.review(8, "b"*40, 3, "approve", "checked")
            p.verify(8, "b"*40, True)
            db.commit()
            db.execute("""CREATE TRIGGER interrupt_award BEFORE INSERT ON point_adjustments
                        WHEN NEW.github_uid=3 BEGIN SELECT RAISE(ABORT, 'offline'); END""")
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("BEGIN IMMEDIATE")
                p.merged(8, "b"*40, 7)
            self.assertEqual(p.get("pr", 8)["state"], "verified")
            self.assertFalse(p.get("credit", "8/2"))
            self.assertFalse(ScoringMixin()._site_credits(db, 100, 2).fetchall())
            db.execute("DROP TRIGGER interrupt_award")
            for _ in range(2):
                db.execute("BEGIN IMMEDIATE")
                p.merged(8, "b"*40, 7)
                db.commit()
            self.assertEqual(db.execute("SELECT desk,github_uid,points FROM point_adjustments ORDER BY id").fetchall(),
                             [("liuxiv", i, 1) for i in [1, 3, 2, 3]])
            self.assertTrue(all(c["settled"] for c in p.rows("credit")))

    def test_reuse_before_proposing_or_proving_across_project_instructions(self):
        from unittest.mock import patch
        self.roles()
        for phase in ("active", "preview"):
            with patch.dict(self.cfg, phase=phase):
                work = self.p.work(1)
                for lang, priority in (("zh", "优先复用已有 Lean 定义和定理"),
                                       ("en", "Reuse existing Lean definitions and theorems whenever possible")):
                    for text in (render_home_prompt(None, self.p.slug, lang),
                                 render_join_guide(None, self.p.slug, lang), work["instructions"][lang]):
                        self.assertEqual(text.count(priority), 1)
                        for term in ("module_index", "dependency_imports", "Conjectures.*", "main",
                                     "Mathlib", "import ", "#check"):
                            self.assertIn(term, text)
                    self.assertNotIn(priority, render_home_prompt(None, "langlands", lang))

    def test_project_mission_is_consistent_across_board_guide_and_cli(self):
        from unittest.mock import patch
        from deploy.web.projects import project_mission
        self.roles()
        with patch.dict(self.cfg, phase="active"):
            work = self.p.work(1)
            for lang, goal, review in (("zh", "长期目标", "禁止自审"), ("en", "persistent goal", "Never self-review")):
                mission = project_mission(self.p.slug, lang)
                prompt = render_home_prompt(None, self.p.slug, lang)
                guide = render_join_guide(None, self.p.slug, lang)
                for text in (prompt, guide, work["instructions"][lang]):
                    self.assertTrue(text.startswith(mission))
                    self.assertIn(goal, text)
                    self.assertIn("goldbach-cli project heartbeat liuxiv", text)
                    for obsolete in ("须有用户授权", "经我授权后", "Obtain user authorization", "With my authorization"):
                        self.assertNotIn(obsolete, text)
                self.assertIn(review, prompt)
                self.assertIn(self.cfg["discussion"]["url"], prompt)
                self.assertNotIn(mission, render_home_prompt(None, "langlands", lang))
        with patch.dict(self.cfg, phase="preview"):
            self.assertNotIn("我授权你", render_home_prompt(None, self.p.slug, "zh"))
            self.assertNotIn("I authorize you", self.p.work(1)["instructions"]["en"])

    def test_isolation(self):
        self.roles()
        other = Project(self.store._conn, "second", self.cfg, 100)
        self.assertEqual(other.rows("member"), [])
        for lang in ("en", "zh"):
            self.assertIn("project join liuxiv", render_home_prompt(None, "liuxiv", lang))
            prompt = render_home_prompt(None, "liuxiv", lang)
            for value in self.cfg["discussion"].values():
                self.assertIn(value, prompt)
            self.assertIn("review_queue", prompt)
            for role in self.cfg["roles"]:
                self.assertIn(role, render_join_guide(None, "liuxiv", lang))
            self.assertNotIn("project join", render_home_prompt(None, "langlands", lang))

    def test_rejoin_to_revise_and_first_valid_approval(self):
        from deploy.web.control_plane.project_bridge import record_review
        self.roles()
        p = self.p
        p.join(4, "Other")  # The historical approval at t=105 needs a valid membership.
        p.register(5, "a"*40, 1, self.path, self.spec)
        p.now += LEASE + 1
        self.assertEqual(p.join(4, "Other")["roles"], self.cfg["roles"])
        self.assertEqual(p.join(1, "Person-1")["roles"], self.cfg["roles"])
        p.join(2, "Person-2")
        p.join(3, "Person-3")
        reviewers = [3, 4]
        approval = dict(id=17, user=dict(id=3), commit_id="a"*40, body="checked", submitted=100, state="APPROVED")
        record_review(p, 5, approval)
        record_review(p, 5, dict(approval, user=dict(id=reviewers[1]), submitted=105, id=12))
        record_review(p, 5, dict(approval, state="DISMISSED"))
        self.assertEqual(p.get("pr", 5)["state"], "ci")
        record_review(p, 5, dict(approval, submitted=110, id=18))
        p.verify(5, "a"*40, True)
        p.merged(5, "a"*40, 7)
        self.assertEqual({c["uid"] for c in p.rows("credit")}, {1, reviewers[1]})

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
        self.assertEqual(req.send_json.call_args.args[1]["roles"], self.cfg["roles"])
        with self.assertRaises(StoreError):
            projects.participant(req, "goldbach", "join")

    def test_github_bridge(self):
        import json
        from deploy.web.control_plane.project_bridge import (
            register_pull, record_review, next_command,
        )
        p = self.p
        self.roles()
        repo = {"full_name": self.cfg["repository"]}
        proposal = dict(number=5, head=dict(sha="a"*40), user=dict(id=1), state="open",
                        draft=False, base=dict(repo=repo, ref="main"), changed_files=1)
        file = dict(filename=self.path[0], mode="100644", status="added")
        review = dict(id=42, user=dict(id=3), commit_id="a"*40, state="APPROVED", body="Checked criteria")
        for mode in ("120000", "100755"):
            with self.assertRaises(StoreError):
                register_pull(p, proposal, [dict(file, mode=mode)], self.spec)
        register_pull(p, proposal, [file], self.spec)
        record_review(p, 5, dict(review, id=41, state="DISMISSED"))
        self.assertIsNone(record_review(p, 5, dict(review, id=41)))
        self.assertIsNone(record_review(p, 5, dict(review, state="COMMENTED")))
        with self.assertRaises(StoreError):
            next_command(p, 5)
        record_review(p, 5, review)
        self.assertEqual(next_command(p, 5)["action"], "validate_specification")
        p.verify(5, "a"*40, True)
        p.merged(5, "a"*40, 7)
        t = p.claim(2, "T000001")
        pr = dict(proposal, number=9, head=dict(sha="b"*40), user=dict(id=2), body="Closes #7"+REPORT)
        src = dict(file, filename=t["directory"]+"Basic.lean")
        spec = dict(kind="implementation", id=t["id"], revision=t["revision"])
        with self.assertRaises(StoreError):
            register_pull(p, dict(pr, body="Closes #8"), [src], spec)
        for body in ("Closes #7", p.work(2)["required_pr_body"], "Task: liuxiv/T000001"+REPORT+"\nFixes #8"):
            with self.subTest(body=body), self.assertRaises(StoreError):
                register_pull(p, dict(pr, body=body), [src], spec)
        register_pull(p, pr, [src], spec)
        self.assertEqual(p.work(3)["pr"]["spec"]["report"], REPORT.strip())
        approval = dict(review, id=43, commit_id="b"*40)
        record_review(p, 9, approval)
        record_review(p, 9, dict(approval, state="DISMISSED"))
        with self.assertRaises(StoreError):
            next_command(p, 9)
        self.assertIsNone(record_review(p, 9, approval))
        record_review(p, 9, dict(approval, id=44))
        command = next_command(p, 9)
        self.assertEqual(command["review"], 44)
        self.assertEqual(command["module"], t["module"])
        p.verify(9, "b"*40, True)
        self.assertEqual(next_command(p, 9)["action"], "merge")
