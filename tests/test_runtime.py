import base64
import gzip
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RuntimeVerifiedImports(unittest.TestCase):
    def test_verified_imports_gzip_etag_and_304(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            data_root = base / "data"
            snap = data_root / "snapshots" / ("a" * 40)
            snap.mkdir(parents=True)
            (data_root / "current").symlink_to(snap)
            (snap / "revision").write_text("a" * 40, encoding="ascii")
            (snap / "openings.json").write_text("{}", encoding="ascii")
            (snap / "gaps.json").write_text(json.dumps({
                "gaps": [
                    {"id": "L-goldbach-a", "statement": "theorem a : True", "depends_on": ["L-goldbach-b"], "plain_statement": {"zh": "A", "en": "A"}},
                    {"id": "L-goldbach-b", "statement": "theorem b : True", "depends_on": [], "plain_statement": {"zh": "B", "en": "B"}},
                ]
            }), encoding="utf-8")
            (snap / "problems.json").write_text("{}", encoding="utf-8")
            payload = json.dumps({"modules": {f"M{i}": "0" * 64 for i in range(64)}}).encode("utf-8")
            (snap / "verified-imports.json").write_bytes(payload)

            state = base / "state"
            release = base / "release"
            creds = base / "creds"
            for d in (state, release, creds):
                d.mkdir()
            (creds / "webhook").write_bytes(b"test-webhook-secret")
            (creds / "staging-basic").write_bytes(b"staging:secret")

            env = dict(
                os.environ,
                DATA_ROOT=str(data_root),
                RELEASE_ROOT=str(release),
                STATE_DIRECTORY=str(state),
                CREDENTIALS_DIRECTORY=str(creds),
                WEB_ENV="staging",
                PUBLIC_ORIGIN="https://staging.goldbach.tech",
                SITE_SHA="b" * 40,
            )
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "ops/runtime.py")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                if not line:
                    raise AssertionError(f"runtime failed to start: {proc.stderr.read()}")
                port = int(line)
                auth = "Basic " + base64.b64encode(b"staging:secret").decode("ascii")

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth, "Accept-Encoding": "gzip"})
                    resp = conn.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
                    self.assertEqual(resp.getheader("Cache-Control"), "public, max-age=60")
                    self.assertEqual(resp.getheader("Vary"), "Accept-Encoding")
                    etag = resp.getheader("ETag")
                    self.assertEqual(etag, '"' + hashlib.sha256(body).hexdigest() + '"')
                    self.assertEqual(gzip.decompress(body), payload)

                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth, "Accept-Encoding": "gzip", "If-None-Match": etag})
                    resp304 = conn.getresponse()
                    self.assertEqual(resp304.status, 304)
                    self.assertEqual(resp304.read(), b"")
                    self.assertEqual(resp304.getheader("ETag"), etag)

                    conn.request("GET", "/verified-imports.json", headers={"Authorization": auth})
                    resp_plain = conn.getresponse()
                    plain = resp_plain.read()
                    self.assertEqual(resp_plain.status, 200)
                    self.assertIsNone(resp_plain.getheader("Content-Encoding"))
                    self.assertEqual(resp_plain.getheader("Cache-Control"), "public, max-age=60")
                    self.assertEqual(plain, payload)

                    conn.request("GET", "/theme.js", headers={"Authorization": auth, "Accept-Encoding": "gzip"})
                    resp_theme = conn.getresponse()
                    theme_body = resp_theme.read()
                    self.assertEqual(resp_theme.status, 200)
                    self.assertEqual(resp_theme.getheader("Content-Encoding"), "gzip")
                    self.assertIn(b"goldbach-theme", gzip.decompress(theme_body))

                    conn.request("GET", "/api/track", headers={"Authorization": auth})
                    resp_track = conn.getresponse()
                    self.assertEqual(resp_track.status, 200)
                    self.assertEqual(resp_track.getheader("Cache-Control"), "no-store")
                    self.assertEqual(json.loads(resp_track.read())["clicks"]["zhihu-question"], 0)

                    conn.request(
                        "POST",
                        "/api/track",
                        body=json.dumps({"key": "zhihu-question"}).encode(),
                        headers={"Authorization": auth, "Content-Type": "application/json"},
                    )
                    resp_post = conn.getresponse()
                    self.assertEqual(resp_post.status, 200)
                    self.assertEqual(json.loads(resp_post.read()), {"ok": True})

                    conn.request("GET", "/api/track", headers={"Authorization": auth})
                    resp_track2 = conn.getresponse()
                    self.assertEqual(json.loads(resp_track2.read())["clicks"]["zhihu-question"], 1)

                    # Verify X-Goldbach-Staging-Auth allows Bearer business token without header collision.
                    conn.request(
                        "POST",
                        "/api/desk/submit-direct",
                        body=json.dumps({"gap": "L-goldbach-a"}).encode(),
                        headers={
                            "X-Goldbach-Staging-Auth": auth,
                            "Authorization": "Bearer " + ("x" * 32),
                            "Content-Type": "application/json",
                        },
                    )
                    resp_direct = conn.getresponse()
                    direct_payload = json.loads(resp_direct.read())
                    # Reaches desk auth layer (contributor_auth_required) rather than staging Basic 401 or invalid_submission.
                    self.assertEqual(resp_direct.status, 401)
                    self.assertEqual(direct_payload.get("error"), "contributor_auth_required")

                    conn.request(
                        "POST",
                        "/api/track",
                        body=json.dumps({"key": "unknown"}).encode(),
                        headers={"Authorization": auth, "Content-Type": "application/json"},
                    )
                    resp_bad = conn.getresponse()
                    resp_bad.read()
                    self.assertEqual(resp_bad.status, 400)

                    # Verify 3-tuple /health, /release-status, and /api/metrics.
                    conn.request("GET", "/health", headers={"Authorization": auth})
                    resp_health = conn.getresponse()
                    health = json.loads(resp_health.read())
                    self.assertEqual(resp_health.status, 200)
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["environment"], "staging")
                    self.assertEqual(health["site_revision"], "b" * 40)
                    self.assertEqual(health["catalogue_revision"], "a" * 40)
                    self.assertEqual(health["proof_base_revision"], hashlib.sha256(payload).hexdigest()[:16])

                    conn.request("GET", "/api/metrics", headers={"Authorization": auth})
                    resp_metrics = conn.getresponse()
                    metrics = json.loads(resp_metrics.read())
                    self.assertEqual(resp_metrics.status, 200)
                    self.assertGreaterEqual(metrics["requests"]["total"], 6)
                    self.assertGreaterEqual(metrics["errors"]["client"], 1)

                    conn.request("GET", "/release-status", headers={"Authorization": auth})
                    resp_rel = conn.getresponse()
                    rel = json.loads(resp_rel.read())
                    self.assertEqual(resp_rel.status, 200)
                    self.assertEqual(rel["proof_base_revision"], hashlib.sha256(payload).hexdigest()[:16])
                    self.assertEqual(rel["catalogue_revision"], "a" * 40)

                    # Verify structured hourly JSONL access log is emitted under STATE_DIRECTORY/logs.
                    log_file = state / "logs" / "access.jsonl"
                    self.assertTrue(log_file.is_file())
                    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                    self.assertGreaterEqual(len(records), 6)
                    paths = {r["path"] for r in records}
                    self.assertIn("/health", paths)
                    self.assertIn("/verified-imports.json", paths)
                    sample = next(r for r in records if r["path"] == "/health")
                    self.assertEqual(sample["status"], 200)
                    self.assertEqual(sample["env"], "staging")
                    self.assertEqual(sample["site_revision"], "b" * 40)
                    self.assertEqual(sample["desk"], "goldbach")
                    self.assertIn(sample["client_kind"], {"browser", "cli", "ci", "ops_agent", "bot", "other"})
                    self.assertIsInstance(sample["latency_ms"], (int, float))
                    self.assertIsInstance(sample["bytes"], int)
                    self.assertGreater(sample["bytes"], 0)
                    self.assertTrue(sample["request_id"])
                    self.assertTrue(resp_health.getheader("X-Request-Id"))

                    # Verify legacy download endpoint returns deprecation shim pointing to official CLI repo.
                    conn.request("GET", "/downloads/goldbach-cli/goldbach.py", headers={"Authorization": auth})
                    resp_cli = conn.getresponse()
                    cli_raw = resp_cli.read()
                    cli_text = cli_raw.decode("utf-8")
                    self.assertEqual(resp_cli.status, 200)
                    self.assertIn("https://staging.goldbach.tech", cli_text)
                    self.assertIn("https://github.com/Goldbach-Proofs/goldbach-proofs-cli", cli_text)
                    self.assertIn("goldbach_cli.py", cli_text)

                    # Verify Toolkit & Skill Registry and Fact Graph APIs.
                    conn.request("GET", "/api/tools", headers={"Authorization": auth})
                    resp_tools = conn.getresponse()
                    tools_doc = json.loads(resp_tools.read())
                    self.assertEqual(resp_tools.status, 200)
                    self.assertEqual(tools_doc["schema"], "goldbach-tools-registry/v1")
                    self.assertEqual(tools_doc["cli"]["sha256"], hashlib.sha256(cli_raw).hexdigest())
                    self.assertEqual(tools_doc["cli"]["bytes"], len(cli_raw))
                    self.assertGreaterEqual(len(tools_doc["skills"]), 4)

                    conn.request("GET", "/api/graph/summary?desk=goldbach", headers={"Authorization": auth})
                    resp_gs = conn.getresponse()
                    gs = json.loads(resp_gs.read())
                    self.assertEqual(resp_gs.status, 200)
                    self.assertEqual(gs["stats"]["node_count"], 2)
                    self.assertEqual(gs["stats"]["edge_count"], 1)

                    conn.request("GET", "/api/graph/subgraph?root=L-goldbach-a&depth=2", headers={"Authorization": auth})
                    resp_sub = conn.getresponse()
                    sub = json.loads(resp_sub.read())
                    self.assertEqual(resp_sub.status, 200)
                    self.assertEqual({n["id"] for n in sub["nodes"]}, {"L-goldbach-a", "L-goldbach-b"})
                    self.assertEqual(len(sub["edges"]), 1)

                    for number, updated in enumerate((None, {"Conjectures.New": "c" * 64})):
                        replacement = snap.with_name(f"{snap.name}-{number:032x}")
                        replacement.mkdir()
                        for name in ("revision", "gaps.json", "problems.json", "openings.json"):
                            (replacement / name).write_bytes((snap / name).read_bytes())
                        if updated is not None:
                            (replacement / "verified-imports.json").write_text(json.dumps(updated))
                        pending = data_root / ".current.next"
                        pending.symlink_to(replacement)
                        os.replace(pending, data_root / "current")
                        conn.request("GET", "/verified-imports.json", headers={"Authorization": auth, "If-None-Match": etag})
                        changed = conn.getresponse()
                        changed_body = json.loads(changed.read())
                        if updated is None:
                            self.assertEqual(changed.status, 503)
                            self.assertEqual(changed_body["error"], "verified_imports_unavailable")
                        else:
                            self.assertEqual(changed.status, 200)
                            self.assertEqual(changed_body, updated)
                        conn.request("GET", "/release-status", headers={"Authorization": auth})
                        status = conn.getresponse()
                        self.assertEqual(status.status, 200)
                        self.assertEqual(json.loads(status.read())["data_sha"], "a" * 40)
                finally:
                    conn.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_hot_reload_keeps_presence_background_thread_count_constant(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            data_root = base / "data"
            snaps = []
            for ch in ("a", "b", "c"):
                snap = data_root / "snapshots" / (ch * 40)
                snap.mkdir(parents=True)
                (snap / "revision").write_text(ch * 40, encoding="ascii")
                (snap / "openings.json").write_text("{}", encoding="ascii")
                (snap / "gaps.json").write_text(json.dumps({"gaps": []}), encoding="utf-8")
                (snap / "problems.json").write_text("{}", encoding="utf-8")
                (snap / "verified-imports.json").write_text('{"modules":{}}', encoding="utf-8")
                snaps.append(snap)
            current = data_root / "current"
            current.symlink_to(snaps[0])
            state, release, creds = base / "state", base / "release", base / "creds"
            for d in (state, release, creds):
                d.mkdir()
            (creds / "webhook").write_bytes(b"test-webhook-secret")
            (creds / "staging-basic").write_bytes(b"staging:secret")

            probe = f"""
import os, sys, threading
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'ops')!r})
import runtime
counts = []
for snap in {[str(s) for s in snaps]!r}:
    link = Path({str(current)!r})
    tmp = link.with_name('current.tmp')
    if tmp.exists() or tmp.is_symlink(): tmp.unlink()
    tmp.symlink_to(snap)
    tmp.replace(link)
    runtime.request_handler()
    counts.append(sum(1 for t in threading.enumerate() if t.name == 'presence-counts' and t.is_alive()))
print(counts)
"""
            env = dict(
                os.environ,
                DATA_ROOT=str(data_root),
                RELEASE_ROOT=str(release),
                STATE_DIRECTORY=str(state),
                CREDENTIALS_DIRECTORY=str(creds),
                WEB_ENV="production",
                PUBLIC_ORIGIN="https://www.goldbach.tech",
                SITE_SHA="d" * 40,
            )
            out = subprocess.check_output([sys.executable, "-c", probe], env=env, text=True).strip()
            self.assertEqual(out, "[1, 1, 1]")

    def test_runtime_builds_and_caches_overlay_from_objects_git_when_missing_in_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            data_root = base / "data"
            data_root.mkdir(parents=True)
            work = base / "work"
            work.mkdir()
            subprocess.run(["git", "init", "-q", str(work)], check=True)

            def git_work(*args):
                return subprocess.check_output(
                    ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@e.org", *args],
                    text=True,
                ).strip()

            gaps_doc = {
                "gaps": [
                    {
                        "id": "L-goldbach-in",
                        "statement": "True 1",
                        "role": "lemma",
                        "module": "Conjectures.Goldbach.InMod",
                        "file": "lean/Conjectures/Goldbach/InMod.lean",
                        "depends_on": [],
                        "imports": [],
                        "plain_statement": {"zh": "前置", "en": "Input"},
                    },
                    {
                        "id": "L-goldbach-br",
                        "statement": "True 2",
                        "role": "conditional",
                        "module": "Conjectures.Goldbach.BrMod",
                        "file": "lean/Conjectures/Goldbach/BrMod.lean",
                        "depends_on": [],
                        "imports": [],
                        "plain_statement": {"zh": "桥接", "en": "Bridge"},
                    },
                    {
                        "id": "L-goldbach-out",
                        "statement": "True 3",
                        "role": "target",
                        "module": "Conjectures.Goldbach.OutMod",
                        "file": "lean/Conjectures/Goldbach/OutMod.lean",
                        "depends_on": [],
                        "imports": [],
                        "plain_statement": {"zh": "目标", "en": "Target"},
                    },
                ]
            }
            (work / "lean/Conjectures/Goldbach").mkdir(parents=True)
            (work / "lean/Conjectures/Goldbach/OutMod.lean").write_text(
                "import Conjectures.Goldbach.InMod\ntheorem t : True := trivial\n",
                encoding="utf-8",
            )
            (work / "research/change-sets").mkdir(parents=True)
            (work / "research/change-sets/sr.json").write_text(
                json.dumps({
                    "version": 1,
                    "request_id": "rt-sr",
                    "links": [{
                        "kind": "sufficient_reduction",
                        "output": "L-goldbach-out",
                        "inputs": ["L-goldbach-in"],
                        "bridge": "L-goldbach-br",
                    }],
                }),
                encoding="utf-8",
            )
            git_work("add", ".")
            git_work("commit", "-qm", "seed")
            rev = git_work("rev-parse", "HEAD")

            bare = data_root / "objects.git"
            subprocess.run(["git", "clone", "--bare", "--quiet", str(work), str(bare)], check=True)

            # Create a legacy snapshot WITHOUT dependency-overlay.json and with an un-enriched fact-graph.sqlite.
            snap = data_root / "snapshots" / rev
            snap.mkdir(parents=True)
            (data_root / "current").symlink_to(snap)
            (snap / "revision").write_text(rev, encoding="ascii")
            (snap / "openings.json").write_text("{}", encoding="ascii")
            (snap / "gaps.json").write_text(json.dumps(gaps_doc), encoding="utf-8")
            (snap / "problems.json").write_text("{}", encoding="utf-8")
            (snap / "verified-imports.json").write_text("{}", encoding="utf-8")
            sys.path.insert(0, str(ROOT / "deploy"))
            from web.graph import build_fact_graph_db
            build_fact_graph_db(snap / "fact-graph.sqlite", gaps_doc, {}, {})

            state, release, creds = base / "state", base / "release", base / "creds"
            for d in (state, release, creds):
                d.mkdir()
            (creds / "webhook").write_bytes(b"test-webhook-secret")
            (creds / "staging-basic").write_bytes(b"staging:secret")

            env = dict(
                os.environ,
                DATA_ROOT=str(data_root),
                RELEASE_ROOT=str(release),
                STATE_DIRECTORY=str(state),
                CREDENTIALS_DIRECTORY=str(creds),
                WEB_ENV="staging",
                PUBLIC_ORIGIN="https://staging.goldbach.tech",
                SITE_SHA="c" * 40,
            )
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "ops/runtime.py")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            try:
                port = int(proc.stdout.readline().strip())
                auth = "Basic " + base64.b64encode(b"staging:secret").decode("ascii")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("GET", "/api/graph/summary", headers={"Authorization": auth})
                    gs = json.loads(conn.getresponse().read())
                    self.assertEqual(gs["stats"]["static_reduction_edges"], 2)

                    conn.request("GET", "/api/task?lemma=L-goldbach-out", headers={"Authorization": auth})
                    td = json.loads(conn.getresponse().read())
                    self.assertEqual(td["readiness"], "awaiting_premises")
                    self.assertEqual(td["depends_on"], ["L-goldbach-in", "L-goldbach-br"])
                    self.assertEqual(td["imports"], [])
                    self.assertEqual(len(td["static_reductions"]), 1)
                finally:
                    conn.close()
                self.assertTrue((state / "overlay-cache" / f"overlay-{rev[:16]}.json").is_file())
                index_rev = hashlib.sha256((snap / "verified-imports.json").read_bytes()).hexdigest()[:16]
                self.assertTrue((state / "graph-cache" / f"fact-graph-{rev[:16]}-{index_rev}-ov.sqlite").is_file())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_runtime_upgrades_stale_overlay_to_main_and_serves_live_dynamic_graph(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            data_root = base / "data"
            work = base / "work"
            work.mkdir()

            def git_work(*args):
                return subprocess.check_output(["git", "-C", str(work), *args], text=True).strip()

            git_work("init", "-q", "-b", "main")
            git_work("config", "user.email", "test@example.com")
            git_work("config", "user.name", "Test")
            (work / "research").mkdir()
            (work / "lean/Conjectures/Goldbach").mkdir(parents=True)
            gaps_doc = {
                "gaps": [
                    {
                        "id": "L-goldbach-parent",
                        "module": "Conjectures.Goldbach.Parent",
                        "file": "lean/Conjectures/Goldbach/Parent.lean",
                        "statement": "∀ n : Nat, n = n",
                        "plain_statement": {"zh": "母题", "en": "Parent"},
                        "depends_on": [],
                        "imports": [],
                    },
                    {
                        "id": "L-goldbach-child",
                        "module": "Conjectures.Goldbach.Child",
                        "file": "lean/Conjectures/Goldbach/Child.lean",
                        "statement": "∀ n : Nat, n + 0 = n",
                        "plain_statement": {"zh": "子题", "en": "Child"},
                        "depends_on": [],
                        "imports": [],
                    },
                ]
            }
            (work / "research/gaps.json").write_text(json.dumps(gaps_doc), encoding="utf-8")
            (work / "research/problems.json").write_text("{}", encoding="utf-8")
            git_work("add", ".")
            git_work("commit", "-qm", "v1-catalogue")
            rev_old = git_work("rev-parse", "HEAD")

            # Second commit adds a new Lean proof import without changing gaps.json (simulating proof merge train).
            (work / "lean/Conjectures/Goldbach/Parent.lean").write_text(
                "import Conjectures.Goldbach.Child\ntheorem p : True := trivial\n",
                encoding="utf-8",
            )
            git_work("add", ".")
            git_work("commit", "-qm", "v2-proof")
            rev_new = git_work("rev-parse", "HEAD")

            bare = data_root / "objects.git"
            subprocess.run(["git", "clone", "--bare", "--quiet", str(work), str(bare)], check=True)

            # Snapshot has legacy v1 dependency-overlay.json pinned to rev_old.
            snap = data_root / "snapshots" / rev_old
            snap.mkdir(parents=True)
            (data_root / "current").symlink_to(snap)
            (snap / "revision").write_text(rev_old, encoding="ascii")
            (snap / "openings.json").write_text("{}", encoding="ascii")
            (snap / "gaps.json").write_text(json.dumps(gaps_doc), encoding="utf-8")
            (snap / "problems.json").write_text("{}", encoding="utf-8")
            (snap / "verified-imports.json").write_text("{}", encoding="utf-8")
            sys.path.insert(0, str(ROOT / "deploy"))
            from web.dep_overlay import empty_overlay
            from web.graph import build_fact_graph_db
            legacy_ov = {**empty_overlay(rev_new), "version": 1}
            (snap / "dependency-overlay.json").write_text(json.dumps(legacy_ov), encoding="utf-8")
            build_fact_graph_db(snap / "fact-graph.sqlite", gaps_doc, {}, {})

            state, release, creds = base / "state", base / "release", base / "creds"
            for d in (state, release, creds):
                d.mkdir()
            (creds / "webhook").write_bytes(b"test-webhook-secret")
            (creds / "staging-basic").write_bytes(b"staging:secret")

            # Pre-seed a dynamic task in control-plane store so live Fact Graph must include it!
            from web.control_plane.store import PlatformStore
            cp_store = PlatformStore(state / "control-plane")
            admin_tok = cp_store.issue_token("admin", ["admin", "publish", "submit"])["token"]
            cp_store.close()

            env = dict(
                os.environ,
                DATA_ROOT=str(data_root),
                RELEASE_ROOT=str(release),
                STATE_DIRECTORY=str(state),
                CREDENTIALS_DIRECTORY=str(creds),
                WEB_ENV="staging",
                PUBLIC_ORIGIN="https://staging.goldbach.tech",
                SITE_SHA="d" * 40,
            )
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "ops/runtime.py")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            try:
                port = int(proc.stdout.readline().strip())
                auth = "Basic " + base64.b64encode(b"staging:secret").decode("ascii")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    # 1. Stale overlay at rev_old was upgraded automatically to rev_new (Parent -> Child edge exists).
                    conn.request("GET", "/api/task?lemma=L-goldbach-parent", headers={"Authorization": auth})
                    td = json.loads(conn.getresponse().read())
                    self.assertEqual(td["depends_on"], ["L-goldbach-child"])

                    # 2. Dynamically created task immediately appears in /api/graph/subgraph (no 404!).
                    body = json.dumps({
                        "desk": "goldbach",
                        "skip_lean_check": True,
                        "tasks": [{
                            "id": "L-goldbach-live-dyn",
                            "statement": "∀ n : Nat, n + 1 = 1 + n",
                            "depends_on": ["L-goldbach-child"],
                            "plain_statement": {"zh": "实时动态题", "en": "Live dyn task"},
                        }],
                    }).encode("utf-8")
                    conn.request(
                        "POST",
                        "/api/v1/tasks",
                        body=body,
                        headers={
                            "X-Goldbach-Staging-Auth": auth,
                            "Authorization": f"Bearer {admin_tok}",
                            "Content-Type": "application/json",
                        },
                    )
                    resp_pub = conn.getresponse()
                    self.assertEqual(resp_pub.status, 201, resp_pub.read())
                    resp_pub.read()

                    conn.request("GET", "/api/graph/subgraph?root=L-goldbach-live-dyn&depth=1", headers={"Authorization": auth})
                    resp_sub = conn.getresponse()
                    self.assertEqual(resp_sub.status, 200)
                    sub = json.loads(resp_sub.read())
                    self.assertEqual({n["id"] for n in sub["nodes"]}, {"L-goldbach-live-dyn", "L-goldbach-child"})
                finally:
                    conn.close()
                self.assertTrue((state / "overlay-cache" / f"overlay-{rev_old[:12]}-{rev_new[:12]}.json").is_file())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
