"""Flat configs, the three identities, and the crash-safe run archive (Stage 1 invariants #10-20)."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel, ValidationError

import ape_review.archive as archive_module
from ape_review.archive import (
    ARCHIVE,
    INPUTS,
    REVIEW,
    ArchiveError,
    ArchiveIntegrityError,
    ArchiveLocked,
    ArchiveModeError,
    ArchiveRecord,
    RunArchive,
    RunInputs,
    run_archived,
)
from ape_review.config import (
    ModelConfig,
    ScaffoldConfig,
    StudyConfig,
    generation_id,
    load_case_set,
    load_model,
    load_scaffold,
    load_study,
    pr_text_sha256,
    reading_id,
    reviewer_id,
    run_inputs,
)
from ape_review.schema import Finding, PRInput, Review, StepTrace, Target, TextProvenance, sha256_bytes

REPO_CONFIGS = Path(__file__).resolve().parents[2] / "configs"


# --- Configs -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "loader"),
    [("models", load_model), ("scaffolds", load_scaffold)],
)
def test_every_example_config_loads_strictly_by_path_and_name(kind: str, loader: Callable) -> None:
    paths = sorted((REPO_CONFIGS / kind).glob("*.yaml"))
    assert len(paths) >= 4
    for path in paths:
        by_path = loader(path)
        assert by_path == loader(path.stem, configs_root=REPO_CONFIGS)
        assert by_path.name == path.stem


def _write_yaml(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_extends_is_rejected_at_top_level(tmp_path: Path) -> None:
    path = _write_yaml(tmp_path / "models" / "child.yaml", {"extends": "base.yaml", "name": "c", "model_name": "m"})
    with pytest.raises(ValueError, match="extends"):
        load_model(path)


def test_extends_is_rejected_when_nested_in_an_arm_config(tmp_path: Path) -> None:
    study = {
        "study_id": "s",
        "cases": "val",
        "models": ["m"],
        "scaffolds": ["s"],
        "arms": [{"name": "solo", "reviewer": "solo", "config": {"extends": "other"}}],
    }
    _write_yaml(tmp_path / "studies" / "s.yaml", study)
    with pytest.raises(ValueError, match=r"arms\[0\]\.config\.extends"):
        load_study("s", configs_root=tmp_path)


def test_unknown_keys_and_bad_values_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_model(_write_yaml(tmp_path / "a.yaml", {"name": "a", "model_name": "m", "thinking_budget": 3}))
    with pytest.raises(ValidationError):
        ScaffoldConfig.model_validate({"name": "s", "scaffold_type": "codex", "runtime": {"max_concurrency": 0}})
    with pytest.raises(ValueError, match="mapping"):
        load_model(_write_yaml(tmp_path / "b.yaml", ["not", "a", "mapping"]))


def test_unknown_config_name_is_reported(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="models"):
        load_model("missing", configs_root=tmp_path)


def test_case_set_and_study_load_by_name(tmp_path: Path) -> None:
    _write_yaml(
        tmp_path / "cases" / "val.yaml",
        {"name": "val", "cases_jsonl": "data/val.jsonl", "pr_numbers": [1, 2], "exposure": "sealed_test"},
    )
    _write_yaml(
        tmp_path / "studies" / "s.yaml",
        {
            "study_id": "s",
            "cases": "val",
            "models": ["opus_5_5"],
            "scaffolds": ["claude_code_sub"],
            "scorer": {"matcher_model": "opus_5_5", "matcher_scaffold": "claude_code_sub", "anchor_arm": "solo"},
            "arms": [
                {"name": "solo", "reviewer": "solo"},
                {"name": "reconcile", "reviewer": "reconcile", "parent_arm": "solo", "role_models": {"critic": "x"}},
            ],
        },
    )
    cases = load_case_set("val", configs_root=tmp_path)
    assert cases.cases_jsonl == Path("data/val.jsonl") and cases.exposure == "sealed_test"
    study = load_study("s", configs_root=tmp_path)
    assert study.scorer is not None and study.scorer.reading_budgets == [None]
    assert study.arms[1].parent_arm == "solo"


@pytest.mark.parametrize(
    ("arms", "scorer_anchor", "message"),
    [
        ([{"name": "a", "reviewer": "solo"}, {"name": "a", "reviewer": "solo"}], None, "unique"),
        ([{"name": "a", "reviewer": "solo", "parent_arm": "b"}], None, "parent_arm"),
        ([{"name": "a", "reviewer": "solo", "parent_arm": "a"}], None, "parent_arm"),
        ([{"name": "a", "reviewer": "solo"}], "b", "anchor_arm"),
    ],
)
def test_study_rejects_dangling_arm_references(arms: list, scorer_anchor: str | None, message: str) -> None:
    scorer = {"matcher_model": "m", "matcher_scaffold": "s", "anchor_arm": scorer_anchor}
    with pytest.raises(ValidationError, match=message):
        StudyConfig.model_validate(
            {"study_id": "s", "cases": "c", "models": ["m"], "scaffolds": ["s"], "scorer": scorer, "arms": arms}
        )


def test_study_execution_policy_and_baseline_are_validated_and_enter_no_identity() -> None:
    base = {"study_id": "s", "cases": "c", "models": ["opus_5_5"], "scaffolds": ["claude_code_sub"],
            "arms": [{"name": "solo", "reviewer": "solo"}, {"name": "hist", "reviewer": "solo",
                                                            "config": {"enable_history": True}}]}
    default = StudyConfig.model_validate(base)
    assert default.baseline_arm is None and default.execution.max_concurrency == 12
    assert default.execution.per_route_concurrency == {"subscription": 4, "provider": 8}
    assert (default.execution.judge_concurrency, default.execution.per_model_concurrency) == (8, {})
    tuned = StudyConfig.model_validate({**base, "baseline_arm": "solo", "execution": {
        "max_concurrency": 2, "per_model_concurrency": {"opus_5_5": 1}, "per_route_concurrency": {"provider": 1},
        "judge_concurrency": 3}})
    for bad, message in (({"baseline_arm": "nope"}, "baseline_arm"),
                         ({"execution": {"max_concurrency": 0}}, "max_concurrency"),
                         ({"execution": {"per_model_concurrency": {"m": 0}}}, "per_model_concurrency"),
                         ({"execution": {"per_route_concurrency": {"provider": -1}}}, "per_route_concurrency"),
                         ({"execution": {"judge_concurrency": 0}}, "judge_concurrency"),
                         ({"execution": {"workers": 3}}, "workers")):
        with pytest.raises(ValidationError, match=message):
            StudyConfig.model_validate({**base, **bad})

    case = PRInput(case_id=CASE, pr_number=1, base_sha="b", reviewed_head_sha="h", patch_sha256="p",
                   title=TextProvenance(text="t"), description=TextProvenance(text="d"), diff="", changed_files=[])

    def ids(study: StudyConfig) -> list[tuple[str, str]]:
        found = [run_inputs(reviewer=arm.reviewer, reviewer_config=arm.config, model=model, scaffold=scaffold,
                            case=case, configs_root=REPO_CONFIGS)
                 for arm in study.arms for model in study.models for scaffold in study.scaffolds]
        return [(i.reviewer_id, i.generation_id) for i in found]

    assert ids(default) == ids(tuned)


# --- Identities --------------------------------------------------------------------------------


def _reviewer_id(**overrides: object) -> str:
    scaffold = ScaffoldConfig(name="cc", scaffold_type="claude_code", tools=["Read"])
    args: dict = {
        "reviewer_name": "solo",
        "design_version": "1",
        "effective_config": {"leads": 4},
        "prompt_digests": {"system": "abc"},
        "tool_schemas": {"submit": {"type": "object"}},
        "role_models": {"default": ModelConfig(name="opus", model_name="claude-opus-5-5").model_dump(mode="json")},
        "role_scaffolds_semantic": {"default": scaffold.model_dump(mode="json")},
    }
    args.update(overrides)
    return reviewer_id(**args)


def _scaffold_dump(**update: object) -> dict:
    return ScaffoldConfig.model_validate(
        {"name": "cc", "scaffold_type": "claude_code", "tools": ["Read"], **update}
    ).model_dump(mode="json")


def test_runtime_policy_does_not_change_reviewer_id() -> None:
    fast = _scaffold_dump(runtime={"max_concurrency": 32, "retry_attempts": 5, "verifier_backend": "server"})
    assert _reviewer_id(role_scaffolds_semantic={"default": fast}) == _reviewer_id()


def test_semantic_settings_change_reviewer_id() -> None:
    base = _reviewer_id()
    tighter = _scaffold_dump(limits={"max_turns": 40})
    carryover_off = ModelConfig(name="opus", model_name="claude-opus-5-5", reasoning_carryover=False)
    variants = {
        _reviewer_id(role_scaffolds_semantic={"default": tighter}),
        _reviewer_id(role_models={"default": carryover_off.model_dump(mode="json")}),
        _reviewer_id(prompt_digests={"system": "abd"}),
        _reviewer_id(tool_schemas={"submit": {"type": "object", "required": ["findings"]}}),
        _reviewer_id(design_version="2"),
    }
    assert base not in variants and len(variants) == 5


def test_changing_an_effective_default_changes_reviewer_id() -> None:
    class FourLeads(BaseModel):
        leads: int = 4

    class FiveLeads(BaseModel):
        leads: int = 5

    # The hack this design forbids: both defaults serialize to {} and would collide.
    assert FourLeads().model_dump(exclude_defaults=True) == FiveLeads().model_dump(exclude_defaults=True) == {}
    four = _reviewer_id(effective_config=FourLeads().model_dump())
    five = _reviewer_id(effective_config=FiveLeads().model_dump())
    assert four != five
    assert four == _reviewer_id(effective_config=FourLeads(leads=4).model_dump())


def _generation_id(**overrides: object) -> str:
    args: dict = {
        "reviewer_id": "r",
        "case_id": "mathlib4#1@abc",
        "patch_sha256": "p",
        "workspace_key": "w",
        "cutoff_at": "2026-01-01T00:00:00Z",
        "corpus_digests": {"history": "h"},
        "parent_generation_id": None,
        "sample_index": 0,
    }
    args.update(overrides)
    return generation_id(**args)


@pytest.mark.parametrize(
    "override",
    [
        {"parent_generation_id": "g0"},
        {"cutoff_at": None},
        {"cutoff_at": "2026-01-02T00:00:00Z"},
        {"sample_index": 1},
        {"workspace_key": "w2"},
        {"corpus_digests": {"history": "h2"}},
        {"patch_sha256": "p2"},
        {"pr_text_sha256": "t2"},
        {"reviewer_id": "r2"},
    ],
)
def test_generation_id_binds_every_input(override: dict) -> None:
    assert _generation_id(**override) != _generation_id()


@pytest.mark.parametrize(
    "override",
    [{"reading_budget": None}, {"rubric_id": "resolution_v1"}, {"judge_identity": {"model": "other"}}],
)
def test_reading_id_binds_every_input(override: dict) -> None:
    args: dict = {
        "generation_id": "g",
        "reference_sha256": "ref",
        "rubric_id": "issue_v1",
        "reading_budget": 5,
        "judge_identity": {"model": "opus"},
    }
    assert reading_id(**{**args, **override}) != reading_id(**args)


# --- Archive -----------------------------------------------------------------------------------

GEN = "gen0001"
CASE = "mathlib4#42814@abc123"


def _inputs(**overrides: object) -> RunInputs:
    data: dict = {
        "generation_id": GEN,
        "reviewer": "solo",
        "reviewer_id": "rev",
        "case_id": CASE,
        "pr_number": 42814,
        "base_sha": "base",
        "reviewed_head_sha": "head",
        "patch_sha256": "patch",
        "cutoff_at": "2026-01-01T00:00:00Z",
        "prompts": {"system": "You review Mathlib PRs.\n", "user": "Review this diff:\n+theorem foo"},
        "tool_schemas": {"submit_review": {"type": "object"}},
        "corpus_digests": {},
        "parent_generation_id": None,
        "effective_config": {"leads": 4},
        "models": {"default": {"model_name": "claude-opus-5-5"}},
        "scaffolds": {"default": {"scaffold_type": "claude_code"}},
        "sample_index": 0,
    }
    data.update(overrides)
    return RunInputs.model_validate(data)


def _review(*findings: Finding, case_id: str = CASE, generation: str = GEN) -> Review:
    return Review(case_id=case_id, generation_id=generation, message="Thanks!", findings=list(findings))


class SystemFault(Exception):
    """An infrastructure error (crashed scaffold, network): retried on resume."""


class Dispatcher:
    """Stands in for a model session; counts how many sessions were started."""

    def __init__(self, outcome: Callable[[], Review | None]) -> None:
        self.outcome = outcome
        self.sessions = 0

    def __call__(self) -> Review | None:
        self.sessions += 1
        return self.outcome()


def _run(root: Path, inputs: RunInputs, dispatch: Dispatcher, *, resume: bool = False) -> ArchiveRecord:
    """The runner's use of the archive: recover first, then (re)dispatch."""
    with RunArchive(root, inputs.generation_id) as archive:
        if resume and (record := archive.recover_on_resume()) is not None:
            return record
        archive.prepare_inputs(inputs, resume=resume)
        try:
            review = dispatch()
        except SystemFault as exc:
            return archive.record_failure(str(exc), retryable=True)
        if review is None:
            return archive.record_failure("no review submitted", retryable=False)
        return archive.accept_review(review)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


def _crash_before(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    real = archive_module._write_once

    def write_once(path: Path, data: bytes) -> None:
        if path.name == name:
            raise KeyboardInterrupt(f"killed before {name}")
        real(path, data)

    monkeypatch.setattr(archive_module, "_write_once", write_once)


# Invariant 10: three distinct outcomes.


def test_accepted_empty_review_is_archived_with_no_findings(tmp_path: Path) -> None:
    record = _run(tmp_path, _inputs(), Dispatcher(lambda: _review()))
    assert record.status == "accepted" and record.review is not None and record.review.findings == []
    inputs, loaded = RunArchive.load_verified(tmp_path / GEN)
    assert inputs == _inputs() and loaded == record
    assert loaded.review_sha256 == sha256_bytes((tmp_path / GEN / REVIEW).read_bytes())


def test_anchorless_finding_is_kept_as_a_pr_level_finding(tmp_path: Path) -> None:
    question = Finding(claim="Is this lemma used anywhere?", suggested_fix="Remove it or add a use.")
    _run(tmp_path, _inputs(), Dispatcher(lambda: _review(question)))
    _, record = RunArchive.load_verified(tmp_path / GEN)
    assert record.review is not None
    assert [f.target for f in record.review.findings] == [Target(path=None)]


def test_unsubmitted_review_is_a_failure_without_review_json(tmp_path: Path) -> None:
    record = _run(tmp_path, _inputs(), Dispatcher(lambda: None))
    assert (record.status, record.retryable, record.review) == ("failed", False, None)
    run_dir = tmp_path / GEN
    assert sorted(p.name for p in run_dir.iterdir()) == [ARCHIVE, INPUTS]
    with pytest.raises(ArchiveIntegrityError):
        RunArchive.load_verified(run_dir)


def test_inputs_are_written_verbatim_before_dispatch(tmp_path: Path) -> None:
    seen: list[RunInputs] = []

    def outcome() -> Review:
        seen.append(RunInputs.model_validate_json((tmp_path / GEN / INPUTS).read_bytes()))
        return _review()

    _run(tmp_path, _inputs(), Dispatcher(outcome))
    assert seen == [_inputs()]
    assert seen[0].prompts["user"] == "Review this diff:\n+theorem foo"


def test_execute_inputs_omit_the_mock_key(tmp_path: Path) -> None:
    with RunArchive(tmp_path, GEN) as archive:
        path = archive.prepare_inputs(_inputs(mock=False))
        assert "mock" not in json.loads(path.read_bytes())


# Invariant 11: crash between files is recovered with zero new sessions.


def test_crash_between_review_and_archive_recovers_without_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finding = Finding(target=Target(path="Mathlib/A.lean", line_start=3), claim="c", suggested_fix="f")
    first = Dispatcher(lambda: _review(finding))
    _crash_before(ARCHIVE, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, _inputs(), first)
    monkeypatch.undo()
    review_bytes = (tmp_path / GEN / REVIEW).read_bytes()
    assert not (tmp_path / GEN / ARCHIVE).exists()

    resumed = Dispatcher(lambda: pytest.fail("resume must not start a session"))
    record = _run(tmp_path, _inputs(), resumed, resume=True)
    assert resumed.sessions == 0 and first.sessions == 1
    assert record.status == "accepted" and record.review == _review(finding)
    assert (tmp_path / GEN / REVIEW).read_bytes() == review_bytes

    sealed = _snapshot(tmp_path)
    assert _run(tmp_path, _inputs(), resumed, resume=True) == record
    assert resumed.sessions == 0 and _snapshot(tmp_path) == sealed


def test_crash_after_inputs_redispatches_on_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _crash_before(REVIEW, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, _inputs(), Dispatcher(lambda: _review()))
    monkeypatch.undo()
    assert sorted(p.name for p in (tmp_path / GEN).iterdir()) == [INPUTS]

    resumed = Dispatcher(lambda: _review())
    assert _run(tmp_path, _inputs(), resumed, resume=True).status == "accepted"
    assert resumed.sessions == 1


def test_leftover_temp_file_does_not_block_a_fresh_run(tmp_path: Path) -> None:
    (tmp_path / GEN).mkdir()
    (tmp_path / GEN / ".inputs.json.tmp").write_bytes(b"{partial")
    assert _run(tmp_path, _inputs(), Dispatcher(lambda: _review())).status == "accepted"


# Invariant 13: system errors are requeued, model failures are not.


def test_system_error_is_requeued_on_resume(tmp_path: Path) -> None:
    def fault() -> Review:
        raise SystemFault("scaffold exited 137")

    failed = _run(tmp_path, _inputs(), Dispatcher(fault))
    assert (failed.status, failed.retryable, failed.error) == ("failed", True, "scaffold exited 137")

    retry = Dispatcher(lambda: _review())
    assert _run(tmp_path, _inputs(), retry, resume=True).status == "accepted"
    assert retry.sessions == 1
    kept = ArchiveRecord.model_validate_json((tmp_path / GEN / "failure-1.json").read_bytes())
    assert kept == failed
    RunArchive.load_verified(tmp_path / GEN)


def test_model_failure_is_not_requeued(tmp_path: Path) -> None:
    _run(tmp_path, _inputs(), Dispatcher(lambda: None))
    before = _snapshot(tmp_path)
    retry = Dispatcher(lambda: _review())
    with pytest.raises(ArchiveError, match="nothing to requeue"):
        _run(tmp_path, _inputs(), retry, resume=True)
    assert retry.sessions == 0 and _snapshot(tmp_path) == before


# Invariants 15 and 20: refused resumes write nothing.


def _assert_refused(tmp_path: Path, error: type[Exception], match: str, **run: object) -> None:
    before = _snapshot(tmp_path)
    dispatch = Dispatcher(lambda: _review())
    with pytest.raises(error, match=match):
        _run(tmp_path, run.pop("inputs", _inputs()), dispatch, **run)  # type: ignore[arg-type]
    assert dispatch.sessions == 0 and _snapshot(tmp_path) == before


def test_resume_of_a_finished_run_is_refused_by_prepare(tmp_path: Path) -> None:
    _run(tmp_path, _inputs(), Dispatcher(lambda: _review()))
    before = _snapshot(tmp_path)
    with RunArchive(tmp_path, GEN) as archive, pytest.raises(ArchiveError, match="already finished"):
        archive.prepare_inputs(_inputs(), resume=True)
    assert _snapshot(tmp_path) == before


def test_resume_with_no_saved_state_is_refused(tmp_path: Path) -> None:
    _assert_refused(tmp_path, ArchiveError, "does not exist", resume=True)
    (tmp_path / GEN).mkdir()
    _assert_refused(tmp_path, ArchiveError, "never written", resume=True)


def test_reusing_a_run_without_resume_is_refused(tmp_path: Path) -> None:
    _run(tmp_path, _inputs(), Dispatcher(lambda: None))
    _assert_refused(tmp_path, ArchiveError, "resume it instead")


def test_resume_with_different_inputs_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _crash_before(REVIEW, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, _inputs(), Dispatcher(lambda: _review()))
    monkeypatch.undo()
    changed = _inputs(prompts={"system": "A different brief.", "user": "Review this diff:\n+theorem foo"})
    _assert_refused(tmp_path, ArchiveError, "differs", inputs=changed, resume=True)
    before = _snapshot(tmp_path)
    with RunArchive(tmp_path, GEN) as archive, pytest.raises(ArchiveError, match="not 'gen0001'"):
        archive.prepare_inputs(_inputs(generation_id="other"), resume=True)
    assert _snapshot(tmp_path) == before


def test_concurrent_run_on_the_same_generation_is_refused(tmp_path: Path) -> None:
    with RunArchive(tmp_path, GEN) as holder:
        holder.prepare_inputs(_inputs())
        _assert_refused(tmp_path, ArchiveLocked, "another run", resume=True)
        _assert_refused(tmp_path, ArchiveLocked, "another run")
        holder.accept_review(_review())
    assert _run(tmp_path, _inputs(), Dispatcher(lambda: _review()), resume=True).status == "accepted"


def test_different_generations_run_independently(tmp_path: Path) -> None:
    with RunArchive(tmp_path, GEN) as first, RunArchive(tmp_path, "gen0002") as second:
        first.prepare_inputs(_inputs())
        second.prepare_inputs(_inputs(generation_id="gen0002"))
        first.accept_review(_review())
        second.accept_review(_review(generation="gen0002"))
    assert RunArchive.load_verified(tmp_path / "gen0002")[0].generation_id == "gen0002"


# Write-once and misuse.


def test_outcomes_need_prepared_inputs_and_are_write_once(tmp_path: Path) -> None:
    with RunArchive(tmp_path, GEN) as archive:
        with pytest.raises(ArchiveError, match="prepare_inputs"):
            archive.accept_review(_review())
        archive.prepare_inputs(_inputs())
        with pytest.raises(ArchiveError, match="does not match"):
            archive.accept_review(_review(case_id="mathlib4#1@zzz"))
        archive.accept_review(_review())
        with pytest.raises(ArchiveError, match="already has"):
            archive.accept_review(_review())
        with pytest.raises(ArchiveError, match="already has an outcome"):
            archive.record_failure("late", retryable=True)


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", ".hidden"])
def test_generation_id_must_be_a_plain_directory_name(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        RunArchive(tmp_path, bad)


# Invariant 16: tampering is detected.


@pytest.fixture
def accepted_run(tmp_path: Path) -> Path:
    finding = Finding(target=Target(path="Mathlib/A.lean", line_start=1), claim="c", suggested_fix="f")
    _run(tmp_path, _inputs(), Dispatcher(lambda: _review(finding)))
    return tmp_path / GEN


def _replace_json(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _reseal(run_dir: Path) -> None:
    """Recompute archive.json's digests, as a forger with write access would."""
    record = ArchiveRecord.model_validate_json((run_dir / ARCHIVE).read_bytes())
    record = record.model_copy(
        update={
            "inputs_sha256": sha256_bytes((run_dir / INPUTS).read_bytes()),
            "review_sha256": sha256_bytes((run_dir / REVIEW).read_bytes()),
        }
    )
    (run_dir / ARCHIVE).write_bytes(archive_module._encode(record, exclude={"review"}))


def test_edited_inputs_are_rejected(accepted_run: Path) -> None:
    _replace_json(accepted_run / INPUTS, "You review Mathlib PRs.", "You review Mathlib PRs. Hint: ask for simp.")
    with pytest.raises(ArchiveIntegrityError, match=INPUTS):
        RunArchive.load_verified(accepted_run)


def test_edited_review_is_rejected(accepted_run: Path) -> None:
    _replace_json(accepted_run / REVIEW, '"claim": "c"', '"claim": "better claim"')
    with pytest.raises(ArchiveIntegrityError, match=REVIEW):
        RunArchive.load_verified(accepted_run)


def test_swapped_case_id_is_rejected_even_when_resealed(accepted_run: Path) -> None:
    _replace_json(accepted_run / REVIEW, CASE, "mathlib4#99999@fff")
    _reseal(accepted_run)
    with pytest.raises(ArchiveIntegrityError, match="case"):
        RunArchive.load_verified(accepted_run)


def test_swapped_generation_directory_is_rejected(accepted_run: Path) -> None:
    moved = accepted_run.parent / "gen0002"
    shutil.copytree(accepted_run, moved)
    with pytest.raises(ArchiveIntegrityError, match="generation ids disagree"):
        RunArchive.load_verified(moved)


def test_missing_inputs_are_rejected(accepted_run: Path) -> None:
    (accepted_run / INPUTS).unlink()
    with pytest.raises(ArchiveIntegrityError, match="missing"):
        RunArchive.load_verified(accepted_run)


def test_recovery_refuses_a_stranded_review_from_another_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _crash_before(ARCHIVE, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, _inputs(), Dispatcher(lambda: _review()))
    monkeypatch.undo()
    _replace_json(tmp_path / GEN / REVIEW, CASE, "mathlib4#99999@fff")
    before = _snapshot(tmp_path)
    with RunArchive(tmp_path, GEN) as archive, pytest.raises(ArchiveIntegrityError, match="review case"):
        archive.recover_on_resume()
    assert _snapshot(tmp_path) == before


# --- The shared identity helper and the archived run ---------------------------------------------


def test_run_inputs_resolve_every_setting_and_are_the_one_generation_identity() -> None:
    case = PRInput(case_id=CASE, pr_number=42814, base_sha="b", reviewed_head_sha="h", patch_sha256="p",
                   title=TextProvenance(text="t"), description=TextProvenance(text="d"), diff="", changed_files=[])

    def inputs(**overrides: object) -> RunInputs:
        return run_inputs(**{"reviewer": "solo", "reviewer_config": {}, "model": "opus_5_5",
                             "scaffold": "claude_code_sub", "case": case, "configs_root": REPO_CONFIGS, **overrides})

    first = inputs()
    assert first == inputs() and first.reviewer == "solo"
    assert first.prompts == {"prompt_file": (REPO_CONFIGS.parent / "prompts/solo.md").read_text(encoding="utf-8")}
    assert first.effective_config["enable_history"] is False  # defaults materialised
    assert first.models["default"]["model_name"] == "claude-opus-5-5"
    changed = [inputs(sample_index=1), inputs(cutoff_at="2026-01-01T00:00:00Z"), inputs(parent_generation_id="x"),
               inputs(reviewer_config={"enable_history": True}), inputs(model="local_ds41_flash")]
    assert len({first.generation_id, *(i.generation_id for i in changed)}) == 6


def test_the_title_and_description_as_shown_enter_the_generation_identity(tmp_path: Path) -> None:
    """The same patch with its title withheld and with it shown are different generations, so two
    case sets that differ only in what the reviewer reads never share a sealed review."""
    base = PRInput(case_id=CASE, pr_number=30458, base_sha="b", reviewed_head_sha="h", patch_sha256="p",
                   title=TextProvenance(text="feat: a lemma", status="review_time_verified"),
                   description=TextProvenance(text="Adds a lemma."), diff="", changed_files=[])
    variants = [
        base,
        base.model_copy(update={"title": TextProvenance(text="feat: a lemma", status="withheld")}),
        base.model_copy(update={"title": TextProvenance(text="feat: another lemma", status="review_time_verified")}),
        base.model_copy(update={"description": TextProvenance(text="Adds two lemmas.")}),
        base.model_copy(update={"description": TextProvenance(text="Adds a lemma.", status="withheld")}),
    ]
    found = [run_inputs(reviewer="solo", reviewer_config={}, model="opus_5_5", scaffold="claude_code_sub",
                        case=case, configs_root=REPO_CONFIGS) for case in variants]
    assert len({i.generation_id for i in found}) == len(variants)
    assert len({i.pr_text_sha256 for i in found}) == len(variants)
    assert found[0].pr_text_sha256 == pr_text_sha256(base)

    with RunArchive(tmp_path, found[1].generation_id) as archive:
        archive.prepare_inputs(found[1])
    recorded = json.loads((tmp_path / found[1].generation_id / "inputs.json").read_text())
    assert recorded["pr_text_sha256"] == pr_text_sha256(variants[1])
    older = {key: value for key, value in recorded.items() if key != "pr_text_sha256"}
    assert RunInputs.model_validate(older).pr_text_sha256 is None  # runs sealed before the field still parse


def test_a_case_set_corpus_enters_the_identity_only_when_its_search_tool_is_on(tmp_path: Path) -> None:
    case = PRInput(case_id=CASE, pr_number=1, base_sha="b", reviewed_head_sha="h", patch_sha256="p",
                   title=TextProvenance(text="t"), description=TextProvenance(text="d"), diff="", changed_files=[])
    corpus = tmp_path / "history.jsonl"
    corpus.write_text('{"a": 1}\n')

    def gid(config: dict, corpora: dict | None) -> RunInputs:
        return run_inputs(reviewer="solo", reviewer_config=config, model="opus_5_5", scaffold="claude_code_sub",
                          case=case, configs_root=REPO_CONFIGS, corpora=corpora)

    off = gid({}, None)
    assert gid({}, {"history_search": corpus}).generation_id == off.generation_id
    on = gid({"enable_history": True}, {"history_search": corpus})
    assert "corpus:history_search" in on.corpus_digests
    assert on.generation_id != gid({"enable_history": True}, None).generation_id
    corpus.write_text('{"a": 2}\n')
    assert gid({"enable_history": True}, {"history_search": corpus}).generation_id != on.generation_id


# --- Uncapped scorer default and v2 rubric registration ----------------------------------------


def test_scorer_default_reading_budget_is_uncapped_only() -> None:
    from ape_review.config import ScorerConfig

    cfg = ScorerConfig(matcher_model="m", matcher_scaffold="s")
    assert cfg.reading_budgets == [None]


def test_historical_nov10_study_yamls_still_pin_the_three_budgets() -> None:
    """The nov10 studies are historical and their sealed readings pin the old budget list."""
    for name in ("nov10_two_model_repl", "nov10_four_arm_oracle"):
        study = load_study(name, configs_root=REPO_CONFIGS)
        assert study.scorer is not None
        assert study.scorer.reading_budgets == [5, 10, None]
        assert study.scorer.rubrics == ["issue_v1", "resolution_v1"]


def test_v2_rubric_prompt_files_exist_and_are_discoverable_by_the_cli_convention() -> None:
    """Rubrics map to `prompts/match_<rubric>.md`; v2 prompts must be discoverable there."""
    from ape_review.runtime import load_prompt

    v1_issue = load_prompt("prompts/match_issue_v1.md")
    v1_res = load_prompt("prompts/match_resolution_v1.md")
    v2_issue = load_prompt("prompts/match_issue_v2.md")
    v2_res = load_prompt("prompts/match_resolution_v2.md")
    # v1 is untouched; v2 is different (new rubric, new matcher)
    assert v1_issue and v1_res and v2_issue and v2_res
    assert v1_issue != v2_issue and v1_res != v2_res
    # v2 pins the two edge cases explicitly
    assert "Alternative proof golf" in v2_res and "Subsumed local edit" in v2_res
    assert "Subsumed local edit" in v2_issue and "verbosity" in v2_issue.lower()


def test_v1_reading_id_is_stable_and_v2_rubric_does_not_collide() -> None:
    """Pinned: a v1 reading id with fixed inputs never drifts; v2 rubric is distinct."""
    base = {"generation_id": "gen-fixed", "reference_sha256": "ref-fixed", "reading_budget": None,
            "judge_identity": {"model": "opus_5_5", "scaffold": "claude_code_sub", "mock": False, "reader_index": 0,
                               "prompts": {"issue_v1": "digest-i1", "resolution_v1": "digest-r1"}}}
    assert reading_id(rubric_id="issue_v1", **base) == (
        "5774cdcc68d366abe5def3d74fbb00919ff339fd8442651516db213046271caa")
    assert reading_id(rubric_id="resolution_v1", **base) == (
        "7f06e46a0f676f600be2da1e77845637256f212131d36db21297101147986693")
    assert reading_id(rubric_id="issue_v2", **base) != reading_id(rubric_id="issue_v1", **base)
    assert reading_id(rubric_id="resolution_v2", **base) != reading_id(rubric_id="resolution_v1", **base)


def test_generation_id_hash_for_fixed_inputs() -> None:
    """Pinned generation_id for fixed inputs; also: varying ScorerConfig.reading_budgets or
    scorer.rubrics must not change generation_id (scorer settings enter no generation identity)."""
    from ape_review.config import ScorerConfig

    def gid() -> str:
        return generation_id(reviewer_id="rev-fixed", case_id="mathlib4#1@abc", patch_sha256="p-fixed",
                             workspace_key="", pr_text_sha256="t-fixed", cutoff_at="2026-01-01T00:00:00Z",
                             corpus_digests={}, parent_generation_id=None, sample_index=0)

    assert gid() == "2402a2b46f1bd5033123c1d692801f7535efd836418ba065c83302367ef12482"

    # Scorer settings are policy, not identity: varying the default budgets or the rubric list on
    # ScorerConfig must leave generation_id unchanged.
    stashed = gid()
    for _ in (ScorerConfig(matcher_model="m", matcher_scaffold="s"),
              ScorerConfig(matcher_model="m", matcher_scaffold="s", reading_budgets=[5, 10, None]),
              ScorerConfig(matcher_model="m", matcher_scaffold="s", rubrics=["issue_v2", "resolution_v2"]),
              ScorerConfig(matcher_model="m", matcher_scaffold="s", reading_budgets=[None],
                           rubrics=["issue_v1"])):
        assert gid() == stashed


@pytest.mark.parametrize(
    ("model", "scaffold", "expected_reviewer_id", "expected_generation_id"),
    [
        (
            "opus_5_5",
            "claude_code_sub",
            "45f348cae5aa878791800da891f2ff7f0e7dfc85f601ddd1f499923ac8d82821",
            "c7ae0134a405b742e6d41d42d7de18c40f0e4e923e63fe3eafd8e83fce41a032",
        ),
        (
            "elm_gpt_6_2_sol",
            "claude_code_sub",
            "ddb0153208cdd7ac3aa6056fe3c9c38887cb42bb2bdc29254fbc67c636373141",
            "d11bea4e1adb2e9e191d4f7bc71e54b2fab5b4adeb564fd8975b0a1a629bd38f",
        ),
        (
            "elm_gpt_6_2_sol",
            "codex_ro",
            "37df30a18ea05b771826d458960c89181af73641d8204464d89a47606da8b684",
            "3fb9e5a3074e3098370e6640804af5ae46a0f2fdaaa481975331226a123d067d",
        ),
    ],
)
def test_historical_run_inputs_identities_match_origin_ape_review(
    model: str, scaffold: str, expected_reviewer_id: str, expected_generation_id: str
) -> None:
    """Pinned 64-char hex reviewer_id and generation_id hashes verified against origin/ape-review
    (`efc19d67`), so any accidental drift in shipped configs, prompts, or identity hashing fails loudly."""
    case = PRInput(
        case_id=CASE,
        pr_number=42814,
        base_sha="base",
        reviewed_head_sha="head",
        patch_sha256="p" * 64,
        title=TextProvenance(text="feat: add Foo.bar_le"),
        description=TextProvenance(text="Adds a lemma."),
        diff="+theorem Foo.bar_le : True := trivial",
        changed_files=[],
    )
    inputs = run_inputs(
        reviewer="solo",
        reviewer_config={},
        model=model,
        scaffold=scaffold,
        case=case,
        cutoff_at="2026-01-01T00:00:00Z",
        configs_root=REPO_CONFIGS,
    )
    assert inputs.reviewer_id == expected_reviewer_id
    assert inputs.generation_id == expected_generation_id


def test_run_archived_calls_once_requeues_a_failure_and_then_serves_the_seal(tmp_path: Path) -> None:
    calls: list[int] = []

    async def produce() -> Review:
        calls.append(1)
        if len(calls) == 1:
            raise SystemFault("scaffold crashed")
        return _review()

    with pytest.raises(SystemFault):
        asyncio.run(run_archived(tmp_path, _inputs(), produce))
    assert RunArchive(tmp_path, GEN).archive_path.is_file()  # the failure is recorded, retryable
    assert asyncio.run(run_archived(tmp_path, _inputs(), produce)) == _review()
    assert asyncio.run(run_archived(tmp_path, _inputs(), produce)) == _review()
    assert len(calls) == 2 and (tmp_path / GEN / "failure-1.json").is_file()


@pytest.mark.parametrize("sealed", [False, True], ids=["stranded", "sealed"])
def test_mock_resume_reads_each_evidence_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sealed: bool) -> None:
    inputs = _inputs(mock=True)
    runs_root = tmp_path / ".mock"
    record = _run(runs_root, inputs, Dispatcher(lambda: _review()))
    run_dir = runs_root / GEN
    if not sealed:
        (run_dir / ARCHIVE).unlink()

    reads = []
    read_bytes = Path.read_bytes

    def track_read(path: Path) -> bytes:
        if path.parent == run_dir:
            reads.append(path.name)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", track_read)
    assert asyncio.run(run_archived(runs_root, inputs, pytest.fail)) == record.review
    assert sorted(reads) == sorted([INPUTS, REVIEW] + ([ARCHIVE] if sealed else []))
    assert json.loads(read_bytes(run_dir / ARCHIVE)) == record.model_dump(exclude={"review"})


@pytest.mark.parametrize("sealed", [False, True], ids=["stranded", "sealed"])
def test_execute_cannot_recover_a_legacy_mock(tmp_path: Path, sealed: bool) -> None:
    inputs = _inputs()
    mock_review = _review().model_copy(update={"trace": [StepTrace(step="review", model="mock")]})
    _run(tmp_path, inputs, Dispatcher(lambda: mock_review))
    if not sealed:
        (tmp_path / GEN / ARCHIVE).unlink()  # crash between review.json and archive.json
    before = _snapshot(tmp_path)
    with pytest.raises(ArchiveModeError, match="refusing mock review in execute mode"):
        asyncio.run(run_archived(tmp_path, inputs, pytest.fail))
    assert _snapshot(tmp_path) == before
