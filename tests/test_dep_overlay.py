"""Tests for read-only cross-desk dependency overlay builder, applier, and Fact Graph integration."""

from graphlib import TopologicalSorter
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT / "ops"))

from content import activate
from web.dep_overlay import (
    apply_dependency_overlay,
    apply_runtime_proof_imports,
    build_dependency_overlay,
    build_dependency_overlay_from_sources,
    cache_runtime_proof_imports_batch,
    clear_runtime_proof_imports_cache,
    load_dependency_overlay,
    parse_lean_imports,
    parse_lean_imports_bytes_prefix,
)
from web.graph import (
    build_fact_graph_db,
    build_live_graph_index,
    query_graph_summary,
    query_live_graph_summary,
    query_live_subgraph,
    query_subgraph,
)


class DependencyOverlayTests(unittest.TestCase):
    def test_parse_lean_imports_handles_nested_comments_and_modifiers(self):
        src = """
/-
  outer comment /- nested import Conjectures.Goldbach.FakeInComment -/
  still inside comment
  import Conjectures.Goldbach.AlsoFake
-/
-- import Conjectures.Goldbach.LineCommentFake
prelude
module
import Mathlib
public import Conjectures.Goldbach.First -- trailing comment
private import all Conjectures.TwinPrimes.Second
meta import «Conjectures.Goldbach.Third»

theorem foo : True := by
  -- import Conjectures.Goldbach.AfterHeader
  trivial
"""
        self.assertEqual(
            parse_lean_imports(src),
            [
                "Mathlib",
                "Conjectures.Goldbach.First",
                "Conjectures.TwinPrimes.Second",
                "Conjectures.Goldbach.Third",
            ],
        )

    def test_folder_helpers_cross_desk_cycles_change_sets_and_immutability(self):
        gaps_doc = {
            "tracks": [
                {"id": "t-base", "title": {"zh": "基础", "en": "Base"}, "description": {"zh": "a", "en": "a"}, "feeds": []},
                {"id": "t-top", "title": {"zh": "顶层", "en": "Top"}, "description": {"zh": "b", "en": "b"}, "feeds": []},
            ],
            "gaps": [
                {
                    "id": "L-goldbach-base",
                    "track": "t-base",
                    "module": "Conjectures.Goldbach.Base",
                    "file": "lean/Conjectures/Goldbach/Base.lean",
                    "statement": "1 = 1",
                    "imports": [],
                    "depends_on": [],
                },
                {
                    "id": "L-goldbach-top",
                    "track": "t-top",
                    "module": "Conjectures.Goldbach.Top",
                    "file": "lean/Conjectures/Goldbach/Top.lean",
                    "statement": "2 = 2",
                    "imports": ["Conjectures.Goldbach.Base"],
                    "depends_on": ["L-goldbach-base"],
                },
                {
                    "id": "L-goldbach-bridge",
                    "track": "t-top",
                    "module": "Conjectures.Goldbach.Bridge",
                    "file": "lean/Conjectures/Goldbach/Bridge.lean",
                    "statement": "3 = 3",
                    "imports": [],
                    "depends_on": [],
                },
            ],
        }
        problems_doc = {
            "twin-primes": {
                "gaps": [
                    {
                        "id": "L-twin-primes-helper",
                        "module": "Conjectures.TwinPrimes.Helper",
                        "file": "lean/Conjectures/TwinPrimes/Helper.lean",
                        "statement": "4 = 4",
                        "imports": [],
                        "depends_on": [],
                    }
                ]
            }
        }
        lean_files = {
            # Entry file imports its own folder helper and a dynamic cut module.
            "lean/Conjectures/Goldbach/Top.lean": (
                "import Conjectures.Goldbach.Top.Aux\n"
                "import Conjectures.Cuts.Task0123456789abcdef01234567\n"
                "theorem Conjectures.Goldbach.Top : 2 = 2 := rfl\n"
            ),
            # Folder helper imports cross-desk TwinPrimes.Helper and self sub-helper.
            "lean/Conjectures/Goldbach/Top/Aux.lean": (
                "import Conjectures.Goldbach.Top.SubAux\n"
                "import Conjectures.TwinPrimes.Helper\n"
                "def aux := 1\n"
            ),
            # Base attempts a reverse import of Top -> must be skipped to preserve acyclicity!
            "lean/Conjectures/Goldbach/Base.lean": (
                "import Conjectures.Goldbach.Top\n"
                "theorem Conjectures.Goldbach.Base : 1 = 1 := rfl\n"
            ),
        }
        change_sets = {
            "research/change-sets/sr-1.json": json.dumps({
                "version": 1,
                "request_id": "req-sr-1",
                "links": [
                    {
                        "kind": "sufficient_reduction",
                        "output": "L-goldbach-top",
                        "inputs": ["L-twin-primes-helper"],
                        "bridge": "L-goldbach-bridge",
                    },
                    # Duplicate reduction should be deduped.
                    {
                        "kind": "sufficient_reduction",
                        "output": "L-goldbach-top",
                        "inputs": ["L-twin-primes-helper"],
                        "bridge": "L-goldbach-bridge",
                    },
                ],
            }),
        }

        overlay = build_dependency_overlay_from_sources(
            gaps_doc, problems_doc, lean_files, change_sets, source_sha="a" * 40
        )
        self.assertEqual(overlay["stats"]["lean_files_scanned"], 3)
        self.assertEqual(overlay["stats"]["change_sets_scanned"], 1)
        self.assertEqual(overlay["stats"]["skipped_cycles"], 1)
        self.assertEqual(overlay["stats"]["static_reduction_count"], 1)

        # Folder helper cross-desk import attributed to L-goldbach-top, plus bridge from change-set.
        self.assertEqual(
            overlay["extra_depends_on"]["L-goldbach-top"],
            ["L-twin-primes-helper", "L-goldbach-bridge"],
        )
        # Reverse import cycle skipped cleanly.
        self.assertNotIn("L-goldbach-base", overlay["extra_depends_on"])
        self.assertEqual(
            overlay["cut_imports"]["L-goldbach-top"],
            ["Conjectures.Cuts.Task0123456789abcdef01234567"],
        )
        self.assertEqual(
            overlay["static_reductions"]["L-goldbach-top"],
            [{"inputs": ["L-twin-primes-helper"], "bridge": "L-goldbach-bridge", "request_id": "req-sr-1"}],
        )
        self.assertEqual(overlay["extra_track_feeds"], {"t-base": ["t-top"]})
        self.assertIn("Conjectures.Goldbach.Top.Aux", overlay["module_imports"])

        # Apply overlay and verify strict statement/imports/module/file immutability.
        orig_gaps_json = json.dumps(gaps_doc, sort_keys=True)
        orig_probs_json = json.dumps(problems_doc, sort_keys=True)
        eg, ep = apply_dependency_overlay(gaps_doc, problems_doc, overlay)
        self.assertEqual(json.dumps(gaps_doc, sort_keys=True), orig_gaps_json)
        self.assertEqual(json.dumps(problems_doc, sort_keys=True), orig_probs_json)

        by_id = {g["id"]: g for g in eg["gaps"]} | {g["id"]: g for d in ep.values() for g in d["gaps"]}
        self.assertEqual(
            by_id["L-goldbach-top"]["depends_on"],
            ["L-goldbach-base", "L-twin-primes-helper", "L-goldbach-bridge"],
        )
        self.assertEqual(by_id["L-goldbach-top"]["imports"], ["Conjectures.Goldbach.Base"])
        self.assertEqual(by_id["L-goldbach-top"]["statement"], "2 = 2")
        self.assertEqual(by_id["L-goldbach-top"]["file"], "lean/Conjectures/Goldbach/Top.lean")
        self.assertEqual(eg["tracks"][0]["feeds"], ["t-top"])

        # Combined dependency graph is strictly acyclic.
        ts = TopologicalSorter({gid: set(g.get("depends_on", ())) for gid, g in by_id.items()})
        self.assertEqual(len(tuple(ts.static_order())), 4)

        # Fact Graph receives both overlay depends_on and static_reduction edges.
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "fact-graph.sqlite"
            meta = build_fact_graph_db(db, gaps_doc, problems_doc, overlay=overlay)
            self.assertEqual(meta["static_reduction_edges"], "2")
            summary = query_graph_summary(db)
            self.assertEqual(summary["stats"]["static_reduction_edges"], 2)
            sub = query_subgraph(db, "L-goldbach-top", depth=1)
            edge_triples = {(e["src"], e["dst"], e["kind"]) for e in sub["edges"]}
            self.assertIn(("L-twin-primes-helper", "L-goldbach-top", "depends_on"), edge_triples)
            self.assertIn(("L-twin-primes-helper", "L-goldbach-top", "static_reduction"), edge_triples)
            self.assertIn(("L-goldbach-bridge", "L-goldbach-top", "static_reduction"), edge_triples)

    def test_git_build_activate_and_corrupt_overlay_graceful_degradation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "git"
            subprocess.run(["git", "init", "-q", db], check=True)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", db, "-c", "user.name=test", "-c", "user.email=test@example.org", *args],
                    text=True,
                ).strip()

            (db / "research/change-sets").mkdir(parents=True)
            (db / "lean/Conjectures/Goldbach").mkdir(parents=True)
            gaps_doc = {
                "tracks": [],
                "gaps": [
                    {
                        "id": "L-goldbach-p",
                        "module": "Conjectures.Goldbach.P",
                        "file": "lean/Conjectures/Goldbach/P.lean",
                        "statement": "True",
                        "imports": [],
                    },
                    {
                        "id": "L-goldbach-c",
                        "module": "Conjectures.Goldbach.C",
                        "file": "lean/Conjectures/Goldbach/C.lean",
                        "statement": "True",
                        "imports": [],
                    },
                    {
                        "id": "L-goldbach-b",
                        "module": "Conjectures.Goldbach.B",
                        "file": "lean/Conjectures/Goldbach/B.lean",
                        "statement": "True",
                        "imports": [],
                    },
                ],
            }
            (db / "research/gaps.json").write_text(json.dumps(gaps_doc), encoding="utf-8")
            (db / "research/problems.json").write_text("{}", encoding="utf-8")
            (db / "research/ROADMAP.md").write_text("Roadmap", encoding="utf-8")
            (db / "lean/Conjectures/Goldbach/P.lean").write_text(
                "import Conjectures.Goldbach.C\ntheorem Conjectures.Goldbach.P : True := trivial\n",
                encoding="utf-8",
            )
            (db / "research/change-sets/cs.json").write_text(
                json.dumps({
                    "version": 1,
                    "request_id": "req-git-1",
                    "links": [
                        {
                            "kind": "sufficient_reduction",
                            "output": "L-goldbach-p",
                            "inputs": ["L-goldbach-c"],
                            "bridge": "L-goldbach-b",
                        }
                    ],
                }),
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-qm", "init")
            sha = git("rev-parse", "HEAD")

            direct_overlay = build_dependency_overlay(db, sha, gaps_doc, {})
            self.assertEqual(direct_overlay["source_sha"], sha)
            self.assertEqual(direct_overlay["extra_depends_on"]["L-goldbach-p"], ["L-goldbach-c", "L-goldbach-b"])

            activate(root, db, sha, {}, 4)
            snap = root / "current"
            loaded = load_dependency_overlay(snap)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["stats"]["static_reduction_count"], 1)
            summary = query_graph_summary(snap / "fact-graph.sqlite")
            self.assertEqual(summary["stats"]["static_reduction_edges"], 2)

            # Corrupt or wrong-version overlay degrades gracefully to None.
            bad_dir = root / "bad-snap"
            bad_dir.mkdir()
            self.assertIsNone(load_dependency_overlay(bad_dir))
            (bad_dir / "dependency-overlay.json").write_text("{not-json", encoding="utf-8")
            self.assertIsNone(load_dependency_overlay(bad_dir))
            (bad_dir / "dependency-overlay.json").write_text(json.dumps({"version": 99}), encoding="utf-8")
            self.assertIsNone(load_dependency_overlay(bad_dir))

    def test_extra_track_feeds_ignores_cross_desk_track_name_collisions_and_dedups_sr_inputs(self):
        gaps_doc = {
            "tracks": [
                {"id": "track-a", "title": {"zh": "A", "en": "A"}, "description": {"zh": "", "en": ""}, "feeds": []},
                {"id": "track-b", "title": {"zh": "B", "en": "B"}, "description": {"zh": "", "en": ""}, "feeds": []},
            ],
            "gaps": [
                {
                    "id": "L-goldbach-consumer",
                    "track": "track-b",
                    "module": "Conjectures.Goldbach.Consumer",
                    "file": "lean/Conjectures/Goldbach/Consumer.lean",
                    "depends_on": [],
                    "imports": [],
                },
                {
                    "id": "L-goldbach-in1",
                    "track": "track-b",
                    "module": "Conjectures.Goldbach.InOne",
                    "file": "lean/Conjectures/Goldbach/InOne.lean",
                    "depends_on": [],
                    "imports": [],
                },
                {
                    "id": "L-goldbach-br",
                    "track": "track-b",
                    "module": "Conjectures.Goldbach.Br",
                    "file": "lean/Conjectures/Goldbach/Br.lean",
                    "depends_on": [],
                    "imports": [],
                },
            ],
        }
        # Non-Goldbach task happens to share track ID "track-a" with Goldbach!
        problems_doc = {
            "twin-primes": {
                "gaps": [
                    {
                        "id": "L-twin-primes-shared-track",
                        "track": "track-a",
                        "module": "Conjectures.TwinPrimes.SharedTrack",
                        "file": "lean/Conjectures/TwinPrimes/SharedTrack.lean",
                        "depends_on": [],
                        "imports": [],
                    }
                ]
            }
        }
        lean_files = {
            "lean/Conjectures/Goldbach/Consumer.lean": "import Conjectures.TwinPrimes.SharedTrack\n",
        }
        change_sets = {
            "research/change-sets/dup.json": json.dumps({
                "version": 1,
                "request_id": "dup-sr",
                "links": [
                    {
                        "kind": "sufficient_reduction",
                        "output": "L-goldbach-consumer",
                        "inputs": ["L-goldbach-in1", "L-goldbach-in1"],
                        "bridge": "L-goldbach-br",
                    }
                ],
            }),
        }
        overlay = build_dependency_overlay_from_sources(gaps_doc, problems_doc, lean_files, change_sets)
        # Cross-desk dependency on twin-primes task with track="track-a" must NOT add track-a -> track-b feed.
        self.assertEqual(overlay["extra_track_feeds"], {})
        # Duplicate inputs in sufficient_reduction are deduplicated cleanly.
        self.assertEqual(
            overlay["static_reductions"]["L-goldbach-consumer"][0]["inputs"],
            ["L-goldbach-in1"],
        )

    def test_bundled_verified_bridge_sufficient_reduction_and_from_to_links(self):
        gaps_doc = {
            "tracks": [],
            "gaps": [
                {"id": "L-goldbach-parent", "module": "Conjectures.Goldbach.Parent", "depends_on": []},
                {"id": "L-goldbach-near", "module": "Conjectures.Goldbach.Near", "depends_on": []},
                {"id": "L-goldbach-far", "module": "Conjectures.Goldbach.Far", "depends_on": []},
            ],
        }
        problems_doc = {
            "sieve-parity": {
                "gaps": [
                    {"id": "L-sp-general", "module": "Conjectures.SieveParity.General", "depends_on": []},
                    {"id": "L-sp-crt", "module": "Conjectures.SieveParity.Crt", "depends_on": []},
                ]
            }
        }
        change_sets = {
            "research/change-sets/b11.json": json.dumps({
                "version": 1,
                "request_id": "circle-fixed-target-b11",
                "tasks": [
                    {"id": "L-goldbach-near"},
                    {"id": "L-goldbach-far"},
                    {
                        "id": "L-goldbach-b11-recovery",
                        "plain_statement": {"zh": "B11 接回证书", "en": "B11 recovery bridge"},
                    },
                ],
                "links": [
                    {
                        "kind": "sufficient_reduction",
                        "output": "L-goldbach-parent",
                        "inputs": ["L-goldbach-near", "L-goldbach-far"],
                        "bridge": "L-goldbach-b11-recovery",
                    }
                ],
            }),
            "research/change-sets/sp.json": json.dumps({
                "version": 1,
                "request_id": "sp-opening",
                "links": [
                    {"from": "L-sp-general", "to": "L-sp-crt", "kind": "input"},
                ],
            }),
        }
        ov = build_dependency_overlay_from_sources(gaps_doc, problems_doc, {}, change_sets)
        self.assertEqual(ov["stats"]["static_reduction_count"], 1)
        sr = ov["static_reductions"]["L-goldbach-parent"][0]
        self.assertTrue(sr["bridge_verified"])
        self.assertEqual(sr["bridge"], "L-goldbach-b11-recovery")
        self.assertEqual(sr["bridge_plain_statement"]["en"], "B11 recovery bridge")
        self.assertEqual(ov["extra_depends_on"]["L-goldbach-parent"], ["L-goldbach-near", "L-goldbach-far"])
        self.assertEqual(ov["extra_depends_on"]["L-sp-general"], ["L-sp-crt"])

    def test_apply_runtime_proof_imports_and_live_fact_graph(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as folder:
            proofs_dir = Path(folder)
            entry = proofs_dir / "lean/Conjectures/Goldbach/DynConsumer.lean"
            helper = proofs_dir / "lean/Conjectures/Goldbach/DynConsumer/Helper.lean"
            entry.parent.mkdir(parents=True)
            helper.parent.mkdir(parents=True)
            entry.write_text(
                "import Conjectures.Goldbach.DynConsumer.Helper\n"
                "import Conjectures.Goldbach.StaticBase\n"
                "theorem t : True := trivial\n",
                encoding="utf-8",
            )
            helper.write_text(
                "import Conjectures.TwinPrimes.TpHelper\n"
                "import Conjectures.Cuts.Task0123456789abcdef01234567\n"
                "theorem h : True := trivial\n",
                encoding="utf-8",
            )
            desks = {
                "goldbach": SimpleNamespace(gaps={
                    "L-goldbach-static-base": {
                        "id": "L-goldbach-static-base",
                        "module": "Conjectures.Goldbach.StaticBase",
                        "depends_on": [],
                        "plain_statement": {"zh": "静态基", "en": "Static base"},
                    },
                    "L-goldbach-dyn-consumer": {
                        "id": "L-goldbach-dyn-consumer",
                        "module": "Conjectures.Goldbach.DynConsumer",
                        "depends_on": [],
                        "dynamic": True,
                        "plain_statement": {"zh": "动态消费", "en": "Dyn consumer"},
                    },
                }),
                "twin-primes": SimpleNamespace(gaps={
                    "L-twin-primes-helper": {
                        "id": "L-twin-primes-helper",
                        "module": "Conjectures.TwinPrimes.TpHelper",
                        "depends_on": [],
                        "plain_statement": {"zh": "孪生辅助", "en": "TP helper"},
                    }
                }),
            }
            touched = apply_runtime_proof_imports(desks, proofs_dir)
            self.assertEqual(touched, {"goldbach": {"L-goldbach-dyn-consumer"}})
            dyn_gap = desks["goldbach"].gaps["L-goldbach-dyn-consumer"]
            self.assertEqual(
                set(dyn_gap["depends_on"]),
                {"L-goldbach-static-base", "L-twin-primes-helper"},
            )
            self.assertEqual(
                dyn_gap["cut_imports"],
                ["Conjectures.Cuts.Task0123456789abcdef01234567"],
            )

            idx = build_live_graph_index(desks, verified_imports_count=7)
            summary = query_live_graph_summary(idx)
            self.assertEqual(summary["stats"]["node_count"], 3)
            self.assertEqual(summary["stats"]["edge_count"], 2)
            self.assertEqual(summary["stats"]["verified_imports_count"], 7)
            sub = query_live_subgraph(idx, "L-goldbach-dyn-consumer", depth=1)
            self.assertIsNotNone(sub)
            self.assertEqual(
                {n["id"] for n in sub["nodes"]},
                {"L-goldbach-dyn-consumer", "L-goldbach-static-base", "L-twin-primes-helper"},
            )

    def test_parse_lean_imports_bytes_prefix_handles_truncation_safely(self):
        # Complete small buffer parses cleanly.
        self.assertEqual(
            parse_lean_imports_bytes_prefix(b"import Mathlib\nimport Conjectures.Goldbach.A\n", complete=True),
            ("Mathlib", "Conjectures.Goldbach.A"),
        )
        # Incomplete buffer where header terminated before truncation parses cleanly.
        self.assertEqual(
            parse_lean_imports_bytes_prefix(
                b"import Conjectures.Goldbach.A\ntheorem x : True := trivial\npartial_tail",
                complete=False,
            ),
            ("Conjectures.Goldbach.A",),
        )
        # Incomplete buffer sliced mid-import line must return None instead of falsely terminating.
        self.assertIsNone(
            parse_lean_imports_bytes_prefix(b"import Conjectures.Goldbach.A\nimp", complete=False)
        )
        # Incomplete buffer with no newline must return None.
        self.assertIsNone(
            parse_lean_imports_bytes_prefix(b"import Conjectures.Goldbach.A", complete=False)
        )

    def test_apply_runtime_proof_imports_uses_primed_cache_and_parallel_deterministic_order(self):
        import time
        from types import SimpleNamespace
        from unittest import mock
        import web.dep_overlay as dep_mod

        clear_runtime_proof_imports_cache()
        self.addCleanup(clear_runtime_proof_imports_cache)

        with tempfile.TemporaryDirectory() as folder:
            proofs_dir = Path(folder)
            gb_dir = proofs_dir / "lean/Conjectures/Goldbach"
            gb_dir.mkdir(parents=True)

            # Create 40 files (>= 32 parallel threshold), including a mutual import pair A <-> B
            # to verify deterministic sorted-path cycle resolution.
            (gb_dir / "CycA.lean").write_text(
                "import Conjectures.Goldbach.CycB\ntheorem a : True := trivial\n", encoding="utf-8"
            )
            (gb_dir / "CycB.lean").write_text(
                "import Conjectures.Goldbach.CycA\ntheorem b : True := trivial\n", encoding="utf-8"
            )
            for i in range(38):
                (gb_dir / f"Mod{i:02d}.lean").write_text(
                    "import Conjectures.Goldbach.CycA\ntheorem m : True := trivial\n", encoding="utf-8"
                )

            def make_desks():
                gaps = {
                    "L-cyc-a": {"id": "L-cyc-a", "module": "Conjectures.Goldbach.CycA", "depends_on": []},
                    "L-cyc-b": {"id": "L-cyc-b", "module": "Conjectures.Goldbach.CycB", "depends_on": []},
                }
                for i in range(38):
                    gaps[f"L-mod-{i:02d}"] = {
                        "id": f"L-mod-{i:02d}",
                        "module": f"Conjectures.Goldbach.Mod{i:02d}",
                        "depends_on": [],
                    }
                return {"goldbach": SimpleNamespace(gaps=gaps)}

            # Cold parallel scan: sorted rel order means CycA is processed before CycB,
            # so CycA -> CycB is accepted and CycB -> CycA is rejected as a cycle.
            desks1 = make_desks()
            touched1 = apply_runtime_proof_imports(desks1, proofs_dir)
            self.assertEqual(len(touched1["goldbach"]), 39)
            self.assertEqual(desks1["goldbach"].gaps["L-cyc-a"]["depends_on"], ["L-cyc-b"])
            self.assertEqual(desks1["goldbach"].gaps["L-cyc-b"]["depends_on"], [])
            self.assertEqual(desks1["goldbach"].gaps["L-mod-37"]["depends_on"], ["L-cyc-a"])

            # Prime non-racy batch cache and confirm zero disk reads on subsequent full scan.
            future_ns = time.time_ns() + 10_000_000_000
            entries = []
            for p in sorted(gb_dir.glob("*.lean")):
                rel = f"lean/Conjectures/Goldbach/{p.name}"
                entries.append((rel, p.stat(), parse_lean_imports(p.read_text(encoding="utf-8"))))
            self.assertEqual(cache_runtime_proof_imports_batch(proofs_dir, entries, now_ns=future_ns), 40)

            desks2 = make_desks()
            with mock.patch.object(dep_mod, "parse_lean_imports_file", side_effect=AssertionError("unexpected read")):
                touched2 = apply_runtime_proof_imports(desks2, proofs_dir)
            self.assertEqual(touched2, touched1)
            self.assertEqual(desks2["goldbach"].gaps["L-cyc-a"]["depends_on"], ["L-cyc-b"])
            self.assertEqual(desks2["goldbach"].gaps["L-cyc-b"]["depends_on"], [])

            # Mutating one file invalidates only that file's stat identity and re-reads only it.
            (gb_dir / "Mod00.lean").write_text(
                "import Conjectures.Goldbach.CycB\ntheorem m0 : True := trivial\n", encoding="utf-8"
            )
            re_read = []
            orig_parse = dep_mod.parse_lean_imports_file

            def _track(path):
                re_read.append(Path(path).name)
                return orig_parse(path)

            desks3 = make_desks()
            with mock.patch.object(dep_mod, "parse_lean_imports_file", side_effect=_track):
                apply_runtime_proof_imports(desks3, proofs_dir)
            self.assertEqual(re_read, ["Mod00.lean"])
            self.assertEqual(desks3["goldbach"].gaps["L-mod-00"]["depends_on"], ["L-cyc-b"])

            clear_runtime_proof_imports_cache()


if __name__ == "__main__":
    unittest.main()
