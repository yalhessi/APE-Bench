# APE Framework

Standalone Autonomous Proof Engineering (APE) harness, Lean verification/retrieval services,
and agent scaffolds (`ape_agent`, `claude_code`, `codex`) over upstream APE-Bench.

## Contract

- `src/ape/` imports nothing from external task packages or dataset builders
  (`tests/ape/test_framework_isolation.py` enforces this boundary).
- External task packages register via `ExecutionConfig.task_modules` so worker processes
  discover them without modifying `src/ape/`.
- Run framework tests with:
  `PYTHONPATH=$PWD/src:$PWD ape/bin/python -m pytest tests/ape tests/orchestration tests/cli`
- Ask before pushing, rewriting published history, or deleting branches.
