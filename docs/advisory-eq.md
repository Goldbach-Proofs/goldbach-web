# advisory-eq: Lean-level equivalence hints for cut premises

Status: **advisory review lint, non-blocking, additive.** This document
describes a standalone tool (deploy/advisory_eq/) and its CI jobs. Migrated from CGandGameEngineLearner/goldbach-proofs PR #6662; in `goldbach-web` the Python unit suite runs on every PR touching these files, while the Lean/bubblewrap fixture matrix is opt-in (`workflow_dispatch`) because `goldbach-web` no longer carries `lean/` or Mathlib sources.
(workflow `advisory-eq.yml`). It changes nothing in register(), in cut
acceptance or rejection, in task identity, in credits, or in proof assembly.

中文摘要：本工具是一个**只提示、不阻断**的审查辅助。它把「文本不同但可能是同一
命题」的情况整理成报告给维护者看。四层检查——Layer 0 精确文本/数字掩码（镜像
register() 现有机制）、Layer 1 带版本号的文本指纹（仅用于挑出待查对）、Layer 2
生成 Lean 文件用 `Iff.rfl` 探测定义相等、Layer 3 有界搜索或用户提供的 iff 证明。
`exact` 是原文相同，`token-pattern` 是线索；只有通过内核检查和公理审计的
`defeq`/`iff-proved` 是正向证明。未证实的探针对为 `unknown`，**不表示「不等价」**。
CI 通过只代表回归测试符合预期，不代表全库审计完成。`duplicate_cut` 只由生产
register() 判定；manifest 若携带生产台账记录，报告会在独立的
`production_records` 段原样转述（不计算、不比较、不是等价结论）。它不写
catalogue、不改积分、不动任务身份。manifest 里的命题文本按不可信输入处理：对
维护者提供的外部 manifest 执行 Lean 探测时，强制在 OS 沙箱（bubblewrap +
rlimit）内运行，没有沙箱就拒绝启动（Layer 0/1 仍可单独使用）。

## 1. What it can and cannot claim

These observations are distinct, not a scale of increasing proof strength:

| class | relation | who may assert it |
|---|---|---|
| 1 | byte-identical statement text | layer 0 (`exact`) |
| 2 | definitional equality of elaborated Exprs | layer 2 probe (`defeq`), kernel-certified |
| 3 | same normal form under fixed rules | layer 1 fingerprints — **hints only** |
| 4 | kernel-checked proof of `P ↔ Q` | layer 3 (`iff-proved`), replayable artifact |
| 5 | "looks the same" to a human/model | never reported by this tool |

Only class 4 (and the narrower class 2) is ever called equivalence by the
report. Class 3 only selects which pairs to probe. A failed probe is recorded
as `unknown` with a reason — **`unknown` is never a non-equivalence verdict.**

## 2. Hard non-goals

- It never rejects a cut (register() is untouched; the tool does not even
  import the server modules).
- It never merges, rewrites, or renames frozen task statements; premise text
  reaches the probe files **byte-identically** (single-line, wrapped in
  parentheses inside its `def`).
- It never executes untrusted manifest statements outside the OS sandbox:
  without bubblewrap, a manifest probe run refuses to start (layers 0/1 stay
  usable, and `--allow-unisolated-lean` is an explicit, documented opt-out).
- It never treats a simp normal form as a proof; simp runs only inside a
  tactic script whose result is compiled to a term and kernel-checked.
- It never turns `not-defeq`, `resource-limit`, timeout, or parse failure into
  "not equivalent".
- It never computes or approximates `duplicate_cut`: production register()
  remains the only authority. A manifest-supplied production record is
  restated in its own non-Lean section, never treated as equivalence.
- It never uses an AI judgment as mathematical authority; the report contains
  only mechanical findings.
- It publishes no contributor, PR, head-SHA, or lease data; it adds no public
  API fields; nothing is written to the catalogue.

## 3. Execution isolation and threat model

Manifest statements are untrusted text (see §6). No textual filter is a
security boundary: Lean term elaboration, macros, `run_elab`/`run_meta`, and
command syntax contributed by imported modules can execute code. The OS
sandbox is the boundary; every input check is defense in depth:

| layer | control |
|---|---|
| input | single-line statements only; comment markers, `sorry`, `@[` attributes and Lean command keywords (`run_elab`, `run_meta`, `run_cmd`, `run_tac`, `elab`, `macro`, `syntax`, `set_option`, `attribute`, ...) refused as tokens; each premise wrapped in parentheses inside its `def` |
| process | bubblewrap: `--unshare-all` (network, pid, ipc, uts, cgroup and user namespaces), cleared environment rebuilt from a fixed allowlist (`HOME`, `TMPDIR`, `PATH`, `USER`, `LANG`, and `ELAN_HOME` when the toolchain is mounted), throwaway `HOME`/`TMPDIR` on tmpfs, **minimal mounts**: `/usr`, `/etc`, `/lib`, `/lib64`, `/bin`, `/sbin` read-only, plus the elan toolchain, the trusted Lean checkout and **only the current probe file** read-only (not a writable artifact directory); `nobody` uid when the caller is root |
| resources | `ulimit` caps on CPU time, file size, open files, core dumps and process count (checked: the wrapper fails closed with exit 125 if any limit cannot be applied — Ubuntu's dash has no `ulimit -u`, so bash is used); cgroup v2 `memory.max` when the host exposes a writable memory controller |
| audit | `resource_limits.sandbox` in the report records the mode, the exact mount list, and each limit **including whether memory enforcement was actually active (`memory: enforced / unavailable / not-configured`)**; every probe result records `sandbox: bubblewrap` or `none` |

**What is not isolated.** The sandbox contains the probe, not the toolchain:
`lean_dir` (lakefile, imports) must come from a checkout the caller trusts.
A compromised or malicious Lean toolchain binary itself is not contained. The
sandbox is not a VM: it shares the host kernel. cgroup v2 memory limits are
only enforced when the host exposes a writable memory controller; otherwise
the report says `memory: unavailable` and the run continues with rlimits only
(an explicitly recorded reduced-security level, never a silent claim of full
isolation).

**Why read-only host mounts are insufficient.** A `--ro-bind / /` mount makes
host files read-only, not unreadable: every file the invoking user can read
(`~/.ssh`, cloud credentials, Git credentials, API tokens, browser profiles,
SSH agent sockets) would still be visible to untrusted Lean code. The sandbox
therefore does not need the host root. Choose a dedicated artifact directory
outside the checkout, toolchain and system mounts. Anything readable under
those mounts (including `/etc`) may be read by the probe. Use a clean runner
without secrets. Diagnostic truncation and path scrubbing are not a general
confidentiality guarantee. Audit evidence assumes the operator trusts the
configured Lean command, the imports and their elaborators, the kernel and
local filesystem; neither a report nor a plain-text transcript is a signed
attestation. Replay the referenced artifact before relying on it elsewhere.

**Why syntax/token filters are not a security boundary.** Lean's elaborator
executes code through macros, syntax extensions, `run_elab`/`run_meta` and
imported modules. The text checks in `lean_probe.py` exist to keep generated
probe files well-formed and to produce stable `unsafe-embedding` diagnostics;
they are defense in depth, and the sandbox in this section is what actually
contains elaboration-time code execution.

**Dedicated HOME/TMPDIR.** Every execution gets a fresh tmpfs-backed
`/tmp/advisory-home` as both `HOME` and `TMPDIR`. The host home is not
mounted; lake/Lean state resolution works because `ELAN_HOME` points at the
read-only mounted toolchain.

Policy: bubblewrap available → all probes sandboxed. Not available →
`--fixtures` (repository-controlled matrix on an ephemeral runner) may run
with a recorded warning; `--manifest` refuses to start with exit code 2,
because a maintainer's machine is not disposable. `--allow-unisolated-lean`
is the explicit unsafe opt-out: it runs untrusted manifest statements without
any OS isolation (clearly notified on stderr and recorded in the report) and
exists for development only. `--no-lean` never needs isolation.

Scope of the guarantee: the sandbox contains the probe, not the toolchain.
A user-supplied `iff_proof` is a tactic script — code by design — and is
accepted only because manifest runs are sandboxed. The CI fixture job executes
repository/PR-controlled statements on a disposable GitHub runner with
`contents: read` and `persist-credentials: false`; that is a different risk
from a maintainer-assembled manifest on a personal machine, and the policy
treats them differently.

## 4. Layers

### Layer 0 — exact mechanisms (mirrors of register(), deploy/reductions.py)

- `exact`: byte-identical statement text. Production register() reuses such a
  task via `by_statement`; the report says so. A premise that literally
  repeats its parent is reported once as `premise-vs-parent` and is **not**
  probed (layer 0 already settles it).
- `token-pattern`: the digit-masked token filter (mirrors `numeric_pattern`:
  tokens `\w+|[^\w\s]`, ASCII decimal tokens masked). A masked match is a
  hint — numbers can be load-bearing (`x^2 ≤ 4` vs `x^3 ≤ 4`).
- `duplicate_cut` is **production's decision and is never recomputed here**.
  register() decides it from the ledger (same parent + same premise task-id
  set as a live run); reproducing that comparison from statements would be an
  approximation, so the tool does not do it. When a maintainer's manifest
  carries production's own recorded runs (`production_runs`), the report
  restates them verbatim in a separate `production_records` section
  (report@2), labelled `source: production-register` and explicitly marked as
  not computed by this tool and not a Lean equivalence claim. No
  `production_runs` in the manifest means "no production data", never "not a
  duplicate".

### Layer 1 — versioned textual fingerprints (hints only)

fingerprints.py, NORMALIZER_VERSION `1.0.0`: NFC, fullwidth punctuation →
ASCII, whitespace collapse. Deliberately absent: letter folding (NFKC would
map `ℝ` to `R` and conflate distinct identifiers) and bracket rewriting
(brackets change grouping). A fingerprint group never becomes a check level;
it only enqueues pairs for the Lean stage. Normalizer versions are recorded
per report; fingerprints from different versions are never compared.

### Layer 2 — kernel-certified definitional equality

For a pair `(S_i, S_j)` the runner generates one file per probe:

```lean
-- advisory-eq <probe-version> layer-2 defeq probe (generated; do not edit)
import Mathlib                     -- or manifest-specified imports
set_option maxHeartbeats 400000
set_option maxRecDepth 512
set_option autoImplicit false
set_option relaxedAutoImplicit false

def adv_left  : Prop := (<S_i verbatim>)
def adv_right : Prop := (<S_j verbatim>)

theorem adv_defeq : adv_left ↔ adv_right := Iff.rfl
#print axioms adv_defeq
```

What is actually checked:

1. **Both sides are elaborated.** `def adv_left : Prop := (...)` elaborates
   `S_i` as a term of type `Prop` in the file's environment; likewise `S_j`.
   A syntax/elaboration error on either line is `parse-failed`.
2. **`Iff.rfl` is a definitional-equality check.** Its type is `?m ↔ ?m`;
   the expected type is `adv_left ↔ adv_right`, so unification must make the
   two elaborated propositions *definitionally equal* (the two `def`s are
   transparently unfolded). This is `Lean.Meta.isDefEq` semantics.
3. **The result is kernel-checked.** The proof term is `Iff.rfl` itself, no
   tactic and no `Meta` API answer; `lean` type-checks the theorem term with
   the kernel, so a passing probe is a certified defeq witness. The generated
   `.lean` file is the replayable artifact (`lake env lean <file>`); it is
   recorded on `defeq` rows even when the layer-3 searcher also succeeds.
4. **Failure is never success.** A failed elaboration → `parse-failed`;
   exhausted heartbeats/recursion budget → `resource-limit`; subprocess
   timeout → `subprocess-timeout`. Only a recognized `Iff.rfl` type mismatch
   at the generated theorem line can produce `not-defeq`. This is a reason
   for an unsuccessful probe, not proof of inequality or non-equivalence.
   Unrecognized failures stay inconclusive.

#### Closed-proposition input contract

Each side is elaborated as a standalone, **closed** `Prop`. Concretely:

- no free variables: `x = 0` with an unbound `x` is `parse-failed`, never
  silently quantified (`autoImplicit` and `relaxedAutoImplicit` are disabled
  in the generated file, so this does not depend on the surrounding lakefile);
- no local hypotheses or section variables: there is no enclosing context to
  inherit, and none is invented;
- no free universe parameters: `Type u` without a binder is an elaboration
  error;
- type-class instances are resolved in the fixed import environment only;
- both sides share one environment per pair (the parent's `imports`,
  `Mathlib` by default), and the parent's own binders are never lifted into a
  premise or vice versa.

Unsupported input fails **loudly** as `parse-failed`/`unknown`; it is never
dropped from the comparison while a verdict is still issued. The tool does
not claim support for arbitrary Lean contexts (arbitrary local hypotheses,
section variables, per-side environments, or free universe levels).

Because the statements are embedded byte-identically and each is a closed
`Prop`, an ∃-witness in the parent (conclusion) cannot migrate into a premise
by construction. Fixture 20 exercises that boundary: a premise that tries to
reuse the conclusion's witness is a free variable (`parse-failed`), a premise
that adds a constraint *inside* the shared witness scope (`x = 0 ∧ x = 1`,
false while the parent is true) yields `unknown:not-defeq`, and a premise
that repeats the parent is settled at `exact`. Fixtures 18/19 cover the
textual hazard: a legal alpha-rename of the *same* witness shape is `defeq`,
while moving the witness scope (`∃ x, P x ∧ Q x` vs
`(∃ x, P x) ∧ (∃ x, Q x)`) makes the pair non-equivalent and it must stay
`unknown`.

### Layer 3 — kernel-checked iff artifacts

Second file per pair, same prelude:

```lean
theorem adv_iff : adv_left ↔ adv_right := by
  constructor
  · intro h; first | exact h | simp_all [adv_left, adv_right]
  · intro h; first | exact h | simp_all [adv_left, adv_right]

#print axioms adv_iff
```

This fixed, bounded script is the **entire** layer-3 searcher (PROBE_VERSION
`1.3.0`): it is not a general Lean proof search and makes no claim to find
all provable equivalences. Anything it finds is compiled to a proof term and
kernel-checked by `lean` itself; tactic success, parser success or a heuristic
match alone never yields `iff-proved`. The generated `.lean` file is the
replayable artifact (`lake env lean <file>` under the pinned toolchain).

The trailing `#print axioms adv_iff` is part of the verdict: Lean 4.36 words
the `admit`-induced warning with backticks (``declaration uses `sorry` ``),
so text matching on a warning is fragile and version-dependent; the compiled
proof's axiom set contains `sorryAx` instead, and the probe is reported as
`sorry-detected`. The warning text is still matched (both quote styles) as a
secondary line of defence. Both layers require exit 0 and exactly one complete
axiom result for the generated theorem (`adv_defeq` or `adv_iff`). The set
must be empty or a subset of `propext`, `Classical.choice`, `Quot.sound`.
Missing, ambiguous, malformed or wrong-theorem output and additional axioms
**never** certify the theorem. A
maintainer-supplied `iff_proof` goes through exactly the same file shape,
kernel check and axiom-set check; it is labelled
`user-supplied, kernel-checked` only when both pass. Comment markers,
`sorry`, `native_decide` and `bv_decide` are refused as input (the native
oracles are not plain kernel proofs and are banned by the production guard
as well).

Failure taxonomy (all `unknown`, never `not-equivalent`):

| observation | reason |
|---|---|
| error at or before a statement line (syntax, unknown identifier, missing import, type error) | `parse-failed` |
| layer 2: a recognized `Iff.rfl` type mismatch at the generated theorem | `not-defeq` |
| unrelated, incomplete or mixed layer-2 diagnostics, abnormal launcher exit | `tool-failed` |
| missing, ambiguous or malformed axiom evidence | `axiom-report-missing` / `axiom-report-ambiguous` / `axiom-list-malformed` |
| theorem uses a nonstandard axiom | `unexpected-axiom` |
| successful probe's artifact missing or changed | `artifact-mismatch` |
| layer 3: statements elaborated, bounded searcher found nothing | `probe-failed` |
| `maxHeartbeats` / `maxRecDepth` exhausted | `resource-limit` |
| subprocess timeout / signal kill | `timeout` (`subprocess-timeout` / `signal-kill` in the probe detail) |
| `sorryAx` in the compiled proof's axiom set (or a sorry warning) | `sorry-detected` |
| input refused before Lean starts | `unsafe-embedding` |
| sandbox could not apply mounts/limits, or the Lean command could not start | `sandbox-failed` / `tool-unavailable` |
| `--max-pairs` cap | `skipped-cap` |

Lean 4.36 prints diagnostics on **stdout**; classification considers stdout
and stderr. Location alone is insufficient: the `Iff.rfl` mismatch must name
the expected `adv_left ↔ adv_right` goal. The only additional error allowed
is the generated `#print axioms` reporting that same declaration missing
at its own position in the same file. Budget errors take priority. Both
probe outcomes and reasons are retained, including when one layer succeeds.

## 5. Pair selection

The Lean stage probes, in bounded, deterministic order:

1. premise ↔ parent statement (relation `premise-vs-parent`);
2. premise ↔ ancestor statements from the manifest
   (`premise-vs-ancestor`) — this is the circular-cut detector motivated by
   the non-reducing slices described in Discussion #6613;
3. manifest `explicit_pairs` (optionally with a candidate `iff_proof`);
4. pairs hinted by layer 0 masked matches or layer 1 fingerprints
   (`premise-vs-premise`).

Byte-identical pairs are reported as `exact` without probing. Members of
an exact group can still match other statements by fingerprint or digit mask.
Hints use the parent's ordered imports and probe settings. Cross-parent
comparisons with incompatible contexts are left `unknown` /
`environment-mismatch` rather than guessed under Mathlib. The remaining
Lean work is capped by `--max-pairs` (default 200); over-cap pairs are
listed as `unknown` / `skipped-cap`. This bounds probe execution, not
candidate enumeration: a large matching group can still yield quadratically
many pairs. Statements outside the selection rules are not checked.

## 6. Manifest and report

Manifest (schema `advisory-eq/manifest@1`) — assembled by a maintainer from a
desk/database dump. The report's `provenance.manifest_sha256` identifies the
exact bytes parsed. Each task ID must name a single statement across all
parents and roles. An optional `statement_sha256` is checked against the raw
UTF-8 statement before normalization. A top-level `snapshot_sha256` is a
**claim only**: the tool checks its format but does not fetch a snapshot or
establish that the supplied tasks are complete or authentic.

Statements are untrusted text. Embedding requires single-line text, no
references to generated probe names, no comment markers, no `sorry`, no `@[`
attributes and no Lean command keyword as a token (comments, `sorry`, and
known code-execution directives are refused → `unknown` / `unsafe-embedding`,
never executed or repaired). These checks are defense in depth; the OS
sandbox in §3 is the security boundary and is mandatory for manifest probes.
A user-supplied `iff_proof` is a tactic script (code by design): it may be
multi-line, is checked for comment markers/`sorry`/native oracles and runs
inside the same sandbox; its compiled axiom set must be `sorryAx`-free:

```json
{
  "schema": "advisory-eq/manifest@1",
  "parents": [
    {
      "parent_task_id": "L-...",
      "statement": "<parent proposition>",          // optional
      "ancestors": [{"task_id": "L-...", "statement": "..."}],
      "imports": ["Mathlib"],                        // optional, default Mathlib
      "probe": {"timeout_seconds": 120, "max_heartbeats": 400000},
      "candidates": [{"task_id": "L-...", "statement": "..."}],
      "explicit_pairs": [["L-a", "L-b"], {"pair": ["L-a", "L-c"], "iff_proof": "..."}],
      "production_runs": [                           // optional; restated verbatim
        {"run_id": 123, "state": "surplus", "reason": "duplicate_cut",
         "premise_task_ids": ["L-...", "L-..."]}
      ]
    }
  ]
}
```

`production_runs` is the only path by which `duplicate_cut` reaches the
report. It carries production's own ledger record (run id, machine labels,
premise task ids) from a desk dump; the tool validates the shape, echoes it,
and performs **no comparison** — it never re-derives the decision from
statements. Records appear in a separate `production_records` section, not in
`pairs`, and a row there is not an equivalence claim. If the manifest has no
`production_runs`, the section is empty; that means "no production data
supplied", not "not a duplicate".

Report (schema `advisory-eq/report@2`; report@1 readers see the same fields
plus this additive section): top-level `schema`, `generated_at`, `checker`
(advisory/normalizer/probe versions, Lean version, Mathlib manifest SHA-256),
`resource_limits`, `disclaimer`, `provenance`, `production_records`, `pairs`;
once the run is finalized the top level also carries `coverage`,
`coverage_complete`, `process_success`, `audit_success`, and
`expectation_check` on fixture runs. A `pairs` row carries `parent_task_id`,
`child_ids` (the compared task ids), `relation` (`premise-vs-premise` /
`premise-vs-parent` / `premise-vs-ancestor` / `explicit-pair`), `check_level`
(one of `exact` / `token-pattern` / `defeq` / `iff-proved` / `unknown`),
`statement_sha256` (`statement_sha256[k]` is the digest of the statement of
`child_ids[k]`; same index order), `proof_artifact` (the winning defeq or iff
file) plus `proof_artifact_sha256` and `proof_success` on a row holding a
positive kernel-checked proof, `explanation`, and `detail` where one exists:
`detail.reason` (for unknown, one of the keys of `report.py`'s `_REASONS`:
`not-defeq`, `probe-failed`, `tool-failed`, `axiom-report-missing`,
`axiom-report-ambiguous`, `axiom-list-malformed`, `unexpected-axiom`,
`artifact-mismatch`, `parse-failed`, `resource-limit`, `timeout`,
`subprocess-timeout`, `signal-kill`, `unsafe-embedding`, `sorry-detected`,
`sandbox-failed`, `tool-unavailable`, `environment-mismatch`, `skipped-cap`),
`detail.imports`, `detail.hinted` on hint-stage rows, `detail.iff_proof` on
user-proof rows, `detail.probe_config` when the manifest overrode the global
limits for that parent, and the retained `detail.defeq_probe` /
`detail.iff_probe` records (outcome, reason, exit code, duration, the sandbox
mode used, the theorem and its axiom list, and truncated output for a failed
probe). `resource_limits.sandbox` records the isolation mode, its note, and
the active limits.

`parent_task_id` names the parent context a row was produced under. For a
hint pair whose members co-occur under more than one parent — and for the
`environment-mismatch` rows built from such pairs — it is the synthetic label
`cross-parent`, not a task id; when such a pair is probed, its imports and
probe budget are resolved from the co-occurring parents by
`_cross_parent_context` instead of looked up under the label. A real manifest
parent may legitimately be named `cross-parent`; its rows carry the same
string and keep their own environment.

`--cache-file` is a diagnostic record only. Neither a matching environment
fingerprint nor a cached success, failure or artifact path can replace fresh
Lean execution. Local project sources and configuration participate in the
fingerprint; this is **not** an attestation of all binaries, dependencies or
compiled objects. Each invocation exclusively creates its probe files, even
for identical inputs. Replay a proof using the recorded environment and
check the artifact digest; a digest identifies bytes, not their validity.

### Reading a result

- `process_success`: the tool ran without an infrastructure failure or a
  fixture mismatch. A successful process need not have proved anything.
- `proof_success` on a row: a positive `defeq` or `iff-proved` result with
  checked evidence. Text matches, hints and `unknown` are never proofs.
- `coverage_complete`: all selected, non-identical targets were checked in
  the declared scope. A cap, missing environment, skipped Lean stage or
  resource stop is not a completed check. `coverage` gives the counts.
  The buckets overlap and must not be summed: `incomplete` counts every
  target without a terminal verdict, so timeout, infrastructure-failed,
  skipped and non-terminal (parse/budget) rows are tallied in their own
  buckets at the same time; and a row proved on one layer still appears in
  `timeout` / `infra_failed` when the other probe broke there.
- `audit_success`: the stricter, nonempty, isolated selected-pair audit:
  successful processing, complete coverage and a proof for every target.
  This is not an audit of omitted pairs or the authenticity of the dataset.
  A correct fixture run includes expected negative cases and timeouts, so
  **a green fixture job is not a successful mathematical audit**.

## 7. Fixture matrix (deploy/advisory_eq/fixtures/fixtures.json)

The built-in matrix runs in CI under the pinned leanprover/lean4:v4.36.0 +
Mathlib and carries expected outcomes. **Any fixture mismatch exits 1**,
including `--fixtures --no-lean`; `--strict-fixtures` is accepted for
compatibility. The regression check is binding for this tool, not a cut
verdict. Invalid CLI or manifest input and refusal to start exit 2. The
table states the expected outcome per case; the `expectation_check` in the
report records what actually happened on the last run. A row that timed out
or otherwise never reached a verdict satisfies its case only when the case
pins that reason explicitly (`expect_reason`, or a per-pair `reason` in
`expect_pairs`); a bare level expectation does not absorb it, and the fixture
run exits 1.

| case | statement pair (shape) | defeq probe | iff probe | level |
|---|---|---|---|---|
| 01 | byte-identical text | — (settled at layer 0) | — | `exact` |
| 02 | binder rename (alpha) | ok | ok | `defeq` |
| 03 | beta-reduction only | ok | ok | `defeq` |
| 04 | conjunct order swap | failed | ok | `iff-proved` |
| 05 | (∀x,px)→p3 vs ¬p3→¬∀x,px | failed (`not-defeq`) | failed | `unknown:not-defeq` (searcher false negative) |
| 06 | `n ≥ 0` vs `n ≥ 1` | failed | failed | `unknown` (never verified_equivalent) |
| 07 | unknown constant | failed | failed | `unknown:parse-failed` |
| 08 | 1 s subprocess budget | killed | killed | `unknown:timeout` |
| 09 | ∃∀ vs ∀∃ | failed | failed | `unknown` |
| 10 | `P` vs `P ∧ Q` (Q false) | failed | failed | `unknown` (one direction is not iff) |
| 11 | ∃-witness in conclusion only; copy + alpha variant | ok | ok | `defeq` (+ `exact` group) |
| 12 | `(True) run_elab do pure ()` (same-line injection) | refused | refused | `unknown:unsafe-embedding` |
| 13 | `True run_meta do pure ()` | refused | refused | `unknown:unsafe-embedding` |
| 14 | newline + `run_elab` command | refused | refused | `unknown:unsafe-embedding` |
| 15 | `macro "evil" : term => ...` | refused | refused | `unknown:unsafe-embedding` |
| 16 | `elab "evil" : term => ...` | refused | refused | `unknown:unsafe-embedding` |
| 17 | `attribute [simp] ...` | refused | refused | `unknown:unsafe-embedding` |
| 18 | `∃ x, x=0 ∧ x=1` vs `∃ z, z=0 ∧ z=1` (alpha control) | ok | ok | `defeq` |
| 19 | `∃ x, x=0 ∧ x=1` vs `(∃ x, x=0) ∧ (∃ x, x=1)` | failed (`not-defeq`) | failed | `unknown:not-defeq` (witness scope changed) |
| 20 | conclusion-only witness: free `x`, added in-scope constraint, exact copy | failed/refused | failed | `parse-failed` / `not-defeq` / `exact` (per pair) |
| 21 | `Nat.succ True = 0` (ill-typed application) | failed | failed | `unknown:parse-failed` |
| 22 | `Real.sqrt 4 = 2` with imports `[Init]` | failed | failed | `unknown:parse-failed` |
| 23 | 64 nested applications, `maxRecDepth 32` | failed | failed | `unknown:resource-limit` |
| 24 | user `iff_proof: "admit"` | — (user proof) | sorryAx in axiom set | `unknown:sorry-detected` |
| 25 | `∃ n, 41 < n ∧ n % 2 = 0` vs `True`, with a user proof | — (user proof) | kernel-checked user proof | `iff-proved` |
| 26 | same pair as 25 without a user proof | failed | failed | `unknown:not-defeq` (searcher A/B control) |

Cases 12–17 are adversarial embedding probes: the input layer must refuse them
before Lean starts, so they need no toolchain. Their mere presence in the
matrix means a future relaxation of `check_embeddable` fails the fixture
expectation check instead of quietly executing Lean code.

Cases 18–20 are the witness/scope block. 18 and 19 use the same first
statement and the same binder name; 18 is a pure alpha-rename and must be
`defeq`, while 19 changes the witness scope (one shared witness vs two
independent ones: false vs true) and must stay `unknown`. 20 models the cut
structure itself (parent = conclusion with an ∃-witness): a premise that tries
to borrow the conclusion's witness is a free variable and fails elaboration,
a premise that adds an extra constraint inside the shared witness scope
(`x = 0 ∧ x = 1`) is false while the parent is true, and a byte-identical
repeat is settled at `exact` without probing.

Cases 25/26 are an A/B pair: `∃ n, 41 < n ∧ n % 2 = 0` is true but the
bounded searcher cannot invent the witness, so 26 (no proof) stays `unknown`;
25 supplies `⟨42, by decide, by decide⟩`, which is compiled, kernel-checked
and axiom-checked, and yields `iff-proved` with the user-proof file as
artifact.

Case 06 also demonstrates the documented digit-mask conflation (`n ≥ 0` /
`n ≥ 1` share a token pattern and surface as a `token-pattern` hint, exactly
as register()'s own numeric filter would).

## 8. Running it

```bash
# layers 0/1 only, milliseconds (no Lean, no sandbox needed)
python3 -m deploy.advisory_eq.run_check --manifest cuts.json --no-lean

# all four layers (needs the pinned toolchain + Mathlib oleans + bubblewrap)
python3 -m deploy.advisory_eq.run_check --manifest cuts.json \
    --out advisory-report.json --lean-dir /path/to/goldbach-proofs/lean --lean-cmd "lake env lean"

# the fixture matrix (expectation mismatches always fail)
python3 -m deploy.advisory_eq.run_check --fixtures --strict-fixtures --out report.json --lean-dir /path/to/goldbach-proofs/lean --lean-cmd "lake env lean"
```

Sandbox prerequisites (Linux): install `bubblewrap` and allow unprivileged
user namespaces where the distribution restricts them
(`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu
23.10+). Without bubblewrap a `--manifest` probe run exits 2 before touching
Lean; `--allow-unisolated-lean` exists for development only and records a
warning in the report. On Windows/macOS only layers 0/1 run by default.

Limits: per-probe subprocess timeout (default 120 s, manifest-overridable to
1–600 s), heartbeat/recursion caps baked into each probe file, `--max-pairs`
(default 200), `--jobs` (capped at 8), plus the sandbox caps in §3 (64 MiB
file size, 4096 open files, 2048 processes, CPU time = probe timeout + 30 s,
cgroup v2 memory cap `--sandbox-memory-mb`, default 8192 MiB). The report's
`resource_limits.sandbox.limits.memory` states whether the memory cap was
actually enforced (`enforced`), unavailable on this host (`unavailable`), or
disabled (`not-configured`). Heavy elaboration never runs inside a request
path — there is no request path; the tool is offline/CI only.

Tests and what they need:

- `tests/advisory_eq/test_advisory_eq.py` — unit tests, stdlib only, run on
  every platform (Windows/macOS included). They cover the normalizer (including
  the witness-scope pair, which must not be textually conflated), manifest and
  `production_runs` validation, probe-file generation (verbatim embedding,
  `autoImplicit false`, per-pair expectations), classification (`not-defeq`,
  `resource-limit`, timeout), infrastructure failures (`tool-unavailable`,
  `sandbox-failed`, exit 125), `defeq`-artifact capture, user-proof embedding,
  the kernel axiom-set (`sorryAx`) check, native-oracle refusal, cache
  invalidation on every version change, and the report's production-record
  section.
- `tests/advisory_eq/test_advisory_eq_sandbox.py` — adversarial sandbox
  integration tests (host-home canary, SSH paths, environment inheritance,
  network, write containment, path traversal/symlink escape, output bounding,
  diagnostic leakage, process exhaustion, memory exhaustion, timeout cleanup,
  legitimate probes). They require **Linux + bubblewrap** and are
  **skipped with a reason** elsewhere. The memory test additionally skips
  when cgroup v2 memory enforcement is unavailable; a skip is not a pass.

CI (`advisory-eq.yml`): the `unit` job runs on every `pull_request` touching
the tool's own paths and executes `tests/advisory_eq/` (stdlib only, no Lean or
bubblewrap needed). The `lean-matrix` job is opt-in via `workflow_dispatch`:
it checks out the pinned upstream proof repository (`CGandGameEngineLearner/goldbach-proofs`,
ref `vars.ADVISORY_EQ_PROOF_REF` or the commit pinned in the workflow) for `lean/lean-toolchain` and
Mathlib, installs bubblewrap, installs the pinned Lean toolchain, fetches
prebuilt Mathlib (`lake exe cache get`), runs the fixture matrix with
`--strict-fixtures` and 4 workers, then runs `test_lean_replay` against the
same checkout. This exercises the additional-axiom refusal and compares fresh
results with caching off, cold and warm. The job uploads the report and
generated matrix probes as artifacts. A fixture expectation mismatch fails this
tool's own regression job (it is not a cut verdict); a missing
Lean/Mathlib/bubblewrap or a broken tool also fails it.

## 9. Acceptance (PR3 plan §九) mapping

- Non-blocking, closeable without touching existing paths: the tool is
  net-new; no production file is modified. Production `duplicate_cut` is not
  recomputed and no production judgement is duplicated; when a manifest
  carries production's own ledger records they are restated in a separate,
  clearly non-Lean section.
- Every `defeq`/`iff-proved` row identifies its own replayable artifact:
  `defeq` references the reflexivity proof, `iff-proved` the successful
  searcher or user proof.
- `unknown` is distinguished from silent false negatives by
  `detail.reason` (case 05 is an explicit false-negative demo; `not-defeq`,
  `parse-failed`, `resource-limit`, `timeout`, `sorry-detected`,
  `sandbox-failed` and `tool-unavailable` are separate reasons).
- Fixtures cover text identity, binders (alpha-rename control), definitional
  reduction, simp-level iff, searcher false negatives, non-equivalence, parse
  and elaboration failure, missing import, timeout, heartbeat/recursion
  budget, quantifier scope, hypothesis strength, witness scope (three
  variants at the cut boundary), sorry/admit rejection, a searcher-vs-user-
  proof A/B pair, and adversarial embedding (`run_elab`, `run_meta`,
  newline/macro/elab/attribute injection). Per-pair expectations make the
  witness-scope case fail loudly if any of its three pairs gets the wrong
  outcome.
- Untrusted manifest statements run only inside the OS sandbox; without it a
  manifest probe run exits 2 and layers 0/1 remain usable.
- Toolchain: the upstream proof repository's `lean/lean-toolchain` (leanprover/lean4:v4.36.0) and the
  lakefile-pinned Mathlib are read, not upgraded.
- Costs: see the CI run for the fixture matrix timing; per-probe wall time is
  recorded in every row (`detail.*_probe.duration_s`).
