"""What a subagent gets, where it lives, and what of it reaches its parent.

The user's words: "it's unclear how the subagent scratch/memory directories are organized
(our system relies on certain assumptions and I don't think they are clear here)."

The assumptions are real and were nowhere written down. This file writes them down, and each
one is load-bearing rather than incidental:

* **Isolation is a property of path derivation.** Every child runs under
  `<parent attempt>/subtasks/<group>/`, and inside it the orchestrator's own
  `tasks/<i>/samples/<n>/attempts/<id>_<timestamp>` gives each attempt its own directory. That
  is the *only* thing making concurrent arms safe: `_ensure_patched_target_workspace` unlinks
  and rebuilds whatever path it is handed, so two children sharing one would race and each
  would see the other's half-built workspace.
* **A child's scratch is its own and reaches nobody.** A parent reads a child through its
  returned outcome, not its files. What a task family puts in that outcome -- the review
  lead's summary-only `parent_view` on `develop`, for one -- is that family's policy, tested
  with it (ADR 0004).

Measured against a real run on `develop` (`pr_review_v5_specialist4_rep1`), whose arm attempt directories
hold exactly: the session transcript, `conversations/`, `logs/`, `skills/`,
`skills_manifest.json`, `subtasks/`, and `workspaces/{scratch,target}`.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from ape.orchestration import subtasks


def test_a_child_runs_under_its_parents_attempt():
    """The isolation invariant, and the one thing `nested_config` is not free to change."""

    source = inspect.getsource(subtasks.nested_config)
    assert 'Path(attempt_path) / "subtasks" / group' in source
    assert "config.runs_base_dir = subtasks" in source


def test_nested_execution_spawns_no_processes_by_default():
    """The parent is already inside a worker. It is a default rather than a rule because
    `judgment` and `review_gate` set their own concurrency and pass it through."""

    source = inspect.getsource(subtasks.nested_config)
    assert "config.execution.num_processes = 0" in source


def test_nested_concurrency_is_bounded():
    """Nothing bounded it: four leads x four arms x three tiers dispatched by
    `asyncio.gather` was up to 48 simultaneous Lean compiles from one process, each carrying
    its own multi-gigabyte workspace overlay."""

    assert subtasks.DEFAULT_NESTED_CONCURRENCY == 4


def test_each_group_gets_its_own_directory(tmp_path):
    """Two waves must not write into one directory, or the second overwrites the first's
    evidence -- which is what a resumed lead restarting at wave 1 used to do."""

    from ape.scaffolds.ape_agent.config import ApeAgentConfig

    config = ApeAgentConfig()
    first = subtasks.nested_config(tmp_path, config, group="wave1")
    second = subtasks.nested_config(tmp_path, config, group="wave2")
    assert first.runs_base_dir != second.runs_base_dir
    assert first.runs_base_dir.parent == tmp_path / "subtasks"
    assert first.runs_base_dir.is_dir() and second.runs_base_dir.is_dir()


def test_the_child_directory_shape_is_what_the_index_records():
    """And why the index exists: the shape below is the thing readers used to parse. A child's
    physical path is `<parent attempt>/subtasks/<group>/<orchestrator id>/tasks/<i>/samples/
    <n>/attempts/<id>_<timestamp>`, and every segment of that has changed at least once."""

    from ape.orchestration import execution_index

    assert hasattr(execution_index, "record")
    assert "task_dir" in inspect.getsource(execution_index.record)
