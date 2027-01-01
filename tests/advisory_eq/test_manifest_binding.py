"""Statement-binding and provenance tests for advisory manifest loading.

The manifest loader enforces these invariants:

- a task id names exactly one statement text document-wide (cross-parent and
  cross-role clashes were silently last-write-wins into run_check's by_id map);
- optional statement_sha256 on parent/candidate/ancestor entries is verified
  against the exact original UTF-8 bytes (baseline ignored the field);
- optional top-level snapshot_sha256 is format-checked and reported as
  UNVERIFIED in provenance -- the tool never fetches upstream data and never
  opens any path the manifest names;
- unknown probe keys are refused (they used to ride through into report rows
  via probe_config), explicit pairs must reference ids local to their parent,
  and duplicate JSON keys are refused instead of silently last-write-wins;
- the raw manifest bytes are read exactly once and their sha256 is recorded.

Red-green by construction: each failure mode above was demonstrated on the
baseline commit before the fix landed (the new-API tests raise AttributeError
there; the validator tests see their assertRaises fail). Stdlib only: no Lean,
no network, no fixture edits.

Run from the repository root:
  python -m unittest tests.advisory_eq.test_manifest_binding
"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.advisory_eq import manifest as manifest_mod

SCHEMA = manifest_mod.MANIFEST_SCHEMA


def sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parent(pid="L-p", statement=None, candidates=None, **extra):
    group = {"parent_task_id": pid,
             "candidates": candidates if candidates is not None else
             [{"task_id": f"{pid}-c1", "statement": "True"}]}
    if statement is not None:
        group["statement"] = statement
    group.update(extra)
    return group


def doc_of(*parents, **top):
    return {"schema": SCHEMA, "parents": list(parents), **top}


class IdBindingTests(unittest.TestCase):
    """Same id must mean the same text everywhere (the by_id overwrite bug)."""

    def test_cross_parent_same_id_different_text_rejected(self):
        doc = doc_of(parent("L-p", candidates=[{"task_id": "shared", "statement": "True"}]),
                     parent("L-q", candidates=[{"task_id": "shared", "statement": "False"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_cross_parent_same_id_same_text_allowed(self):
        doc = doc_of(parent("L-p", candidates=[{"task_id": "shared", "statement": "T"}]),
                     parent("L-q", candidates=[{"task_id": "shared", "statement": "T"}]))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_role_clash_parent_statement_vs_candidate_rejected(self):
        # "L-p" carries the parent statement and also names a candidate with a
        # different text: iter_statements yields both, by_id keeps only one.
        doc = doc_of(parent("L-p", statement="P",
                            candidates=[{"task_id": "L-p", "statement": "C"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_role_clash_ancestor_vs_candidate_rejected(self):
        doc = doc_of(parent("L-p",
                            ancestors=[{"task_id": "L-a", "statement": "A"}],
                            candidates=[{"task_id": "L-a", "statement": "B"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_role_clash_same_text_allowed(self):
        doc = doc_of(parent("L-p", statement="S",
                            ancestors=[{"task_id": "L-a", "statement": "S"}],
                            candidates=[{"task_id": "L-a", "statement": "S"},
                                        {"task_id": "L-p", "statement": "S"}]))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_within_parent_same_text_repeat_allowed(self):
        # Context grouping belongs to the hint layer; the loader
        # only refuses contradictory bindings.
        doc = doc_of(parent("L-p", candidates=[
            {"task_id": "L-c1", "statement": "T"},
            {"task_id": "L-c1", "statement": "T"}]))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_within_parent_different_text_rejected(self):
        # Baseline behaviour kept: the schema @1 duplicate-task_id case.
        doc = doc_of(parent("L-p", candidates=[
            {"task_id": "L-c1", "statement": "True"},
            {"task_id": "L-c1", "statement": "False"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)


class DuplicateParentIdTests(unittest.TestCase):
    """A parent_task_id names one parent group: the same id twice is refused."""

    def test_duplicate_parent_task_id_rejected(self):
        doc = doc_of(parent("L-p", candidates=[{"task_id": "L-p-c1", "statement": "True"}]),
                     parent("L-p", candidates=[{"task_id": "L-p-c2", "statement": "False"}]))
        with self.assertRaises(manifest_mod.ManifestError) as caught:
            manifest_mod.parse_manifest(doc)
        self.assertIn("duplicate parent", str(caught.exception))


class StatementSha256Tests(unittest.TestCase):
    """Supplied statement hashes are verified, never ignored."""

    def test_matching_candidate_hash_accepted(self):
        stmt = "∀ n : ℕ, n + 0 = n"
        doc = doc_of(parent("L-p", candidates=[
            {"task_id": "L-c1", "statement": stmt, "statement_sha256": sha256_hex(stmt)}]))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_mismatching_candidate_hash_rejected(self):
        doc = doc_of(parent("L-p", candidates=[
            {"task_id": "L-c1", "statement": "True",
             "statement_sha256": sha256_hex("False")}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_hash_binds_original_utf8_bytes_not_normalized_text(self):
        raw = "∃ x : ℕ, x=0"
        near = "∃ x : ℕ, x=0 "  # trailing space: same meaning, different bytes
        doc = doc_of(parent("L-p", candidates=[
            {"task_id": "L-c1", "statement": raw, "statement_sha256": sha256_hex(near)}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_parent_and_ancestor_hashes_verified(self):
        bad_anc = doc_of(parent("L-p", statement="P",
                                ancestors=[{"task_id": "L-a", "statement": "A",
                                            "statement_sha256": sha256_hex("X")}],
                                candidates=[{"task_id": "L-c1", "statement": "C"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(bad_anc)
        bad_parent = doc_of(parent("L-p", statement="P",
                                   statement_sha256=sha256_hex("Q"),
                                   candidates=[{"task_id": "L-c1", "statement": "C"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(bad_parent)

    def test_parent_hash_without_statement_rejected(self):
        doc = doc_of(parent("L-p", statement_sha256=sha256_hex("P"),
                            candidates=[{"task_id": "L-c1", "statement": "C"}]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_explicit_null_hash_counts_as_absent(self):
        # "statement_sha256": null is "no digest" everywhere (same convention
        # as the optional state/reason labels), including a parent with no
        # statement -- it must not trip the orphan-digest rule.
        doc = doc_of(parent("L-p", statement_sha256=None,
                            candidates=[{"task_id": "L-c1", "statement": "C",
                                         "statement_sha256": None}]))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_hash_format_enforced(self):
        for bad in ("deadbeef", "A" * 64, "z" * 64, 123, sha256_hex("True").upper()):
            doc = doc_of(parent("L-p", candidates=[
                {"task_id": "L-c1", "statement": "True", "statement_sha256": bad}]))
            with self.assertRaises(manifest_mod.ManifestError, msg=repr(bad)[:40]):
                manifest_mod.parse_manifest(doc)


class SnapshotSha256Tests(unittest.TestCase):
    """A supplied snapshot digest is format-checked and stays unverified."""

    def test_bad_format_rejected(self):
        doc = doc_of(parent(), snapshot_sha256="nope")
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_valid_snapshot_marked_unverified(self):
        digest = sha256_hex("upstream-desk-dump")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps(doc_of(parent(), snapshot_sha256=digest)),
                            encoding="utf-8")
            _doc, prov = manifest_mod.load_manifest_with_provenance(path)
        self.assertEqual(prov["snapshot_sha256"], digest)
        self.assertEqual(prov["snapshot_verification"], "unverified")
        note = prov.get("snapshot_note", "").lower()
        self.assertIn("never", note)  # must not claim the snapshot was fetched
        self.assertNotIn("verified against", note)

    def test_absent_snapshot_recorded_as_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(json.dumps(doc_of(parent())), encoding="utf-8")
            _doc, prov = manifest_mod.load_manifest_with_provenance(path)
        self.assertIsNone(prov["snapshot_sha256"])
        self.assertEqual(prov["snapshot_verification"], "absent")


class GroupingValidationTests(unittest.TestCase):
    """Unknown probe keys and non-local explicit pairs are load-time errors."""

    def test_unknown_probe_key_rejected(self):
        doc = doc_of(parent("L-p", probe={"timeout_seconds": 30, "evil": "free text"}))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_known_probe_keys_accepted(self):
        doc = doc_of(parent("L-p", probe={"timeout_seconds": 30, "max_heartbeats": 1000,
                                          "max_rec_depth": 64}))
        manifest_mod.parse_manifest(doc)  # must not raise

    def test_explicit_pair_ghost_id_rejected(self):
        doc = doc_of(parent("L-p", explicit_pairs=[["L-p-c1", "ghost"]]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_explicit_pair_cross_parent_reference_rejected(self):
        doc = doc_of(parent("L-p", explicit_pairs=[["L-p-c1", "L-q-c1"]]),
                     parent("L-q"))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_explicit_pair_parent_without_statement_rejected(self):
        # collect_lean_pairs has no statement text to resolve a bare
        # parent_task_id with; the loader used to accept the dangling pair.
        doc = doc_of(parent("L-p", explicit_pairs=[["L-p", "L-p-c1"]]))
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.parse_manifest(doc)

    def test_local_explicit_pairs_accepted(self):
        doc = doc_of(parent("L-p", statement="P",
                            ancestors=[{"task_id": "L-a", "statement": "A"}],
                            explicit_pairs=[["L-p", "L-a"],
                                            {"pair": ["L-a", "L-p-c1"],
                                             "iff_proof": "rfl"}]))
        manifest_mod.parse_manifest(doc)  # must not raise


class DuplicateJsonKeyTests(unittest.TestCase):
    """Duplicate keys in one JSON object are refused, never last-write-wins."""

    def _load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text(text, encoding="utf-8")
            return manifest_mod.load_manifest(path)

    def test_top_level_duplicate_rejected(self):
        text = ('{"schema": "%s", "schema": "%s", "parents": [%s]}'
                % (SCHEMA, SCHEMA, json.dumps(parent())))
        with self.assertRaises(manifest_mod.ManifestError):
            self._load(text)

    def test_nested_duplicate_rejected(self):
        inner = ('{"parent_task_id": "L-p", "candidates": '
                 '[{"task_id": "L-c1", "statement": "T", "statement": "F"}]}')
        text = '{"schema": "%s", "parents": [%s]}' % (SCHEMA, inner)
        with self.assertRaises(manifest_mod.ManifestError):
            self._load(text)


class ProvenanceTests(unittest.TestCase):
    """load_*_with_provenance accounts for exactly what was on disk."""

    def write(self, tmp, doc):
        path = Path(tmp) / "m.json"
        path.write_bytes(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        return path

    def test_manifest_sha256_matches_file_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, doc_of(parent()))
            raw = path.read_bytes()
            _doc, prov = manifest_mod.load_manifest_with_provenance(path)
        self.assertEqual(prov["manifest_sha256"], hashlib.sha256(raw).hexdigest())

    def test_statement_hash_coverage_counts(self):
        stmt = "True"
        doc = doc_of(parent("L-p", statement="P", statement_sha256=sha256_hex("P"),
                            ancestors=[{"task_id": "L-a", "statement": "A"}],
                            candidates=[{"task_id": "L-c1", "statement": stmt,
                                         "statement_sha256": sha256_hex(stmt)},
                                        {"task_id": "L-c2", "statement": "C2"}]))
        # statements: parent + ancestor + 2 candidates = 4; hashed = 2
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, doc)
            _doc, prov = manifest_mod.load_manifest_with_provenance(path)
        self.assertEqual(prov["statements"], 4)
        self.assertEqual(prov["statement_sha256_verified"], 2)
        self.assertEqual(prov["statement_sha256_missing"], 2)

    def test_old_api_returns_same_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, doc_of(parent("L-p", statement="P")))
            old_doc = manifest_mod.load_manifest(path)
            new_doc, _prov = manifest_mod.load_manifest_with_provenance(path)
        self.assertEqual(old_doc, new_doc)

    def test_invalid_utf8_is_manifest_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_bytes(b'{"schema": "' + SCHEMA.encode("ascii")
                             + b'", "parents": []}\xff\xfe')
            with self.assertRaises(manifest_mod.ManifestError):
                manifest_mod.load_manifest(path)

    def test_invalid_json_is_still_manifest_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            path.write_text('{"schema": broken', encoding="utf-8")
            with self.assertRaises(manifest_mod.ManifestError):
                manifest_mod.load_manifest(path)

    def test_manifest_named_paths_are_never_opened(self):
        # The manifest carries snapshot/probe-looking path strings; loading it
        # must open exactly one file: the manifest itself.
        doc = doc_of(parent("L-p", statement="P",
                            probe={"timeout_seconds": 5},
                            explicit_pairs=[["L-p", "L-p-c1"]]),
                     snapshot_sha256=sha256_hex("snap"))
        doc["parents"][0]["imports"] = ["Mathlib.Topology.Whatever"]
        opened = []
        real_open = open
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, doc)

            def spy(file, *args, **kwargs):
                opened.append(str(file))
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", spy):
                manifest_mod.load_manifest_with_provenance(path)
        self.assertEqual(set(opened), {str(path)})
        self.assertEqual(len(opened), 1)  # raw bytes enter exactly once


class FixtureProvenanceTests(unittest.TestCase):
    """The built-in fixture matrix keeps loading through both APIs."""

    def test_fixture_loads_via_both_apis(self):
        doc, fixture_doc = manifest_mod.load_fixture_manifest()
        wdoc, wfixture, prov = manifest_mod.load_fixture_manifest_with_provenance()
        self.assertEqual(doc, wdoc)
        self.assertEqual(fixture_doc["schema"], SCHEMA)
        self.assertEqual(wfixture, wdoc)  # original API returned the same object twice
        self.assertEqual(len(doc["parents"]), 26)
        self.assertEqual(prov["statements"], 55)
        self.assertEqual(prov["statement_sha256_verified"], 0)
        self.assertEqual(prov["snapshot_verification"], "absent")
        fixture_path = Path(manifest_mod.__file__).parent / "fixtures" / "fixtures.json"
        self.assertEqual(prov["manifest_sha256"],
                         hashlib.sha256(fixture_path.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
