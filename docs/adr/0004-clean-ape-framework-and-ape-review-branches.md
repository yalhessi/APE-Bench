# ADR 0004: Clean `ape-framework` and `ape-review` branches (superseding ADR 0002)

*2026-12-03. Supersedes [ADR 0002](0002-run-named-reviewers-on-episodes.md).*

## Observation

On 25 November 2026, ADR 0002 retired an in-repo fresh-package proposal (`v6`) in favor of reorganizing inside `src/mathlib_review/` on `develop`. Within one week of that decision:

1. Three overlapping execution frontends (`study.py`, `reviewers.py`, `composition.py`) and **two mutually incompatible YAML schemas inside `configs/studies/`** landed beside `runner.py` (2,559 lines) and `cli.py` (1,312 lines, 55 leaf commands).
2. `WholePRReviewTask` inherited through a 1,725-line legacy stack (`BasePRReviewTask` → `SoloReviewTask` → `WholePRReviewTask`), explicitly disabling inherited fields (`system_prompt_file: None`, `finding_budget: 0`, `review_notes: False`), while `src/ape/`, `src/mathlib_review/`, and `src/datasets/` remained locked in a K3 circular dependency.
3. Agents continued bypassing the canonical harness with probe scripts (15 new `.py` and 4 `.sh` files under `results/pr_review_v5/probes/` since Nov 24) and off-harness Codex subagent runs (`whole-pr-choice-pilot-2026-11-27`, `whole-pr-design-candidates-2026-11-27`).
4. Duplicate, subtly divergent prompt/input definitions across legacy paths eroded trust in historical measurements—including cases where maintainer hints or post-cutoff examples entered prompts undetected.

## Inference

Reorganizing *inside* `develop`'s 230k-line, five-generation tree cannot break the additive-bloat cycle: historical compatibility checks, frozen v1–v4 task hierarchies, and research/gold artifacts sitting beside reviewer code systematically pull every new feature back into legacy glue. Furthermore, the end goal is a **clean, auditable, deployable Mathlib PR review tool** whose core is structurally incapable of reading ground truth and whose prompts, conventions, models, scaffolds, and reviewer strategies are easy to inspect and tinker with.

## Decision

1. **Leave `develop` untouched** as the complete historical lab notebook (preserving git history, `docs/questions.md`, `docs/dead-ends.md`, and earlier ADRs).
2. **Cut `ape-framework` from `develop` by deletion**, removing all Mathlib PR review and custom dataset layers (`formal_math/{review,pr_review,pr_review_v2,pr_split,pr_shared,reviewed_proof_engineering}`, `src/mathlib_review/`, custom `src/datasets/{pr_review*,pull_requests,zulip,legacy}`, `configs/`, `results/`, `inputs/`) while preserving all verified APE framework fixes (LLM providers/pricing, Responses API carryover, local reasoning preservation, modern Claude Code & Codex scaffolds, `run_subtasks`, strict `resolve_task_config`, `PacketSessionTask`, and scaffold regression tests). Add a clean `task_modules` worker-import hook so external task packages register without `ape` importing them.
3. **Branch `ape-review` from `ape-framework`** to build a fresh, standalone `src/ape_review/` package (~2,500–3,500 LOC) with a hard AST-enforced boundary between the **deployable, gold-free review tool** (`ape_review`) and **downstream benchmark evaluation** (`ape_review.bench`). Port behavioral edge-case *tests* from `develop`, not legacy `mathlib_review` modules.

Full locked specification and preserved Claude/Codex reviews: [2026-12-03-fresh-ape-review-architecture.md](../plans/2026-12-03-fresh-ape-review-architecture.md).
