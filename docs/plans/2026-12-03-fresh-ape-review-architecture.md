# Locked Architecture Plan (v2): Frozen `ape-framework` + Clean `ape-review`

*Locked 2026-12-03 after adversarial reviews by Claude and Codex (preserved verbatim in §11).*
*Status: **LOCKED — ready for Stage 0 execution (`ape-framework` branch cut).***

---

## 0. Core Product & Research Principle

**We are building a clean, trustworthy, deployable Mathlib PR review tool first, with benchmark evaluation layered strictly downstream.**

`develop` grew to 230.7k tracked Python lines, 224 YAMLs, 139 CLIs, and a K3 circular dependency because it was engineered as an evaluation/probe labyrinth that carried five generations of historical compatibility shims. That created duplicate, subtly divergent definitions and allowed maintainer hints/asks to slip into prompts undetected.

**Clean-break decisions:**
1. **`develop` remains untouched as the exploratory lab notebook** (full provenance, `docs/questions.md`, `docs/dead-ends.md`).
2. **Zero legacy compatibility shims or lifted `src/mathlib_review/` code.** We do not preserve `BasePRReviewTask` / `SoloReviewTask` / `V5DatasetConfig`, legacy archive importers, or byte-identical reproduction of exploratory November pilot prompts.
3. **Every ICML paper result is generated cleanly end-to-end by this single, auditable, deployable tool**—where any maintainer or reviewer can inspect verbatim prompts (`inputs.json`) and run the exact same tool on live Mathlib PRs.
4. **Separate the *boring, rock-solid core* from the *deliberately tinkerable surface*** so Mathlib contributors and researchers can easily swap prompts, conventions, models, scaffolds, and reviewer strategies without risking core invariants or silent leakage.
5. **Explicitly deferred:** Building a new longitudinal 2-year monthly Mathlib benchmark (10–50 PRs/month). Schemas in §4 stay cleanly extensible for it later.

---

## 1. Branch Topology & Freezing `ape-framework`

```text
develop (6752744a — untouched historical record)
 └── ape-framework  (cut by DELETION of review/dataset code; tagged ape-framework-rc1 -> ape-framework-v1)
      └── ape-review  (100% fresh src/ape_review/ + configs/ + prompts/ + tests/ape_review/)
```

### 1.1 Cutting `ape-framework` by Deletion (Not Cherry-Picking)
Cherry-picking across 144 interleaved framework commits risks silently losing hard-won scaffold/relay fixes. Instead:
1. Branch `ape-framework` from `develop`.
2. **Delete** all domain/research layers:
   - `src/ape/tasks/lean_tasks/formal_math/{review,pr_review,pr_review_v2,pr_split,pr_shared,reviewed_proof_engineering}/`
   - `src/mathlib_review/`, `src/datasets/`, `configs/`, `results/`, `inputs/`, `supervisor_update_*`, stray root `bench` log.
3. Clean up the ~8 framework files referencing deleted review tasks (`src/ape/tasks/lean_tasks/__init__.py`, etc.).
4. Preserve **all** verified framework upgrades and fixes intact:
   - LLM clients, prompt-cache pricing (`prompt_inclusive`), budget caps, Responses API carryover + reasoning summary + message phase preservation (`e9cdedfb`), ELM stateless Responses & 429 handling, `LLMProvider.LOCAL` with `reasoning_content` preservation.
   - Modern `claude_code` (per-session relay addresses `196d9485`, containment, subscription/provider routes, clean MCP shutdown) and `codex` (>64 KiB event lines `1579fd45`, read-only sandbox, relayed builtins).
   - `orchestration/{subtasks,execution_index,pipeline,products}.py`, strict `resolve_task_config()`, safe resume, `PacketSessionTask`, `utils/file_ops.py` (symlink permission safety), Lean `experimental.module` + `lake setup-file` support.
5. Port the 4 scaffold regression test files (`test_claude_code_containment.py`, `test_codex_scaffold.py`, etc.) into `tests/ape/`, repair the 9 tests in `tests/ape/` + `tests/orchestration/` that imported review code, and ensure `pytest tests/ape tests/orchestration` passes cleanly.
6. Add a tiny `task_modules: list[str]` loader in worker startup so external packages (`ape_review`) register tasks via `ape.tasks.base.register_task` cleanly under both `fork` and `spawn`—**zero `ape -> ape_review` imports**.
7. Tag `ape-framework-rc1` once green; freeze and tag `ape-framework-v1` only *after* `ape-review` exercises it on a real validation run.

---

## 2. Boring Core vs. Tinkerable Surface (`ape-review`)

| Layer | Components | Design Contract |
|---|---|---|
| **Boring Core** *(small, rarely changed, heavily tested)* | • Frozen `ape-framework` execution engine<br>• Gold-free `PRInput` & `Review` schemas (§4)<br>• `LeanVerifier` interface + reflink reviewed workspaces (§3)<br>• `ReviewRuntime` (`ctx.agent`, `ctx.lean`, `ctx.search`, `ctx.cache` + verbatim `inputs.json` logging)<br>• Three explicit identities: `reviewer`, `generation`, `reading` (§5)<br>• Crash-safe archiving & AST gold-isolation tests (§8) | One canonical implementation of each primitive; protected by behavioral regression tests ported from `develop` (not legacy code). |
| **Tinkerable Surface** *(designed for researchers & maintainers)* | • **Prompts** (`prompts/*.md` — plain Markdown files)<br>• **Conventions** (readable, editable rule files—curated by maintainers *or* induced from dated PRs)<br>• **Reviewers** (`src/ape_review/reviewers/*.py` — one 60–120 line class per strategy)<br>• **Models & Scaffolds** (separate flat `configs/models/*.yaml` & `configs/scaffolds/*.yaml`)<br>• **Optional Tools** (toggleable registry: `declaration_search`, `lean_compare_client`, gated `history_search` / `zulip_search`) | Zero `extends:` chains; swapping a prompt, model, scaffold, convention set, or reviewer strategy is a 1-line edit, testable with `--mock` before any API spend. |

---

## 3. Lean Workspaces, Verification & Parallel Exploration

Grounded in empirical measurements on this exact machine (`nfs4` v4.2, `cp --reflink=always` works natively, 1.1 TB RAM / 1,038 GB free, 48/60 validation workspaces already built, 19 Lean toolchains across validation v4.21.0-rc3..v4.29.0-rc8, Lean 4.26.0 LSP cross-file check):

### 3.1 Reviewed Workspaces (`workspaces.py`)
- **Use `cp --reflink=always`** when materializing `.lake/build` for a reviewed workspace: ~200 s for 81,821 files, **zero new data blocks**, real files (eliminating the symlink-URI bug), reusing existing workspace keys so all 48/60 built validation workspaces work immediately.
- **No CoW symlink farm on the critical path.** Building the 60 sealed `eval` workspaces is one unattended run (~6 h, near-zero extra disk with reflinks).

### 3.2 `LeanVerifier` Interface: Cold First, Persistent Server Behind a Flag
Keep a single narrow `LeanVerifier` protocol (`verify_edit`, `verify_snippet`, `compare_client`) so swapping the backend never touches tools or reviewers:
- **Day-1 default (Cold verifier):** Runs `lake env lean` in the read-only reviewed workspace with **Mathlib's `lake setup-file` options** (`autoImplicit: false`, etc.), **half-declaration edit refusal**, and **`#print axioms` post-check**. Single-file edits only (Lean LSP does not see unsaved edits across modules).
- **Phase-2 backend (Persistent `lean --server`, behind `verifier_backend: server` flag):** Added cleanly after the core harness runs end-to-end, incorporating all Oct 3 invariants (strict `textDocument/waitForDiagnostics` version wait, logical workspace URI, sound-cut vs. whole-file vs. cold import-edit routing, `#print axioms` check, CPU-bounded worker cap). Must pass a parity replay across **≥4 distinct validation toolchain eras** before becoming default.

### 3.3 Core & Ablatable Tools (`tools.py`)
- **Core (always available):** `file_read`, `content_search`, `file_search` (native `Read`/`Grep`/`Glob` on Claude Code & Codex); `lean_verify_edit` (automatically logs every `ok=True` verified edit to the harness's `VerifiedEditLog`); `lean_verify` (with explicit disclosure when `import Mathlib` does not cover PR-new or unrebuilt downstream modules); `declaration_search` (Unicode-safe, full-name repo-wide lookup).
- **Ablatable (toggleable per reviewer):**
  - `lean_compare_client`: compiles the **exact same client snippet** against read-only `base` and read-only `reviewed_head`. **Soundness guard:** returns `inconclusive` if the snippet's imports reach an unrebuilt downstream dependent of a changed module (never auto-rewrites the user's snippet silently).
  - `history_search` & `zulip_search`: mandatory `as_of` cutoff + `exclude_pr` (raises if missing; gates both creation and edit timestamps; `history_search` covers inline comments + review bodies + PR/issue discussions).
- **Dropped:** `code_hover`/`code_goto`/`get_lean_goal`, `naming_norm`, `naming_statement`, `proof_profile`, `lean_retrieve`, deterministic convention detectors.

---

## 4. Clean Schemas: Live-Deployable `PRInput` & Typed-Envelope `Review`

### 4.1 Gold-Free `PRInput` (Works on Live PRs *and* Frozen Snapshots)
```python
class TextProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    status: Literal["live", "review_time_verified", "current_unverified", "withheld", "absent"]

class FileChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    status: Literal["added", "modified", "deleted", "renamed"]
    additions: int
    deletions: int
    old_path: str | None = None

class PRInput(BaseModel):
    """Everything a Reviewer is allowed to see. Strictly gold-free."""
    model_config = ConfigDict(extra="forbid")
    case_id: str                       # "mathlib4#42814@<short_head_sha>" or "local@<sha>"
    pr_number: int | None = None
    base_sha: str
    reviewed_head_sha: str
    patch_sha256: str
    title: TextProvenance
    description: TextProvenance
    diff: str                          # unified diff base..reviewed_head
    changed_files: list[FileChange]
```
- **Zero gold, zero reporting metadata (`ai_authored`, `exposure`), zero study cutoff** on `PRInput`: reporting strata live strictly in `ape_review.bench`, and temporal cutoffs (`as_of`, e.g. PR opening timestamp) live in the study/runtime context.

### 4.2 Minimal Author-Facing `Review` + Harness-Side Epistemic Record
Keep the **LLM-facing submission schema minimal** (and keep `SoloReviewer`'s tool schema completely clean—no treatment-specific fields leaking into Solo!):

```python
class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str | None = None            # None => PR-level finding; anchoring NEVER drops findings
    line_start: int | None = None
    line_end: int | None = None

class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Target
    claim: str                         # why ask for this change
    suggested_fix: str                 # what to ask the author to change (or question)
    # Optional fields populated ONLY by treatment reviewers or harness verification:
    fallback: str | None = None
    patch: str | None = None
    verification: Literal["compiled", "failed", "unchecked", "not_applicable"] = "unchecked"
    evidence: list[str] = []

class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    generation_id: str                 # §5.2 generation identity
    message: str = ""                  # overall author-facing summary (preserved!)
    findings: list[Finding]            # strictly priority-ordered for @5, @10, uncapped
    verified_edits: list[VerifiedEdit] = []   # auto-captured by harness from lean_verify_edit
    intermediate: list[dict[str, Any]] = []   # typed pass outputs (scout leads, etc.)
    trace: list[StepTrace] = []        # per-step prompts, tools, model, tokens, cost, wall_s
```

---

## 5. Configuration, Three Identities & Reproducibility

### 5.1 Four Flat, Orthogonal Config Directories (Zero `extends:` Chains!)
- `configs/models/<name>.yaml` — model name, provider/route, reasoning effort, temperature.
- `configs/scaffolds/<name>.yaml` — scaffold (`ape_agent` | `claude_code` | `codex`), containment/sandbox settings, limits (`max_turns`, token/cost caps), runtime (`max_concurrency`, retries). *(Keeping models and scaffolds separate preserves clean cross-scaffold comparisons.)*
- `configs/cases/<name>.yaml` — frozen `cases.jsonl` path + sha256, `exposure` ledger, optional isolated `gold_path` + `strata_path` (loaded *only* by `bench score`/`report`).
- `configs/studies/<name>.yaml` — self-contained study manifest: `cases`, `models`, `scaffolds`, `samples`, `cutoff_policy` (e.g., `pr_opening`), `scorer`, and `arms: [{name, reviewer, config, role_profiles?}]`.

### 5.2 Three Explicit Identities (No `exclude_defaults` Hack, No `knob()`)
1. **`reviewer_id`:** hash of `(reviewer_name, design_version, effective_resolved_config, verbatim_prompt_templates, tool_schemas, role_model_and_scaffold_settings, limits)`.
2. **`generation_id`:** hash of `(reviewer_id, case_id, patch_sha256, workspace_toolchain, cutoff_at, granted_corpus_digests, parent_generation_id?, sample_index)`.
   - **Shared parent invariant:** Wrapper arms (e.g., reconciliation/critique) explicitly reference the standalone solo arm's accepted `generation_id`—never regenerating a second solo draft.
3. **`reading_id`:** hash of `(generation_id, reference_sha256, rubric_id, reading_budget, judge_model_and_scaffold)`.

### 5.3 Crash-Safe Atomic Archiving
- Every run writes `inputs.json` (verbatim prompts, tool schemas, cutoffs, digests) before dispatch and `review.json` upon acceptance, using crash-safe atomic rename + resume verification (tested for interruption between files, concurrent resumes, altered input files, and accepted empty reviews vs. failed runs).
- `bench score` **refuses any submission lacking a valid harness-written `inputs.json` digest**, making off-harness subagent dumps impossible to mix into paper tables.

---

## 6. Reviewer Protocol, Tinkerable Implementations & Tightened Ablation Scope

### 6.1 Core Protocol (`reviewers/base.py` + `runtime.py`)
```python
class Reviewer(Protocol):
    name: ClassVar[str]
    design_version: ClassVar[str]
    config_class: ClassVar[type[BaseModel]]
    config: BaseModel
    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None: ...
    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review: ...
```
- **Per-PR temporal safety:** `prepare()` never builds one shared catalogue across multi-month PRs with a late cutoff; any historical convention catalogue is strictly cut **before each PR's `cutoff_at`** (or bucketed cleanly per month/cutoff so no future comment or post-cutoff edit can ever enter an earlier PR's prompt).

### 6.2 Disciplined ICML Ablation Set (1–2 Treatments + Equal-Budget Controls)
Respecting statistical power (~39 unseen validation PRs / 75 asks → MDD ≈ 14pp) and compute budgets (1 Claude pass over 39 PRs ≈ three 5-hour windows), we cut speculative 5-arm sweeps down to a focused, interpretable ladder:

1. **`SoloReviewer`** (`prompts/solo.md`): Clean, minimal baseline ("review this PR like a Mathlib maintainer") + core tools.
2. **Equal-budget controls** (per [2026-11-28-review-critique.md](2026-11-28-review-critique.md)):
   - Independent repeat of `SoloReviewer` (equal incremental budget), and/or
   - Ordinary reread of the *same* accepted solo draft (no extra external knowledge).
3. **Treatment 1 — `ConventionReviewer`** (`prompts/conventions_*.md`): Strictly time-gated convention induction (inline + review bodies + Zulip, gated on creation & edit timestamps) with clean delivery toggle (`filtered_notes` vs. `verified_scout`, **after** running a zero-spend check on saved selections to verify top-$k$ ceiling!).
4. **Treatment 2 (optional, gated on zero-spend ceiling check) — `ReconciledReviewer`:** Wraps the *exact same* accepted solo draft + harness `verified_edits` log (`surface_dropped_edits`, `require_minimal_fallbacks`), tested specifically for **model-asymmetric effects** (frontier Opus vs. GPT-6.2 Sol / self-hosted `$0` DeepSeek-V4.1-Flash).

*Note:* `StewardMergeReviewer` with an LLM ranker is **dropped** from the primary ICML plan due to the recorded ranking/selection dead end (AUC 0.48–0.62). Any multi-pass combination must use a fixed, gold-blind composition rule.

---

## 7. Evaluation & ICML Paper Reporting Contract (`ape_review.bench`)

### 7.1 Explicit Pre-Run Evaluation Stages (With Clear Owners)
1. **Validation set audit (zero spend):** Re-derive the unseen validation list from `val-2025-06-2026-03-v1` (drop broken smoke PR `33057`, record disposition of the 2 failed builds, log per-PR exposure including `#26718` & `#36648`).
2. **Sealed `eval` ask-gold construction (mandatory evaluator-only stage):** Freeze the maintainer roster, round boundary, treatment of questions/replies, and two-reader ask extraction rules on validation; run evaluator-only on `eval-2025-06-2026-03-v1` with human confirmation. Missing reference blocks scoring.
3. **Matcher calibration:** Calibrate independent single-review scoring against archived reviews first (measuring per-ask disagreement). Until verified equivalent/better, keep fixed-composition packets with a fixed anchor submission.
4. **True prefix `@k` scoring:** For `@5` and `@10`, score the **actual top-$k$ finding prefix** with findings $k+1 \dots N$ hidden—never infer `@5` from an uncapped judge's single best index.

### 7.2 Mandatory ICML Paper Reporting Table
- **Primary metrics:** **Issue Recall** and **Resolution Recall** at true prefixes **`@5`, `@10`, and uncapped**, reported as both **PR-macro average** and **ask-micro average** with **within-stratum PR-clustered bootstrap 95% CIs** and paired gain/loss counts.
- **Sampling strata (never pooled unweighted):** Report the **main-50** draw (including its 2 natural AI PRs) and the **enriched AI-10** stratum separately.
- **Burden & soundness:** Findings/PR on **quiet (0-ask) PRs**, mean findings/PR overall, patch compile rate, and factual soundness (`checkable` / `refuted` / `inconclusive` denominators).
- **Generalization checks:** At least one **post-cutoff PR cohort** (since 2025-06..2026-03 predates model cutoffs) and **one model under two scaffolds** (`ape_agent` vs. `claude_code`/`codex`).
- **Human calibration:** Blind human audit of 50 stratified ask–finding matcher pairs (human–LLM $\kappa$) and 50–80 unmatched findings (valid/helpful vs. nit vs. wrong).
- **Compute parity:** Exact sessions, processed tokens, USD cost, and 5-hour Claude windows (including matcher sessions).
- **Pre-registered null-result fallback:** If no treatment clears the MDD over budget-matched solo on sealed `eval`, the paper cleanly reports the **open-source tool + leak-free benchmark + empirical convention/failure anatomy + paired transfer estimates & model asymmetry** under the frozen protocol—never relaxing metrics post hoc.

---

## 8. Clean Package Layout & Mechanical Guardrails

```text
src/ape_review/                   # ~2,500–3,500 LOC total; 100% fresh, ZERO legacy mathlib_review imports
├── schema.py                     # PRInput, Target, Finding, VerifiedEdit, Review
├── config.py                     # Model, Scaffold, CaseSet, Study, 3-identity hashing
├── workspaces.py                 # cp --reflink=always reviewed workspaces
├── verifier.py                   # LeanVerifier protocol + cold backend (+ optional persistent server later)
├── tools.py                      # lean_verify_edit, lean_verify, declaration_search, lean_compare_client, gated search
├── runtime.py                    # ReviewRuntime (ctx.agent -> APE Task, ctx.lean, ctx.search, ctx.cache, inputs.json)
├── archive.py                    # Crash-safe atomic inputs.json + review.json storage & resume
├── knowledge.py                  # Strictly as_of + edit-time gated conventions, full-PR history, Zulip
├── reviewers/
│   ├── base.py                   # Reviewer protocol & explicit registry
│   ├── solo.py                   # SoloReviewer
│   ├── conventions.py            # ConventionReviewer
│   └── reconcile.py              # ReconciledReviewer (shared parent draft)
├── bench/                        # STRICTLY DOWNSTREAM — never imported by core tool!
│   ├── gold.py                   # GoldReference, MaintainerAsk, strata metadata
│   ├── scorer.py                 # True-prefix @k Issue/Resolution matcher + patch/contradiction checks
│   ├── study.py                  # Concurrent Study planner/runner with budget & window estimator
│   └── report.py                 # ICML tables, strata-clustered CIs, paired diffs
└── cli.py                        # Clean CLI: live `ape-review pr ...` + `ape-review study {plan,run,score,report}`

prompts/                          # Plain Markdown prompts (easy to inspect & tinker with!)
configs/{models,scaffolds,cases,studies}/
tests/ape_review/                 # Ported behavioral edge-case tests + mock E2E + AST isolation lints
```

### Mechanical Guardrails (Commit 1, All Harnesses: Claude Code, Codex, Antigravity)
1. **AST isolation tests:** `src/ape/` imports **nothing** from `ape_review`; `ape_review` core imports **nothing** from `ape_review.bench`.
2. **Schema & zero-`extends` tests:** Every YAML in `configs/` validates strictly (`extra="forbid"`).
3. **Archive-only scoring gate:** `bench score` refuses any review without a harness-written `inputs.json` digest.
4. **Git hygiene (`.githooks/pre-commit`):** No raw transcripts/archives in git (`.ape/` gitignored); no `.py`/`.sh` execution wrappers in `results/`; reject commits mixing `src/` with `results/`; warn past 400 net Python lines.
5. **Concise `AGENTS.md` + preserved `docs/{questions,dead-ends}.md` + ADR 0004** (recording why we reversed ADR 0002).

---

## 9. Execution Sequence & Go/No-Go Gate

- **Stage 0 (0.5–1 day) — Cut `ape-framework`:** Branch off `develop` by deletion, port the 4 scaffold tests, repair 9 framework tests, add `task_modules` worker registration, tag `ape-framework-rc1`. Write **ADR 0004**.
- **Stage 1 (0.5 day, zero API spend) — Pre-checks:** Audit unseen `val` PR list (drop `33057`, log exposure/build status) and check selector top-$k$ ceiling on saved data.
- **Stage 2 (3–4 days) — Build clean `src/ape_review/`:** Implement core schemas, `workspaces.py` (reflink), `verifier.py` (cold + `lake setup-file` + `#print axioms`), `tools.py`, `runtime.py`, `archive.py`, `SoloReviewer`, `bench/{gold,scorer,study,report}`, and CLI, passing all ported behavioral edge-case tests + `--mock` end-to-end test.
- **Stage 3 (Day 5–6 Go/No-Go Gate):** Run live `ape-review pr` + `ape-review study` on 2 known PRs (including an accepted empty review) with verbatim `inputs.json` audit and portable report replay. **If this gate passes cleanly, proceed to ICML runs on `ape-review`.**
- **Stage 4 (Week 2–3):** Implement `ConventionReviewer` (and `ReconciledReviewer` if pre-check warrants), calibrate matcher, run focused validation comparison (with equal-budget controls & true `@5` prefix scoring), and kick off unattended reflink workspace build + evaluator-only ask-gold construction for sealed `eval-2025-06-2026-03-v1`.
- **Stage 5 (Week 4–5):** Tag `ape-framework-v1`, run single locked sealed `eval` (all 60 + pre-registered nested 12 repeat + post-cutoff check) + human calibration audit → ICML paper writing (Jan 14 abstract / Jan 22 paper).

---

## 10. Reconciliation Ledger: Claude & Codex Review Points

| Review Point | Disposition | Rationale |
|---|---|---|
| **Cut `ape-framework` from `develop` by deletion** (Claude 1A, P6) + carry relay/Codex/phase fixes & 4 scaffold test files (Codex §1) | **ACCEPTED** | Fastest, safest way to keep every framework bugfix with zero domain bloat. |
| **Reflink (`cp --reflink=always`) on NFS 4.2 + cold verifier first; persistent Lean server behind flag later; single-file edits only** (Claude P5/2A–2D, Codex §Lean) | **ACCEPTED** | Measured directly on this box (1.1 TB RAM, NFS 4.2 reflinks work, 19 toolchains); removes biggest schedule risk and makes `workspaces.py` tiny. |
| **`lean_compare_client` downstream-module soundness guard** (Claude P5, Codex 2B) | **ACCEPTED** | Return `inconclusive` when imports touch unrebuilt downstream modules; never silently rewrite snippet. |
| **3 explicit identities (`reviewer`, `generation`, `reading`) + hash resolved `inputs.json` + separate `models`/`scaffolds` + shared solo parent** (Claude P3/P9/5A, Codex §3) | **ACCEPTED** | Eliminates `exclude_defaults` bug, prevents solo drift, preserves scaffold-effect visibility. |
| **Shrink to 1–2 treatments + Nov 28 equal-budget controls + true prefix `@5` scoring + sealed `eval` gold stage + main-50 vs. AI-10 strata + post-cutoff row** (Claude P1–P4, Codex §2/§5) | **ACCEPTED** | Essential for statistical power, compute realism, and ICML rigor. |
| **Lift `BasePRReviewTask`/`SoloReviewTask`/`WholePRReviewTask`/`context_tools` intact & preserve byte-identical #42184 / hover+goto+goal / legacy archive importers** (Claude mod 2/4, Codex §3) | **REJECTED** | Inherits ~9k lines of legacy bloat (`WholePRConfig` disables `SoloReviewConfig` fields!) and prevents clean abstractions. Instead, we port the **behavioral edge-case tests** and make a clean break for a deployable tool. |
| **Keep `composition.py` + `study.py` + `reviewers.py` on `develop` and add parent hook** (Codex §1) | **REJECTED** | Preserves the multi-frontend sprawl and subtle duplicate definitions that caused trust failures. |

---

## Appendix: Preserved Adversarial Reviews (2026-12-03)

### Claude Review Notes

*Reviewed 2026-12-03 against `develop` at `6752744a`. Each finding names what I checked. "Measured today" means I ran it during this review. Nothing here spent model budget.*

#### Verdict

The diagnosis in §0 holds: the sizes, commit ids and coupling claims are accurate. The plan is not ready to cut branches from. Four things need to change first.

1. The three new reviewers in §6.2 were not checked against [questions.md](../questions.md). Each sits beside a recorded null, or a recorded gain of one or two asks.
2. The evaluation contract in §7 depends on inputs that do not exist: ask gold for the sealed set, the `diagnostic_tag` labels, a calibrated single-review matcher, and named human raters.
3. §2 calls the Lean work the highest-leverage investment, but the paper's results do not need it. Most validation workspaces are already built, and two of its premises (NFSv3, memory pressure) are wrong for this machine.
4. The port in §1 and the size estimate in §8 undercount what the working review path depends on, including the regression tests for its tools.

**Verified as stated:** 230,671 tracked Python lines (153,231 `src/`, 52,816 `tests/`, 24,337 `results/`); 224 YAML files; 227 commits touching `src/ape/` (216 non-merge); `main` is the single commit `20017343`; all 18 cited commits exist on `develop`; every `src/ape` import of `src.mathlib_review` or `src.datasets` sits in `formal_math/review/` (30 import lines, 10 files). The Lean figures in §2 match the [October measurements](../../results/pr_review_v5/probes/lean-build-2026-10-03/README.md).

**Not checked:** the ICML dates, "139 runnable CLIs", "56 top-level schemas". I found no source for the "77/124 inline-only" figure in §3 in `docs/` or the probe READMEs.

#### Problems, most serious first

**P1. The reviewer designs repeat questions the project has already answered.** `AGENTS.md` requires the lookup before proposing an experiment. The plan cites only the November transcripts.

| Proposed reviewer | Closest recorded result ([questions.md](../questions.md)) | What it implies |
|---|---|---|
| `ReconciledReviewer`, `surface_dropped_edits` | Edits verified and then withheld were 2 of 67 residual asks. gpt-5.4 and gpt-5.5 withheld more (9 of 38 and 8 of 41 verified edits), and telling them the bar is "would request" doubled gpt-5.5's findings without moving its asks. A contract that forbade withholding reached 14 of 37 against a pre-registered line of 16, at 4.9 findings per quiet PR against a bar of 2.0. | A ceiling of a few percent of misses on Claude. Any gain is on the GPT family, and the cost lands on quiet PRs. |
| `ReconciledReviewer`, `require_minimal_fallbacks` | The [miss audit](../../results/pr_review_v5/probes/convention-scope-2026-11-24/opus-sol-miss-design-audit.md) counts "proposed a different edit at the relevant site" as 4 of 38 asks (v0060, v0061, v0093, v0108), on the ten PRs the design came from. It also says its diagnosis "supports no attribution to a missing alternatives stage". Briefing reviewers to construct alternatives gained nothing on Claude and took gpt-5.2 from 0.12 to 0.06. | At most 4 of 38, in sample. |
| `ConventionReviewer(verified_scout)` | A convention offered for verification, instead of asserted, moved +0.00 to +0.03. Rules pinpointed at places with a decision procedure moved Claude +0.000: the reviewer "verified and overrode each". The selector holds the entry behind an ask for 22 of 33 asks at 25 picks and 0.45 at 10 picks; the plan caps at 4. Of departures a detector finds, 2 of 113 unasked ones are fixed by merge. | Compiling a departure shows the edit is possible. It does not show a maintainer would ask for it. At 4 leads the selector's recall bounds the gain below what the validation asks can detect (P2). |
| `StewardMergeReviewer` | The one positive precedent: a PR-level brief reached 13–14 of 21 PR-level asks against 6–9, at 5.2 findings a PR against a bound of 4. Against it: specialist arms took 37% of spend for 10% of matches; four Opus passes unioned reached 12 of 23 against 7–9 at 7.0 findings per quiet PR; every selector or ranker tried sits at AUC 0.48–0.62. | The second pass may add PR-level asks. The "lightweight merger" that ranks to a fixed budget is the part with a recorded dead end, and the `@5` column depends on it. |

The audit states its own limits: ten familiar PRs and one generation per model, PR and condition. The [November 28 critique plan](2026-11-28-review-critique.md) already sets a stricter design than Tension 6A: two equal-budget controls (an independent repeat and an ordinary reread of the same draft), a fixed gold-blind composition rule, and no model merger.

**P2. The ablation cannot detect effects of the size on record.** The 40-PR validation pin holds 75 agreed asks on 34 PRs. The project's own estimate for that set is a minimum detectable difference of about 0.14, with three repetitions ([conventions assessment](../research/conventions-assessment-2026-10-12.md), row D). The gains on record for changes of this kind are +1 of 38 (selector notes) and +2 of 38 (ordinary final pass). Six byte-identical gpt-5.2 runs spanned 0.125–0.4375. The plan runs five arms on three models with one sample each and states no threshold. Stage 4 says "freeze winner" and does not say what the paper reports if no arm beats a budget-matched solo, which the record makes the likely outcome.

**P3. The evaluation contract names inputs that do not exist.**

- `gold/asks.jsonl` is in neither release. Each holds only `gold/episode_boundaries.jsonl`. Asks are a two-reader labelling product. None exists for the sealed set: [PROJECT-STATUS.md](../PROJECT-STATUS.md) says gold "is to be developed on validation and frozen before it touches test". No stage builds it.
- The `diagnostic_tag` values appear nowhere in the repository except this plan. They are the miss audit's buckets, assigned after reading later replies and Lean replays of what reviewers tried. On the sealed set that labelling must happen blind to reviewer output, under a written rule, or it is a post hoc split.
- Single-review scoring is a new matcher version with no calibration. Two matchers agree on 90–100% of cells, so "drift < 1–2%" is tighter than the instrument's known agreement. It also multiplies matcher sessions by the number of arms: roughly 39 PRs × 15 arm-model cells × 2 readers × 2 rubrics ≈ 2,300 sessions, against about 470 when one packet holds a model's arms. That is my estimate from the plan's own counts.
- `LeanContradictionScorer` is mechanical only for failed patches. "False existence claims" and "wrong signatures" need a model to extract a checkable claim from free text, which is a second judge with its own error rate.
- The human calibration audit has no owner and no hours.
- Every PR in both sets (2025-06 to 2026-03) predates the cutoffs of the three models. The reporting table has no post-cutoff row, although the project has a post-cutoff set and a result on it (0.47 against 0.44–0.59 in-window).
- A profile bundles model, scaffold and route. The recorded harness effect for Opus is +0.10 with an identical prompt, as large as most design effects. `configs/studies/review-matrix.yaml` on `develop` already keeps `models` and `scaffolds` as separate axes.

**P4. The "~40 untouched" validation PRs need an audit before they are the deciding set.** The release has 60 PRs, and 48 are outside small12. The existing pin (`configs/pr_review_v5_val_fresh40_local_ds41_contract2.yaml`) lists 40 numbers. 39 are in the release. The 40th, 33057, is not: it is the development smoke PR whose reviewed state does not compile. Workspaces built for 37 of the 39 as of 2026-10-12, and the two failures have no recorded disposition. The set has also been handled: its asks are labelled (75 on 34 PRs), and 41 validation descriptions were analysed on 2026-11-24. Neither shows gold reaching a design, but nothing records that per PR.

**P5. The Lean infrastructure rests on two wrong premises and is not on the critical path.**

| Measured today | Result |
|---|---|
| Project mount | `nfs4`, `vers=4.2`. The plan and the September note assume NFSv3. |
| `cp --reflink=always` on that mount | Works. 710 build files (38 MB) copied in 1.72 s against 7.33 s plain. Truncating a copied `.ilean` left the base file unchanged. Extrapolated to the 81,821-file build: about 200 s and no new data blocks. One directory, one run. |
| Memory | 1,129 GB total, 1,038 GB available. `/tmp` is a 565 GB tmpfs. |
| Reviewed workspaces already built | Validation: 48 of 60. Sealed set: all 60 base snapshots built, 2 restored, at most 1 reviewed workspace. |
| Lean toolchains across validation's 50 restored bases | 19 distinct, v4.21.0-rc3 to v4.29.0-rc8. |

Consequences:

- Validation needs no new builder. The sealed set's 60 workspaces are one unattended run of the existing builder: about 6 hours at the held-out rate (12 in 74.9 minutes) and 170 GB of 2.3 TB free. The copy-on-write farm saves that one run.
- A reflink copy removes the 2.8 GB cost by changing one copy call in the existing builder. It keeps real files, so the symlink URI defect in §2.2 invariant 2 cannot occur in the build tree.
- Tension 2C is not a constraint here. 16 servers measured 23 GB on a machine with 1.1 TB. The October note also records that each open document has its own worker process (1.6–1.8 GB resident, mostly shared mapping), so the unit to count is open documents, not servers. Three documents per attempt is roughly three times the plan's per-attempt figure. That is still small.
- The persistent server changes the tool's answers. It applies Mathlib's `lake setup-file` options and the cold path does not, and 4 of 146 replayed calls disagreed. If it arrives together with the new harness, Stage 2's reproduction cannot separate harness drift from engine drift.
- Parity was replayed on the development PRs, which come from a few weeks around the turn of 2026 and use the module system. Validation spans 19 toolchains from June 2025 on. I believe the earliest predate Mathlib's move to the module system, which I did not check. The safe-cut rule and Lake's rebuild set both depend on it.
- `lean_compare_client` is not sound "immediately". A reviewed workspace rebuilds only the changed modules and the modules between them. A client snippet whose imports reach an unrebuilt dependent of a changed module mixes stale and rebuilt `.olean`s on the head side. That is the `import Mathlib` problem of Tension 2B, in the tool built to detect interface changes.

**P6. The framework port is specified as a list, and the list is incomplete.**

- Cherry-picking is not viable. 144 non-merge commits touch framework paths outside the six review directories, and 90 of them also touch review or dataset code or its tests.
- §1.1 names about 18 commits. It omits `cli/` (six new files, about 1,800 lines), `scaffolds/skills.py` and `toolkits/skills`, `toolkits/file_system`, `toolkits/code`, `tasks/task_variants.py`, `orchestration/{execution_index,pipeline,products}.py`, and `utils/file_ops.py`. The last holds the fix that stops a failed reviewed build from changing permissions through symlinks into the shared base.
- Stage 0's check is `tests/ape/` plus `tests/orchestration/`. 9 of those 27 files import review or dataset code and will not run on `ape-framework`. The scaffold tests for Claude Code containment and subscription and for the Codex relay and scaffold live in `tests/datasets/`, which the plan does not port. The scaffolds are the most rewritten framework code (about 4,850 changed lines).
- "A ~150-line generalization of `WholePRReviewTask`" hides the stack beneath it: `SoloReviewTask` (468 lines), `BasePRReviewTask` (1,257, including `lean_verify_edit` and the declaration splice) and `context_tools.py` (926).
- §1.1 item 4 puts reviewed-workspace support in the framework, and §8 puts the builder in `ape_review/workspaces.py`. Today `build_reviewed_workspace` is in the framework and calls `prepare_reviewed_sources` in `formal_math/pr_review/core.py`, one of the excluded directories. [dead-ends.md](../dead-ends.md) records the overlay code that entry point needs as 17 methods and about 409 lines.
- [dead-ends.md](../dead-ends.md) says of moving the review task base out of `src/ape/`: "Do not retry". Its cause is that `ape/tasks/__init__.py` eagerly imports the review packages. Deleting those packages removes the cause, so the dead end lifts on this branch. The plan should say so and add a test that imports `ape_review` in a fresh interpreter.
- Tagging the framework frozen on day 2 freezes a new generic task before its first caller exists.

**P7. "Read by path" does not work for `inputs/`, and `PRCase` has fields the releases do not carry.** `inputs/` is tracked on `develop` (852 files, including both releases and the roster their manifests pin). A branch cut from `main` has none of it. `input/episodes.jsonl` carries no timestamp, month, file status or declaration list. `cutoff_at` needs the pull-request store, and `review_started_at` is in the gold boundary file. `metadata` (`ai_authored`, `author_hash`) sits on the one object reviewers may read. `prepare(cases, ctx)` builds one catalogue for cases that span ten months, so either it is cut at the earliest case or it leaks for early cases. The October comparison had 215 of 367 quoted examples dated at or after the reviewed head. A new index over review bodies and issue comments also needs a rule for comments created before the cutoff and edited after it.

**P8. The size and schedule estimates are low.** On `develop` the same functions occupy about 8,900 lines before any new work: the task stack and context tools 2,789, retrieval and its gate 1,666, conventions 1,925, the ask matcher 652, the three frontends 1,196, inputs and digests 693. That excludes the Zulip store (2,408) and the pull-request store (3,598). The plan budgets 3,000–4,500 for a superset. The tools' fixes are held by tests the plan leaves behind: `tests/datasets/test_pr_review_v5_verify_tools.py` alone is 721 lines. [questions.md](../questions.md) lists what those tools did before the fixes: language-server tools dead on the `Mathlib/...` spelling for 47 Opus sessions, leaf-only matches reported as the name, deletion edits that never ran. No stage budgets generation either. A Claude run over the development set is recorded as 19–24M tokens, about one five-hour window. Scaled by PR count, 39 PRs is roughly three windows per arm and sample, which is my estimate.

**P9. Run identity.** `exclude_defaults=True` has the hole Tension 5A describes. Separately, §5.2 hashes `case_id` and `sample_index` into `reviewer_id`, so the id differs for every case and cannot group an arm. A wrapper reviewer's nested `base` run must be the same archived submission as the standalone solo arm. Otherwise the contrast compares two different drafts.

**P10. The guardrails repeat what `develop` already has.** `tests/mathlib_review/test_tree_lints.py` and `tests/datasets/test_package_boundaries.py` already forbid new scripts under `results/` that read runs by hand and already pin the import boundaries. The plan's own account is that agents went around them. A branch from `main` also drops `docs/questions.md`, `docs/dead-ends.md`, the ADRs and `GLOSSARY.md`. P1 shows what proposing without them costs. I found no S3 sync procedure in the checkout guide, and the saved reviews the audit links to live under the gitignored `.ape/`.

**P11. The decision is unrecorded.** [ADR 0002](../adr/0002-run-named-reviewers-on-episodes.md) retired this proposal eight days ago. `AGENTS.md` asks that a reversal record what was observed, what was inferred, and why it changed the choice.

#### Answers to the open tensions

| Tension | Answer |
|---|---|
| 1A | Neither. Branch `ape-framework` from `develop`, delete the six review directories, and fix the eight framework files that still name review tasks (`tasks/lean_tasks/__init__.py` has most of them). `git diff develop ape-framework -- src/ape` is then the complete, reviewable cut, and no fix can be missed. The tree can equal what a port from `main` would produce. |
| 1B | No new mechanism. Keep the review task in `ape_review` and register it with the existing `register_task`. Workers start by `fork` (`orchestrator.py:444`), so they inherit the registry. For a `spawn` start, add a `task_modules` list that the worker imports. Leave `WorkspaceAgentTask` and tool-provider hooks out of the framework. |
| 2A | (a), plus the option the plan lacks: reflink copies, measured above. Skip (c). |
| 2B | Disclose in the tool result, and add the PR's changed modules to an `import Mathlib` header. Refuse or flag a snippet whose imports reach an unrebuilt dependent of a changed module. The cache route stays gated on whether the artifacts still exist, which nobody has probed. |
| 2C | Option 1. Two documents in one server are two worker processes, so they do not disturb each other and sharing a server saves little. Cap concurrent elaborations by CPU. |
| 2D | Single-file edits only. Lean reads imports from `.olean` files on disk and does not see another document's unsaved buffer, so a cross-file edit needs a writable tree and a build. Count cross-file edit attempts in recorded sessions before building anything. This rests on my knowledge of Lean's server, not a test here. |
| 3A | Leave them out. Those tools were dead for 47 Opus sessions, and fixing them moved Opus inside noise (9, 9, 7 of 23 against 7, 7). |
| 4A | Yes. Go further: keep solo's submission schema byte-identical to today's five fields (`claim`, `suggested_fix`, `path`, `line_start`, `line_end`). The proposed `action` enum invites questions and comments, which is a prompt change to the baseline. |
| 4B | No IR. Let `intermediate` carry each reviewer's typed outputs. |
| 5A | Hash what the reviewer is given: the resolved `inputs.json` (prompts or templates, tool schemas, model, limits) plus a hand-bumped `design_version`, which `develop` already has. A new opt-in field then leaves existing arms' bytes unchanged, and a changed default changes them. |
| 5B | A per-step profile in the reviewer's config, defaulting to the arm's. Every resolved profile goes into `inputs.json`, and cost is reported per step. |
| 6A | Use the November 28 design: an independent repeat and an ordinary reread, both at equal budget. A doubled token cap is not a control. |
| 6B | Do not split it further. First count, from the saved selections, how many asks that solo missed appear in the selector's top 4. That costs nothing. |
| 7A | Calibrate single-review scoring on archived reviews before adopting it. Until then keep packets of fixed composition (one model's arms per PR) with a fixed anchor submission in each. |
| 7B | All 60 once, plus the pre-registered nested 12 for variance. A 30–40 subset chosen now is not the sealed draw. |

#### Suggested modifications, in order

1. Write ADR 0004 superseding 0002, with the observation that changed the decision.
2. Add a dated go/no-go: the new harness reproduces a saved solo review's first message and tool schemas byte for byte, the check that exists for PR 42184 at `c5474cb4`. Score similarity cannot be the test, because reviews vary between runs. If the date passes, the paper runs on `develop`'s named path.
3. Cut `ape-framework` from `develop` by deletion (1A). Port the four scaffold test files from `tests/datasets/` and repair the nine that import review code. Tag a release candidate, and tag v1 after the first full validation run.
4. Build `ape_review` by moving the working task, tools, matcher and archive code together with their tests. Do not rewrite them from the schema down.
5. Commit the two frozen releases and the files their manifests pin to the new branch (about 10 MB), verified by the manifest hashes. Carry `docs/questions.md`, `docs/dead-ends.md`, the ADRs and `GLOSSARY.md`, and keep the lookup rule in the new `AGENTS.md`.
6. Start on the cold Lean path with Mathlib's options applied and the existing workspace key, so the 105 built workspaces are reused. Bring the persistent server in afterwards behind a flag, with a replay on validation PRs from at least four toolchain periods. Drop the farm from the critical path.
7. Build one frozen `cases.jsonl` per set from the release and the pull-request store, with a hash. Move reporting metadata out of `PRCase`.
8. Replace §6.2 with at most two treatment arms. For each, state the closest recorded result, the largest gain it could add, and a threshold fixed before the run. Share the solo draft across arms, and use the two equal-budget controls.
9. Add the missing evaluation work as stages with owners: ask gold for the sealed set, a blind rule for any diagnostic split, matcher calibration, the human audit, a post-cutoff row, and one model under two scaffolds.
10. Make scored tables buildable only from harness archives: `score` refuses a submission that has no `inputs.json` digest written by `run`.
11. Re-derive the validation pin from the release, drop 33057, decide the two failed builds, and write a per-PR ledger of what has been read.
12. Add a run budget in sessions, tokens and five-hour windows for validation and for the sealed set, including matcher sessions.

---

## 11. Codex review of the submission plan · 2026-12-03

I would approve extracting a small submission artifact and change the first milestone. A researcher should be able to unpack the artifact on another machine, see exactly what a baseline reviewer was given, and reproduce one paper table from its accepted reviews and saved judgments. The current named-review path already supplies much of that contract. I would keep it available for the paper, extract the minimum path that passes this test, and tag the framework after a real caller exercises it. The reference set and scoring protocol need attention before either the new verifier or the full reviewer matrix.

### What the cleanup must preserve (§§0, 1, 8)

**Use a changed study as the test of simpler architecture.** At `6752744a` I counted 139 Python modules with a `__main__` guard and 55 distinct sets of top-level keys in 224 tracked config YAMLs. Optional fields alone can produce different key sets. Trace one study to measure what a researcher actually has to learn. In the active code, `composition.run_whole_pr` already constructs a `ReviewRequest`, calls `runner.review_episode` and reopens the accepted submission. The convention study uses the shared runner and archive reader too. A second pass needs one additional operation. It selects an accepted draft by episode, arm and sample, gives it to another reviewer, and makes the accepted child available for scoring. Give that operation one owner. Require the same command to work with a different parent, head and reading. The old pilot driver already called the CLI while duplicating sample selection and rescoring. A file-count or script-location gate would still allow that failure. [Composition caller](../../src/mathlib_review/review/composition.py) · [Convention study](../../src/mathlib_review/review/study.py) · [Pilot handoff](../guides/checkout-and-runs.md#preparing-a-pilot-or-evaluation)

**For the framework freeze, select behavior and tests together.** Three fixes worth explicitly carrying from `main..develop` are per-session Claude relay addresses (`196d9485`), Codex event lines larger than 64 KiB (`1579fd45`), and Responses message phase preservation through both relays (`e9cdedfb`). Their tests extend into `tests/datasets/`. I favor small, traceable ports from pinned revisions for the submission slice. Whichever branch direction is used, install the framework in isolation, run one upstream task, then install the review package and reconstruct its task in a fresh worker and a nested execution. The parent CLI’s registry survives Linux `fork` and disappears under `spawn` unless the child loads the registration. Use the existing task registration with a named installed provider loaded before reconstruction. A second concrete task can establish which parts of `WorkspaceAgentTask` merit generalizing. [Eager task imports](../../src/ape/tasks/lean_tasks/__init__.py) · [Worker start methods](../../src/ape/orchestration/orchestrator.py) · [Claude regressions](../../tests/datasets/test_claude_code_containment.py) · [Codex regressions](../../tests/datasets/test_codex_scaffold.py)

**Make the artifact portable.** The worktree helper skips files tracked on `develop`, including the proposed releases. The existing S3 blob store serves immutable Lean artifacts. A new clone also needs the accepted reviews and judge decisions behind a paper table. Publish a versioned bundle or pinned checkout for each required input, with content hashes, toolchain versions and one replay command. Test report reconstruction without lab paths, the shared editable install or provider credentials. After preview, use a local provider to exercise dispatch, acceptance and scoring through the public commands. [Worktree setup](../../.claude/worktree-setup.sh) · [Lean blob store](../../src/ape/toolkits/execute/lean/core/blob_store.py) · [Portable replay starting fixture](../../results/pr_review_v5/probes/named-episode-review-2026-11-25/README.md)

### Which data the paper can make claims about (§§3–5, 7)

- **Give the reference its own production step.** Both releases declare episode boundaries as their gold artifact. The small validation scorer separately joins raw feedback to two readers’ agreed ask IDs. Its extractor explicitly refuses test PRs. Freeze the maintainer roster, round boundary, treatment of questions and replies, source event IDs and exact reviewed patch on validation. Apply that procedure in an evaluator-only step on test, with the planned human confirmation. Make a missing reference block scoring. Only a completed reference can establish zero asks. The existing validation export contains 102 inline comments, 26 issue comments and 16 review bodies. Of the 30 agreed small-validation asks, two are issue comments. An inline-only source would omit both of those asks. The 77/124 figure in §3 needs its own dated source population, and a recovery claim needs a reviewer comparison. [Release manifest](../../inputs/pr_review_v4/releases/val-2025-06-2026-03-v1/manifest.json) · [Feedback extractor](../../src/mathlib_review/analysis/probes.py) · [Validation feedback](../../results/pr_review_v5/probes/model-gap-val-small12/feedback.json) · [Agreed asks](../../results/pr_review_v5/probes/model-gap-val-small12/asks.json)
- **Keep the sampling strata in the estimator.** The sealed test draw contains 50 main-stratum PRs, including two with recorded AI evidence, plus ten additional AI-stratum PRs. Report the main-draw estimate with those two PRs included. Report the enriched stratum separately. An unweighted average of all 60 overrepresents the enrichment as an estimate of ordinary Mathlib traffic. Describe unflagged PRs as having no recorded AI evidence. Apply the sealed replacement walk for a Lean error in a changed file, and record infrastructure failures separately. Quiet PRs contribute to burden and have undefined per-PR recall. For validation, #26718 and #36648 in the candidate list already supplied worked design examples. Record generation exposure, reference inspection and design use separately per head. Both draws cover the same months, so a claim of later-period transfer needs separate evidence. [Draw](../../inputs/pull_requests/evaluation/eval-2025-06-2026-03-v1/draw.json) · [Sampling and replacement rules](../../inputs/pull_requests/evaluation/eval-2025-06-2026-03-v1/spec.json) · [Worked validation cases](../research/industrial-review-harness-internals-2026-11-24.md)
- **Keep provenance in the case and the cutoff in the study.** All 60 validation titles are marked current and unverified. Of the descriptions, 41 are review-time verified, 14 were withheld for post-edit risk and five are marked absent. Plain strings erase those distinctions. Carry the episode’s full head, base, patch digest and provenance. Give AI and exposure metadata to reporting. The November replication used PR opening as its history cutoff and gave solo and automatic the same search access. Switching the cutoff to commit time or giving only the steward richer search changes the treatment. Gate the actual revision of each source text and exclude withheld targets and references to them before induction, indexing and caching. Prove a deployable arm runs with gold physically unavailable. Isolate reference-informed selection from that path. Use a late comment embedded in an early PR’s catalogue as the leakage test. [Episode inputs](../../inputs/pr_review_v4/releases/val-2025-06-2026-03-v1/input/episodes.jsonl) · [Replication settings](../../configs/studies/october-conventions-validation.yaml) · [Excerpt eligibility](../../src/mathlib_review/retrieval/excerpts.py) · [Shared-history decision](../adr/0001-shared-history-for-review-comparisons.md)

### Which review is accepted, resumed and scored (§§4–6)

Preserve the rendered solo brief, submit schema and tool grants for the historical baseline. Today the named reviewer has hover, goto and goal tools, and its submission accepts an overall message as well as the ordered findings. Removing the tools or exposing `action`, `fallback` or `patch` defines a new baseline. Archive the message and original locations. Keep typed check records and traces on the research side. On #42184 the guided reviewer submitted two requests and its verified projection contained zero. A replay must return both. An edit that appears only in the trace should receive zero author-facing credit. The two cases already justify a small evidence record without a general annotation blackboard. [Submission contract](../../src/ape/tasks/lean_tasks/formal_math/review/whole_pr.py) · [Tool grants](../../src/mathlib_review/review/inputs.py) · [#42184 replay](../../results/pr_review_v5/probes/named-episode-review-2026-11-25/README.md)

Keep three identities. A **reviewer** identifies its versioned behavior and each used role’s resolved model, route, prompt, tool implementation and limits. A **generation** adds the episode and patch, workspace/toolchain, granted history or selected packet, parent submission digest and sample. A **reading** adds the reference, rubric, reading budget and judge route to an accepted output. In a local reproduction of §5A, both an effective default of four leads and a default of five serialized as `{}` under `exclude_defaults=True`. Hash the effective settings and let a study supply role-specific profiles. A retry that draws another model response or a server cap that selects a different verifier can affect outcomes. Record the policy and the path taken. Scope a sampled-stage cache to its intended repetition. [Stage-specific profile example](../../configs/studies/ledger-critic.yaml) · [Input pins](../../src/mathlib_review/review/inputs.py)

Keep ADR 0003’s recovery behavior when changing the archive format. Two write-once files can leave a paid, accepted attempt stranded between them. Test interruption at that point, two concurrent resumes, an altered evidence file, and an accepted empty review. Five focused local tests passed on the existing implementation during this review, covering credential-free recovery, accepted empty versus failed submissions, matcher-input replay and rejection of a substituted release patch. An explicit read-only importer can make historical archives scoreable after verifying their original seals, including runs that legitimately predate `inputs.json`. [Archive decision](../adr/0003-named-run-inputs-beside-generation-record.md) · [Regression tests](../../tests/mathlib_review/test_named_reviewers.py)

### What Lean actually verifies (§§2, 3)

The 2,071 to 994 seconds were spent in **146 Lean calls across 12 sessions**. Applying that ratio to the reported 20–51% compile share gives an estimated **1.12–1.36× end-to-end speedup** if all other time stays fixed. The logs also show 943, 6,406 and 21,379 farm links on the three tmpfs cases. The deployment mount currently reports NFS 4.2. The read-only preflight found **48/60 validation workspaces ready** and **0/60 test workspaces ready, with all 60 test bases built**. Start validation on the existing verifier. Benchmark full copies, reflinks and farms on representative builds on the target mount, including base integrity after interruption, deletion and rename. Measure queue time and memory across real worker processes before sharing a mutable server. Competing edits to a single shared document still need a contention measurement. [Replay totals](../../results/pr_review_v5/probes/lean-build-2026-10-03/sessions_analysis.txt) · [Farm and concurrency measurements](../../results/pr_review_v5/probes/lean-build-2026-10-03/README.md) · [Preflight](../../src/mathlib_review/release/prebuild.py)

I tested **2D** in a temporary two-module project on Lean 4.26.0. I built `A` with `oldValue`, renamed it to `newValue` in an unsaved editor buffer and waited for the exact document version. `A` had zero errors. A newly opened `B` containing `import A` and `example : Nat := newValue` reported “Unknown identifier” with dependency building disabled. The identical client compiled after saving and rebuilding `A`. Ship single-file edit verification first. A multi-file patch needs its own rebuilt imports to earn a verified result. For **2B**, preserve the *exact client text* on both revisions. On #33321 an explicit module import succeeds where `import Mathlib` fails. Auto-inserting it would answer a different question. Return an inconclusive result on incomplete import coverage, and report any modified query as a separate witness. Replay against a full-file cold check with the same options and axiom policy before comparing warm timings. [#33321 compiler output](../../results/pr_review_v5/probes/lean-build-2026-10-03/aggregator_33321.txt) · [Strict-wait replay](../../results/pr_review_v5/probes/lean-build-2026-10-03/replay_sessions.py)

### A smaller experiment with an interpretable result (§§6, 7, 9)

1. **Choose one mechanism and its control.** In filtered Sol run `r2ddfcbd11dca3368915a` on #32875, a concrete Portmanteau edit compiled and none of the four filed findings mentioned that file. On filtered #29842 Sol filed the shorter `lim_zero` proof. Use both fixtures to test what “compiled and dropped” counts. Record the invocation, exact edit, outcome and its link to the filed request. Repeated variants and as-is compiles can inflate the count. For reconciliation compare the same accepted parent with an ordinary reread and a fresh independent solo pass, with the same incremental budget and final selection rule. For a scout, hold source, search grants and final reviewer fixed while changing delivery. Non-syntactic leads can carry a precedent or client witness. #41930 had a demonstrated API break and a maintainer ask about the reason for the rename. Use a PR with zero recorded asks for the quiet control. [Filtered findings and transcripts](../../results/pr_review_v5/probes/convention-scope-2026-11-24/filtered-missed-asks.md) · [#41930 and matched controls](2026-11-28-review-critique.md)
2. **Judge the actual reading budget.** The historical depth analysis credits the *one best finding* cited by an uncapped judge. An ask whose best match is seventh could already be addressed by the second finding. Score the actual ranked prefix for each reported budget, with traces, later findings, diagnostic tags and arm names hidden. Freeze whether the overall message is shown. Use both issue and resolution rubrics and preserve credited indices. One flip in a single 38-ask reading is **2.63 percentage points**. Replace the two-PR “drift <2%” gate with per-ask disagreement on a frozen calibration set and blind human review of agreements and misses as well as deltas. Compute paired intervals by resampling PRs within the draw strata, keeping arms, asks and repetitions together. Report generation variance separately from repeated readings. For factual soundness, count checkable, refuted and inconclusive claims with their denominators. A failed proposed patch can coexist with a correct concern. [Historical depth calculation and its limitation](../../results/pr_review_v5/probes/one-reviewer-table-2026-10-10/inspect_reading_depth.py) · [Matcher contract](../../src/mathlib_review/judge/ask_matching.py)
3. **Decide what to cut before spending.** Five arms × three profiles × 30–40 PRs means **450–600 arm-by-PR outputs** for one sample before scout, merger, judge or repeat sessions. Have `plan` expose reused artifacts, outstanding calls, total caps and a pilot-based time estimate. My proposed first-week gate is the portable #42184 replay, a second head including an accepted empty review, and independent rescoring with generation disabled. Then run one validation comparison with a predeclared primary budget and burden criterion. Freeze both the matched baseline and treatment for the same 60 sealed heads and preselect any repeat subset. If validation is inconclusive, report the paired estimate, uncertainty and burden under the frozen protocol. Protect time for human calibration and writing by cutting exploratory arms and model tiers first. The official deadlines are January 14 for the abstract and January 22 for the paper, both Anywhere on Earth. [Existing replay commands](../guides/checkout-and-runs.md#run-and-score-one-reviewer) · [Official ICML 2027 dates](https://icml.cc/Conferences/2027/Dates)
