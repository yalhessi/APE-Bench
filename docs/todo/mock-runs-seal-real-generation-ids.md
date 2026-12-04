# A `--mock` study run seals its mock reviews under the real generation ids

*Found 2026-12-04 on branch `ape-review-selection-oracle`, while checking `nov10_four_arm_oracle`
with `--mock`. No spend, nothing touched in the shared archive.*

## Observed

`ape-review study run nov10_four_arm_oracle --mock --archive-root <scratch>`, where `<scratch>`
held links to the 80 sealed `nov10_two_model_repl` runs, sealed the 20 `conventions_oracle` cells
as mock reviews (trace model `mock`). `study status` against that archive then reported
**100/100 cached, 0 outstanding**. Read against the shared `.ape/ape_review/runs/`, the same
command would have marked the 20 cells done: a later `study run --execute` would skip them, and
`study score` would judge the mock reviews.

## Why

`config.run_inputs` has no mode, so a mock and a real generation of a cell share one
`generation_id`, and `runtime.review_archived` seals either under it. `bench.study.archived_in`
accepts any sealed, accepted archive. (Shared steps are safe: `step_scope` keys them by mode.)

## Workaround in use

Run `--mock` passes against a scratch `--archive-root` (links to the sealed runs keep them cached).

## Candidate fixes, untested

- Seal a mock run under a mock-only root (e.g. `<archive_root>/.mock/`), so `archived_in` never
  sees it.
- Or have `archived_in` refuse an archive whose trace is all `model: mock`, and `review_archived`
  refuse to reuse one in an `--execute` run.

Check first which existing archives, if any, already hold mock reviews under real ids.
