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


if __name__ == "__main__":
    unittest.main()
