"""A study's own directory: manifest, plan, status, links to sealed runs, readings and report."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ape_review.bench.scorer import AskVerdict, ReadingResult
from ape_review.bench.study import StudyPlan, StudyPlanCell
from ape_review.bench.study_dir import StudyDir, StudyStatus, safe_case_id, safe_segment
from ape_review.config import CaseSetConfig, StudyConfig


def cell(gid: str, *, arm: str = "solo", case_id: str = "mathlib4#30458@abc", cached: bool = True) -> StudyPlanCell:
    return StudyPlanCell(arm=arm, model="opus_5_5", scaffold="claude_code_sub", case_id=case_id, sample_index=0,
                         generation_id=gid, parent_generation_id=None, already_cached=cached, cutoff_at=None)


def plan_of(*cells: StudyPlanCell) -> StudyPlan:
    cached = sum(c.already_cached for c in cells)
    return StudyPlan(study_id="s", cells=list(cells), total_sessions=len(cells), cached_sessions=cached,
                     outstanding_sessions=len(cells) - cached, estimated_tokens=0, estimated_five_hour_windows=0,
                     estimated_cost_usd=0)


def sealed_run(archive: Path, gid: str) -> Path:
    (archive / gid).mkdir(parents=True)
    (archive / gid / "archive.json").write_text("{}")
    return archive / gid


def reading(rid: str, gid: str = "g1") -> ReadingResult:
    return ReadingResult(reading_id=rid, generation_id=gid, case_id="c", rubric="issue_v1", reading_budget=5,
                         reader_index=0, verdicts=[AskVerdict(ask_id="a", verdict="no")], finding_count=1)


def test_names_must_be_single_safe_directory_names(tmp_path):
    for bad in ("", ".", "..", "../x", "a/b", ".hidden", "a\0b"):
        with pytest.raises(ValueError):
            safe_segment(bad)
        with pytest.raises(ValueError):
            StudyDir(tmp_path, bad)
    assert safe_case_id("mathlib4#30458@abc") == "mathlib4#30458@abc"
    assert safe_case_id("../x/y") == "x_y" and safe_case_id("local@1/2") == "local@1_2"
    assert StudyDir(tmp_path, "nov10_two_model_repl").path == tmp_path / "nov10_two_model_repl"


def test_manifest_plan_status_and_report_are_whole_files_replaced_atomically(tmp_path):
    study_dir = StudyDir(tmp_path / "studies", "s")
    study = StudyConfig.model_validate({"study_id": "s", "cases": "cs", "models": ["m"], "scaffolds": ["sc"],
                                        "baseline_arm": "solo", "arms": [{"name": "solo", "reviewer": "solo"}]})
    case_set = CaseSetConfig(name="cs", cases_jsonl=Path("cases.jsonl"))
    study_dir.write_manifest(study, case_set)
    manifest = json.loads(study_dir.study_path.read_text())
    assert manifest["study"]["baseline_arm"] == "solo" and manifest["case_set"]["name"] == "cs"
    assert study_dir.cells_dir.is_dir() and study_dir.judge_dir.is_dir()

    plan = plan_of(cell("g1"), cell("g2", cached=False))
    study_dir.write_plan(plan)
    assert StudyPlan.model_validate_json(study_dir.plan_path.read_text()) == plan

    assert study_dir.read_status() is None
    status = study_dir.status(plan, tmp_path / "runs", running=1, failed_cells={"g2": "boom"})
    study_dir.write_status(status)
    assert study_dir.read_status() == status
    assert (status.cached_sessions, status.outstanding_sessions, status.failed_sessions) == (1, 1, 1)
    assert (status.readings_count, status.report_ready) == (0, False)
    assert study_dir.status(plan, tmp_path / "runs", done=1).outstanding_sessions == 0
    assert not [p for p in study_dir.path.iterdir() if p.name.endswith(".tmp")]

    study_dir.write_report("# report\n", "{}\n")
    assert study_dir.report_ready and study_dir.report_md_path.read_text() == "# report\n"
    assert study_dir.status(plan, tmp_path / "runs").report_ready
    assert isinstance(StudyStatus.model_validate_json(study_dir.status_path.read_text()), StudyStatus)


def test_cells_link_to_sealed_runs_only(tmp_path):
    archive, study_dir = tmp_path / "runs", StudyDir(tmp_path / "studies", "s")
    sealed_run(archive, "g1")
    (archive / "g2").mkdir(parents=True)  # inputs written, no outcome yet
    plan = plan_of(cell("g1"), cell("g2", arm="history"), cell("g3", case_id="a/b", cached=False))
    assert study_dir.sync_links(plan, archive) == 1
    link = study_dir.cells_dir / "solo/opus_5_5/claude_code_sub/mathlib4#30458@abc/sample_0"
    assert link.is_symlink() and not os.path.isabs(os.readlink(link))  # same root: relative
    assert link.resolve() == (archive / "g1").resolve() and (link / "archive.json").is_file()
    assert study_dir.link_cell(plan.cells[1], archive) is None and study_dir.link_cell(plan.cells[2], archive) is None

    sealed_run(archive, "g3")
    linked = study_dir.link_cell(plan.cells[2], archive)
    assert linked is not None and linked.parent.name == "a_b" and linked.resolve() == (archive / "g3").resolve()
    assert study_dir.link_cell(plan.cells[0], archive) == link  # idempotent

    elsewhere = tmp_path / "other_runs"
    sealed_run(elsewhere, "g1")
    study_dir.link_cell(plan.cells[0], elsewhere)  # the archive moved: the link follows
    assert link.resolve() == (elsewhere / "g1").resolve()


def test_readings_are_appended_a_line_at_a_time_and_read_back_by_id(tmp_path):
    study_dir = StudyDir(tmp_path, "s")
    assert study_dir.load_readings() == {}
    study_dir.append_reading("solo", reading("r1"))
    study_dir.append_reading("history", reading("r2", "g2"))
    study_dir.append_reading("solo", reading("r1").model_copy(update={"finding_count": 9}))  # a repeat
    with open(study_dir.readings_path, "a") as handle:
        handle.write("\n   \n")
    loaded = study_dir.load_readings()
    assert list(loaded) == ["r1", "r2"] and loaded["r1"] == ("solo", reading("r1"))
    assert loaded["r2"][0] == "history"
    assert study_dir.status(plan_of(cell("g1")), tmp_path).readings_count == 2

    other = tmp_path / "elsewhere.jsonl"
    study_dir.append_reading("solo", reading("r9"), other)
    assert list(study_dir.load_readings(other)) == ["r9"]

    for bad in ("not json", '{"arm": "solo"}', '{"arm": 3, "reading": %s}' % reading("r3").model_dump_json(),
                '{"arm": "solo", "reading": {"reading_id": "r4"}}'):
        broken = tmp_path / "broken.jsonl"
        broken.write_text(f'{{"arm": "solo", "reading": {reading("r5").model_dump_json()}}}\n{bad}\n')
        with pytest.raises(ValueError, match=r"broken.jsonl:2: not a reading line"):
            study_dir.load_readings(broken)
