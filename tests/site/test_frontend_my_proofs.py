"""Exercise the aggregated /api/frontend/my-proofs projection."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from deploy import zhihu_oauth
from deploy.web import my_proofs
from deploy.web.control_plane.store import PlatformStore
from deploy.web.handler_get import GetRoutesMixin


class Request(GetRoutesMixin):
    def __init__(self, app, path):
        self.APP = app
        self.path = path
        self.headers = {"Host": "www.goldbach.tech"}

    def language(self, url):
        return "zh"

    def reply(self, status, body, **kw):
        return status, json.loads(body), kw

    def public_json(self, payload, **kw):
        return self.reply(200, json.dumps(payload).encode(), **kw)


def submission(**overrides):
    row = {
        "id": "sub-1", "desk": "goldbach", "task_id": "L-1", "kind": "prove",
        "module": "Goldbach/One.lean", "handle": "Octocat", "model": "model-x",
        "harness": "codex", "harness_version": "1.2", "file_count": 2, "total_bytes": 1234,
        "state": "accepted", "points_awarded": 7, "elapsed_ms": 9000,
        "created_at": 100, "started_at": 110, "finished_at": 120,
    }
    row.update(overrides)
    return row


def task(**overrides):
    row = {
        "id": "L-1", "desk": "goldbach", "module": "Goldbach/One.lean",
        "file": "Goldbach/One.lean", "statement": "theorem one : True := by trivial",
        "points": 12, "route_id": "route-a", "program": "foundation", "role": "lemma",
        "challenge_only": False, "imports": ["Mathlib"], "depends_on": ["L-0"],
        "author_handle": "author", "source": "arxiv:1", "visibility": "public",
        "plain_statement": {"zh": "中文命题", "en": "English statement"},
        "brief": {"zh": "要点", "en": "Brief"},
        "battle_rating": {"rarity": "SSR", "power": 64, "live_rarity": "R"},
        "metadata_json": "{\"secret\": \"do not expose\"}",
    }
    row.update(overrides)
    return row


class MyProofsTests(unittest.TestCase):
    def make_app(self, *, state="ready", handle="Octocat", subs=None, tasks=None):
        calls = []

        def list_accepted_submissions(*, handle, public_only):
            calls.append(("list", handle, public_only))
            return list(subs or [])

        def get_public_tasks(ids):
            calls.append(("tasks", tuple(ids)))
            return dict(tasks or {})

        def share_identity(headers):
            if isinstance(state, Exception):
                raise state
            return state, ({"handle": handle} if state == "ready" else None)

        app = SimpleNamespace(
            ZHIHU=SimpleNamespace(share_identity=share_identity),
            CONTROL_PLANE=SimpleNamespace(store=SimpleNamespace(
                list_accepted_submissions=list_accepted_submissions,
                get_public_tasks=get_public_tasks,
            )),
        )
        return app, calls

    def get(self, app, path, status=200):
        result, data, headers = Request(app, "/api/frontend/" + path).do_GET()
        self.assertEqual(result, status, path)
        return data, headers

    def test_linked_session_returns_projected_accepted_proofs(self):
        app, calls = self.make_app(
            subs=[submission(finished_at=120), submission(id="sub-2", task_id="L-2", finished_at=None, created_at=130)],
            tasks={"L-1": task()},
        )
        data, headers = self.get(app, "my-proofs?lang=zh")
        self.assertEqual(headers, {"cache": "private, no-store", "vary": "Cookie"})
        self.assertEqual(data["state"], "ready")
        self.assertEqual(data["handle"], "Octocat")
        self.assertEqual(data["accepted_count"], 2)
        self.assertEqual([item["task_id"] for item in data["items"]], ["L-1", "L-2"])
        first = data["items"][0]
        self.assertEqual(first["desk"], "goldbach")
        self.assertEqual(first["module"], "Goldbach/One.lean")
        self.assertEqual(first["file"], "Goldbach/One.lean")
        self.assertEqual(first["rarity"], "SSR")
        self.assertEqual(first["power"], 64)
        self.assertEqual(first["plain"], {"zh": "中文命题", "en": "English statement"})
        self.assertEqual(first["brief"], {"zh": "要点", "en": "Brief"})
        self.assertEqual(first["submission"]["id"], "sub-1")
        self.assertEqual(first["submission"]["harness_version"], "1.2")
        self.assertEqual(first["points_awarded"], 7)
        self.assertEqual(first["imports"], ["Mathlib"])
        self.assertEqual(first["depends_on"], ["L-0"])
        self.assertEqual(first["author_handle"], "author")
        self.assertNotIn("metadata_json", str(data))
        self.assertNotIn("do not expose", str(data))
        # A submission whose task metadata is unavailable still appears with its own fields.
        second = data["items"][1]
        self.assertEqual(second["desk"], "goldbach")
        self.assertEqual(second["plain"], {"zh": "", "en": ""})
        self.assertEqual(second["submission"]["id"], "sub-2")
        self.assertEqual(calls[0], ("list", "Octocat", True))
        self.assertEqual(calls[1], ("tasks", ("L-1", "L-2")))

    def test_unlinked_and_signed_out_sessions_do_not_query_submissions(self):
        for state, expected in (("link", "link"), ("login", "login"), ("unavailable", "login"), ("canonical", "login")):
            app, calls = self.make_app(state=state)
            data, _ = self.get(app, "my-proofs")
            self.assertEqual(data, {
                "state": expected, "handle": "", "fetched_at": data["fetched_at"],
                "accepted_count": 0, "items": [],
            })
            self.assertEqual(calls, [])

    def test_public_handle_lookup_skips_session_identity(self):
        app, calls = self.make_app(state=AssertionError("must not read session"), subs=[submission()], tasks={"L-1": task()})
        data, headers = self.get(app, "my-proofs?handle=Octocat")
        self.assertEqual(data["state"], "public")
        self.assertEqual(data["handle"], "Octocat")
        self.assertEqual(data["accepted_count"], 1)
        self.assertEqual(headers, {"cache": "private, no-store", "vary": "Cookie"})
        self.assertEqual(calls[0], ("list", "Octocat", True))

    def test_empty_handle_falls_back_to_session_identity(self):
        app, _ = self.make_app(subs=[submission()], tasks={"L-1": task()})
        data, _ = self.get(app, "my-proofs?handle=")
        self.assertEqual(data["state"], "ready")
        self.assertEqual(data["handle"], "Octocat")

    def test_invalid_queries_and_handles_are_rejected(self):
        app, calls = self.make_app()
        for path in ("my-proofs?foo=1", "my-proofs?handle=a&handle=b", "my-proofs?lang=de",
                     "my-proofs?handle=-bad", "my-proofs?handle=bad-", "my-proofs?handle=bad--name",
                     "my-proofs?handle=a_b", "my-proofs?handle=" + "a" * 40,
                     "my-proofs?handle=bad%20name"):
            data, _ = self.get(app, path, 400)
            self.assertIn("error", data)
        self.assertEqual(calls, [])

    def test_projection_normalizes_legacy_task_fields(self):
        app, _ = self.make_app(
            subs=[submission(module="", points_awarded="bad")],
            tasks={"L-1": task(
                plain_statement="legacy text", brief=None, imports="not-a-list",
                battle_rating={"live_rarity": "R", "power": 3.9}, points="9",
            )},
        )
        data, _ = self.get(app, "my-proofs")
        item = data["items"][0]
        self.assertEqual(item["plain"], {"zh": "legacy text", "en": ""})
        self.assertEqual(item["brief"], {"zh": "", "en": ""})
        self.assertEqual(item["imports"], [])
        self.assertEqual(item["rarity"], "R")
        self.assertEqual(item["power"], 3)
        self.assertEqual(item["points"], 9)
        self.assertEqual(item["points_awarded"], 0)
        self.assertEqual(item["module"], "Goldbach/One.lean")

    def test_binding_round_trip_can_return_to_my_proofs(self):
        self.assertEqual(zhihu_oauth.NEXT_STEPS["my-proofs"], "/?view=my-proofs&lang={lang}")
        self.assertEqual(zhihu_oauth.ZhihuOAuth.destination("my-proofs", "zh"), "/?view=my-proofs&lang=zh")
        self.assertEqual(zhihu_oauth.ZhihuOAuth.destination("my-proofs", "en"), "/?view=my-proofs&lang=en")


class RealStoreTests(unittest.TestCase):
    def test_accepted_query_and_bulk_task_read_obey_public_visibility(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            store = PlatformStore(Path(folder))
            try:
                db = store._conn
                with store._tx():
                    db.execute("INSERT INTO actors(id,handle,display_name,created_at) VALUES(1,'Octocat','',0)")
                    meta = json.dumps({
                        "plain_statement": {"zh": "中文", "en": "English"},
                        "brief": {"zh": "要点", "en": "Brief"},
                        "source": "arxiv:1", "program": "foundation", "role": "lemma",
                    })
                    db.execute("""INSERT INTO tasks(id,desk,route_id,module,file,statement,statement_sha256,
                                  status,points_base,opened_at,depends_on_json,imports_json,metadata_json,
                                  author_handle,created_at,updated_at,visibility)
                                  VALUES('L-1','goldbach','r1','Goldbach/One.lean','Goldbach/One.lean',
                                  'theorem one : True := by trivial','sha1','proved',1,0,'[]','[]',?,
                                  'author',0,0,'public')""", (meta,))
                    insert = """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                                  handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                                  files_json,state,points_awarded,elapsed_ms,created_at,finished_at)
                                  VALUES(?,?,?,'prove',?,?,1,'Octocat','m','h','1','b',1,1,'[]',?,?,10,100,120)"""
                    db.execute(insert, ("s1", "goldbach", "L-1", "Goldbach/One.lean", "Goldbach/One.lean", "accepted", 7))
                    db.execute(insert, ("s2", "goldbach", "L-1", "Goldbach/One.lean", "Goldbach/One.lean", "rejected", 0))
                accepted = store.list_accepted_submissions(handle="octocat", public_only=True)
                self.assertEqual([row["id"] for row in accepted], ["s1"])
                self.assertEqual(accepted[0]["harness_version"], "1")
                tasks = store.get_public_tasks(["L-1", "missing"])
                self.assertEqual(list(tasks), ["L-1"])
                self.assertEqual(tasks["L-1"]["plain_statement"]["zh"], "中文")
                self.assertEqual(tasks["L-1"]["battle_rating"]["rarity"], "R")
                with store._tx():
                    db.execute("UPDATE tasks SET visibility='reserve' WHERE id='L-1'")
                self.assertEqual(store.list_accepted_submissions(handle="octocat", public_only=True), [])
                self.assertEqual(store.get_public_tasks(["L-1"]), {})
            finally:
                store._conn.close()

    def test_three_db_accepted_query_merges_legacy_and_superseded_leases_without_duplicates(self):
        from tests.support.sqlite import bootstrap, raw_copy

        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            work = root / "work"
            vault = root / "vault"
            work.mkdir()
            raw_copy(work)
            bootstrap(work)
            store = PlatformStore(vault, three_db_dir=work)
            try:
                db = store._conn
                with store._tx():
                    db.execute("INSERT INTO actors(id,handle,display_name,created_at) VALUES(1,'Octocat','',0)")
                    db.execute("INSERT INTO desks(slug,title_zh,title_en,visibility,created_at) VALUES('hidden-desk','','','public',0)")
                    for tid, desk in (
                        ("L-legacy", "goldbach"),
                        ("L-bound", "goldbach"),
                        ("L-superseded", "goldbach"),
                        ("L-native", "goldbach"),
                        ("L-hidden-task", "goldbach"),
                        ("L-hidden-desk", "hidden-desk"),
                    ):
                        db.execute(
                            """INSERT INTO tasks(id,desk,route_id,module,file,statement,statement_sha256,
                               status,points_base,opened_at,depends_on_json,imports_json,metadata_json,
                               author_handle,created_at,updated_at,visibility)
                               VALUES(?,?,'r1',?,?, 'True',?,'open',1,0,'[]','[]','{}','author',0,0,'public')""",
                            (tid, desk, f"Mod.{tid}", f"{tid}.lean", f"sha-{tid}"),
                        )
                        db.execute("INSERT OR IGNORE INTO goldbach_task_openings(desk,gap,opened_at) VALUES(?,?,0)", (desk, tid))

                    # 1. Bound v3 accepted submission (exists in BOTH submissions and goldbach_leases -> must NOT duplicate)
                    bound_head = "1" * 40
                    db.execute(
                        """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                           handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                           files_json,state,points_awarded,elapsed_ms,created_at,started_at,finished_at)
                           VALUES('s-bound','goldbach','L-bound','prove','Mod.L-bound','L-bound.lean',1,
                           'Octocat','m-bound','h-bound','2.0','b1',3,456,'[]','accepted',40,1200,200,205,210)"""
                    )
                    db.execute(
                        """INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,
                           stage,result_json,created_at,finished_at)
                           VALUES('j-bound','verify','goldbach','s-bound',1,?,'completed','accepted','{}',200,210)""",
                        (json.dumps({"desk_submission_id": bound_head}),),
                    )
                    db.execute(
                        """INSERT INTO goldbach_leases(desk,lease_seq,task_rev,token_hash,gap,statement_sha256,
                           handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                           run_id,finished_at,verdict,model,harness,harness_version,points,kind,target_module)
                           VALUES('goldbach',101,1,'tok-bound','L-bound','sha-L-bound','octocat','ip',
                           190,500,500,0,?,200,10001,210,'ACCEPTED','m-bound','h-bound','2.0',40,'prove','Mod.L-bound')""",
                        (bound_head,),
                    )

                    # 2. Concurrent superseded submission whose Desk lease was ACCEPTED -> included with sub metadata
                    sup_head = "2" * 40
                    db.execute(
                        """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                           handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                           files_json,state,points_awarded,elapsed_ms,created_at,started_at,finished_at)
                           VALUES('s-sup','goldbach','L-superseded','prove','Mod.L-superseded','L-superseded.lean',1,
                           'Octocat','m-sup','h-sup','2.1','b2',2,300,'[]','superseded',0,900,300,305,310)"""
                    )
                    db.execute(
                        """INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,
                           stage,result_json,created_at,finished_at)
                           VALUES('j-sup','verify','goldbach','s-sup',1,?,'completed','superseded','{}',300,310)""",
                        (json.dumps({"desk_submission_id": sup_head}),),
                    )
                    db.execute(
                        """INSERT INTO goldbach_leases(desk,lease_seq,task_rev,token_hash,gap,statement_sha256,
                           handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                           run_id,released_at,release_reason,finished_at,verdict,model,harness,harness_version,
                           points,kind,target_module)
                           VALUES('goldbach',102,1,'tok-sup','L-superseded','sha-L-superseded','octocat','ip',
                           290,600,600,0,?,300,10002,308,'superseded',310,'ACCEPTED','m-sup','h-sup','2.1',
                           25,'prove','Mod.L-superseded')""",
                        (sup_head,),
                    )

                    # 3. Historical Desk PR/legacy lease with NO submissions row -> included with unknown normalized
                    db.execute(
                        """INSERT INTO goldbach_leases(desk,lease_seq,task_rev,token_hash,gap,statement_sha256,
                           handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                           run_id,finished_at,verdict,model,harness,harness_version,points,kind,target_module)
                           VALUES('goldbach',103,1,'tok-legacy','L-legacy','sha-L-legacy','octocat','ip',
                           100,400,400,42,'3333333333333333333333333333333333333333',110,
                           10003,150,'ACCEPTED','unknown','antigravity','unknown',1500,'prove','Mod.L-legacy')"""
                    )

                    # 4. Native v3 bearer submission with NO goldbach_leases row -> included
                    db.execute(
                        """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                           handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                           files_json,state,points_awarded,elapsed_ms,created_at,started_at,finished_at)
                           VALUES('s-native','goldbach','L-native','prove','Mod.L-native','L-native.lean',1,
                           'Octocat','m-nat','h-nat','3.0','b4',1,100,'[]','accepted',15,500,400,405,410)"""
                    )

                    # 5. Rejected lease + leases on a task/desk later hidden to reserve -> excluded on public_only=True
                    db.execute(
                        """INSERT INTO goldbach_leases(desk,lease_seq,task_rev,token_hash,gap,statement_sha256,
                           handle,ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,submitted_at,
                           run_id,finished_at,verdict,points,kind,target_module)
                           VALUES
                           ('goldbach',104,1,'tok-rej','L-legacy','sha-L-legacy','octocat','ip',10,20,20,0,'4444444444444444444444444444444444444444',11,10004,12,'REJECTED',0,'prove','Mod.L-legacy'),
                           ('goldbach',105,1,'tok-hid-task','L-hidden-task','sha-L-hidden-task','octocat','ip',10,20,20,0,'5555555555555555555555555555555555555555',11,10005,500,'ACCEPTED',99,'prove','Mod.L-hidden-task'),
                           ('hidden-desk',106,1,'tok-hid-desk','L-hidden-desk','sha-L-hidden-desk','octocat','ip',10,20,20,0,'6666666666666666666666666666666666666666',11,10006,600,'ACCEPTED',88,'prove','Mod.L-hidden-desk')"""
                    )
                store.set_task_visibility(["L-hidden-task"], "reserve", actor_handle="admin")
                store.set_desk_visibility("hidden-desk", "reserve", actor_handle="admin")

                public_rows = store.list_accepted_submissions(handle="Octocat", public_only=True)
                self.assertEqual(
                    [row["id"] for row in public_rows],
                    ["s-native", "s-sup", "s-bound", "lease:goldbach:103"],
                )
                by_id = {row["id"]: row for row in public_rows}
                self.assertEqual(by_id["s-sup"]["file_count"], 2)
                self.assertEqual(by_id["s-sup"]["points_awarded"], 25)
                self.assertEqual(by_id["lease:goldbach:103"]["task_id"], "L-legacy")
                self.assertEqual(by_id["lease:goldbach:103"]["points_awarded"], 1500)
                self.assertEqual(by_id["lease:goldbach:103"]["model"], "")
                self.assertEqual(by_id["lease:goldbach:103"]["harness"], "antigravity")
                self.assertEqual(by_id["lease:goldbach:103"]["harness_version"], "")

                all_rows = store.list_accepted_submissions(handle="Octocat", public_only=False)
                self.assertEqual(
                    [row["id"] for row in all_rows],
                    ["lease:hidden-desk:106", "lease:goldbach:105", "s-native", "s-sup", "s-bound", "lease:goldbach:103"],
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
