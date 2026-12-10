import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"ops"))
from content import activate, compare, fetch_verified_index, resolve, source, sync


class IndexSync(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "git"
        self.root = Path(folder.name) / "data"
        subprocess.run(["git", "init", "-qb", "main", self.db], check=True)
        (self.db / "research").mkdir()
        (self.db / "research/gaps.json").write_text('{"gaps":[{"id":"L-index-test"}]}')
        (self.db / "research/problems.json").write_text("{}")
        (self.db / "research/ROADMAP.md").write_text("Roadmap")
        self.proof = self.db / "lean/Conjectures/Example.lean"
        self.proof.parent.mkdir(parents=True)
        self.proof.write_text("theorem example : True := trivial\n")
        self.module = "Conjectures.Example"
        self.digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        self.extra = {}
        for n in range(7):
            name = f"Added{n}"
            proof = self.proof.with_name(f"{name}.lean")
            proof.write_text(f"theorem added{n} : True := trivial\n")
            self.extra[f"Conjectures.{name}"] = hashlib.sha256(proof.read_bytes()).hexdigest()
        self.commit()
        self.index = {}
        self.raw_index = None
        self.etag = None
        self.status = 200
        self.requests = []
        case = self

        class Upstream(BaseHTTPRequestHandler):
            def do_GET(self):
                validator = self.headers.get("If-None-Match")
                case.requests.append((self.path, validator))
                status = case.status
                if status == 200 and case.etag and validator == case.etag:
                    status = 304
                self.send_response(status)
                if case.etag:
                    self.send_header("ETag", case.etag)
                if status == 302:
                    self.send_header("Location", case.url + "?redirected")
                self.end_headers()
                if status == 200:
                    self.wfile.write(case.raw_index if case.raw_index is not None else json.dumps(case.index).encode())

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/verified-imports.json"

    def commit(self):
        subprocess.run(["git", "-C", self.db, "add", "."], check=True)
        subprocess.run(["git", "-C", self.db, "-c", "user.name=test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "fixture"], check=True)

    def run_sync(self, url=None):
        sync(self.root, str(self.db), "main", url or self.url, 4)
        return (self.root / "current").resolve(strict=True)

    def test_same_sha_revalidates_but_only_changed_mapping_replaces_snapshot(self):
        original = {self.module: self.digest}
        self.index = original.copy()
        self.etag = '"one"'
        first = self.run_sync()
        self.assertEqual(self.run_sync(), first)
        self.assertEqual(self.requests[-1][1], '"one"')
        self.etag = '"two"'
        module, digest = next(iter(self.extra.items()))
        self.index[module] = "0" * 64
        self.assertEqual(self.run_sync(), first)
        self.etag = '"three"'
        self.index[module] = digest
        second = self.run_sync()
        history = (second / "history.json").read_bytes()
        self.assertNotEqual(first, second)
        for name in ("revision", "history.json", "openings.json", "dependency-overlay.json"):
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes())
        self.assertEqual(json.loads((first / "verified-imports.json").read_bytes()), original)
        self.assertEqual(json.loads((second / "verified-imports.json").read_bytes()), self.index)
        for generation, count in ((first, "1"), (second, "2")):
            with closing(sqlite3.connect(generation / "fact-graph.sqlite")) as graph:
                self.assertEqual(graph.execute("SELECT value FROM meta WHERE key='verified_imports_count'")
                                 .fetchone(), (count,))
        self.etag = None
        for module, digest in self.extra.items():
            self.index[module] = digest
            latest = self.run_sync()
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)
        self.assertEqual((latest / "history.json").read_bytes(), history)

    def test_failed_upstream_reuses_same_source_even_without_etag_and_rechecks_tree(self):
        self.index = {self.module: self.digest}
        first = self.run_sync()
        self.status = 503
        self.assertEqual(self.run_sync(), first)
        self.proof.write_text("theorem example : True := by trivial\n")
        self.commit()
        second = self.run_sync()
        self.assertNotEqual((first / "revision").read_text(), (second / "revision").read_text())
        self.assertFalse((second / "verified-imports.json").exists())
        self.status = 200
        self.index = {self.module: hashlib.sha256(self.proof.read_bytes()).hexdigest()}
        self.assertEqual(json.loads((self.run_sync() / "verified-imports.json").read_bytes()), self.index)

    def test_overdeep_upstream_json_preserves_snapshot_and_cache(self):
        self.index = {self.module: self.digest}
        self.etag = '"trusted"'
        first = self.run_sync()
        cache = self.root / "verified-index-upstream.json"
        trusted = cache.read_bytes()
        self.etag = '"bad"'
        depth = sys.getrecursionlimit() + 1
        self.raw_index = b'{"nested":' + b'[' * depth + b'0' + b']' * depth + b'}'
        loads = json.loads

        def decode(raw, *args, **kwargs):
            if raw == self.raw_index:
                # Python versions differ in how the decoder reports excessive nesting.
                raise RecursionError("JSON nesting exceeds the recursion limit")
            return loads(raw, *args, **kwargs)

        with patch("content.json.loads", side_effect=decode):
            self.assertEqual(self.run_sync(), first)
        self.assertEqual(json.loads((first / "verified-imports.json").read_bytes()), self.index)
        self.assertEqual(cache.read_bytes(), trusted)

    def test_healthy_candidate_repairs_corrupt_same_sha_index(self):
        self.index = {self.module: self.digest}
        first = self.run_sync()
        (first / "verified-imports.json").write_bytes(b'{')
        latest = self.run_sync()
        self.assertNotEqual(latest, first)
        self.assertEqual((latest / "revision").read_bytes(), (first / "revision").read_bytes())
        self.assertEqual(json.loads((latest / "verified-imports.json").read_bytes()), self.index)

    def test_failure_without_same_source_evidence_still_publishes_catalogue(self):
        self.status = 503
        first = self.run_sync()
        self.assertTrue((first / "gaps.json").is_file())
        self.assertFalse((first / "verified-imports.json").exists())
        self.status = 200
        self.index = {self.module: self.digest}
        self.run_sync()
        self.status = 503
        latest = self.run_sync(self.url + "?different-source")
        self.assertEqual(json.loads((latest / "verified-imports.json").read_bytes()), self.index)

    def test_upgrade_outage_keeps_published_evidence_before_contacting_upstream(self):
        self.index = {self.module: self.digest}
        original = self.run_sync()
        (self.root / "verified-index-upstream.json").unlink()
        legacy_cache = self.root / "verified-index-http.json"
        legacy_cache.write_text(json.dumps({"url": self.url, "index": self.extra}))
        observed = []

        def unavailable(*args, **kwargs):
            observed.append(json.loads((self.root / "current/verified-imports.json").read_bytes()))
            raise OSError("upstream offline")

        with patch("content.fetch_verified_index", side_effect=unavailable):
            self.assertEqual(self.run_sync(), original)
            (self.db / "research/ROADMAP.md").write_text("New roadmap")
            self.commit()
            latest = self.run_sync()
        self.assertNotEqual(latest, original)
        self.assertEqual(observed, [self.index, self.index])
        self.assertEqual(json.loads((latest / "verified-imports.json").read_bytes()), self.index)

    def test_regressive_candidate_cannot_replace_cache_or_snapshot(self):
        original = {self.module: self.digest}
        self.index = original
        self.etag = '"trusted"'
        first = self.run_sync()
        cache = self.root / "verified-index-upstream.json"
        trusted = cache.read_bytes()
        self.etag = '"reject"'
        self.index = dict(self.extra)
        self.assertEqual(self.run_sync(), first)
        self.assertEqual(cache.read_bytes(), trusted)
        self.index[self.module] = "0" * 64
        (self.db / "research/ROADMAP.md").write_text("New roadmap")
        self.commit()
        latest = self.run_sync()
        self.assertNotEqual(latest, first)
        self.assertEqual(json.loads((latest / "verified-imports.json").read_bytes()), original)
        self.assertEqual(cache.read_bytes(), trusted)
        self.assertEqual(self.requests[-1][1], '"trusted"')
        self.proof.write_text("theorem example : True := by trivial\n")
        self.commit()
        latest = self.run_sync()
        self.assertEqual(json.loads((latest / "verified-imports.json").read_bytes()), self.extra)
        self.assertEqual(json.loads(cache.read_bytes())["etag"], '"reject"')

    def test_legacy_url_uses_direct_upstream_and_refuses_redirects(self):
        with patch("content.urllib.request.OpenerDirector.open", side_effect=OSError) as opened:
            with self.assertRaises(OSError):
                fetch_verified_index(self.root, "https://www.goldbach.tech/verified-imports.json")
            self.assertEqual(opened.call_args.args[0].full_url,
                             "https://jenkins-hook.goldbach.tech/verified-imports.json")
        self.status = 302
        snapshot = self.run_sync()
        self.assertEqual(self.requests, [("/verified-imports.json", None)])
        self.assertFalse((snapshot / "verified-imports.json").exists())

    def test_failed_atomic_switch_preserves_old_generation(self):
        first = self.run_sync()
        self.index = {self.module: self.digest}
        replace = os.replace

        def fail_current(source, target):
            if target == self.root / "current":
                raise OSError("switch failed")
            return replace(source, target)

        with patch("content.os.replace", side_effect=fail_current):
            with self.assertRaisesRegex(OSError, "switch failed"):
                self.run_sync()
        self.assertEqual((self.root / "current").resolve(), first)
        self.assertEqual(json.loads((first / "verified-imports.json").read_bytes()), {})
        self.assertNotEqual(self.run_sync(), first)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 2)


class Versions(unittest.TestCase):
    def test_history_diff_and_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); db=root/"git"
            subprocess.run(["git","init","-q",db],check=True)
            def git(*args):
                return subprocess.check_output(["git","-C",db,"-c","user.name=test","-c","user.email=test@example.org",*args],text=True).strip()
            (db/"research").mkdir(); (db/"lean").mkdir()
            for n in ("gaps.json","problems.json"): (db/"research"/n).write_text("{}")
            (db/"research/ROADMAP.md").write_text("Roadmap")
            commits=[]
            for i in range(6):
                (db/"lean/Proof.lean").write_text(f"-- revision {i}\n")
                git("add",".");git("commit","-qm",str(i));c=git("rev-parse","HEAD");commits.append(c)
                git("update-ref","refs/remotes/origin/dev",c);activate(root,db,c,{},4)
            self.assertEqual(len(list((root/"snapshots").iterdir())),4)
            self.assertEqual((root/"current/revision").read_text(),commits[-1])
            self.assertEqual(source(db,commits[0],"lean/Proof.lean"),b"-- revision 0\n")
            self.assertEqual(compare(db,commits[0],"dev")["added"],1)
            self.assertIn("+-- revision 5",compare(db,commits[0],"dev","lean/Proof.lean")["patch"])
            with self.assertRaises(ValueError):source(db,"dev","../secrets")
            with self.assertRaises(ValueError):resolve(db,"HEAD~5")

    def test_catalogue_prevalidation_blocks_corrupt_updates_and_preserves_current(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "git"
            subprocess.run(["git", "init", "-q", db], check=True)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", db, "-c", "user.name=test", "-c", "user.email=test@example.org", *args],
                    text=True,
                ).strip()

            (db / "research").mkdir()
            (db / "lean").mkdir()
            (db / "research/ROADMAP.md").write_text("Roadmap")
            (db / "research/gaps.json").write_text(json.dumps({
                "gaps": [{"id": "L-goldbach-001", "depends_on": []}]
            }))
            (db / "research/problems.json").write_text(json.dumps({
                "erdos": {"gaps": [{"id": "L-erdos-p1", "depends_on": ["L-erdos-p0"]}]}
            }))
            git("add", ".")
            git("commit", "-qm", "good")
            good = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", good)
            activate(root, db, good, {}, 4)
            self.assertEqual((root / "current/revision").read_text(), good)
            self.assertEqual(len((root / "current/proof-base-revision").read_text().strip()), 16)

            # Duplicate gap ID must be rejected without touching current snapshot.
            (db / "research/gaps.json").write_text(json.dumps({
                "gaps": [{"id": "L-goldbach-001"}, {"id": "L-goldbach-001"}]
            }))
            git("add", ".")
            git("commit", "-qm", "dup")
            bad_dup = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", bad_dup)
            with self.assertRaisesRegex(ValueError, "duplicate task id"):
                activate(root, db, bad_dup, {}, 4)
            self.assertEqual((root / "current/revision").read_text(), good)

            # Invalid depends_on type must also be rejected while preserving previous snapshot.
            (db / "research/gaps.json").write_text(json.dumps({
                "gaps": [{"id": "L-goldbach-001", "depends_on": "not-a-list"}]
            }))
            git("add", ".")
            git("commit", "-qm", "bad-deps")
            bad_deps = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", bad_deps)
            with self.assertRaisesRegex(ValueError, "invalid depends_on"):
                activate(root, db, bad_deps, {}, 4)
            self.assertEqual((root / "current/revision").read_text(), good)
