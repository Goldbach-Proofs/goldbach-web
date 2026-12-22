import sqlite3
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from deploy.web import impact


class ImpactScoreTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE verified_proofs(module TEXT PRIMARY KEY, submission_id TEXT);
            CREATE TABLE submissions(id TEXT PRIMARY KEY, handle TEXT);
            CREATE TABLE actor_identities(github_uid INTEGER, handle TEXT, updated_at INTEGER);
            CREATE TABLE control_plane_settings(
                key TEXT PRIMARY KEY, value_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL);
        """)
        for i, module, handle in (
            (1, "Research.A", "alice"), (2, "Research.B", "bob"),
            (3, "Research.C", "carol"), (4, "Research.D", "dave"),
            (5, "Research.E", "erin"), (1, "Research.A2", "alice"),
        ):
            sid = "s" + module.rsplit(".", 1)[1]
            self.db.execute("INSERT INTO submissions VALUES (?,?)", (sid, handle))
            self.db.execute("INSERT INTO actor_identities VALUES (?,?,?)", (i, handle, i))
            self.db.execute("INSERT INTO verified_proofs VALUES (?,?)", (module, sid))

    def tearDown(self):
        self.db.close()

    def settle(self, sources, points=1000, *, desk="goldbach"):
        return impact.settle(
            self.db, desk=desk, task_id="T", statement_sha256="target-sha",
            proof_submission_id="target", proof_module="Research.T",
            proof_sha256="proof-sha", base_points=points, sources=sources, now=100,
        )

    def test_direct_imports_only_and_account_dedup(self):
        result = self.settle({
            "lean/Research/T.lean": b"import Research.A\nimport Research.B\nimport Research.C\nimport Research.D\n",
            "lean/Research/H.lean": b"import Research.A\nimport Research.A2\nimport Mathlib.Tactic\n",
            "lean/Research/H2.lean": b"import Research.A2\n",
        })
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 4)
        self.assertEqual([(r["handle"], r["numerator"], r["denominator"]) for r in result["rewards"]],
                         [("alice", 1000, 4), ("bob", 1000, 4), ("carol", 1000, 4), ("dave", 1000, 4)])
        self.assertEqual(sum(Fraction(r["numerator"], r["denominator"]) for r in result["rewards"]), 1000)
        self.assertEqual(impact.direct_imports({"lean/Research/T.lean": b"import Research.A\nimport Research.E\n"}),
                         {"Research.A": ["Research.T"], "Research.E": ["Research.T"]})

    def test_second_call_is_idempotent(self):
        sources = {"lean/Research/T.lean": b"import Research.A\n"}
        first = self.settle(sources)
        second = self.settle(sources)
        self.assertEqual(first["id"], second["id"])
        count = self.db.execute(
            "SELECT count(*) FROM control_plane_settings WHERE key LIKE 'impact:v1:r:%'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_no_platform_imports_is_a_zero_settlement(self):
        result = self.settle({"lean/Research/T.lean": b"import Mathlib.Tactic\n"})
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 0)
        self.assertEqual(result["rewards"], [])

    def test_unresolved_author_blocks_payment(self):
        self.db.execute("DELETE FROM actor_identities WHERE handle='bob'")
        result = self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\n"})
        self.assertEqual(result["status"], "pending_author")
        self.assertEqual(result["rewards"], [])
        self.db.execute("INSERT INTO actor_identities VALUES (2,'bob',2)")
        result = self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\n"})
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 2)

    def test_totals_include_recent_hour_and_exact_share(self):
        self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\nimport Research.C\n"}, points=100)
        totals = impact.site_totals(self.db, 100)
        self.assertEqual(totals[1]["total"], Fraction(100, 3))
        self.assertEqual(totals[1]["hour"], Fraction(100, 3))
        self.assertEqual(totals[1]["count"], 1)
        self.assertEqual(impact.user_total(self.db, 1, 100), Fraction(100, 3))
        self.assertEqual(impact.user_total(self.db, 1, 100, desk="goldbach"), Fraction(100, 3))
        self.assertEqual(impact.user_total(self.db, 1, 100, desk="other"), Fraction(0))

    def test_desk_filter_matches_the_whole_slug_literally(self):
        for desk, points in (("lab_a", 10), ("lab_ab", 20), ("labxa", 40)):
            self.settle({"lean/Research/T.lean": b"import Research.A\n"}, points, desk=desk)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="lab_a")["alice"]["total"], 10)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="lab"), {})
        self.assertEqual(impact.site_totals(self.db, 100)[1]["total"], 70)

    def test_reward_range_ignores_other_settings_in_both_queries(self):
        for suffix in ("report", "revision:1", "s:unrelated"):
            impact._put_setting(self.db, impact.KEY_ROOT + suffix, {"other": 1}, 90, "goldbach:T")
        self.assertFalse(impact._has_any_rewards(self.db))
        self.settle({"lean/Research/T.lean": b"import Research.A\n"})
        self.assertEqual(impact.site_totals(self.db, 100)[1]["total"], 1000)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="goldbach")["alice"]["total"], 1000)

    def test_unmigrated_database_reads_as_no_impact(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertFalse(impact.tables_ready(empty))
        self.assertEqual(impact.site_totals(empty, 100), {})
        self.assertEqual(impact.handle_totals(empty, 100), {})
        self.assertIsNone(impact.task_impact(empty, "goldbach", "T", "sha"))

    def test_desk_public_status_adds_impact_to_points_and_available_wallet(self):
        from deploy.desk import Desk
        now = 1_800_000_000
        with TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "impact.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""CREATE TABLE control_plane_settings(
                    key TEXT PRIMARY KEY, value_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL)""")
                impact._put_setting(
                    conn, impact.REWARD_PREFIX + "s1:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 100,
                     "denominator": 3, "credited_at": now - 90}, now - 90, "goldbach:T1")
                impact._put_setting(
                    conn, impact.REWARD_PREFIX + "s2:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 200,
                     "denominator": 3, "credited_at": now - 80}, now - 80, "goldbach:T2")
            with patch("deploy.web.desk.scoring.time.time", return_value=now):
                board = desk.public_status()["rankings"]["all_time"]
            self.assertEqual(board[0]["points"], 100.0)
            self.assertEqual(board[0]["impact_points"], 100.0)
            with desk.transaction() as conn:
                self.assertEqual(desk.wallet_earnings(conn, 11, now), Fraction(100, 1))
                wallet = desk.points_wallet(conn, 11, now)
                self.assertEqual(wallet["historical_points"], {"numerator": 100, "denominator": 1})
                self.assertEqual(wallet["available_points"], 100)

    def test_self_citation_is_excluded_and_does_not_dilute_other_authors(self):
        self.db.execute("INSERT INTO submissions VALUES ('sub_self_only', 'alice')")
        # Pure self-citation: solver alice imports her own prior Research.A.
        only_self = impact.settle(
            self.db, desk="goldbach", task_id="T_self", statement_sha256="sha-self",
            proof_submission_id="sub_self_only", proof_module="Research.TSelf",
            proof_sha256="p-sha", base_points=81,
            sources={"lean/Research/TSelf.lean": b"import Research.A\n"}, now=100,
            proof_handle="alice",
        )
        self.assertEqual(only_self["status"], "settled")
        self.assertEqual(only_self["contributor_count"], 0)
        self.assertEqual(only_self["rewards"], [])
        self.assertEqual(only_self["imports"][0]["status"], "self")
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM control_plane_settings").fetchone()[0], 0
        )

        # Mixed self + external: bob gets 100% (not diluted by alice's own module).
        self.db.execute("INSERT INTO submissions VALUES ('sub_mixed', 'alice')")
        mixed = impact.settle(
            self.db, desk="goldbach", task_id="T_mixed", statement_sha256="sha-mixed",
            proof_submission_id="sub_mixed", proof_module="Research.TMixed",
            proof_sha256="p-sha2", base_points=1000,
            sources={"lean/Research/TMixed.lean": b"import Research.A\nimport Research.B\n"},
            now=100,
        )
        self.assertEqual(mixed["status"], "settled")
        self.assertEqual(mixed["contributor_count"], 1)
        self.assertEqual(
            [(r["handle"], r["numerator"], r["denominator"]) for r in mixed["rewards"]],
            [("bob", 1000, 1)],
        )
        statuses = {item["module"]: item["status"] for item in mixed["imports"]}
        self.assertEqual(statuses, {"Research.A": "self", "Research.B": "eligible"})

        # Renamed GitHub handle with same UID is still caught as self-citation.
        self.db.execute("INSERT INTO actor_identities VALUES (1, 'alice_renamed', 99)")
        self.db.execute("INSERT INTO submissions VALUES ('sub_renamed', 'alice_renamed')")
        renamed = impact.settle(
            self.db, desk="goldbach", task_id="T_renamed", statement_sha256="sha-renamed",
            proof_submission_id="sub_renamed", proof_module="Research.TRenamed",
            proof_sha256="p-sha3", base_points=500,
            sources={"lean/Research/TRenamed.lean": b"import Research.A\n"}, now=100,
            proof_handle="alice_renamed",
        )
        self.assertEqual(renamed["contributor_count"], 0)
        self.assertEqual(renamed["rewards"], [])
        self.assertEqual(renamed["imports"][0]["status"], "self")

    def test_system_and_library_modules_do_not_block_human_authors(self):
        self.db.execute("INSERT INTO submissions VALUES ('s_cat', 'catalogue-admin')")
        self.db.execute("INSERT INTO submissions VALUES ('s_pub', 'task-publisher')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.SysCat', 's_cat')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.SysPub', 's_pub')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.LibMod', 'lib:pr-11102')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.AsmMod', 'asm:red_1')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.LegacyAsm', 'legacy_asm:1')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.SeedMod', 'seed')")

        # Mixed system + human contributor: bob is paid immediately without pending_author.
        mixed = self.settle({
            "lean/Research/T.lean": (
                b"import Research.SysCat\nimport Research.SysPub\n"
                b"import Research.LibMod\nimport Research.AsmMod\n"
                b"import Research.LegacyAsm\nimport Research.SeedMod\n"
                b"import Research.B\n"
            ),
        }, points=733)
        self.assertEqual(mixed["status"], "settled")
        self.assertEqual(mixed["contributor_count"], 1)
        self.assertEqual(
            [(r["handle"], r["numerator"], r["denominator"]) for r in mixed["rewards"]],
            [("bob", 733, 1)],
        )
        statuses = {item["module"]: item["status"] for item in mixed["imports"]}
        self.assertEqual(statuses["Research.SysCat"], "system")
        self.assertEqual(statuses["Research.LibMod"], "system")
        self.assertEqual(statuses["Research.AsmMod"], "system")
        self.assertEqual(statuses["Research.B"], "eligible")

        # Only system modules: settled with 0 rewards and no settings bloat.
        only_sys = impact.settle(
            self.db, desk="goldbach", task_id="T_sys", statement_sha256="sha-sys",
            proof_submission_id="sub_sys", proof_module="Research.TSys",
            proof_sha256="p-sys", base_points=10,
            sources={"lean/Research/TSys.lean": b"import Research.SysCat\nimport Research.LibMod\n"},
            now=100,
        )
        self.assertEqual(only_sys["status"], "settled")
        self.assertEqual(only_sys["rewards"], [])
        self.assertIsNone(impact.task_impact(self.db, "goldbach", "T_sys", "sha-sys"))

    def test_resolve_uid_falls_back_to_goldbach_leases_and_refreshes_handle(self):
        # Remove bob's old handle from actor_identities and store only his renamed handle.
        self.db.execute("DELETE FROM actor_identities WHERE handle='bob'")
        self.db.execute("INSERT INTO actor_identities VALUES (2, 'bob_new', 50)")
        self.db.execute("""
            CREATE TABLE goldbach_leases(
                desk TEXT, gap TEXT, handle TEXT, github_uid INTEGER,
                claimed_at INTEGER, finished_at INTEGER
            )
        """)
        self.db.execute(
            "INSERT INTO goldbach_leases VALUES ('goldbach', 'TaskB', 'bob', 2, 10, 20)"
        )
        result = self.settle({"lean/Research/T.lean": b"import Research.B\n"}, points=120)
        self.assertEqual(result["status"], "settled")
        self.assertEqual(
            [(r["github_uid"], r["handle"], r["numerator"], r["denominator"]) for r in result["rewards"]],
            [(2, "bob_new", 120, 1)],
        )

    def test_list_settlements_and_resettle_pending_and_force_cleanup(self):
        self.db.execute("INSERT INTO submissions VALUES ('s_cat', 'catalogue-admin')")
        self.db.execute("INSERT INTO verified_proofs VALUES ('Research.SysCat', 's_cat')")
        self.db.execute("INSERT INTO submissions VALUES ('sub_whyself', 'erin')")
        self.db.execute("INSERT INTO submissions VALUES ('sub_cat_self', 'catalogue-admin')")
        self.db.execute("INSERT INTO submissions VALUES ('sub_self_legacy', 'alice')")
        self.db.execute("INSERT INTO submissions VALUES ('sub_legit', 'dave')")

        # 1) Legacy pending_author blocked by catalogue-admin alongside human bob.
        sid1 = impact._sid("ember", "T_mixed_pending", "sha1")
        impact._put_setting(
            self.db, impact.SETTLEMENT_PREFIX + sid1,
            {
                "id": "impact_" + sid1, "status": "pending_author",
                "reason": "未确认贡献者账号: Research.SysCat",
                "desk": "ember", "task_id": "T_mixed_pending", "statement_sha256": "sha1",
                "proof_submission_id": "sub_whyself", "proof_module": "Research.T1",
                "proof_sha256": "ps1", "base_points": 733, "contributor_count": 0,
                "created_at": 10, "settled_at": None, "rewards": [],
                "imports": [
                    {"module": "Research.SysCat", "submission_id": "s_cat", "github_uid": None,
                     "handle": "catalogue-admin", "status": "unresolved"},
                    {"module": "Research.B", "submission_id": "sB", "github_uid": 2,
                     "handle": "bob", "status": "eligible"},
                ],
            }, 10, "ember:T_mixed_pending",
        )
        # 2) Legacy pending_author with only catalogue-admin imports.
        sid2 = impact._sid("set", "T_cat_pending", "sha2")
        impact._put_setting(
            self.db, impact.SETTLEMENT_PREFIX + sid2,
            {
                "id": "impact_" + sid2, "status": "pending_author",
                "reason": "未确认贡献者账号: Research.SysCat",
                "desk": "set", "task_id": "T_cat_pending", "statement_sha256": "sha2",
                "proof_submission_id": "sub_cat_self", "proof_module": "Research.T2",
                "proof_sha256": "ps2", "base_points": 1, "contributor_count": 0,
                "created_at": 20, "settled_at": None, "rewards": [],
                "imports": [
                    {"module": "Research.SysCat", "submission_id": "s_cat", "github_uid": None,
                     "handle": "catalogue-admin", "status": "unresolved"},
                ],
            }, 20, "set:T_cat_pending",
        )
        # 3) Legacy settled self-citation (alice importing alice's Research.A).
        sid3 = impact._sid("goldbach", "T_self_legacy", "sha3")
        impact._put_setting(
            self.db, impact.SETTLEMENT_PREFIX + sid3,
            {
                "id": "impact_" + sid3, "status": "settled", "reason": "",
                "desk": "goldbach", "task_id": "T_self_legacy", "statement_sha256": "sha3",
                "proof_submission_id": "sub_self_legacy", "proof_module": "Research.T3",
                "proof_sha256": "ps3", "base_points": 81, "contributor_count": 1,
                "created_at": 30, "settled_at": 30,
                "rewards": [{"github_uid": 1, "handle": "alice", "numerator": 81, "denominator": 1}],
                "imports": [
                    {"module": "Research.A", "submission_id": "sA", "github_uid": 1,
                     "handle": "alice", "status": "eligible"},
                ],
            }, 30, "goldbach:T_self_legacy",
        )
        impact._put_setting(
            self.db, impact.REWARD_PREFIX + sid3 + ":1",
            {"github_uid": 1, "handle": "alice", "numerator": 81, "denominator": 1, "credited_at": 30},
            30, "goldbach:T_self_legacy",
        )
        # 4) Legitimate settled external citation (dave importing carol's Research.C).
        sid4 = impact._sid("goldbach", "T_legit", "sha4")
        impact._put_setting(
            self.db, impact.SETTLEMENT_PREFIX + sid4,
            {
                "id": "impact_" + sid4, "status": "settled", "reason": "",
                "desk": "goldbach", "task_id": "T_legit", "statement_sha256": "sha4",
                "proof_submission_id": "sub_legit", "proof_module": "Research.T4",
                "proof_sha256": "ps4", "base_points": 500, "contributor_count": 1,
                "created_at": 50, "settled_at": 50,
                "rewards": [{"github_uid": 3, "handle": "carol", "numerator": 500, "denominator": 1}],
                "imports": [
                    {"module": "Research.C", "submission_id": "sC", "github_uid": 3,
                     "handle": "carol", "status": "eligible"},
                ],
            }, 50, "goldbach:T_legit",
        )
        impact._put_setting(
            self.db, impact.REWARD_PREFIX + sid4 + ":3",
            {"github_uid": 3, "handle": "carol", "numerator": 500, "denominator": 1, "credited_at": 50},
            50, "goldbach:T_legit",
        )

        self.assertEqual(len(impact.list_settlements(self.db, status="pending_author")), 2)
        self.assertEqual(len(impact.list_settlements(self.db, status=None)), 4)

        # Dry run previews without touching DB.
        preview = impact.resettle(self.db, now=200, status="pending_author", dry_run=True)
        self.assertEqual(preview["examined"], 2)
        self.assertEqual(preview["changed"], 2)
        self.assertEqual(preview["newly_settled"], 1)
        self.assertEqual(preview["cleared"], 1)
        self.assertEqual(len(impact.list_settlements(self.db, status="pending_author")), 2)

        # Real resettle of pending_author pays bob 733 and clears catalogue-admin-only row.
        applied = impact.resettle(self.db, now=200, status="pending_author", dry_run=False)
        self.assertEqual(applied["changed"], 2)
        self.assertEqual(applied["newly_settled"], 1)
        self.assertEqual(applied["cleared"], 1)
        self.assertEqual(applied["still_pending"], 0)
        self.assertEqual(len(impact.list_settlements(self.db, status="pending_author")), 0)
        totals = impact.site_totals(self.db, 200)
        self.assertEqual(totals[2]["total"], 733)
        self.assertEqual(totals[1]["total"], 81)  # settled self-citation untouched without force

        # Force resettle across all records revokes alice's self-citation and preserves carol's settled_at.
        forced = impact.resettle(self.db, now=300, status=None, force=True, dry_run=False)
        self.assertEqual(forced["examined"], 4)
        self.assertEqual(forced["changed"], 1)
        self.assertEqual(forced["cleared"], 1)
        totals_after = impact.site_totals(self.db, 300)
        self.assertNotIn(1, totals_after)
        self.assertEqual(totals_after[2]["total"], 733)
        self.assertEqual(totals_after[3]["total"], 500)
        self.assertEqual(totals_after[3]["latest"], 50)
        self.assertEqual(impact.task_impact(self.db, "goldbach", "T_self_legacy", "sha3")["rewards"], [])


class ControlPlaneImpactAdminTests(unittest.TestCase):
    def test_admin_impact_settlements_and_resettle_routes_and_self_citation_guard(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from deploy.web.control_plane import ControlPlane
        from deploy.web.control_plane.store import PlatformStore
        from tests.support.handler import FakeHandler

        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = PlatformStore(root / "state")
            self.addCleanup(store.close)
            admin_tok = store.issue_token(
                handle="admin_u", scopes=["admin", "publish", "submit"], label="admin", issued_by="system"
            )["token"]
            user_tok = store.issue_token(
                handle="alice", scopes=["submit"], label="user", issued_by="admin_u"
            )["token"]
            with store._tx():
                store._conn.execute("""
                    CREATE TABLE IF NOT EXISTS actor_identities(
                        github_uid INTEGER PRIMARY KEY, handle TEXT NOT NULL, updated_at INTEGER NOT NULL
                    )
                """)
                store._conn.execute("INSERT INTO actor_identities VALUES (101, 'alice', 10)")
                store._conn.execute("INSERT INTO actor_identities VALUES (202, 'bob', 10)")
                store._conn.execute(
                    "INSERT INTO actors(handle, display_name, created_at) VALUES ('bob', 'bob', 10)"
                )
                bob_actor_id = store._conn.execute("SELECT id FROM actors WHERE handle='bob'").fetchone()[0]
                alice_actor_id = store._conn.execute("SELECT id FROM actors WHERE handle='alice'").fetchone()[0]
                store._conn.execute(
                    "INSERT INTO actors(handle, display_name, created_at) VALUES ('catalogue-admin', 'catalogue-admin', 10)"
                )
                cat_actor_id = store._conn.execute("SELECT id FROM actors WHERE handle='catalogue-admin'").fetchone()[0]
                store._conn.execute(
                    "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES ('goldbach', 'G', 'G', 10)"
                )
                for tid, mod, fp in (
                    ("T_alice", "Conjectures.Goldbach.A", "lean/Conjectures/Goldbach/A.lean"),
                    ("T_bob", "Conjectures.Goldbach.B", "lean/Conjectures/Goldbach/B.lean"),
                    ("T_cat", "Conjectures.Goldbach.Cat", "lean/Conjectures/Goldbach/Cat.lean"),
                    ("T_target", "Conjectures.Goldbach.Target", "lean/Conjectures/Goldbach/Target.lean"),
                ):
                    store._conn.execute(
                        """INSERT INTO tasks(id, desk, module, file, statement, statement_sha256,
                           points_base, opened_at, created_at, updated_at)
                           VALUES (?, 'goldbach', ?, ?, 'theorem t : True', ?, 100, 10, 10, 10)""",
                        (tid, mod, fp, "sha_" + tid),
                    )
                for sid, tid, mod, fp, aid, handle in (
                    ("sub_a", "T_alice", "Conjectures.Goldbach.A", "lean/Conjectures/Goldbach/A.lean", alice_actor_id, "alice"),
                    ("sub_b", "T_bob", "Conjectures.Goldbach.B", "lean/Conjectures/Goldbach/B.lean", bob_actor_id, "bob"),
                    ("sub_c", "T_cat", "Conjectures.Goldbach.Cat", "lean/Conjectures/Goldbach/Cat.lean", cat_actor_id, "catalogue-admin"),
                    ("sub_t", "T_target", "Conjectures.Goldbach.Target", "lean/Conjectures/Goldbach/Target.lean", alice_actor_id, "alice"),
                ):
                    store._conn.execute(
                        """INSERT INTO submissions(id, desk, task_id, kind, module, entry_file, actor_id, handle,
                           bundle_sha256, file_count, total_bytes, files_json, state, created_at)
                           VALUES (?, 'goldbach', ?, 'prove', ?, ?, ?, ?, 'bsha', 1, 10, '[]', 'accepted', 10)""",
                        (sid, tid, mod, fp, aid, handle),
                    )
                    if sid != "sub_t":
                        store._conn.execute(
                            """INSERT INTO verified_proofs(module, desk, task_id, submission_id,
                               entry_file, entry_sha256, files_json, verified_at)
                               VALUES (?, 'goldbach', ?, ?, ?, 'esha', '[]', 10)""",
                            (mod, tid, sid, fp),
                        )

            # End-to-end _settle_impact_after_commit passes proof_handle and skips self-citation.
            entry_path = store.submissions_dir / "sub_t" / "lean/Conjectures/Goldbach/Target.lean"
            entry_path.parent.mkdir(parents=True, exist_ok=True)
            entry_path.write_text("import Conjectures.Goldbach.A\n", encoding="utf-8")
            self_res = store._settle_impact_after_commit((
                "goldbach", "T_target", "sha_T_target", "sub_t",
                "Conjectures.Goldbach.Target", "lean/Conjectures/Goldbach/Target.lean",
                "esha_t", 81, 100, "alice",
            ))
            self.assertEqual(self_res["status"], "settled")
            self.assertEqual(self_res["rewards"], [])
            self.assertEqual(self_res["imports"][0]["status"], "self")

            # Seed one pending_author record blocked by catalogue-admin alongside bob.
            sid = impact._sid("goldbach", "T_target", "sha_T_target")
            with store._tx():
                impact._put_setting(
                    store._conn, impact.SETTLEMENT_PREFIX + sid,
                    {
                        "id": "impact_" + sid, "status": "pending_author",
                        "reason": "未确认贡献者账号: Conjectures.Goldbach.Cat",
                        "desk": "goldbach", "task_id": "T_target", "statement_sha256": "sha_T_target",
                        "proof_submission_id": "sub_t", "proof_module": "Conjectures.Goldbach.Target",
                        "proof_sha256": "esha_t", "base_points": 200, "contributor_count": 0,
                        "created_at": 100, "settled_at": None, "rewards": [],
                        "imports": [
                            {"module": "Conjectures.Goldbach.Cat", "submission_id": "sub_c",
                             "github_uid": None, "handle": "catalogue-admin", "status": "unresolved"},
                            {"module": "Conjectures.Goldbach.B", "submission_id": "sub_b",
                             "github_uid": 202, "handle": "bob", "status": "eligible"},
                        ],
                    }, 100, "goldbach:T_target",
                )

            desk_marker = object()
            site_marker = object()
            board_cache = SimpleNamespace(invalidate=Mock(), site_rankings=site_marker)
            app_view = SimpleNamespace(DESKS={"goldbach": desk_marker}, BOARD_CACHE=board_cache)
            plane = ControlPlane(store, app_view=app_view, public_origin="http://localhost", start_ci_v4_dispatcher=False)
            self.addCleanup(plane.close)

            # Non-admin rejected with 403.
            h_forbid = FakeHandler("GET", "/api/v1/admin/impact/settlements", token=user_tok)
            plane.handle_request(h_forbid, "GET")
            self.assertEqual(h_forbid.status, 403)

            # Admin lists pending_author settlements.
            h_list = FakeHandler("GET", "/api/v1/admin/impact/settlements?status=pending_author", token=admin_tok)
            plane.handle_request(h_list, "GET")
            self.assertEqual(h_list.status, 200)
            self.assertEqual(h_list.json()["count"], 1)

            # status=settled without force=True is rejected.
            h_bad = FakeHandler("POST", "/api/v1/admin/impact/resettle", {"status": "settled"}, token=admin_tok)
            plane.handle_request(h_bad, "POST")
            self.assertEqual(h_bad.status, 400)
            self.assertEqual(h_bad.json()["error"], "force_required")

            # Admin dry_run does not invalidate cache or mutate DB.
            h_dry = FakeHandler("POST", "/api/v1/admin/impact/resettle", {"dry_run": True}, token=admin_tok)
            plane.handle_request(h_dry, "POST")
            self.assertEqual(h_dry.status, 200)
            self.assertEqual(h_dry.json()["newly_settled"], 1)
            board_cache.invalidate.assert_not_called()

            # Admin apply resettles pending_author, logs audit, and invalidates desk + site caches.
            h_run = FakeHandler("POST", "/api/v1/admin/impact/resettle", {"status": "pending_author"}, token=admin_tok)
            plane.handle_request(h_run, "POST")
            self.assertEqual(h_run.status, 200)
            body = h_run.json()
            self.assertEqual(body["changed"], 1)
            self.assertEqual(body["newly_settled"], 1)
            invalidated = [call.args[0] for call in board_cache.invalidate.call_args_list]
            self.assertEqual(invalidated, [desk_marker, site_marker])
            audit_rows = store._conn.execute(
                "SELECT action, actor_handle FROM audit_log WHERE action='impact.resettle'"
            ).fetchall()
            self.assertEqual(len(audit_rows), 1)
            self.assertEqual(audit_rows[0]["actor_handle"], "admin_u")

            # Control-plane rankings and contributor total points include impact rewards.
            cp_ranks = store.rankings(limit=20)
            bob_rank = next(r for r in cp_ranks if r["handle"] == "bob")
            self.assertEqual(bob_rank["points"], 200)
            self.assertEqual(bob_rank["impact_points"], 200.0)
            self.assertEqual(store.get_contributor_total_points(handle="bob"), 200)

    def test_multifile_helper_imports_and_settlement_error_recovery(self):
        from deploy.web.control_plane.store import PlatformStore

        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = PlatformStore(root / "state")
            self.addCleanup(store.close)
            with store._tx():
                store._conn.execute("""
                    CREATE TABLE IF NOT EXISTS actor_identities(
                        github_uid INTEGER PRIMARY KEY, handle TEXT NOT NULL, updated_at INTEGER NOT NULL
                    )
                """)
                store._conn.execute("INSERT INTO actor_identities VALUES (101, 'alice', 10)")
                store._conn.execute("INSERT INTO actor_identities VALUES (202, 'bob', 10)")
                store._conn.execute("INSERT INTO actors(handle, display_name, created_at) VALUES ('alice', 'alice', 10)")
                store._conn.execute("INSERT INTO actors(handle, display_name, created_at) VALUES ('bob', 'bob', 10)")
                alice_id = store._conn.execute("SELECT id FROM actors WHERE handle='alice'").fetchone()[0]
                bob_id = store._conn.execute("SELECT id FROM actors WHERE handle='bob'").fetchone()[0]
                store._conn.execute(
                    "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES ('goldbach', 'G', 'G', 10)"
                )
                for tid, mod, fp in (
                    ("T_bob", "Conjectures.Goldbach.UpstreamB", "lean/Conjectures/Goldbach/UpstreamB.lean"),
                    ("T_multi", "Conjectures.Goldbach.Multi", "lean/Conjectures/Goldbach/Multi.lean"),
                    ("T_err", "Conjectures.Goldbach.ErrTask", "lean/Conjectures/Goldbach/ErrTask.lean"),
                ):
                    store._conn.execute(
                        """INSERT INTO tasks(id, desk, module, file, statement, statement_sha256,
                           points_base, opened_at, created_at, updated_at)
                           VALUES (?, 'goldbach', ?, ?, 'theorem t : True', ?, 100, 10, 10, 10)""",
                        (tid, mod, fp, "sha_" + tid),
                    )
                store._conn.execute(
                    """INSERT INTO submissions(id, desk, task_id, kind, module, entry_file, actor_id, handle,
                       bundle_sha256, file_count, total_bytes, files_json, state, created_at)
                       VALUES ('sub_b', 'goldbach', 'T_bob', 'prove', 'Conjectures.Goldbach.UpstreamB',
                               'lean/Conjectures/Goldbach/UpstreamB.lean', ?, 'bob', 'bsha', 1, 10, '[]', 'accepted', 10)""",
                    (bob_id,),
                )
                store._conn.execute(
                    """INSERT INTO verified_proofs(module, desk, task_id, submission_id,
                       entry_file, entry_sha256, files_json, verified_at)
                       VALUES ('Conjectures.Goldbach.UpstreamB', 'goldbach', 'T_bob', 'sub_b',
                               'lean/Conjectures/Goldbach/UpstreamB.lean', 'esha', '[]', 10)"""
                )
                store._conn.execute(
                    """INSERT INTO submissions(id, desk, task_id, kind, module, entry_file, actor_id, handle,
                       bundle_sha256, file_count, total_bytes, files_json, state, created_at)
                       VALUES ('sub_multi', 'goldbach', 'T_multi', 'prove', 'Conjectures.Goldbach.Multi',
                               'lean/Conjectures/Goldbach/Multi.lean', ?, 'alice', 'bsha', 2, 20, '[]', 'accepted', 10)""",
                    (alice_id,),
                )
                store._conn.execute(
                    """INSERT INTO submissions(id, desk, task_id, kind, module, entry_file, actor_id, handle,
                       bundle_sha256, file_count, total_bytes, files_json, state, created_at)
                       VALUES ('sub_err', 'goldbach', 'T_err', 'prove', 'Conjectures.Goldbach.ErrTask',
                               'lean/Conjectures/Goldbach/ErrTask.lean', ?, 'alice', 'bsha', 2, 20, '[]', 'accepted', 10)""",
                    (alice_id,),
                )

            # Multi-file bundle: entry imports own helper, helper imports bob's verified module.
            sub_dir = store.submissions_dir / "sub_multi" / "lean/Conjectures/Goldbach"
            (sub_dir / "Multi").mkdir(parents=True, exist_ok=True)
            (sub_dir / "Multi.lean").write_text("import Conjectures.Goldbach.Multi.Helper\n", encoding="utf-8")
            (sub_dir / "Multi" / "Helper.lean").write_text("import Conjectures.Goldbach.UpstreamB\n", encoding="utf-8")
            multi_res = store._settle_impact_after_commit((
                "goldbach", "T_multi", "sha_T_multi", "sub_multi",
                "Conjectures.Goldbach.Multi", "lean/Conjectures/Goldbach/Multi.lean",
                "esha_m", 300, 100, "alice",
                ["lean/Conjectures/Goldbach/Multi.lean", "lean/Conjectures/Goldbach/Multi/Helper.lean"],
            ))
            self.assertEqual(multi_res["status"], "settled")
            self.assertEqual(
                [(r["handle"], r["numerator"], r["denominator"]) for r in multi_res["rewards"]],
                [("bob", 300, 1)],
            )

            # Transient settlement error is persisted and recoverable via resettle_impact.
            err_dir = store.submissions_dir / "sub_err" / "lean/Conjectures/Goldbach"
            (err_dir / "ErrTask").mkdir(parents=True, exist_ok=True)
            (err_dir / "ErrTask.lean").write_text("import Conjectures.Goldbach.ErrTask.Part\n", encoding="utf-8")
            (err_dir / "ErrTask" / "Part.lean").write_text("import Conjectures.Goldbach.UpstreamB\n", encoding="utf-8")
            with patch.object(impact, "settle", side_effect=RuntimeError("transient pg timeout")):
                with self.assertLogs("deploy.web.control_plane.store", level="ERROR"):
                    err_res = store._settle_impact_after_commit((
                        "goldbach", "T_err", "sha_T_err", "sub_err",
                        "Conjectures.Goldbach.ErrTask", "lean/Conjectures/Goldbach/ErrTask.lean",
                        "esha_e", 150, 100, "alice",
                        ["lean/Conjectures/Goldbach/ErrTask.lean", "lean/Conjectures/Goldbach/ErrTask/Part.lean"],
                    ))
            self.assertEqual(err_res["status"], "error")
            errored = store.list_impact_settlements(status="settlement_error")
            self.assertEqual(len(errored), 1)
            self.assertEqual(errored[0]["task_id"], "T_err")

            recovered = store.resettle_impact(actor_handle="admin_u", status="settlement_error")
            self.assertEqual(recovered["changed"], 1)
            self.assertEqual(recovered["newly_settled"], 1)
            self.assertEqual(recovered["still_errored"], 0)
            self.assertEqual(store.list_impact_settlements(status="settlement_error"), [])
            self.assertEqual(impact.user_total(store._conn, 202, 10**10), Fraction(450, 1))


class ThreeDatabaseImpactTests(unittest.TestCase):
    def test_public_status_reads_impact_with_shared_settings_present(self):
        from deploy.desk import Desk
        from ops.sqlite_3db import schema
        from deploy.web.desk.three_db_lifecycle import CORE
        from tests.support.sqlite import bootstrap, database, raw_copy

        with TemporaryDirectory() as directory:
            root = Path(directory) / "three_db"
            root.mkdir()
            raw_copy(root)
            with database(root / CORE) as db:
                schema.create_agent_exchange(db)
                from deploy.web.desk.wallet import POINTS_DDL
                for ddl in POINTS_DDL:
                    db.execute(ddl)
            bootstrap(root)
            desk = Desk.from_three_db(root, [dict(id="g", statement="g")], b"local")

            # Standby builds a board before the site ranking cache is warm.
            before = desk.public_status()["rankings"]["all_time"]
            self.assertFalse(any(row.get("impact_points") for row in before))
            with database(root / CORE) as db:
                impact._put_setting(
                    db, impact.REWARD_PREFIX + "s:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 100,
                     "denominator": 2, "credited_at": 100}, 100, "goldbach:T")
            board = desk.public_status()["rankings"]["all_time"]
            credited = {row["handle"]: row["impact_points"] for row in board if "impact_points" in row}
            self.assertEqual(credited, {"alice": 50})

            # Three-db wallet and scoring tiers include impact points; get_task reads impact lock-free.
            from concurrent.futures import ThreadPoolExecutor
            from deploy.web.control_plane import bridge, scoring_tiers
            from deploy.web.control_plane.store import PlatformStore

            with desk.transaction() as conn:
                self.assertEqual(desk.site_wallet_earnings(conn._db, 11, 200), Fraction(50, 1))
                wallet = desk.points_wallet(conn, 11, 200)
                self.assertEqual(wallet["available_points"], 50)

            store = PlatformStore(Path(directory) / "cp_state", three_db_dir=root)
            self.addCleanup(store.close)
            bridge.bind_scoring_tiers(store, {"goldbach": desk})
            with store._tx():
                impact._put_setting(
                    store._conn, impact.REWARD_PREFIX + "tier:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 3000,
                     "denominator": 1, "credited_at": 110}, 110, "goldbach:T_tier")
                store._conn.execute(
                    """INSERT OR IGNORE INTO tasks(id, desk, module, file, statement, statement_sha256,
                       status, resolved_module, points_base, opened_at, created_at, updated_at)
                       VALUES ('T_solved', 'goldbach', 'Conjectures.Goldbach.Solved',
                               'lean/Conjectures/Goldbach/Solved.lean', 'theorem s : True',
                               'sha_solved', 'proved', 'Conjectures.Goldbach.Solved', 10, 10, 10, 10)"""
                )
                sid_solved = impact._sid("goldbach", "T_solved", "sha_solved")
                impact._put_setting(
                    store._conn, impact.SETTLEMENT_PREFIX + sid_solved,
                    {"id": "impact_" + sid_solved, "status": "settled", "desk": "goldbach",
                     "task_id": "T_solved", "statement_sha256": "sha_solved", "rewards": [],
                     "imports": [], "base_points": 10, "contributor_count": 0, "created_at": 10, "settled_at": 10},
                    10, "goldbach:T_solved",
                )
            eval_res = scoring_tiers.evaluate_for_store(
                store, handle="alice", github_uid=11, task_raw_points=100, kind="prove"
            )
            self.assertEqual(eval_res["user_points"], 3050)
            self.assertEqual(eval_res["expected_points"], 30)  # L2 30% tier triggered via impact points

            # Solved get_task must read impact via _read_core without acquiring store._lock directly
            # (simulating a contended PostgreSQL spare-pool checkout while the writer holds store._lock).
            from contextlib import contextmanager
            core = store.three_db_lifecycle

            @contextmanager
            def spare_reader(*, short=False):
                with core._db(core.core_path) as ro_db:
                    yield ro_db

            with patch.object(store, "_read_core", side_effect=spare_reader):
                pool = ThreadPoolExecutor(max_workers=1)
                try:
                    with store._lock:
                        task_obj = pool.submit(store.get_task, "T_solved").result(timeout=5)
                finally:
                    pool.shutdown(wait=False)
            self.assertEqual(task_obj["impact"]["id"], "impact_" + sid_solved)


if __name__ == "__main__":
    unittest.main()
