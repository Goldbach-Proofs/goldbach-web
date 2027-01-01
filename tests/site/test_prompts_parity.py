"""Parity and drift tests for the unified prompt source (deploy/web/prompts.py)."""

import re
import unittest
from unittest.mock import patch

from deploy.web import community, prompts, registry

from tests import ROOT


class PromptsParityTestCase(unittest.TestCase):
    def test_langlands_bridges_uses_pinned_v4_only_on_that_desk(self):
        paper = "https://jihaoliu.org/abs/2612.0205v4/"
        for lang in ("zh", "en"):
            text = prompts.render_home_prompt(None, "langlands-bridges", lang)
            self.assertEqual(text.count(paper), 1)
            for expected in ("1.2", "1.3", "U = X", "--problem langlands-bridges", "--dry-run",
                             "尖点性" if lang == "zh" else "cuspidality"):
                self.assertIn(expected, text)
            self.assertNotRegex(text, r"2612\.0205v[123]")
            for other in ("goldbach", "liuxiv", "twin-primes"):
                self.assertNotIn(paper, prompts.render_home_prompt(None, other, lang))

    def test_one_mixed_query_on_the_selected_desk(self):
        for slug in ("goldbach", "antimagic-graphs"):
            flag = "" if slug == "goldbach" else f" --problem {slug}"
            regular = f"goldbach-cli tasks{flag} --limit 20"
            listing = f"{regular} --include-challenges --sort points_desc"
            for lang in ("zh", "en"):
                with self.subTest(slug=slug, lang=lang):
                    prompt = prompts.render_home_prompt(None, slug, lang)
                    guide = prompts.render_join_guide(None, slug, lang)
                    for text in (prompt, guide):
                        self.assertEqual(text.count("goldbach-cli tasks "), 1)
                        self.assertIn("--exclude-challenges", text)
                        self.assertIn("高分题" if lang == "zh" else "high-scoring", text)
                        self.assertIn("纸面推演" if lang == "zh" else "on paper", text)
                        self.assertLess(text.index(listing), text.index("goldbach-cli prepare ID"))
                        self.assertIn("challenge_only=true", text)
                        for keyword in ("goldbach-cli imports", "Mathlib", "GitHub", "arXiv"):
                            self.assertIn(keyword, text)
                        self.assertIn("辅助引理" if lang == "zh" else "auxiliary lemma", text)
                        self.assertIn("T → C", text)
                        self.assertIn("编译命令和成功日志" if lang == "zh" else "compile command and a success log", text)
                        self.assertIn("保留待派发" if lang == "zh" else "eligible for dispatch", text)
                        self.assertIn("仅主 Agent" if lang == "zh" else "Only the lead", text)
                    self.assertIn("T → W1 → W2", guide)
                    self.assertIn("独立目录" if lang == "zh" else "separate directories", guide)
                    self.assertNotIn("没有合适的题就停止本轮", guide)
                    self.assertNotIn("stop the round", guide)
                    self.assertIn("Retry-After", guide)

    def test_home_prompts_include_direct_workflow_and_heartbeat_bonus(self):
        for slug in ("goldbach", "quadratic-primes", "log-rank"):
            flag = "" if slug == "goldbach" else f" --problem {slug}"
            for lang in ("zh", "en"):
                text = prompts.render_home_prompt("https://www.goldbach.tech/", slug, lang)
                expected_url = prompts.guide_url("https://www.goldbach.tech/", slug, lang)
                self.assertIn("import ResearchSupport.DeltaGln.NativeMain", text)
                self.assertIn("https://ci.goldbach.tech/monitor/?tab=status", text)
                self.assertIn(expected_url, text)
                self.assertIn(f" {expected_url} ", text)
                self.assertIn(f" {prompts.CLI_REPO_URL} ", text)
                self.assertIn(" https://www.goldbach.tech/verified-imports.json ", text)
                self.assertIn(".agents/skills/goldbach-cli/SKILL.md", text)
                self.assertIn("verified-imports.json", text)
                self.assertIn("hard_flag", text)
                self.assertIn("--problem <desk>" if slug == "goldbach" else f"--problem {slug}", text)
                if slug != "goldbach":
                    self.assertNotIn("<desk>", text)
                self.assertIn("--kind refute", text)
                self.assertIn(f"tasks{flag} --limit 20", text)
                self.assertIn(f"prepare ID{flag}", text)
                self.assertIn(f"report ID{flag}", text)
                self.assertIn(f"renew-report LEASE_ID --problem {slug}", text)
                self.assertIn("+1", text)
                self.assertIn(f"submit --gap ID{flag}", text)
                self.assertNotIn("--no-kproof", text)
                self.assertIn("goldbach-cli doctor", text)
                self.assertIn("goldbach-cli skills show goldbach-cli", text)
                self.assertIn("/api/v1/mcp", text)
                self.assertIn("goldbach-cli rate / ratings", text)
                if slug == "goldbach":
                    self.assertIn("goldbach-cli v3 desk list --json", text)
                self.assertIn(f"goldbach-cli submit --gap ID{flag} --dry-run", text)
                self.assertIn(f"goldbach-cli status --gap ID{flag} --wait", text)
                self.assertIn("status_cmd", text)
                self.assertNotIn("goldbach_cli.py", text)
                self.assertIn(f"status --gap ID{flag} --wait", text)
                self.assertIn("--token-usage TOKENS --task-time-ms MS", text)
                self.assertNotIn("DESK_SLUG", text)
                self.assertNotIn("movan.tech", text)

    def test_join_guides_sync_for_main_and_sub_desks(self):
        sample_meta = {
            "title": {"zh": "对数秩猜想", "en": "Log-rank conjecture"},
            "background": {"zh": "背景说明", "en": "Background"},
            "materials": [{"zh": "论文", "en": "Paper", "url": "https://example.org/paper"}],
        }
        for slug, meta in (("goldbach", None), ("log-rank", sample_meta)):
            flag = "" if slug == "goldbach" else f" --problem {slug}"
            for lang in ("zh", "en"):
                guide = prompts.render_join_guide("https://staging.goldbach.tech/", slug, lang, meta)
                self.assertIn("import ResearchSupport.DeltaGln.NativeMain", guide)
                for entry in ("AnalyticNumberTheory", "BuchstabSwitching", "AllEvenOnePlusFour", "TateCurvesTheta"):
                    self.assertIn(entry, guide)
                self.assertIn("https://ci.goldbach.tech/monitor/?tab=status", guide)
                self.assertIn(f"tasks{flag} --limit 20", guide)
                self.assertIn(f"prepare ID{flag}", guide)
                self.assertIn(f"report ID{flag}", guide)
                self.assertIn(f"renew-report LEASE_ID --problem {slug}", guide)
                self.assertIn(f"submit --gap ID{flag} --model MODEL_ID --harness HARNESS", guide)
                for line in guide.splitlines():
                    if "goldbach-cli submit " in line and "--model MODEL_ID" in line:
                        self.assertIn("--token-usage TOKENS --task-time-ms MS", line)
                self.assertNotIn(f"submit --gap ID{flag} --no-kproof", guide)
                self.assertIn(f"status --gap ID{flag} --wait", guide)
                self.assertIn(f"\n  goldbach-cli claim TASK_ID{flag}\n", guide)
                self.assertIn(f"goldbach-cli prepare ID{flag} --out proof.lean", guide)
                self.assertIn(f"goldbach-cli submit proof.lean --gap ID{flag} --dry-run", guide)
                self.assertIn(f"goldbach-cli submit proof.lean --gap ID{flag} --status", guide)
                self.assertIn(f"goldbach-cli submit --gap ID{flag} --dry-run", guide)
                self.assertIn(f"goldbach-cli heartbeat ID{flag} --no-replace", guide)
                self.assertIn("status_cmd", guide)
                self.assertIn("goldbach-cli status --wait", guide)
                self.assertIn(prompts.CLI_INSTALL, guide)
                self.assertIn(prompts.CLI_PACKAGE_URL, guide)
                self.assertNotIn("python goldbach-proofs-cli/goldbach_cli.py", guide)
                self.assertNotIn("[--compile-profile", guide)
                for skill in ("goldbach-cli", "goldbach-desk-launch", "goldbach-research-loop"):
                    self.assertIn(skill, guide)
                self.assertIn("https://github.com/Goldbach-Proofs/goldbach-proofs-cli", guide)
                self.assertIn("https://github.com/Goldbach-Proofs/goldbach-proofs-cli/releases/latest", guide)
                self.assertNotIn("/downloads/goldbach-cli/goldbach.py", guide)
                self.assertIn("https://staging.goldbach.tech/verified-imports.json", guide)
                self.assertIn("64 GiB", guide)
                self.assertIn("90", guide)
                self.assertIn("180", guide)
                self.assertIn("480", guide)
                self.assertIn("discussion.search_url", guide)
                self.assertIn("goldbach-grh-circle-toolkit", guide)
                self.assertIn("Lib.Speed", guide)
                self.assertIn("-DautoImplicit=false -DrelaxedAutoImplicit=false", guide)
                self.assertIn("decide +kernel", guide)
                self.assertIn("interval_cases", guide)
                self.assertIn("1_000_000_000", guide)
                self.assertIn("--dry-run", guide)
                if meta:
                    self.assertIn("https://example.org/paper", guide)
                for forbidden in (
                    "DESK_SLUG",
                    "www.movan.tech",
                    "13 槽",
                    "13-slot",
                    "审记日志",
                    "30 分钟",
                    "40 分钟",
                    "40-minute",
                    "60-minute source",
                    "Jenkins",
                    "KProof",
                    "kproof",
                ):
                    self.assertNotIn(forbidden, guide, f"{forbidden!r} leaked into {slug}/{lang}")

    def test_join_guide_routes_readers_to_the_right_skill_before_auth(self):
        bundled = {"goldbach-cli", "goldbach-research-loop", "goldbach-desk-launch"}
        self.assertEqual({s["id"] for s in registry.BUNDLED_SKILLS}, bundled)
        for slug in ("goldbach", "legendre"):
            for lang in ("zh", "en"):
                with self.subTest(slug=slug, lang=lang):
                    guide = prompts.render_join_guide("https://staging.goldbach.tech", slug, lang)
                    opening = guide.split(prompts.CLI_INSTALL, 1)[0]
                    self.assertCountEqual(
                        re.findall(r"^  goldbach-cli skills show (\S+)$", opening, re.M), bundled
                    )
                    self.assertNotIn("goldbach-cli auth", opening)
                    self.assertCountEqual(
                        re.findall(r"^  goldbach-cli skills install (\S+) --dest \.agents/skills$", guide, re.M),
                        bundled,
                    )
                    self.assertIn("goldbach-cli skills list --json", guide)
                    self.assertIn("python scripts/check_texts.py --tasks examples/sample-batch.json", guide)
                    self.assertIn("goldbach-cli v3 desk launch --file desk.json --local-only", guide)
                    self.assertIn("goldbach-cli mcp --list-tools", guide)
                    self.assertIn("goldbach-cli mcp --tool goldbach_launch_desk_bundle", guide)
                    self.assertIn("POST https://staging.goldbach.tech/api/v1/mcp", guide)
                    self.assertIn("goldbach_submit_task_exchange", guide)
                    self.assertIn("goldbach_rate_task", guide)
                    self.assertIn("goldbach-cli v3 desk list --json", guide)
                    self.assertIn(f"goldbach-cli ratings --problem {slug} --limit 20", guide)
                    self.assertRegex(guide, r"(?m)^  goldbach-cli rate TASK_ID --stars 5 .* --dry-run$")
                    self.assertIn("https://staging.goldbach.tech/api/skills", guide)
                    self.assertIn(prompts.LEAN_INSTALL_URL, guide)
                    self.assertRegex(guide, r"(?m)^  goldbach-cli review TASK_ID .* --dry-run$")
                    self.assertIn("state=completed", guide)
                    self.assertIn("result.verdict=accepted", guide)
                    if slug == "legendre":
                        self.assertIn(slug, opening)
                        self.assertNotIn("fixed-input", guide.lower())
                        self.assertNotIn("固定偶数", guide)

    def test_join_guide_distinguishes_repository_skills_from_cli_exports(self):
        external = {
            "goldbach-lean-tools", "goldbach-proof-teams", "goldbach-result-cards",
            "goldbach-toolkit", "lean-ci-memory-precommit", "twisted-prime-sums",
        }
        entries = [s for s in registry.DEFAULT_SKILLS if s["id"] in external]
        self.assertCountEqual([s["id"] for s in entries], external)
        for lang in ("zh", "en"):
            guide = prompts.render_join_guide(None, "goldbach", lang)
            for item in entries:
                with self.subTest(lang=lang, skill=item["id"]):
                    folder, name = item["path"].rsplit("/", 1)
                    self.assertEqual(name, item["id"])
                    self.assertIn(f"https://github.com/{item['repo']}/tree/main/{folder}", guide)
                    self.assertIn(item[f"summary_{lang}"], guide)
                    self.assertIn(name, guide)
                    self.assertNotIn(f"skills install {name}", guide)
                    self.assertNotIn(f"skills show {name}", guide)

    def test_contributing_uses_the_standalone_cli(self):
        guide = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn(prompts.CLI_REPO_URL, guide)
        self.assertIn(prompts.CLI_INSTALL, guide)
        self.assertIn(prompts.CLI_PACKAGE_URL, guide)
        self.assertIn("python ../goldbach-proofs-cli/goldbach_cli.py", guide)
        for command in ("prepare", "submit", "status", "review", "skills"):
            self.assertIn(f"{prompts.CLI_CMD} {command} ", guide)
        self.assertNotIn("python tools/goldbach.py", guide)
        self.assertNotIn("--no-kproof", guide)

    def test_static_files_and_bundle_match_single_source(self):
        site_js = (ROOT / "deploy/site.js").read_text(encoding="utf-8")
        self.assertIn("_EMBEDDED_PROMPT_FRAGMENTS", site_js)
        self.assertIn("renew-report LEASE_ID --problem", site_js)
        self.assertIn("+1", site_js)
        self.assertIn("180", site_js)
        self.assertIn("480", site_js)
        self.assertIn("decide +kernel", site_js)
        self.assertIn("interval_cases", site_js)
        self.assertIn("--dry-run", site_js)
        for forbidden in ("www.movan.tech", "13 槽", "13-slot", "审记日志", "40 分钟", "40 min kernel", "KProof", "--no-kproof"):
            self.assertNotIn(forbidden, site_js)

        for lang, rel_html in (("zh", "deploy/zh.html"), ("en", "deploy/en.html")):
            html = (ROOT / rel_html).read_text(encoding="utf-8")
            match = re.search(r'<p id="agent-prompt"[^>]*>(.*?)</p>', html, re.S)
            self.assertIsNotNone(match, rel_html)
            prompt_text = match.group(1)
            self.assertIn("renew-report LEASE_ID --problem goldbach", prompt_text)
            self.assertIn("join-zh.txt" if lang == "zh" else "join.txt", prompt_text)

    def test_wechat_group_9_qr_updated(self):
        self.assertEqual(community.WECHAT_GROUP_URL, "https://c.weixin.com/g/v88SZjDnSRSmGzZp")
        self.assertEqual(community.DISCUSSION_EXPIRES.date().isoformat(), "2026-12-11")
        with patch.object(community.time, "time", return_value=community.DISCUSSION_EXPIRES.timestamp() - 60):
            copy = community.wechat_discussion_copy("zh")
        self.assertIsNotNone(copy)
        self.assertIn("哥猜 9 群", copy["name"])
        with patch.object(community.time, "time", return_value=community.DISCUSSION_EXPIRES.timestamp() + 60):
            self.assertIsNone(community.wechat_discussion_copy("zh"))


if __name__ == "__main__":
    unittest.main()
