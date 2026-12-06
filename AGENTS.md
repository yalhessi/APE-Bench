# APE-Bench: `ape-review`

This fork studies how to review a Mathlib PR that already compiles: what a maintainer would ask the
author to change, and why. AI-generated PRs are an intended use case; keep them labelled and
included by default when building datasets.

## Two halves, one direction

- **Core tool**: `src/ape_review/` outside `bench/`. Reviews a live or frozen PR with no gold in
  reach: `PRInput` in, `Review` out. Runs on the frozen `ape` engine (`src/ape/`), which imports
  nothing from `ape_review`.
- **Benchmark**: `src/ape_review/bench/`. The only code that reads gold (maintainer asks, strata).
  The core imports it nowhere; the CLI's `study` commands load it inside their function bodies.
  `tests/ape_review/test_isolation_and_lints.py` enforces both directions.
- Every scored review comes from a sealed run directory (`inputs.json`, `review.json`,
  `archive.json`) written by `ape-review`. The scorer refuses anything else.

## Before proposing an experiment

Look up the closest previous result in `docs/questions.md` and stopped approaches in
`docs/dead-ends.md`, then follow the entry to its saved run. Status lives in
`docs/PROJECT-STATUS.md` and `docs/plans/STATUS.md`.

When a proposed change rests on a diagnosis (say, "the reviewer withheld a finding"), name an
observation that tells the candidate explanations apart, and check it on a saved case before
building. When a case changes a project decision, record what was observed, what was inferred and
why the choice changed; keep an unresolved explanation in its investigation, open to challenge.

## How to tinker: vary one axis

| To vary | Edit | Then |
|---|---|---|
| A prompt's wording | `prompts/*.md` (plain Markdown, `{{name}}` and `{{#flag}}` sections) | the prompt digest changes the `reviewer_id` |
| A reviewer's settings | its arm's `config:` in `configs/studies/<study>.yaml` | each setting is a field of the reviewer's config class |
| A reviewing strategy | a new `src/ape_review/reviewers/<name>.py`, `@register_reviewer`, imported in `reviewers/__init__.py` | steps go through `ctx.agent`, `ctx.cache`, `ctx.load_parent_review()` |
| The model | `configs/models/<name>.yaml` | list it under the study's `models:` |
| The harness | `configs/scaffolds/<name>.yaml` (`ape_agent`, `claude_code`, `codex`) | list it under `scaffolds:`; run models x scaffolds as a factorial |
| The cases | `configs/cases/<name>.yaml` (frozen JSONL + sha256, gold, strata, cutoffs) | point the study's `cases:` at it |
| A wrapper over an arm | an arm with `parent_arm:` | it reads the parent's sealed review, never a new draft |
| The tools granted | the reviewer's `enable_*` flags; tools themselves in `src/ape_review/tools.py` | search stays behind the cutoff gate |
| Scoring | `scorer:` in the study (rubrics, budgets, matcher); `prompts/match_<rubric>.md` | `@k` reads the true first `k` findings |

```
# Each pass: the same commands, different configs.
ape-review study plan   <study>          # matrix, cache state, estimate, pool, workspace blockers
ape-review study run    <study> --mock   # zero-spend pass through the real path
ape-review study status <study> --mock   # cached and outstanding by model × arm, readings, report
ape-review study score  <study> --mock   # resumes: packets already read are skipped
ape-review study report <study> --mock   # against the study's baseline_arm
ape-review pr --case-file cases.jsonl --case-id <id> --reviewer solo --model <m> --scaffold <s> --mock
```

A study owns `.ape/ape_review/studies/<study_id>/` (plan, live status, `cells/` links into the
shared run archive, judge traces, `readings.jsonl`, `report.md` and `report.json`; layout in
`src/ape_review/bench/study_dir.py`) and its worker pool (the study's `execution:` block; it enters
no identity). Wrappers start as soon as their own parent is sealed.

A new variation is a config, prompt or reviewer run through this harness. Probe drivers, scripts
under `results/`, and subagent reviews or judgements scored outside the archive all bypass the
identities and the seal, so their numbers never join a table.

## Designing a change

Trace the closest existing caller to the module that owns the behaviour, extend the owner, and
exercise the change through the caller (and `--mock`). Add a CLI command only for an operation a
researcher invokes directly. When preparing a pilot or handing off a run, follow
[checkout and run procedures](docs/guides/checkout-and-runs.md#preparing-a-pilot-or-evaluation).

Follow the Research Promotion Ladder when moving a variation into the tool. Core and benchmark
infrastructure need an independent opposite-vendor review on both Standards and Spec before merge.

## Working in this checkout

- Active branches: work on `ape-review` (this main checkout, or a topic worktree based on it) for
  the review tool, configs, and studies; work on `ape-framework` (`.claude/worktrees/ape-framework`)
  for `src/ape/` engine and scaffold changes, then merge into `ape-review`. `develop` is frozen as
  a read-only historical lab notebook (ADR 0004, parked in `.claude/worktrees/develop-legacy`).
  Worktrees share data stores and the Python environment
  ([checkout and run procedures](docs/guides/checkout-and-runs.md)).
- Tests: `PYTHONPATH=$PWD/src:$PWD ape/bin/python -m pytest tests/`. Lint: `ruff check src/ape_review tests/ape_review`.
- Small logical commits with explicit paths. Enable the shared hook once per clone with
  `git config core.hooksPath .githooks`: it keeps `src/` and `results/` in separate commits,
  keeps scripts out of `results/`, and flags commits past 400 net Python lines.
- Ask before pushing, rewriting published history or deleting branches. API-backed generation,
  ingestion and judging (`--execute`) are user-run: hand over the complete command and run the
  `--mock` pass here.

## Pointers

- Use the [coding standards](CODING_STANDARDS.md) when implementing or reviewing a change.
- For issues and specs, see the [issue tracker](docs/agents/issue-tracker.md) and
  [triage and stage labels](docs/agents/triage-labels.md).
- Naming a concept or revisiting a design decision: [domain documentation](docs/agents/domain.md).
- Architecture of this branch: `docs/plans/2026-12-03-fresh-ape-review-architecture.md`.
