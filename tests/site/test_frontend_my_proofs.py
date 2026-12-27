"""Exercise the aggregated /api/frontend/my-proofs projection."""

from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import zhihu_oauth
from deploy.web import my_proofs
from deploy.web.control_plane.store import PlatformStore
from deploy.web.handler_get import GetRoutesMixin
from tests.support.sqlite import CORE, bootstrap, database, raw_copy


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
        self.assertEqual(data["accepted_count"], 1)
        self.assertEqual([item["task_id"] for item in data["items"]], ["L-1"])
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
        # The second task disappeared before hydration; don't expose its submission.
        self.assertNotIn("sub-2", str(data))
        self.assertEqual(calls[0], ("list", "Octocat", True))
        self.assertEqual(calls[1], ("tasks", ("L-1", "L-2")))

    def test_unlinked_and_signed_out_sessions_do_not_query_submissions(self):
        for state, expected in (("link", "link"), ("login", "login"), ("unavailable", "login"), ("canonical", "login")):
            app, calls = self.make_app(state=state)
            data, _ = self.get(app, "my-proofs")
            self.assertEqual(data, {
                "state": expected, "handle": "", "fetched_at": data["fetched_at"],
                "accepted_count": 0, "total": 0, "page": 1, "limit": 200, "pages": 0,
                "stats": {"accepted": 0, "desks": 0, "points": 0, "highest": "",
                          "grades": {}, "desk_counts": {}},
                "items": [],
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

    def test_paginates_filters_sorts_and_returns_global_stats(self):
        rarities = [("R", 45), ("UR", 70), ("SSR", 62), ("R", 44), ("N", 30)]
        names = [("甲", "Alpha"), ("乙", "Beta"), ("丙", "Gamma"), ("丁", "Delta"), ("戊", "Epsilon")]
        subs = [
            submission(id=f"sub-{i}", task_id=f"L-{i}", module=f"M{i}", desk="bsd" if i % 2 == 0 else "goldbach",
                       points_awarded=i, finished_at=100 + i, created_at=100 + i)
            for i in range(1, 6)
        ]
        tasks = {
            f"L-{i}": task(
                id=f"L-{i}", module=f"M{i}", file=f"M{i}",
                plain_statement={"zh": names[i - 1][0], "en": names[i - 1][1]},
                brief={"zh": "", "en": ""},
                battle_rating={"rarity": rarities[i - 1][0], "power": rarities[i - 1][1]},
            )
            for i in range(1, 6)
        }
        app, _ = self.make_app(subs=subs, tasks=tasks)
        data, _ = self.get(app, "my-proofs?handle=Octocat&page=2&limit=2")
        self.assertEqual(data["accepted_count"], 5)
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["page"], 2)
        self.assertEqual(data["limit"], 2)
        self.assertEqual(data["pages"], 3)
        self.assertEqual([item["task_id"] for item in data["items"]], ["L-3", "L-2"])
        self.assertEqual(data["stats"]["accepted"], 5)
        self.assertEqual(data["stats"]["desks"], 2)
        self.assertEqual(data["stats"]["points"], 15)
        self.assertEqual(data["stats"]["highest"], "UR")
        self.assertEqual(data["stats"]["grades"], {"R": 2, "UR": 1, "SSR": 1, "N": 1})
        self.assertEqual(data["stats"]["desk_counts"], {"goldbach": 3, "bsd": 2})

        grade, _ = self.get(app, "my-proofs?handle=Octocat&grade=UR")
        self.assertEqual(grade["total"], 1)
        self.assertEqual([item["task_id"] for item in grade["items"]], ["L-2"])
        desk, _ = self.get(app, "my-proofs?handle=Octocat&desk=bsd")
        self.assertEqual([item["task_id"] for item in desk["items"]], ["L-4", "L-2"])
        search, _ = self.get(app, "my-proofs?handle=Octocat&q=gamma")
        self.assertEqual([item["task_id"] for item in search["items"]], ["L-3"])
        power, _ = self.get(app, "my-proofs?handle=Octocat&sort=power&limit=2")
        self.assertEqual([item["task_id"] for item in power["items"]], ["L-2", "L-3"])
        ranked, _ = self.get(app, "my-proofs?handle=Octocat&sort=grade")
        self.assertEqual([item["task_id"] for item in ranked["items"]], ["L-2", "L-3", "L-1", "L-4", "L-5"])
        clamped, _ = self.get(app, "my-proofs?handle=Octocat&page=99&limit=2")
        self.assertEqual(clamped["page"], 3)
        self.assertEqual(len(clamped["items"]), 1)

        for bad in ("limit=201", "limit=0", "page=0", "grade=ZZ", "sort=bad", "desk=Bad", "q=" + "a" * 201):
            self.get(app, "my-proofs?handle=Octocat&" + bad, status=400)

    def test_fast_share_rating_path_paginates_without_hydrating_every_task(self):
        calls = []
        subs = [submission(id=f"sub-{i}", task_id=f"L-{i}", finished_at=100 + i, created_at=100 + i)
                for i in range(1, 206)]
        tasks = {
            f"L-{i}": task(id=f"L-{i}", battle_rating={"rarity": "SSR", "power": 64})
            for i in range(1, 206)
        }
        def list_accepted_submissions(*, handle, public_only):
            return list(subs)
        def get_public_tasks(ids):
            calls.append(tuple(ids))
            return {tid: tasks[tid] for tid in ids if tid in tasks}
        app = SimpleNamespace(
            CONTROL_PLANE=SimpleNamespace(store=SimpleNamespace(
                list_accepted_submissions=list_accepted_submissions,
                get_public_tasks=get_public_tasks,
            )),
            ZHIHU=SimpleNamespace(share_identity=lambda headers: ("ready", {"handle": "Octocat"})),
        )
        desk = type("Desk", (), {"slug": "goldbach"})()
        gaps = {
            f"L-{i}": {
                "id": f"L-{i}", "proved": True, "resolved": True,
                "battle_rating": {"rarity": "UR", "power": 67, "projected": False},
            }
            for i in range(1, 206)
        }
        app.DESKS = {"goldbach": desk}
        app.BOARD_CACHE = SimpleNamespace(snapshots={desk: (0, None, {"by_id": gaps})})
        app.board_snapshot = lambda _desk: {"by_id": gaps}
        data, _ = self.get(app, "my-proofs?handle=Octocat&page=1&limit=200")
        self.assertEqual(data["accepted_count"], 205)
        self.assertEqual(data["total"], 205)
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["limit"], 200)
        self.assertEqual(data["pages"], 2)
        self.assertEqual(len(data["items"]), 200)
        self.assertEqual(data["items"][0]["task_id"], "L-205")
        self.assertEqual(data["items"][-1]["task_id"], "L-6")
        self.assertTrue(all(item["rarity"] == "UR" and item["power"] == 67 for item in data["items"]))
        self.assertEqual(data["stats"]["highest"], "UR")
        self.assertEqual(data["stats"]["grades"], {"UR": 205})
        self.assertEqual(calls, [tuple(f"L-{i}" for i in range(205, 5, -1))])
        second, _ = self.get(app, "my-proofs?handle=Octocat&page=2&limit=200")
        self.assertEqual(second["page"], 2)
        self.assertEqual([item["task_id"] for item in second["items"]],
                         ["L-5", "L-4", "L-3", "L-2", "L-1"])
        self.assertEqual(calls[-1], ("L-5", "L-4", "L-3", "L-2", "L-1"))
        ur, _ = self.get(app, "my-proofs?handle=Octocat&grade=UR&page=1&limit=200")
        self.assertEqual((ur["total"], len(ur["items"]), ur["page"]), (205, 200, 1))

    def test_ex_grade_is_preserved_in_stats_filter_and_sort(self):
        subs = [
            submission(id="sub-1", task_id="L-1"),
            submission(id="sub-2", task_id="L-2"),
            submission(id="sub-3", task_id="L-3"),
            submission(id="sub-4", task_id="L-4"),
        ]
        tasks = {
            "L-1": task(id="L-1", battle_rating={"rarity": "EX", "power": 80}),
            "L-2": task(id="L-2", battle_rating={"rarity": "UR", "power": 70}),
            "L-3": task(id="L-3", battle_rating={"rarity": "C", "power": 20}),
            "L-4": task(id="L-4", battle_rating={"rarity": "UNKNOWN", "power": 10}),
        }
        app, _ = self.make_app(subs=subs, tasks=tasks)
        data, _ = self.get(app, "my-proofs?handle=Octocat")
        self.assertEqual(data["stats"]["highest"], "EX")
        self.assertEqual(data["stats"]["grades"], {"EX": 1, "UR": 1, "C": 1, "": 1})
        self.assertEqual([item["rarity"] for item in data["items"]], ["EX", "UR", "C", ""])
        ex, _ = self.get(app, "my-proofs?handle=Octocat&grade=EX")
        self.assertEqual(ex["total"], 1)
        self.assertEqual([item["task_id"] for item in ex["items"]], ["L-1"])
        c_only, _ = self.get(app, "my-proofs?handle=Octocat&grade=C")
        self.assertEqual(c_only["total"], 1)
        self.assertEqual([item["task_id"] for item in c_only["items"]], ["L-3"])
        unrated, _ = self.get(app, "my-proofs?handle=Octocat&grade=none")
        self.assertEqual(unrated["total"], 1)
        self.assertEqual([item["task_id"] for item in unrated["items"]], ["L-4"])
        ranked, _ = self.get(app, "my-proofs?handle=Octocat&sort=grade")
        self.assertEqual([item["task_id"] for item in ranked["items"]], ["L-1", "L-2", "L-3", "L-4"])

    def test_ex_and_c_grades_survive_share_card_rating_path(self):
        subs = [
            submission(id="sub-1", task_id="L-1", finished_at=200, created_at=200),
            submission(id="sub-2", task_id="L-2", finished_at=100, created_at=100),
        ]
        tasks = {
            "L-1": task(id="L-1", battle_rating={"rarity": "SSR", "power": 65}),
            "L-2": task(id="L-2", battle_rating={"rarity": "N", "power": 30}),
        }
        app, _ = self.make_app(subs=subs, tasks=tasks)
        desk = type("Desk", (), {"slug": "goldbach"})()
        gaps = {
            "L-1": {
                "id": "L-1", "proved": True, "resolved": True,
                "battle_rating": {"rarity": "EX", "power": 88, "projected": True, "dims": {"M": 70, "L": 60, "I": 95}},
            },
            "L-2": {
                "id": "L-2", "proved": True, "resolved": True,
                "battle_rating": {"rarity": "C", "power": 22, "projected": False},
            },
        }
        app.DESKS = {"goldbach": desk}
        app.BOARD_CACHE = SimpleNamespace(snapshots={desk: (0, None, {"by_id": gaps})})
        app.board_snapshot = lambda _desk: {"by_id": gaps}
        data, _ = self.get(app, "my-proofs?handle=Octocat")
        self.assertEqual(data["stats"]["highest"], "EX")
        self.assertEqual(data["stats"]["grades"], {"EX": 1, "C": 1})
        self.assertEqual([item["rarity"] for item in data["items"]], ["EX", "C"])
        ex, _ = self.get(app, "my-proofs?handle=Octocat&grade=EX")
        self.assertEqual([item["task_id"] for item in ex["items"]], ["L-1"])

    def test_uses_share_card_totals_and_credited_gaps(self):
        subs = [submission(id="sub-1", task_id="L-1", desk="goldbach", kind="cut"),
                submission(id="sub-2", task_id="L-2", desk="goldbach")]
        tasks = {"L-1": task(id="L-1"), "L-2": task(id="L-2")}
        store = SimpleNamespace(
            list_accepted_submissions=lambda **kw: list(subs),
            get_public_tasks=lambda ids: {tid: tasks[tid] for tid in ids if tid in tasks},
            three_db_lifecycle=object(),
            hidden_desk_slugs=lambda: set(),
        )
        app = SimpleNamespace(
            CONTROL_PLANE=SimpleNamespace(store=store),
            ZHIHU=SimpleNamespace(share_identity=lambda headers: ("ready", {"handle": "Octocat"})),
            DESKS={"goldbach": object()}, PROBLEMS={}, BOARD_CACHE=None,
            board_snapshot=lambda _desk: {"by_id": {}},
        )
        share_stats = {
            "totals": {"accepted": 1, "desks": 1, "points": 3114},
            "highest": "UR",
            "grades": {"UR": 1},
            "desk_counts": {"goldbach": 1},
            "credited": {"goldbach": {"L-2"}},
            "ratings": {"goldbach": {"L-2": {"rarity": "UR", "power": 70, "projected": False}}},
        }
        with patch.object(my_proofs.share, "handle_card_ratings", return_value=share_stats) as mocked:
            data, _ = self.get(app, "my-proofs?handle=Octocat")
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(data["accepted_count"], 1)
        self.assertEqual(data["stats"]["accepted"], 1)
        self.assertEqual(data["stats"]["points"], 3114)
        self.assertEqual(data["stats"]["highest"], "UR")
        self.assertEqual(data["stats"]["grades"], {"UR": 1})
        self.assertEqual(data["stats"]["desk_counts"], {"goldbach": 1})
        self.assertEqual([item["task_id"] for item in data["items"]], ["L-2"])
        self.assertEqual(data["items"][0]["rarity"], "UR")
        self.assertEqual(data["items"][0]["power"], 70)

    def test_share_card_rating_overrides_control_plane_rating(self):
        app, _ = self.make_app(
            subs=[submission()],
            tasks={"L-1": task(battle_rating={"rarity": "SSR", "power": 65})},
        )
        desk = type("Desk", (), {"slug": "goldbach"})()
        gap = {
            "id": "L-1", "proved": True, "resolved": True,
            "battle_rating": {
                "rarity": "UR", "power": 67, "live_rarity": "UR", "live_power": 67,
                "projected": False, "dims": {"M": 50, "L": 32, "I": 82, "E": 100, "T": 84},
            },
        }
        app.DESKS = {"goldbach": desk}
        app.BOARD_CACHE = SimpleNamespace(snapshots={desk: (0, None, {"by_id": {"L-1": gap}})})
        app.board_snapshot = lambda _desk: {"by_id": {"L-1": gap}}
        data, _ = self.get(app, "my-proofs?handle=Octocat")
        item = data["items"][0]
        self.assertEqual(item["rarity"], "UR")
        self.assertEqual(item["power"], 67)

    def test_binding_round_trip_can_return_to_my_proofs(self):
        self.assertEqual(zhihu_oauth.NEXT_STEPS["my-proofs"], "/?view=my-proofs&lang={lang}")
        self.assertEqual(zhihu_oauth.ZhihuOAuth.destination("my-proofs", "zh"), "/?view=my-proofs&lang=zh")
        self.assertEqual(zhihu_oauth.ZhihuOAuth.destination("my-proofs", "en"), "/?view=my-proofs&lang=en")


class RealStoreTests(unittest.TestCase):
    def test_shared_core_includes_public_legacy_proofs_and_cuts_without_mirrors(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        work = root / 'work'
        work.mkdir()
        raw_copy(work)
        with database(work / CORE) as db:
            def lease(seq, gap='g', kind='prove', desk='goldbach', handle='OctoCat',
                      verdict='ACCEPTED', sha=None, uid=None):
                db.execute('''INSERT INTO goldbach_leases(
                            desk,lease_seq,token_hash,gap,statement_sha256,handle,ip_key,
                            claimed_at,expires_at,absolute_expires_at,run_id,kind,verdict,
                            submitted_at,finished_at,points,github_uid,private_diagnostic)
                            VALUES(?,?,?,?,?,?,'private',1,8000,8000,?,?,?,50,?,999,?,'sensitive')''',
                           (desk, seq, str(seq), gap, sha or 'sha-' + gap, handle,
                            seq, kind, verdict, seq + 100, uid))

            lease(21)
            lease(22, kind='cut', uid=17)
            lease(23, kind='cut')
            lease(24, gap='h', desk='erdos')
            lease(25, gap='missing')
            lease(26, kind='refute')
            lease(27, gap='h', desk='erdos', kind='cut', sha='old-sha')
            lease(28, gap='h', desk='erdos', kind='cut', verdict='REJECTED')
            lease(29, gap='h', desk='erdos', kind='cut', handle='unrelated')
            lease(30, gap='h', desk='goldbach', handle='moved')
            db.execute("INSERT INTO actors(id,handle,display_name,created_at) VALUES(1,'octocat','',0)")
            db.execute('''INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                          handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                          files_json,state,points_awarded,elapsed_ms,created_at,finished_at)
                          VALUES('modern','goldbach','g','prove','g','g',1,'octocat','m','h','1',
                                 'b',1,1,'[]','accepted',7,10,100,110)''')
        bootstrap(work)
        store = self.enterContext(closing(PlatformStore(root / 'vault', three_db_dir=work)))
        app = SimpleNamespace(CONTROL_PLANE=SimpleNamespace(store=store))
        for state in ('ready', 'public'):
            result = my_proofs.build(app, state=state, handle='OCTOCAT')
            self.assertEqual(result['accepted_count'], 3)
            items = result['items']
            self.assertEqual([i['submission']['id'] for i in items],
                             ['legacy:erdos:24', 'legacy:goldbach:23', 'modern'])
            self.assertEqual([i['submission']['kind'] for i in items], ['prove', 'cut', 'prove'])
            self.assertEqual([i['points_awarded'] for i in items], [0, 0, 7])
            self.assertTrue(items[0]['submission']['legacy'])
            self.assertNotIn('legacy', items[-1]['submission'])
            self.assertNotIn('sensitive', str(result))
        limited = store.list_accepted_submissions(handle='octocat', limit=1, public_only=True)
        self.assertEqual([r['id'] for r in limited], ['legacy:erdos:24'])
        moved = store.list_accepted_submissions(handle='moved', public_only=True)
        self.assertEqual([r['id'] for r in moved], ['legacy:goldbach:30'])
        for slug in ('goldbach', 'erdos'):
            with store._tx():
                store._conn.execute("UPDATE desks SET visibility='reserve' WHERE slug=?", (slug,))
                self.assertEqual(store.list_accepted_submissions(handle='moved', public_only=True), [])
                store._conn.execute("UPDATE desks SET visibility='public' WHERE slug=?", (slug,))
        with store._tx():
            store._conn.execute("UPDATE tasks SET visibility='reserve' WHERE id='h'")
        self.assertEqual([r['task_id'] for r in store.list_accepted_submissions(
            handle='octocat', public_only=True)], ['g', 'g'])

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

    def test_accepted_history_is_not_capped_at_1000(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            store = PlatformStore(Path(folder))
            try:
                db = store._conn
                with store._tx():
                    db.execute("INSERT INTO actors(id,handle,display_name,created_at) VALUES(1,'Octocat','',0)")
                    db.execute("""INSERT INTO tasks(id,desk,route_id,module,file,statement,statement_sha256,
                                  status,points_base,opened_at,depends_on_json,imports_json,metadata_json,
                                  author_handle,created_at,updated_at,visibility)
                                  VALUES('L-1','goldbach','r1','M','M',
                                  'theorem one : True := by trivial','sha1','proved',1,0,'[]','[]','{}',
                                  'author',0,0,'public')""")
                    insert = """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                                  handle,model,harness,harness_version,bundle_sha256,file_count,total_bytes,
                                  files_json,state,points_awarded,elapsed_ms,created_at,finished_at)
                                  VALUES(?, 'goldbach', 'L-1', 'prove', 'M', 'M', 1, 'Octocat',
                                         'm', 'h', '1', 'b', 1, 1, '[]', 'accepted', 1, 1, ?, ?)"""
                    db.executemany(insert, [(f"s{i}", 100 + i, 200 + i) for i in range(1005)])

                rows = store.list_accepted_submissions(handle="octocat", public_only=True)
                self.assertEqual(len(rows), 1005)
                self.assertEqual([row["id"] for row in rows[:2]], ["s1004", "s1003"])
                limited = store.list_accepted_submissions(handle="octocat", public_only=True, limit=3)
                self.assertEqual([row["id"] for row in limited], ["s1004", "s1003", "s1002"])
            finally:
                store._conn.close()

    def test_shared_core_history_returns_every_accepted_proof(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        work = root / 'work'
        work.mkdir()
        raw_copy(work)
        with database(work / CORE) as db:
            for i in range(1005):
                gap = f"g{i}"
                db.execute("""INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                             opened_at,created_at,updated_at) VALUES(?, 'goldbach', ?, ?, ?, ?, 0,0,0)""",
                           (gap, gap, gap, gap, 'sha-' + gap))
                db.execute("""INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,
                            handle,ip_key,claimed_at,expires_at,absolute_expires_at,run_id,kind,verdict,
                            submitted_at,finished_at,points)
                            VALUES('goldbach',?,?,?,?,'OctoCat','ip',1,8000,8000,?,'prove','ACCEPTED',50,?,1)""",
                           (i + 100, f"t{i}", gap, 'sha-' + gap, 1000 + i, 2000 + i))
        bootstrap(work)
        store = self.enterContext(closing(PlatformStore(root / 'vault', three_db_dir=work)))
        app = SimpleNamespace(CONTROL_PLANE=SimpleNamespace(store=store))
        rows = store.list_accepted_submissions(handle='octocat', public_only=True)
        self.assertEqual(len(rows), 1005)
        self.assertEqual(rows[0]['id'], 'legacy:goldbach:2004')
        self.assertEqual(rows[-1]['id'], 'legacy:goldbach:1000')
        limited = store.list_accepted_submissions(handle='octocat', public_only=True, limit=2)
        self.assertEqual([row['id'] for row in limited], ['legacy:goldbach:2004', 'legacy:goldbach:2003'])
        result = my_proofs.build(app, handle='octocat', state='public')
        self.assertEqual(result['accepted_count'], 1005)
        self.assertEqual(result['total'], 1005)
        self.assertEqual(result['page'], 1)
        self.assertEqual(result['limit'], 200)
        self.assertEqual(result['pages'], 6)
        self.assertEqual(len(result['items']), 200)
        self.assertEqual(result['items'][0]['task_id'], 'g1004')
        last = my_proofs.build(app, handle='octocat', state='public', page=6)
        self.assertEqual(last['page'], 6)
        self.assertEqual(len(last['items']), 5)
        self.assertEqual(last['items'][-1]['task_id'], 'g0')


if __name__ == "__main__":
    unittest.main()
