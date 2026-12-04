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

## Cause before the fix

`config.run_inputs` has no mode, so a mock and a real generation of a cell share one
`generation_id`, and `runtime.review_archived` seals either under it. `bench.study.archived_in`
accepts any sealed, accepted archive. (Shared steps are safe: `step_scope` keys them by mode.)

## Resolution on `fix-mock-archive-ids` (Refs #17)

Mock generation and scoring use `<archive_root>/.mock/<generation_id>/`. Mock study files,
including cell links and readings, live under `<studies_root>/.mock/<study_id>/`.
Keeping the same generation IDs preserves both historical Nov10 matrices. Use `study status
<study> --mock` to inspect the mock pass. Plain `study status` reports real cache coverage.

The archive records `mock: true` in the sealed inputs of new mock reviews. For older seals,
a step whose model is `mock` identifies a mock review. Real planning treats it as outstanding.
Real generation and scoring refuse it and print its path before dispatch. The shared archive
audit verified 106 accepted seals and found zero with mock provenance.

The scratch replay used the current four-arm oracle config and links to the replication's 80
real seals. Sixty cells overlap. The real plan showed **60 cached, 20 outstanding** before
and after generating all 80 mock reviews. A second mock run reused **80/80**. Against the
shared real archive, both Nov10 plans verified **80/80** at their pinned generation IDs.
