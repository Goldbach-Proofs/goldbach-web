from tests import ROOT
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(ROOT/"ops"))
from content import activate, compare, resolve, source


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
