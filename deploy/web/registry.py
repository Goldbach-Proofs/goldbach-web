"""Toolkit & Skill Registry manifest builder (CLI, Agent Skills, and verified Lean toolkits)."""
from collections import Counter
import hashlib
import json
from pathlib import Path

CLI_REPO_URL = "https://github.com/Goldbach-Proofs/goldbach-proofs-cli"
CLI_RELEASES_URL = f"{CLI_REPO_URL}/releases/latest"
CLI_VERSION = "2.13.0"
CLI_PACKAGE_URL = f"{CLI_REPO_URL}/releases/tag/v{CLI_VERSION}"
CLI_WHEEL = f"goldbach_proofs_cli-{CLI_VERSION}-py3-none-any.whl"
CLI_SKILLS_ZIP = f"goldbach-skills-{CLI_VERSION}.zip"
CLI_INSTALL = f"python -m pip install --no-index --no-deps --upgrade ./{CLI_WHEEL}"


BUNDLED_SKILLS = (
    {
        "id": "goldbach-cli",
        "name": "Goldbach Official CLI",
        "category": "cli",
        "summary_zh": "安装与诊断 CLI、获取证明或反驳模板、预检、私密提交和按回执查询结果",
        "summary_en": "Set up the CLI, prepare a proof or refutation, preflight, submit privately and check the receipt",
        "repo": "Goldbach-Proofs/goldbach-proofs-cli",
        "path": ".agents/skills/goldbach-cli",
    },
    {
        "id": "goldbach-desk-launch",
        "name": "Research Desk Launcher (Skill + MCP)",
        "category": "catalogue",
        "summary_zh": "检查研究台草稿、路线和首批题目，获授权后发布并验收。新研究台默认 reserve，公开需显式选择 public",
        "summary_en": "Validate desk drafts, routes and initial tasks, then publish with permission. New desks default to reserve. Select public explicitly to go live.",
        "repo": "Goldbach-Proofs/goldbach-proofs-cli",
        "path": ".agents/skills/goldbach-desk-launch",
    },
    {
        "id": "goldbach-research-loop",
        "name": "Research Loop",
        "category": "catalogue",
        "summary_zh": "拆分研究目标、独立复核候选任务、跟踪发布裁决并回接已验证成果",
        "summary_en": "Decompose a goal, review proposed tasks, track publication verdicts and reuse verified results",
        "repo": "Goldbach-Proofs/goldbach-proofs-cli",
        "path": ".agents/skills/goldbach-research-loop",
    },
)

PROOF_SKILLS = (
    {
        "id": "goldbach-proof-teams",
        "name": "Multi-Agent Proof Teams",
        "category": "workflow",
        "summary_zh": "按证明依赖分配多人或多 Agent 任务，检查哪些结果能合并。",
        "summary_en": "Coordinate agents around proof dependencies and check which results combine.",
        "repo": "CGandGameEngineLearner/goldbach-proofs",
        "path": ".agents/skills/goldbach-proof-teams",
    },
    {
        "id": "goldbach-lean-tools",
        "name": "Reusable Lean Modules",
        "category": "lean",
        "summary_zh": "把已核验引理整理为可导入的 Lean 模块，检查依赖和公理。",
        "summary_en": "Turn verified lemmas into reusable Lean modules and audit imports and axioms.",
        "repo": "CGandGameEngineLearner/goldbach-proofs",
        "path": ".agents/skills/goldbach-lean-tools",
    },
    {
        "id": "goldbach-result-cards",
        "name": "Verified Result Cards",
        "category": "workflow",
        "summary_zh": "核对公开裁决，区分证明、反驳和拆题，再生成成果卡。",
        "summary_en": "Verify public verdicts and make a result card distinguishing proofs, refutations and reductions.",
        "repo": "CGandGameEngineLearner/goldbach-proofs",
        "path": ".agents/skills/goldbach-result-cards",
    },
)

TOOLKIT_SKILLS = (
    {
        "id": "goldbach-toolkit",
        "name": "Community Toolkit Guide",
        "category": "community-toolkit",
        "summary_zh": "查找可复用工具，核对适用前提和交付方式。",
        "summary_en": "Find reusable tools, check assumptions and prepare contributions.",
        "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit",
        "path": "skills/goldbach-toolkit",
    },
    {
        "id": "lean-ci-memory-precommit",
        "name": "Lean Memory and Stack Checks",
        "category": "lean",
        "summary_zh": "排查本地可编译、干净环境却内存不足或栈溢出的问题。",
        "summary_en": "Diagnose memory and stack failures in clean builds.",
        "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit",
        "path": "skills/lean-ci-memory-precommit",
    },
    {
        "id": "twisted-prime-sums",
        "name": "Twisted Prime Sums",
        "category": "community-toolkit",
        "summary_zh": "查找含狄利克雷特征和加性相位的素数和估计，核对 GRH 等假设。",
        "summary_en": "Find bounds for prime sums with characters and additive phases, and check GRH assumptions.",
        "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit",
        "path": "skills/twisted-prime-sums",
    },
)

DEFAULT_SKILLS = (
    *BUNDLED_SKILLS,
    *PROOF_SKILLS,
    *TOOLKIT_SKILLS,
    # Keep the collection link for existing clients. It is not an installable CLI skill.
    {
        "id": "goldbach-grh-circle-toolkit",
        "name": "GRH & Circle Method Community Toolkit",
        "category": "community-toolkit",
        "summary_zh": "社区维护的纯 Mathlib GRH 圆法/筛法工具库与检索脚本",
        "summary_en": "Community-maintained Mathlib GRH circle-method and combinatorics toolkit",
        "repo": "goldbach-proofs-resources/goldbach-grh-circle-toolkit",
        "path": "skills",
    },
)


def summarize_lean_toolkits(verified_imports):
    """Aggregate verified Lean import modules by top-level mathematical namespace."""
    if not isinstance(verified_imports, dict):
        return {"total_modules": 0, "namespaces": []}
    counts = Counter()
    for module in verified_imports:
        if not isinstance(module, str) or not module:
            continue
        parts = module.split(".")
        ns = ".".join(parts[:2]) if parts[0] == "Conjectures" and len(parts) >= 2 else parts[0]
        counts[ns] += 1
    return {
        "total_modules": sum(counts.values()),
        "namespaces": [{"namespace": ns, "modules": cnt} for ns, cnt in counts.most_common(32)],
    }


def render_cli_deprecation_shim(origin: str, *, legacy_name: str = "goldbach.py") -> bytes:
    """Return a valid Python deprecation shim directing legacy downloaders to goldbach-proofs-cli."""
    origin = origin.rstrip("/")
    script = (
        "#!/usr/bin/env python3\n"
        f'"""Deprecated single-file {legacy_name} shim — redirects users & agents to Goldbach-Proofs/goldbach-proofs-cli."""\n'
        "import sys\n\n"
        f"CLI_REPO = {CLI_REPO_URL!r}\n"
        f"CLI_RELEASES = {CLI_RELEASES_URL!r}\n"
        f"SITE = {origin!r}\n\n"
        "sys.exit(\n"
        f'    "[DEPRECATED] Single-file {legacy_name} hosted on " + SITE + " has been retired.\\n"\n'
        f'    "Download the wheel and SHA256SUMS.txt from {CLI_PACKAGE_URL}. Verify the digest, then run\\n"\n'
        f'    "  {CLI_INSTALL}\\n"\n'
        '    "  goldbach-cli --version\\n"\n'
        '    "  goldbach-cli doctor\\n"\n'
        '    "  goldbach-cli skills list\\n"\n'
        '    "For a source checkout, run python goldbach_cli.py --help inside " + CLI_REPO + "\\n"\n'
        '    "Releases: " + CLI_RELEASES + "\\n"\n'
        ")\n"
    )
    return script.encode("utf-8")


def render_cli_bytes(cli_path: Path | None, origin: str, *, legacy_name: str = "goldbach.py") -> bytes:
    """Return custom CLI bytes when cli_path exists, otherwise the official deprecation shim."""
    origin = origin.rstrip("/")
    if cli_path is not None and cli_path.is_file():
        return cli_path.read_bytes().replace(
            b'SITE = os.environ.get("GOLDBACH_SITE", "https://www.movan.tech/goldbach")',
            f'SITE = os.environ.get("GOLDBACH_SITE", {origin!r})'.encode("utf-8"),
            1,
        )
    return render_cli_deprecation_shim(origin, legacy_name=legacy_name)


def build_registry_payload(*, origin: str, cli_path: Path | None = None, snapshot_dir: Path | None = None, verified_imports=None):
    origin = origin.rstrip("/")
    cli_content = render_cli_bytes(cli_path, origin)
    cli_sha = hashlib.sha256(cli_content).hexdigest() if cli_content is not None else None
    cli_bytes = len(cli_content) if cli_content is not None else 0

    skills = list(DEFAULT_SKILLS)
    extra_toolkits = []
    if snapshot_dir is not None:
        manifest_path = snapshot_dir / "tools-manifest.json"
        if manifest_path.is_file():
            try:
                override = json.loads(manifest_path.read_bytes())
                if isinstance(override, dict):
                    if isinstance(override.get("skills"), list):
                        skills = override["skills"]
                    if isinstance(override.get("toolkits"), list):
                        extra_toolkits = override["toolkits"]
            except ValueError:
                pass

    return {
        "schema": "goldbach-tools-registry/v1",
        "cli": {
            "name": "goldbach-proofs-cli",
            "repo_url": CLI_REPO_URL,
            "download_url": CLI_RELEASES_URL,
            "legacy_shim_url": f"{origin}/downloads/goldbach-cli/goldbach.py",
            "sha256": cli_sha,
            "bytes": cli_bytes,
            "join_prompts": {
                "en": f"{origin}/join.txt",
                "zh": f"{origin}/join-zh.txt",
            },
        },
        "mcp": {
            "http_endpoint": f"{origin}/api/v1/mcp",
            "transport": "streamable-http-jsonrpc",
            "local_stdio_cmd": "goldbach-cli mcp",
            "auth_headers": ["X-Goldbach-Auth", "Authorization"],
            "capabilities": ["tasks", "agent_exchange", "task_ratings", "desk_launch"],
            "task_ratings_board_url": f"{origin}/api/v1/task-ratings/board",
        },
        "skills": skills,
        "lean_toolkits": {
            **summarize_lean_toolkits(verified_imports),
            "verified_imports_url": f"{origin}/verified-imports.json",
            "external": extra_toolkits,
        },
    }
