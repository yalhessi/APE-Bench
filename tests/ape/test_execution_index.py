"""Where a task ran, written down instead of inferred from where its directory sits.

`trajectory.py` recovered "which arm, which wave" by parsing paths, and said so: "the
orchestrator encodes them in the directory it creates for each batch, so the path *is* the
provenance." It cost two things:

* `samples/0` hardcoded, so any sample index but 0 is invisible;
* a depth-sensitive glob, so retiring budget tiers turned `subtasks/wave<N>/<tier>/<id>/` into
  `subtasks/wave<N>/<id>/` and the reader needed a second glob. The next change needs a third.

Neither is a reader bug. The information is known at dispatch and thrown away.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ape.orchestration import execution_index


class _Attempt:
    def __init__(self, path, status="completed", cost=0.1, cached_cost=0.04, attempt_id="a1"):
        self.path, self.status, self.cost = path, status, cost
        self.cached_cost, self.attempt_id = cached_cost, attempt_id

    def model_dump(self, mode="json"):
        return {"path": str(self.path), "status": self.status, "cost": self.cost,
                "cached_cost": self.cached_cost, "attempt_id": self.attempt_id}


class _Sample:
    def __init__(self, index, attempts):
        self.index, self.attempts = index, attempts

    def model_dump(self, mode="json"):
        return {"sample_index": self.index,
                "attempts": [a.model_dump() for a in self.attempts]}


def test_a_row_names_the_attempt_paths_the_orchestrator_recorded(tmp_path):
    """Rather than rebuilding them as `samples/0/attempts/attempt_*`, which is the hardcoding
    this replaces."""

    rows = execution_index.attempt_rows([
        _Sample(0, [_Attempt(tmp_path / "a0", cost=0.1)]),
        _Sample(1, [_Attempt(tmp_path / "a1", cost=0.2)]),
    ])
    assert [r["sample_index"] for r in rows] == [0, 1]
    assert rows[1]["path"].endswith("a1")


def test_a_sample_index_other_than_zero_is_visible(tmp_path):
    """It was not. `_sample_cost` reads `samples/0/sample.json` and nothing else."""

    rows = execution_index.attempt_rows([_Sample(2, [_Attempt(tmp_path / "x")])])
    assert rows[0]["sample_index"] == 2


def test_rows_round_trip(tmp_path):
    path = tmp_path / "execution_index.jsonl"
    execution_index.append(path, {"semantic_id": "wu:1#proof_golf", "group": "wave1"})
    execution_index.append(path, {"semantic_id": "wu:2#duplication", "group": "wave2"})
    rows = execution_index.load(path)
    assert [r["semantic_id"] for r in rows] == ["wu:1#proof_golf", "wu:2#duplication"]
    assert all(r["version"] == execution_index.INDEX_VERSION for r in rows)


def test_a_retry_replaces_its_earlier_row(tmp_path):
    """Append-only, so both lines exist; the resolver keeps the last, which is the retry."""

    path = tmp_path / "i.jsonl"
    execution_index.append(path, {"semantic_id": "wu:1#a", "task_dir": "first"})
    execution_index.append(path, {"semantic_id": "wu:1#a", "task_dir": "second"})
    assert execution_index.by_semantic_id(path)["wu:1#a"]["task_dir"] == "second"


def test_a_truncated_final_line_does_not_lose_the_rest(tmp_path):
    path = tmp_path / "i.jsonl"
    execution_index.append(path, {"semantic_id": "wu:1#a"})
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"semantic_id": "wu:2')
    assert [r["semantic_id"] for r in execution_index.load(path)] == ["wu:1#a"]


def test_a_write_failure_never_propagates(tmp_path):
    """Losing the index must not lose the work it indexes."""

    execution_index.append(None, {"semantic_id": "x"})
    assert execution_index.load(None) == []
    assert execution_index.by_semantic_id(tmp_path / "absent.jsonl") == {}


# --- what `record` writes -----------------------------------------------------------------


class _Result:
    def __init__(self, task_id, global_index, task_type="arm"):
        self.data = {"task_id": task_id, "global_index": global_index,
                     "task_type": task_type, "success": True}

    def model_dump(self, mode="json"):
        return dict(self.data)


class _Results:
    def __init__(self, results):
        self.task_results = results


class _Orchestrator:
    def __init__(self, tasks_dir):
        self.tasks_dir = tasks_dir


def test_record_maps_the_semantic_id_the_caller_dispatched_under(tmp_path, monkeypatch):
    path = tmp_path / "i.jsonl"
    orchestrator = _Orchestrator(tmp_path / "tasks")
    results = _Results([_Result("pr5_wu1_golf", 3)])

    asyncio.run(execution_index.record(
        path, orchestrator, results,
        semantic_ids={"pr5_wu1_golf": "wu:1#proof_golf"}, group="wave2", parent="ep:1"))

    row = execution_index.by_semantic_id(path)["wu:1#proof_golf"]
    assert row["group"] == "wave2"
    assert row["parent"] == "ep:1"
    assert row["task_dir"].endswith("tasks/3")


def test_a_task_with_no_semantic_id_is_still_indexed(tmp_path):
    """An unindexed task is worse than a coarsely-indexed one: it is the row a reader needs
    when something ran that the caller did not expect."""

    path = tmp_path / "i.jsonl"
    asyncio.run(execution_index.record(
        path, _Orchestrator(tmp_path / "tasks"), _Results([_Result("stray", 9)]),
        semantic_ids={}, group="wave1"))
    assert "stray" in execution_index.by_semantic_id(path)


def test_recording_without_a_path_is_a_no_op(tmp_path):
    asyncio.run(execution_index.record(
        None, _Orchestrator(tmp_path), _Results([_Result("t", 1)]),
        semantic_ids={}, group="g"))


# --- the index must never be able to fail the work it indexes ------------------------------
#
# On `pr5_smoke4_rep8` it did. `TaskStorage.load_all_samples()` returns `Dict[int, Sample]`,
# `attempt_rows` iterated it directly and got ints, and the `TypeError` raised out of
# `run_wave` -- *after* the orchestrator had run the arms. Every one of the four leads lost
# every wave, the run closed `partial` with 47 coverage gaps, and $3.13 of billed arm work was
# spent and discarded while the manifest reported $0.27.


def test_attempt_rows_takes_what_the_storage_api_returns():
    """A dict keyed by sample index, which is what `load_all_samples` gives."""

    class _S:
        def __init__(self, index):
            self.index = index

        def model_dump(self, mode="json"):
            return {"sample_index": self.index,
                    "attempts": [{"path": f"/tmp/{self.index}", "status": "completed",
                                  "cost": 0.1, "cached_cost": 0.04, "attempt_id": 1}]}

    rows = execution_index.attempt_rows({1: _S(1), 0: _S(0)})
    assert [r["sample_index"] for r in rows] == [0, 1], "dict order must follow sample index"
    assert execution_index.attempt_rows([_S(0)])[0]["sample_index"] == 0
    assert execution_index.attempt_rows({}) == []
    assert execution_index.attempt_rows(None) == []


def test_a_broken_index_does_not_fail_the_wave(tmp_path, monkeypatch):
    """The structural half, and the one that matters: `append` already swallowed its errors
    because "losing the index must not lose the work it indexes". `record` did not, so a shape
    bug one frame deeper cost a run every result it had just paid for."""

    def _explode(_samples):
        raise TypeError("'int' object is not iterable")

    monkeypatch.setattr(execution_index, "attempt_rows", _explode)
    # Must return normally rather than propagate.
    asyncio.run(execution_index.record(
        tmp_path / "i.jsonl", _Orchestrator(tmp_path / "tasks"),
        _Results([_Result("t", 1)]), semantic_ids={}, group="wave1"))


def test_one_unindexable_task_does_not_lose_the_others():
    """Per task, not per batch: a row that cannot be built should cost that row only."""

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "i.jsonl"
        results = _Results([_Result("good", 1), _Result("bad", None), _Result("also", 2)])
        asyncio.run(execution_index.record(
            path, _Orchestrator(Path(tmp) / "tasks"), results,
            semantic_ids={"good": "wu:1#a", "also": "wu:2#b"}, group="wave1"))
        indexed = execution_index.by_semantic_id(path)
        assert {"wu:1#a", "wu:2#b"} <= set(indexed)
