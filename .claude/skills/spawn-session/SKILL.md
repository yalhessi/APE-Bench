---
name: spawn-session
description: Hand a GitHub issue or written brief to a background Claude or Codex worker. Use for requests like "spawn a session for <todo>", "start phase 1 in a fresh session", or "hand this thread off", and to monitor the worker, review its branch against standards and spec with the opposite vendor, or finish the worktree.
---

# Spawn a session

Check `git worktree list`, `spawn.sh status` and the topic's commits before starting a second
worker. For research threads, check `docs/dead-ends.md` and put the stage gate in the issue or
brief. Include the reading list, deliverable and condition for stopping. The worker gets this
text and the repo instructions. It has no access to the planning conversation.

## Start and monitor

Run from any checkout of the repository. Each topic names one branch, worktree and worker.

```bash
spawn="$(git rev-parse --show-toplevel)/.claude/skills/spawn-session/spawn.sh"
"$spawn" start selection-gate --issue 42 --runner codex --base ape-review
"$spawn" start catalogue-io --brief docs/todo/catalogue.md --model claude-sonnet-5-5
"$spawn" status
"$spawn" wait selection-gate
"$spawn" report selection-gate
```

- Supply `--issue N`, `--brief FILE`, or both. An issue supplies its title, labels and body
  through authenticated `gh` and adds `Refs #N` to the worker's commit instructions.
  `APE_GH_REPO` overrides `yalhessi/APE-Bench`.
- `start --base` defaults to `ape-review` for new branches. `review --base` defaults to `ape-review` when available, then `develop`.
  An existing topic branch or worktree is reused. A live worker owns its worktree, and `APE_SPAWNED_BY` blocks recursive starts.
  Workers commit on their topic and hand back hashes, measurements and open decisions.
  Paid runs require the user's authorization for the exact command.
- **Claude** is the default. `spawn.sh defaults` shows the parent transcript's model, effort
  and permission mode. Override with `--model M --effort E --permission-mode P`. Supply all
  three when starting without a Claude transcript. Background `auto` and `bypassPermissions`
  require prior opt-in in the Claude CLI. An interactive permission prompt can stall a worker.
- **Codex** runs detached with `codex exec`. It uses its configured model and effort unless
  given `--model M` or `--effort E`. Workers and reviews default to `--sandbox danger-full-access`
  because bubblewrap fails here with `RTM_NEWADDR: Operation not permitted`. Select
  `--sandbox read-only` or `workspace-write` on hosts that support it.
- `report` and `wait` take the topic or printed ID (a unique prefix works). Run `wait` in the
  background for a completion notification. It exits silently with code 0 when the worker
  finishes or Claude stops being busy. Use `report` for the final message or failure diagnostic.
- For a Claude worker, use `SendMessage` with `to: "<topic>"`, `notify_when_idle: true` and
  no message for a one-shot summary. With different parent and worker permission modes the
  notice can appear only in the log, so keep the background waiter.
- VS Code lists a Claude session in the window opened on its worktree. To continue the session
  there, run `claude stop <id>` first so only one process writes the transcript.
- State for the latest worker per topic lives under the main checkout's ignored
  `.claude/worktrees/.spawn-state/<topic>/`. Codex writes its log, final message and exit code there.
  Claude keeps its native transcript. Its metadata points there when available and uses
  `null` for the exit file. Use `claude logs <id>` or `claude attach <id>` for live access.
  Both runners consume the account's model allowance. A detached process can still die when
  the login session scope is torn down. Use the [run procedures](../../../docs/guides/checkout-and-runs.md)
  for a job that must survive a restart.

## Review a branch

Choose the vendor opposite the implementer. The default Codex reviewer suits Claude-authored
work. Pass `--runner claude` for Codex-authored work. Give a Tier 2 review its issue or brief.

```bash
"$spawn" review catalogue-io --brief docs/todo/catalogue.md
"$spawn" review selection-gate --issue 42 --runner claude --out /path/to/review
```

Both axes read the same merge-base diff. Reviewing the current HEAD includes staged, unstaged and untracked
changes. Another commit gets a temporary detached checkout at its exact tip.
`--model M` and `--effort E` apply to both reviewers.

**Standards** checks the repo rules and Fowler smell baseline. **Spec** checks the issue or
brief. They run concurrently as fresh sessions. Omit both spec sources for a Standards-only
pass. Claude uses `dontAsk` with only Read, Glob and Grep. Codex receives explicit read-only instructions.
On this host its default sandbox gives the process filesystem write access.

The command prints both sections, saves each raw response and diagnostic log, and reports
each failed axis with its exit code. The default output lives in `.spawn-state/reviews/<branch>-<timestamp>-…/`.
`--out DIR` selects another location. A fresh subdirectory preserves any earlier report there.

## Finish

Read the report and verify the commits, then run `"$spawn" finish <topic>`. It stops the worker,
removes the worktree and clears its launcher state. The branch and its commits remain available
for the promotion decision. Commit or save any uncommitted or untracked work first.
`finish <topic> --force` explicitly discards those changes.
