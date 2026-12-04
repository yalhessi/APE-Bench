# Coding standards for ape-review

## Extend the owner

Trace a real caller into `src/ape_review/` and put the change in the module that owns
the behaviour. Give callers one operation that handles the whole decision. A pass-through
wrapper, an unused extension point or a separate probe script leaves that decision elsewhere.
Aim for at most about 400 net `src/` lines per ticket. Split larger changes at a boundary
where each part can be exercised through its existing entry point.

## Keep gold out of the review

Core review code must run with gold physically absent. Keep gold, rubrics and all
`bench/` imports inside the benchmark. Only the CLI's study commands wire it in locally.
Core file loaders must reject gold-bearing files, including extra fields in otherwise
valid inputs. Editing the frozen engine in `src/ape/` requires explicit approval.

## Preserve identities and evidence

A registered reviewer's config fields and defaults participate in historical identities.
For a prototype, register a new reviewer and config. Preserve the existing field set and defaults.
When touching identity or config code, pin concrete `reviewer_id` and `generation_id`
hex hashes for existing inputs in tests so an accidental identity change is visible.

Read each evidence file once with `read_bytes()`. Hash and parse those same bytes.
Use the verified sealed archive as the authority when mutable run metadata disagrees.
Give `--mock` and `--execute` separate artifact locations so neither can satisfy the other's lookup.

## Respect the shared server

The shared asyncio loop serves every worker. Move heavy synchronous NFS, workspace,
catalogue and `fsync` operations into `asyncio.to_thread` or a bounded pool.
Bound subprocess concurrency and reap whole process trees on completion, failure and cancellation.

This is a collaborator's Linux server with Kerberos NFSv4.2 and about 50 GB of home quota.
Reuse the shared workspace and data links. Never copy multi-GB workspaces to `/tmp`,
`/data/local` or `~`.

## Research Promotion Ladder

- **Tier 0 — prompt/config.** Change only `prompts/*.md` or `configs/` and exercise the
  variation through the CLI with `--mock`.
- **Tier 1 — experimental strategy.** State the stage gate up front, such as offline
  `study selection` or a dev replication. Keep the strategy on its topic branch and
  worktree until it passes. If it fails, record the result in `docs/dead-ends.md` and leave it unmerged.
- **Tier 2 — core/bench infrastructure.** Merge into `ape-review` only after `pytest` and
  `ruff` pass and an independent reviewer from the opposite vendor completes both
  **Standards** and **Spec** against the change and its issue or brief.
