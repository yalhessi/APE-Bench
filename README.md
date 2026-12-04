# APE-Review (`yalhessi/APE-Bench`)

Mathlib PR review tool and reproducible evaluation harness built on the clean [`ape-framework`](https://github.com/yalhessi/APE-Bench/tree/ape-framework) engine over [APE-Bench](https://arxiv.org/abs/2504.19110v3).

Given a Mathlib PR that already compiles, what would a maintainer ask the author to change, and why?

## Repository Layout

- **`main`** — Upstream APE-Bench reference snapshot.
- **`ape-framework`** — Clean standalone APE engine (`src/ape/`), Lean verification/retrieval services, and scaffolds (`ape_agent`, `claude_code`, `codex`) with zero review/benchmark imports.
- **`ape-review`** *(this branch)* — Standalone, gold-free PR review tool (`src/ape_review/` outside `bench/`) plus downstream benchmark evaluation (`src/ape_review/bench/`). AST-enforced isolation guarantees the core reviewer never touches gold.

## Setup

Prerequisites: Python 3.10+, Git, and [Lean 4 / elan](https://leanprover.github.io/lean4/doc/setup.html).

```bash
git clone -b ape-review https://github.com/yalhessi/APE-Bench.git
cd APE-Bench
python -m venv ape && source ape/bin/activate
pip install -e .
git config core.hooksPath .githooks
```

Verify the local installation with zero API spend:

```bash
PYTHONPATH=$PWD/src:$PWD pytest tests/ape_review tests/cli
ruff check src/ape_review tests/ape_review
```

## Quick Start

### 1. Review a single PR (gold-free core tool)

```bash
# Dry run through the full pipeline (no API spend)
ape-review pr --case-file data/ape_review_sets/nov10/cases.jsonl \
  --case-id mathlib4#28649@d44c2a8887c5 \
  --reviewer solo --model opus_5_5 --scaffold claude_code_sub --mock

# Live review (requires model credentials and a prepared workspace)
ape-review pr --case-file <cases.jsonl> --case-id <case_id> \
  --reviewer conventions --model <model> --scaffold <scaffold> --execute
```

### 2. Run and evaluate a comparative study (benchmark)

Studies live in `configs/studies/*.yaml` and seal every review under a content-addressed `generation_id` in `.ape/ape_review/runs/`. A mock pass uses `runs/.mock/<generation_id>/` and keeps its study files in `studies/.mock/<study_id>/`. Use `--mock` on `plan`, `run`, `status`, `score`, and `report` to follow that pass.

```bash
ape-review study plan      <study>          # matrix, cache state, token/cost estimate, workspace readiness
ape-review study status    <study>          # cached vs outstanding by model x arm
ape-review study run       <study> --execute
ape-review study score     <study> --execute
ape-review study report    <study>          # blind-judged metrics against baseline_arm
ape-review study selection <study>          # offline convention-selection attrition scorecard ($0 spend)
```

## Contributing & Architecture

- [AGENTS.md](AGENTS.md) — Core/benchmark boundary, how to vary one axis cleanly, and run commands.
- [CODING_STANDARDS.md](CODING_STANDARDS.md) — Codebase invariants and the Research Promotion Ladder.
- [docs/plans/2026-12-03-fresh-ape-review-architecture.md](docs/plans/2026-12-03-fresh-ape-review-architecture.md) — Locked architecture specification.
- [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md) & [docs/agents/triage-labels.md](docs/agents/triage-labels.md) — GitHub Issues workflow and `stage:*` labels.
- [GLOSSARY.md](GLOSSARY.md) & [docs/adr/](docs/adr/) — Shared terminology and architectural decision records.
