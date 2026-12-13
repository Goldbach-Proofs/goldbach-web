"""End-to-end tests use only generated, disposable databases."""
from contextlib import closing
from functools import cache
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Lock
import unittest
from unittest.mock import patch

from ops import migrate_sqlite_3db as cli
from ops.sqlite_3db import audit, convert, files, schema


_source_init = Lock()


@cache
def _source_images():
    """Keep only the bytes of the closed, pristine source databases."""
    images = []
    with tempfile.TemporaryDirectory() as folder:
        for name in schema.SOURCES:
            path = Path(folder) / (name + ".sqlite3")
            with closing(sqlite3.connect(path)) as db, db:
                if name == "platform":  # WAL header, but no unmerged frames after close.
                    db.execute("PRAGMA journal_mode=WAL")
                schema.create_empty(db, name, include_recovery=name == "erdos")
                if name == "platform":
                    db.executemany("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES(?,'','',0)",
                                   [(convert.slug(s),) for s in schema.DESKS])
                elif name == "fact-graph":
                    db.executemany("INSERT INTO meta VALUES(?,?)", [
                        ("built_at", "2026-12-07T12:00:00Z"), ("node_count", "0"), ("edge_count", "0")])
            images.append((name, path.read_bytes()))
    return tuple(images)


class SnapshotFixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.parent = Path(folder.name).resolve()
        self.root = self.parent / ("备份 #1%" if os.name == "nt" else "备份 #1?")
        self.state = self.root / "state"
        self.platform = self.state / "control-plane/platform.sqlite3"
        self.graph = self.root / "content/current/fact-graph.sqlite"
        self.out = self.parent / "new"
        self.paths = {s: self.state / (s + ".sqlite3") for s in schema.SOURCES}
        self.paths.update({"platform": self.platform, "fact-graph": self.graph})
        with _source_init:
            images = _source_images()
        for name, image in images:
            path = self.paths[name]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(image)
        self.archive = self.state / "archive/old.sqlite3"
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"never touch")

    def edit(self, name, sql):
        with closing(sqlite3.connect(self.paths[name])) as db:
            db.executescript(sql)

    def migrate(self):
        return cli.migrate(self.state, self.platform, self.graph, self.out, self.root)

    def snapshot(self):
        return {p: files.digest(p) for p in self.root.rglob("*") if p.is_file()}

    def assert_clean(self):
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.parent.glob(".3db-*")))



class MigrationTests(SnapshotFixture):
    def test_snapshot_copies_preserve_wal_without_sharing_files(self):
        peer = SnapshotFixture()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        for name, path in self.paths.items():
            self.assertFalse(path.samefile(peer.paths[name]))
            self.assertEqual(files.digest(path), files.digest(peer.paths[name]))
        self.edit("platform", "DELETE FROM desks")
        with closing(sqlite3.connect(peer.platform)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM desks").fetchone(), (len(schema.DESKS),))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_points_round_trip_and_independent_audit(self):
        from deploy.web.desk.wallet import POINTS_DDL
        from ops import verify_sqlite_3db as independent

        for name in ("verdicts", "erdos"):
            desk = convert.slug(name)
            self.edit(name, ";\n".join((*POINTS_DDL,
                f"INSERT INTO point_redemptions VALUES('{desk}',7,'priority','target',20,1)",
                f"INSERT INTO point_claim_priority VALUES('{desk}','gap','sha',7,2)")))
        before = self.snapshot()
        report = self.migrate()
        independent.verify(self.root, self.out, dict(sources={}, targets={}, integrity={}))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(report["sources"]["verdicts"]["checks"]["point_redemptions"]["rows"], 1)
        with convert.reader(self.out / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT desk,cost FROM point_redemptions ORDER BY desk").fetchall(),
                             [("erdos", 20), ("goldbach", 20)])
            self.assertEqual(db.execute("SELECT desk,queued_at FROM point_claim_priority ORDER BY desk").fetchall(),
                             [("erdos", 2), ("goldbach", 2)])

    def test_existing_core_upgrade_preserves_rows_and_refuses_partial_schema(self):
        from ops.sqlite_3db.convert import migrate_points

        self.migrate()
        path = self.out / convert.CORE
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('DROP TABLE point_redemptions')
        with self.assertRaisesRegex(ValueError, '积分表结构不符'):
            migrate_points(path)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertNotIn('point_redemptions', convert.tables(db))
            db.execute('DROP TABLE point_claim_priority')
            db.execute("INSERT INTO actors(id,handle,created_at) VALUES (9,'saved',1)")
        self.assertTrue(migrate_points(path))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO point_redemptions VALUES('goldbach',1,'priority','test',20,1)")
        self.assertFalse(migrate_points(path))
        with convert.reader(path) as db:
            self.assertEqual(db.execute('SELECT handle FROM actors').fetchall(), [('saved',)])
            self.assertEqual(db.execute('SELECT cost FROM point_redemptions').fetchall(), [(20,)])

    def test_reject_partial_changed_or_foreign_namespace_points(self):
        from deploy.web.desk.wallet import POINTS_DDL

        points = ";\n".join(POINTS_DDL)
        path = self.paths["verdicts"]
        original = path.read_bytes()
        for sql in (POINTS_DDL[0], points.replace("cost > 0", "cost >= 0"),
                    points + "; INSERT INTO point_claim_priority VALUES('erdos','g','s',1,0)"):
            with self.subTest(sql=sql):
                self.edit("verdicts", sql)
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.migrate()
                self.assert_clean()
                self.assertEqual(self.snapshot(), before)
                path.write_bytes(original)

    def add_incidental_tables(self, path):
        with closing(sqlite3.connect(path)) as db:
            db.executescript(schema._sections()["desk"] + schema._sections()["recovery"])
            db.execute("DROP TABLE verdicts")

    def test_empty_desk_objects_are_checked_without_preprocessing(self):
        from ops import verify_sqlite_3db as independent
        from ops.benchmark_sqlite_3db import load_paths

        for name in (*convert.ACTIVITY_SOURCES, *convert.EXTRA_CORE):
            self.add_incidental_tables(self.paths[name])
        self.edit("github-device", "INSERT INTO device_starts(rowid,network,started) VALUES(77,'n',1)")
        self.edit("link-clicks", schema._sections()["click-targets"] +
                  "INSERT INTO link_click_targets VALUES('key','target',3)")
        self.edit("task-display", "INSERT INTO sqlite_sequence VALUES('task_display_leases',91)")
        self.add_incidental_tables(self.state / "control_plane.sqlite3")
        (self.state / "platform.sqlite3").touch()
        before = self.snapshot()
        report = self.migrate()
        self.assertEqual(report["summary"]["verified_empty_desk_tables"], 84)
        self.assertEqual(report["summary"]["verified_empty_files"],
                         ["state/control_plane.sqlite3", "state/platform.sqlite3"])
        self.assertEqual(report["outputs"][convert.ACTIVITY]["business_tables"], 10)
        with convert.reader(self.out / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT rowid FROM device_starts").fetchall(), [(77,)])
        with convert.reader(self.out / convert.ACTIVITY) as db:
            self.assertEqual(convert.sequences(db)["task_display_leases"], 91)
            self.assertEqual(db.execute("SELECT total FROM link_click_targets").fetchall(), [(3,)])
        verified = dict(sources={}, targets={}, integrity={})
        independent.verify(self.root, self.out, verified)
        _, _, hashes = load_paths(self.root, self.out)
        for label in report["summary"]["verified_empty_files"]:
            for digest in (report["source_sha256_before"], report["source_sha256_after"],
                           verified["sha256_before"], verified["sha256_after"], hashes):
                self.assertEqual(digest[label], before[self.root / label])
        self.assertEqual(self.snapshot(), before)
        self.edit("github-device", "INSERT INTO consumed_recover_challenges VALUES('a',9,1)")
        with self.assertRaisesRegex(ValueError, "附带研究桌表非空"):
            independent.verify(self.root, self.out, dict(sources={}, targets={}, integrity={}))

    def test_reject_partial_or_nonempty_incidental_tables(self):
        for name, sql, reason in (
            ("actor-moderation", "DROP VIEW posted_reward_shares", "结构不符"),
            ("contributor-links", "INSERT INTO sqlite_sequence VALUES('additional_proofs',0)", "序列记录"),
            ("page-views", "INSERT INTO workbench_sessions VALUES('a','b',2)", "非空"),
            ("task-display", "ALTER TABLE cut_tasks ADD COLUMN other BLOB", "结构不符"),
        ):
            with self.subTest(name=name):
                path = self.paths[name]
                clean = path.read_bytes()
                self.add_incidental_tables(path)
                self.edit(name, sql)
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, reason):
                    self.migrate()
                self.assert_clean()
                self.assertEqual(self.snapshot(), before)
                path.write_bytes(clean)

    def test_reject_ambiguous_root_databases_and_sidecars(self):
        self.add_incidental_tables(self.paths["github-device"])
        old_index = Path(str(self.paths["github-device"]) + "-shm")
        old_index.touch()
        with self.assertRaisesRegex(ValueError, "存在旁文件"):
            self.migrate()
        old_index.unlink()
        stub = self.state / "platform.sqlite3"
        stub.write_bytes(b"data")
        with self.assertRaisesRegex(ValueError, "占位文件非空"):
            self.migrate()
        stub.unlink()
        stub.symlink_to(self.platform)
        with self.assertRaisesRegex(ValueError, "独立普通文件"):
            self.migrate()
        stub.unlink()
        extra = self.state / "control_plane.sqlite3"
        self.add_incidental_tables(extra)
        for suffix in ("-wal", "-journal", "-shm"):
            side = Path(str(extra) + suffix)
            side.touch()
            with self.assertRaisesRegex(ValueError, "占位文件存在旁文件"):
                self.migrate()
            side.unlink()
        with closing(sqlite3.connect(extra)) as db, db:
            db.execute("INSERT INTO consumed_recover_challenges VALUES('a',9,1)")
        with self.assertRaisesRegex(ValueError, "附带研究桌表非空"):
            self.migrate()
        self.assert_clean()

    def test_round_trip_data_cursors_history_and_sequences(self):
        for desk in ("verdicts", "erdos"):
            self.edit(desk, """
                INSERT INTO goldbach_leases(rowid,token_hash,gap,statement_sha256,handle,ip_key,
                    claimed_at,expires_at,absolute_expires_at,model,target_module,receipt_id)
                VALUES(72,'token','g','sha','h','k',0,1,2,'model','module','r');
                INSERT INTO reward_pools(id,target,version,opener,opened_at,closes_at,finalized_at)
                VALUES(8,'g','v','r',0,3600,3600);
                INSERT INTO reward_shares VALUES(8,4,'r',1,2);
                INSERT INTO reductions VALUES(7,'g','m','done',NULL);
                INSERT INTO point_adjustments(id,handle,points,reason,effective_at,created_at)
                VALUES(900,'h',-1,'r',1,1);
                DELETE FROM point_adjustments;
            """)
        self.edit("erdos", "INSERT INTO consumed_recover_challenges VALUES('hash',9,3)")
        self.edit("task-display", """
            INSERT INTO display_heartbeat_credits(desk,lease_id,hour_index,github_uid,handle,gap,credited_at)
            VALUES('goldbach',476,1,7,'h','g',1);
            INSERT INTO sqlite_sequence(name,seq) VALUES('task_display_leases',42);
        """)
        self.edit("github-device", "INSERT INTO device_starts(rowid,network,started) VALUES(851,'n',1)")
        self.edit("platform", """
            INSERT INTO actors(id,handle,created_at) VALUES(4,'a',0);
            UPDATE sqlite_sequence SET seq=18 WHERE name='actors';
        """)
        Path(str(self.graph) + "-wal").touch()
        before = self.snapshot()
        report = self.migrate()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(report["source_sha256_before"], report["source_sha256_after"])
        self.assertEqual(len(report["sources"]), 21)
        core = report["outputs"][convert.CORE]
        self.assertEqual(core["statistics"]["command"], "ANALYZE main")
        self.assertEqual(core["statistics"]["populated_tables"],
                         sum(n > 0 for n in core["table_rows"].values()))
        self.assertGreaterEqual(core["statistics"]["stat1_rows"], core["statistics"]["populated_tables"])
        self.assertEqual(set(core["reward_recovery_contract"].values()), {"ok"})
        self.assertEqual(report["sources"]["erdos"]["reward_recovery"]["consumed_challenges"], 1)
        self.assertEqual(report["sources"]["verdicts"]["reward_recovery"]["consumed_challenges"], 0)
        self.assertEqual(report["sources"]["erdos"]["reward_recovery"]["shares"], 1)
        self.assertEqual(sum("split" in r for r in report["sources"].values()), 20)
        self.assertEqual(len(list(self.out.iterdir())), 4)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.out / convert.GRAPH).stat().st_mode & 0o777, 0o400)
        self.assertEqual(files.digest(self.graph), files.digest(self.out / convert.GRAPH))
        self.assertEqual(json.loads((self.out / "report.json").read_text()), report)
        with convert.reader(self.out / convert.CORE) as db:
            self.assertEqual(len(convert.tables(db)), 54)
            self.assertEqual(db.execute("SELECT desk,lease_seq,model,target_module FROM goldbach_leases "
                                        "ORDER BY desk").fetchall(),
                             [("erdos", 72, "model", "module"), ("goldbach", 72, "model", "module")])
            self.assertEqual(db.execute("SELECT credit FROM posted_reward_shares").fetchall(), [(0.5,)] * 2)
            self.assertEqual(db.execute("SELECT count(*) FROM desk_reductions").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT count(*) FROM reductions").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT desk FROM consumed_recover_challenges").fetchall(), [("erdos",)])
            self.assertEqual(db.execute("SELECT rowid FROM device_starts").fetchone(), (851,))
            self.assertEqual(dict(db.execute("SELECT entity,last_id FROM desk_sequences WHERE desk='goldbach'")),
                             dict(point_adjustments=900, reward_pools=8, goldbach_leases=72,
                                  additional_proofs=0, dynamic_task_audit=0))
            self.assertEqual(convert.sequences(db)["actors"], 18)
        with closing(sqlite3.connect(self.out / convert.ACTIVITY)) as db:
            self.assertEqual(len(convert.tables(db)), 10)
            self.assertEqual(db.execute("""INSERT INTO task_display_leases
                (github_uid,desk,gap,statement_sha256,created_at,renewed_at,expires_at)
                VALUES(7,'goldbach','g','sha',0,0,1)""").lastrowid, 477)
            self.assertEqual(db.execute("SELECT sum(points) FROM display_heartbeat_credits").fetchone(), (1,))

    def test_target_clicks_in_current_dev_round_trip_and_prepare(self):
        from deploy.web import storage
        from ops import compare_sqlite_3db_results as results, prepare_sqlite_3db as working
        from ops import verify_sqlite_3db as independent

        # Exercise the actual dev DDL on generated tables rather than solely our copy of it.
        _, _, _, clicks = storage.init_telemetry_stores(self.state / "verdicts.sqlite3")
        for target in ("example.org/a", "example.org/b", "example.org/a"):
            storage.record_link_click(clicks, "zhihu-outbound", target, now=1735689600)
        storage.record_link_click(clicks, "zhihu-outbound", "example.org/a", now=1735776000)
        before = self.snapshot()
        report = self.migrate()
        self.assertEqual(report["outputs"][convert.ACTIVITY]["business_tables"], 10)
        for table, n in (("link_click_targets", 2), ("link_click_targets_daily", 3)):
            check = report["sources"]["link-clicks"]["checks"][table]
            self.assertEqual(check["rows"], n)
            self.assertEqual(check["source_sha256"], check["target_sha256"])
            self.assertEqual(check["source_sha256"], check["split_sha256"])

        verified = dict(sources={}, targets={}, integrity={})
        independent.verify(self.root, self.out, verified)
        self.assertEqual(verified["targets"][convert.ACTIVITY]["business_tables"], 10)
        original = results.shared_results("link-clicks", clicks, 1735776000)
        self.assertEqual(len(original), 4)
        self.assertEqual(original, results.shared_results("link-clicks", self.out / convert.ACTIVITY, 1735776000))
        work = self.parent / "work"
        working.prepare(self.out, work)
        self.assertEqual(storage.read_link_click_targets(work / convert.ACTIVITY, "zhihu-outbound"),
                         [{"target": "example.org/a", "total": 3}, {"target": "example.org/b", "total": 1}])
        self.assertEqual(self.snapshot(), before)

        # A same-size replacement must be detected even though both tables remain present.
        with closing(sqlite3.connect(self.out / convert.ACTIVITY)) as db, db:
            db.execute("UPDATE link_click_targets_daily SET total=total+1")
        changed = dict(sources={}, targets={}, integrity={})
        with self.assertRaisesRegex(ValueError, "逐值"):
            independent.verify(self.root, self.out, changed)
        self.assertEqual(changed["summary"]["missing_rows"], 3)
        self.assertEqual(changed["summary"]["extra_rows"], 3)

    def test_old_clicks_keep_eight_tables_and_reject_mismatched_inventory(self):
        from ops import prepare_sqlite_3db as working, verify_sqlite_3db as independent

        report = self.migrate()
        self.assertEqual(report["outputs"][convert.ACTIVITY]["business_tables"], 8)
        verified = dict(sources={}, targets={}, integrity={})
        independent.verify(self.root, self.out, verified)
        work = self.parent / "work"
        working.prepare(self.out, work)
        with closing(sqlite3.connect(work / convert.ACTIVITY)) as db:
            self.assertFalse(schema.CLICK_TARGETS.intersection(convert.tables(db)))
        report["sources"]["link-clicks"]["tables"].extend(sorted(schema.CLICK_TARGETS))
        (self.out / "report.json").write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "成品校验失败"):
            working.snapshot(self.out)

    def test_partial_target_click_schema_cannot_publish(self):
        for table in sorted(schema.CLICK_TARGETS):
            with self.subTest(table=table):
                self.edit("link-clicks", f"CREATE TABLE {table}(key TEXT)")
                with self.assertRaisesRegex(ValueError, "目标点击表缺失"):
                    self.migrate()
                self.assert_clean()
                self.edit("link-clicks", f"DROP TABLE {table}")

    def test_explicit_cli_and_repeated_runs(self):
        self.assertEqual(cli.main(["--state-dir", str(self.state), "--platform", str(self.platform),
                                   "--fact-graph", str(self.graph), "--output", str(self.out)]), 0)
        second = self.parent / "second"
        self.assertEqual(cli.main(["--backup-root", str(self.root), "--output", str(second)]), 0)
        for name in (convert.CORE, convert.ACTIVITY, convert.GRAPH):
            self.assertEqual(files.digest(self.out / name), files.digest(second / name))
        with self.assertRaises(FileExistsError):
            self.migrate()

    def test_existing_in_place_or_aliased_output(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        empty = self.parent / "existing"
        empty.mkdir()
        dangling = self.parent / "broken"
        dangling.symlink_to(self.parent / "absent")
        for output in (empty, self.graph, self.root / "new", alias / "nested", dangling):
            with self.subTest(output=output), self.assertRaises((FileExistsError, ValueError)):
                cli.migrate(self.state, self.platform, self.graph, output, self.root)
        self.assertTrue(empty.is_dir())
        self.assertTrue(dangling.is_symlink())
        self.assert_clean()

    def test_alias_of_state_cannot_bypass_backup_root_guard(self):
        alias = self.parent / "state-link"
        alias.symlink_to(self.state, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "隔离"):
            cli.migrate(alias, self.platform, self.graph, self.root / "new")
        self.assertFalse((self.root / "new").exists())

    def test_reject_live_wal_without_modifying_it(self):
        with closing(sqlite3.connect(self.paths["page-views"])) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO page_views VALUES('sample',1)")
            writer.commit()
            before = self.snapshot()
            self.assertTrue(Path(str(self.paths["page-views"]) + "-wal").stat().st_size)
            with self.assertRaisesRegex(ValueError, "未合并日志"):
                self.migrate()
            self.assertEqual(before, self.snapshot())
        self.assert_clean()

    def test_reject_unknown_missing_and_corrupt_database(self):
        extra = self.state / "unknown.sqlite3"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "未知源库"):
            self.migrate()
        extra.unlink()
        self.paths["page-views"].unlink()
        with self.assertRaisesRegex(ValueError, "缺少源库"):
            self.migrate()
        self.paths["page-views"].write_bytes(b"not a real database")
        with self.assertRaises(sqlite3.DatabaseError):
            self.migrate()
        self.assert_clean()

    def test_reject_fresh_desk_in_historical_batch(self):
        self.edit("erdos", "DROP TABLE dynamic_tasks; DROP TABLE dynamic_routes; DROP TABLE dynamic_task_audit")
        with self.assertRaisesRegex(ValueError, "历史表清单"):
            self.migrate()
        self.assert_clean()

    def test_reject_slug_mismatch(self):
        self.edit("platform", "UPDATE desks SET slug='wrong' WHERE slug='goldbach'")
        with self.assertRaisesRegex(ValueError, "desks.slug"):
            self.migrate()
        self.assert_clean()

    def test_reject_dangling_graph_edge_even_without_declared_fk(self):
        self.edit("fact-graph", "UPDATE meta SET value='1' WHERE key='edge_count';"
                               "INSERT INTO edges VALUES('a','b','k')")
        with self.assertRaisesRegex(ValueError, "悬空边"):
            self.migrate()
        self.assert_clean()

    def test_reject_invalid_pool_reference(self):
        self.edit("erdos", "INSERT INTO reward_shares VALUES(88,1,'r',1,2)")
        with self.assertRaisesRegex(ValueError, "外键"):
            self.migrate()
        self.assert_clean()

    def test_changed_source_at_final_check_is_fatal(self):
        verify = audit.verify

        def simulate_writer(*args):
            result = verify(*args)
            self.edit("link-clicks", "INSERT INTO link_clicks VALUES('changed',1)")
            return result

        with patch.object(audit, "verify", side_effect=simulate_writer), self.assertRaisesRegex(ValueError, "已变化"):
            self.migrate()
        self.assert_clean()

    def test_corrupted_target_rolls_back_whole_batch(self):
        self.edit("link-clicks", "INSERT INTO link_clicks VALUES('x',3)")
        build = convert.build

        def corrupt(paths, directory, records):
            build(paths, directory, records)
            with closing(sqlite3.connect(directory / convert.ACTIVITY)) as db, db:
                db.execute("UPDATE link_clicks SET total=4")

        with patch.object(convert, "build", side_effect=corrupt), self.assertRaisesRegex(ValueError, "内容不一致"):
            self.migrate()
        self.assert_clean()

    def test_empty_pools_and_existing_suspicious_receipts_are_reported_without_repairs(self):
        self.edit("erdos", """
            INSERT INTO reward_pools(id,target,version,opener) VALUES(4,'g','v','absent');
            INSERT INTO consumed_recover_challenges VALUES('legacy',100,101);
        """)
        before = self.snapshot()
        report = self.migrate()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(report["sources"]["verdicts"]["reward_recovery"],
                         dict(pools=0, shares=0, consumed_challenges=0, existing_warnings={}))
        self.assertEqual(report["sources"]["erdos"]["reward_recovery"]["existing_warnings"],
                         dict(unmatched_opener=1, unexpected_challenge_hash=1, unexpected_challenge_window=1))
        with convert.reader(self.out / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT opener FROM reward_pools").fetchone(), ("absent",))

    def test_reject_corrupt_statistics_or_target_structure_even_with_empty_pools(self):
        build = convert.build
        for sql, error in (
            ("DELETE FROM sqlite_stat1 WHERE tbl='desk_sequences'", "ANALYZE"),
            ("DROP INDEX consumed_recover_challenges_expires", "索引结构"),
            ("DROP INDEX shared_receipt; CREATE INDEX shared_receipt ON goldbach_leases(desk, receipt_id)",
             "同桌奖池回执"),
            ("DROP VIEW public_reward_pools; CREATE VIEW public_reward_pools AS "
             "SELECT p.*,l.handle AS opener_handle FROM reward_pools p "
             "LEFT JOIN goldbach_leases l ON l.receipt_id=p.opener", "公开奖池视图"),
        ):
            def corrupt(paths, directory, records):
                build(paths, directory, records)
                with closing(sqlite3.connect(directory / convert.CORE)) as db:
                    db.executescript(sql)

            with self.subTest(sql=sql), patch.object(convert, "build", side_effect=corrupt):
                with self.assertRaisesRegex(ValueError, error):
                    self.migrate()
                self.assert_clean()

    def test_equal_count_replacement_of_risky_receipt_blocks_publication(self):
        self.edit("verdicts", "INSERT INTO reward_pools(id,target,version,opener) VALUES(1,'g','v','old')")
        build = convert.build

        def replace(paths, directory, records):
            build(paths, directory, records)
            with closing(sqlite3.connect(directory / convert.CORE)) as db, db:
                db.execute("UPDATE reward_pools SET opener='new'")

        with patch.object(convert, "build", side_effect=replace), self.assertRaisesRegex(ValueError, "关联有差异"):
            self.migrate()
        self.assert_clean()

    def test_concurrent_empty_directory_is_not_overwritten(self):
        with self.assertRaises(FileExistsError):
            with files.batch(self.out) as temp:
                (temp / "report.json").write_text("{}")
                self.out.mkdir()
                original = self.out.stat().st_ino
        self.assertEqual(self.out.stat().st_ino, original)
        self.assertFalse(list(self.out.iterdir()))
        self.assertFalse(list(self.parent.glob(".3db-*")))
