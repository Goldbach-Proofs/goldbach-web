"""Regression tests for ordered task lists during control-plane hydration."""
from contextlib import nullcontext
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web.control_plane import bridge, PlatformStore


class _Gaps(list):
    scans = 0

    def __iter__(self):
        self.scans += 1
        return super().__iter__()


class GapProjectionTests(unittest.TestCase):
    def make_app(self, goldbach, erdos=()):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = PlatformStore(directory.name)
        self.addCleanup(self.store.close)
        desk_db = sqlite3.connect(":memory:")
        self.addCleanup(desk_db.close)
        desks, lists, owners = {}, {}, {}
        for slug, ids in (("goldbach", goldbach), ("erdos", erdos)):
            gaps = {tid: {"id": tid, "statement": tid} for tid in ids}
            desks[slug] = SimpleNamespace(
                slug=slug, gaps=gaps, statement_hashes={}, transaction=lambda write=False: nullcontext(desk_db),
            )
            owners.update(dict.fromkeys(ids, slug))
            lists[slug] = _Gaps(gaps.values())
        return SimpleNamespace(
            DESKS=desks, GAPS=lists["goldbach"], PROBLEMS={"erdos": {"gaps": lists["erdos"]}},
            GAP_DESKS=owners, TASK_ROUTE={},
        )

    def tasks(self, rows):
        with self.store._lock, self.store._tx():
            self.store._conn.executemany("""
                INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,visibility,
                                  opened_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,0,?,0)
            """, [(tid, slug, tid, tid, tid, "sha-" + tid, visibility, i)
                  for i, (tid, slug, visibility) in enumerate(rows)])

    def test_full_sync_scans_each_existing_list_once_and_keeps_display_order(self):
        ids = [f"t{i}" for i in range(40)]
        app = self.make_app(ids[::-1])
        self.tasks((tid, "goldbach", "public") for tid in ids)
        for scans in (1, 2):
            self.assertEqual(bridge.sync_dynamic_tasks_to_desks(app, self.store), len(ids))
            self.assertEqual(app.GAPS.scans, scans)
        self.assertEqual([g["id"] for g in app.GAPS], ids[::-1])
        for gap in app.GAPS:
            self.assertIs(gap, app.DESKS["goldbach"].gaps[gap["id"]])
        with patch.object(bridge, "_gap_positions", side_effect=AssertionError("targeted update")):
            bridge.sync_dynamic_tasks_to_desks(app, self.store, task_ids=ids[:2])

    def test_hide_and_move_shift_slots_during_full_sync(self):
        app = self.make_app(["hide", "move", "later", "first"], ["other", "last"])
        self.tasks([
            ("first", "goldbach", "public"), ("other", "erdos", "public"),
            ("hide", "goldbach", "reserve"), ("move", "erdos", "public"),
            ("later", "goldbach", "public"), ("last", "erdos", "public"),
        ])
        bridge.sync_dynamic_tasks_to_desks(app, self.store)
        self.assertEqual([g["id"] for g in app.GAPS], ["later", "first"])
        self.assertEqual([g["id"] for g in app.PROBLEMS["erdos"]["gaps"]], ["other", "last", "move"])
        self.assertNotIn("hide", app.GAP_DESKS)
        self.assertNotIn("move", app.DESKS["goldbach"].gaps)
        self.assertEqual(app.GAP_DESKS["move"], "erdos")
        self.assertIs(app.GAPS[0], app.DESKS["goldbach"].gaps["later"])

    def test_reordered_list_and_concurrent_addition_are_rechecked(self):
        gaps = [{"id": tid} for tid in "abc"]
        indexes = {}
        bridge._upsert_gap_list(gaps, "b", {"id": "b"}, indexes=indexes)
        gaps.reverse()
        bridge._upsert_gap_list(gaps, "a", {"id": "a", "new": True}, indexes=indexes)
        bridge._upsert_gap_list(gaps, "c", {"id": "c"}, indexes=indexes)
        gaps.append({"id": "d"})
        bridge._upsert_gap_list(gaps, "d", {"id": "d", "new": True}, indexes=indexes)
        self.assertEqual(gaps, [{"id": "c"}, {"id": "b"}, {"id": "a", "new": True}, {"id": "d", "new": True}])

    def test_duplicate_or_malformed_entries_preserve_first_match(self):
        for prefix in ([], [None, {}, {"id": []}]):
            with self.subTest(prefix=prefix):
                gaps = [*prefix, {"id": "a"}, {"id": "a"}]
                bridge._upsert_gap_list(gaps, "a", {"id": "a", "new": True}, indexes={})
                self.assertEqual(gaps, [*prefix, {"id": "a", "new": True}, {"id": "a"}])

    def test_proof_import_projection_scans_gap_list_once(self):
        from pathlib import Path

        ids = [f"t{i:02d}" for i in range(40)]
        app = self.make_app(ids)
        app.DESKS["goldbach"].gaps["t00"]["module"] = "Conjectures.Goldbach.Base"
        proofs_dir = Path(self.store.proofs_dir)
        gb_dir = proofs_dir / "lean/Conjectures/Goldbach"
        gb_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, len(ids)):
            tid = ids[i]
            mod = f"Mod{i:02d}"
            app.DESKS["goldbach"].gaps[tid]["module"] = f"Conjectures.Goldbach.{mod}"
            (gb_dir / f"{mod}.lean").write_text(
                "import Conjectures.Goldbach.Base\ntheorem t : True := trivial\n",
                encoding="utf-8",
            )
        app.GAPS.scans = 0
        touched = bridge._apply_control_plane_proof_imports(app, self.store)
        self.assertEqual(touched, {"goldbach"})
        self.assertEqual(app.GAPS.scans, 1)
        self.assertEqual(app.DESKS["goldbach"].gaps["t39"]["depends_on"], ["t00"])

    def test_full_sync_bulk_checks_closed_lifecycle_tickets(self):
        from contextlib import contextmanager

        ids = [f"c{i}" for i in range(10)]
        app = self.make_app(ids)
        self.tasks((tid, "goldbach", "public") for tid in ids)
        with self.store._lock, self.store._tx():
            self.store._conn.execute("UPDATE tasks SET status='closed', closed_reason='done'")

        mem = sqlite3.connect(":memory:")
        self.addCleanup(mem.close)
        mem.execute("CREATE TABLE lifecycle_tasks(desk TEXT, id TEXT, status TEXT, statement_sha256 TEXT)")
        mem.executemany(
            "INSERT INTO lifecycle_tasks VALUES ('goldbach', ?, 'closed', 'sha')",
            [(tid,) for tid in ids],
        )

        class _FakeLifecycle:
            core_path = "core"

            @contextmanager
            def _db(self, _path):
                yield mem

            def ticket(self, desk, tid):
                raise AssertionError(f"unexpected per-task ticket lookup for {desk}/{tid}")

        lifecycle = _FakeLifecycle()
        self.store.three_db_lifecycle = lifecycle
        app.DESKS["goldbach"].three_db_lifecycle = lifecycle
        with patch.object(bridge, "_merged_workspace", return_value=SimpleNamespace()):
            self.assertEqual(bridge.sync_dynamic_tasks_to_desks(app, self.store), len(ids))

        # A closed task missing from lifecycle_tasks must still fall back to lifecycle.ticket and fail closed.
        mem.execute("DELETE FROM lifecycle_tasks WHERE id='c9'")
        with patch.object(bridge, "_merged_workspace", return_value=SimpleNamespace()):
            with self.assertRaisesRegex(AssertionError, "goldbach/c9"):
                bridge.sync_dynamic_tasks_to_desks(app, self.store)
