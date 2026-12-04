"""Every module together at zero spend: the CLI's `pr` and `study` commands over real flat configs,
the three built-in reviewers in mock mode, the run archive, true-prefix scoring and the report, and
the workspace task's review tools on an MCP server."""

from __future__ import annotations

import asyncio
import functools
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ape.scaffolds.ape_agent.config import ApeAgentConfig
from ape.tasks.base import create_task_from_data
from ape_review import verifier
from ape_review.archive import RunArchive
from ape_review.bench.gold import GoldReference, MaintainerAsk, StratumMeta
from ape_review.cli import DEFAULT_HOOKS, RuntimeHooks, main, mock_judge
from ape_review.reviewers import get_reviewer_class
from ape_review.reviewers.solo import SoloSubmission
from ape_review.runtime import MOCK_ITEMS, REVIEW_WORKSPACE_TASK_TYPE
from ape_review.schema import FileChange, PRInput, Review, TextProvenance

ROOT = Path(__file__).resolve().parents[2]
CUTOFF = "2026-02-01T00:00:00+00:00"
MAIN, QUIET, AI = "mathlib4#101@a1", "mathlib4#102@b2", "mathlib4#103@c3"


def make_pr(case_id: str, number: int) -> PRInput:
    return PRInput(case_id=case_id, pr_number=number, base_sha="b" * 40, reviewed_head_sha="h" * 40,
                   patch_sha256=f"{number:064d}", title=TextProvenance(text=f"feat: lemma {number}"),
                   description=TextProvenance(text="Adds a lemma."), diff="+theorem foo : True := trivial\n",
                   changed_files=[FileChange(path="Mathlib/Foo.lean", status="modified", additions=1)])


def write_lines(path: Path, models) -> Path:
    path.write_text("".join(m.model_dump_json() + "\n" for m in models), encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Shipped model and scaffold configs, plus a case set (main, quiet, AI-enriched) and a study
    with the solo baseline, the conventions treatment and the reconciled wrapper of solo."""
    for kind, name in (("models", "opus_5_5"), ("scaffolds", "claude_code_sub")):
        (tmp_path / "configs" / kind).mkdir(parents=True)
        shutil.copy(ROOT / "configs" / kind / f"{name}.yaml", tmp_path / "configs" / kind)
    cases = [make_pr(MAIN, 101), make_pr(QUIET, 102), make_pr(AI, 103)]
    write_lines(tmp_path / "cases.jsonl", cases)
    write_lines(tmp_path / "gold.jsonl", [
        GoldReference(case_id=case.case_id, pr_number=case.pr_number,
                      asks=[MaintainerAsk(ask_id=f"{case.case_id}/a{i}", text=f"ask {i}") for i in range(n)])
        for case, n in zip(cases, (3, 0, 2), strict=True)])
    write_lines(tmp_path / "strata.jsonl", [
        StratumMeta(case_id=c.case_id, pr_number=c.pr_number, stratum="ai_enriched" if c.case_id == AI else "main",
                    ai_evidence=c.case_id == AI) for c in cases])
    (tmp_path / "cutoffs.json").write_text(json.dumps({c.case_id: CUTOFF for c in cases}))
    (tmp_path / "catalogue.json").write_text(json.dumps({
        "cutoff_at": "2026-01-01T00:00:00Z", "source_digest": "d",
        "entries": [{"id": "simp-only", "rule": "Use `simp only` in non-terminal position.",
                     "latest_timestamp": "2025-12-01T00:00:00Z", "source_refs": ["mathlib4#77"]}]}))
    (tmp_path / "configs/cases").mkdir()
    (tmp_path / "configs/cases/val.yaml").write_text(json.dumps({
        "name": "val", "cases_jsonl": str(tmp_path / "cases.jsonl"), "gold_path": str(tmp_path / "gold.jsonl"),
        "strata_path": str(tmp_path / "strata.jsonl"), "cutoffs_path": str(tmp_path / "cutoffs.json")}))
    (tmp_path / "configs/studies").mkdir()
    (tmp_path / "configs/studies/ladder.yaml").write_text(json.dumps({
        "study_id": "ladder", "cases": "val", "models": ["opus_5_5"], "scaffolds": ["claude_code_sub"],
        "scorer": {"matcher_model": "opus_5_5", "matcher_scaffold": "claude_code_sub", "rubrics": ["issue_v1"],
                   "reading_budgets": [5, None], "anchor_arm": "solo"},
        "arms": [{"name": "reconciled", "reviewer": "reconciled", "parent_arm": "solo"},
                 {"name": "conventions", "reviewer": "conventions",
                  "config": {"catalogue_path": str(tmp_path / "catalogue.json"), "delivery_mode": "raw_sentences"}},
                 {"name": "solo", "reviewer": "solo"}]}))
    return tmp_path


def cli(root: Path, *argv: str, hooks: RuntimeHooks = DEFAULT_HOOKS) -> int:
    studies = ["--studies-root", str(root / "studies")] if argv[0] == "study" else []
    return main([*argv, "--configs-root", str(root / "configs"), "--archive-root", str(root / "runs"), *studies],
                hooks=hooks)


def sealed(root: Path) -> list[Path]:
    return sorted(p for p in (root / "runs/.mock").iterdir() if not p.name.startswith("."))


def test_reviewers_are_registered_on_package_import():
    assert {get_reviewer_class(name).name for name in ("solo", "conventions", "reconciled")} == \
        {"solo", "conventions", "reconciled"}


def test_pr_mock_seals_a_verified_review_and_serves_it_again(root, capsys):
    argv = ("pr", "--case-file", str(root / "cases.jsonl"), "--case-id", MAIN, "--reviewer", "solo",
            "--model", "opus_5_5", "--scaffold", "claude_code_sub")
    assert cli(root, *argv, "--mock") == 0
    out = capsys.readouterr().out
    assert f"{MOCK_ITEMS} finding(s); sealed in" in out and "Fix: review findings 1 suggested_fix" in out
    [run_dir] = sealed(root)
    assert {p.name for p in run_dir.iterdir()} == {"inputs.json", "review.json", "archive.json"}
    inputs, record = RunArchive.load_verified(run_dir)
    assert inputs.mock is True
    assert inputs.reviewer == "solo" and inputs.prompts["prompt_file"] == (ROOT / "prompts/solo.md").read_text()
    assert len(record.review.findings) == MOCK_ITEMS and record.review.trace[0].model == "mock"

    before = {p.name: p.read_bytes() for p in run_dir.iterdir()}
    assert cli(root, *argv, "--mock", "--json") == 0  # sealed: served from the archive, nothing rewritten
    assert json.loads(capsys.readouterr().out)["generation_id"] == run_dir.name
    assert {p.name: p.read_bytes() for p in run_dir.iterdir()} == before and sealed(root) == [run_dir]
    assert cli(root, *argv, "--dry-run") == 0
    assert json.loads(capsys.readouterr().out).items() >= {"generation_id": run_dir.name, "sealed": False}.items()


def test_study_plans_runs_scores_and_reports_end_to_end_in_mock_mode(root, capsys):
    assert cli(root, "study", "plan", "ladder", "--json") == 0
    plan = json.loads(capsys.readouterr().out)
    cells = plan["cells"]
    assert (plan["total_sessions"], plan["outstanding_sessions"]) == (9, 9)
    assert [c["arm"] for c in cells] == ["conventions"] * 3 + ["solo"] * 3 + ["reconciled"] * 3
    assert {c["cutoff_at"] for c in cells} == {CUTOFF}  # from the case set's cutoffs_path
    solo_of = {c["case_id"]: c["generation_id"] for c in cells if c["arm"] == "solo"}

    study_dir = root / "studies" / "ladder"
    assert json.loads((study_dir / "study.json").read_text())["study"]["study_id"] == "ladder"
    assert json.loads((study_dir / "plan.json").read_text())["outstanding_sessions"] == 9

    assert cli(root, "study", "run", "ladder", "--mock") == 0
    study_dir = root / "studies/.mock/ladder"
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ran": 9, "cached": 0, "failed": {}, "study_dir": str(study_dir)}
    assert "[9/9 done | 0 running | 0 failed |" in captured.err  # live progress, one line per event
    status = json.loads((study_dir / "status.json").read_text())
    assert (status["cached_sessions"], status["outstanding_sessions"], status["done_sessions"]) == (9, 0, 9)
    links = sorted(p for p in (study_dir / "cells").rglob("sample_0"))
    assert len(links) == 9 and {p.resolve().name for p in links} == {c["generation_id"] for c in cells}
    for cell in cells:
        run_dir = root / "runs/.mock" / cell["generation_id"]
        inputs, record = RunArchive.load_verified(run_dir)
        # The plan's id is the one written to inputs.json, byte for byte.
        assert json.loads((run_dir / "inputs.json").read_bytes())["generation_id"] == cell["generation_id"]
        assert (inputs.reviewer, inputs.cutoff_at) == (cell["arm"], CUTOFF)  # arms are named for their reviewer
        if cell["arm"] == "reconciled":  # the wrapper revised solo's sealed review, not a fresh draft
            parent = solo_of[cell["case_id"]]
            assert inputs.parent_generation_id == cell["parent_generation_id"] == parent
            assert record.review.intermediate[0] == {"step": "parent", "generation_id": parent,
                                                     "findings": MOCK_ITEMS, "verified_edits": 0}
        if cell["arm"] == "conventions":
            assert [t.step for t in record.review.trace] == ["select", "review"]
            assert inputs.corpus_digests.keys() == {"catalogue_path"}

    assert cli(root, "study", "plan", "ladder") == 0
    assert "9 sessions, 0 cached, 9 outstanding" in capsys.readouterr().out
    assert cli(root, "study", "plan", "ladder", "--mock") == 0
    assert "9 sessions, 9 cached, 0 outstanding" in capsys.readouterr().out
    assert cli(root, "study", "run", "ladder", "--mock") == 0
    assert json.loads(capsys.readouterr().out)["ran"] == 0
    assert cli(root, "study", "status", "ladder", "--mock", "--json") == 0
    status = json.loads(capsys.readouterr().out)
    assert (status["cached_sessions"], status["outstanding_sessions"], status["readings_count"]) == (9, 0, 0)
    assert status["by_model_arm"]["opus_5_5 × solo"] == {"cached": 3, "outstanding": 0}
    assert status["report_ready"] is False and status["workspaces_ready"] == 0

    packets = []

    def recording_judge(scorer, **kwargs):
        async def judge(payload):
            packets.append(payload)
            return await mock_judge(payload)
        return judge

    readings = study_dir / "readings.jsonl"
    hooks = RuntimeHooks(review=DEFAULT_HOOKS.review, judge=recording_judge)
    assert cli(root, "study", "score", "ladder", "--mock", hooks=hooks) == 0
    assert "wrote 36 readings" in capsys.readouterr().out
    rows = [json.loads(line) for line in readings.read_text().splitlines()]
    assert len(rows) == 3 * 3 * 2 * 2  # arms x cases x budgets x the default two readers
    assert {r["reading"]["reading_budget"]: r["reading"]["finding_count"] for r in rows} == {5: 5, None: MOCK_ITEMS}
    at_5 = [p for p in packets if p["reading_budget"] == 5]
    assert at_5 and all([f["index"] for f in r["findings"]] == [1, 2, 3, 4, 5] for p in at_5 for r in p["reviews"])
    assert not any("findings 6" in json.dumps(p) or "findings 7" in json.dumps(p) for p in at_5)  # true prefix
    assert len(packets) == 2 * 2 * 2  # two readers; the quiet PR is read without the judge
    first, second = (p for p in packets if p["reading_budget"] is None and p["case_id"] == packets[0]["case_id"])
    assert sorted(r["alias"] for r in first["reviews"]) == sorted(r["alias"] for r in second["reviews"])

    before, packets[:] = readings.read_bytes(), []
    assert cli(root, "study", "score", "ladder", "--mock", hooks=hooks) == 0  # resumed: everything is cached
    out = capsys.readouterr().out
    assert "wrote 0 readings" in out and "36 were already there" in out
    assert packets == [] and readings.read_bytes() == before

    assert cli(root, "study", "report", "ladder", "--mock", "--format", "json", "--n-boot", "50") == 0  # baseline: the anchor
    report = json.loads(capsys.readouterr().out)
    assert json.loads((study_dir / "report.json").read_text()) == report
    assert (study_dir / "report.md").read_text().startswith("|")
    assert json.loads((study_dir / "status.json").read_text())["report_ready"] is True
    assert report["partial_credit"] == 0.0
    row = {(r["stratum"], r["arm"], r["budget"]): r for r in report["rows"]}
    main_solo, ai_solo = row[("main", "solo", 5)], row[("ai_enriched", "solo", 5)]
    assert (main_solo["prs"], main_solo["prs_with_asks"], main_solo["quiet_prs"]) == (2, 1, 1)
    assert main_solo["quiet_burden"] == 5.0  # findings shown on the quiet PR at @5
    assert main_solo["ask_micro_recall"] == pytest.approx(1 / 3)  # reached only: 1 of 3 asks
    assert main_solo["partial_rate"] == pytest.approx(1 / 3)  # the partial is reported, not credited
    assert (ai_solo["prs"], ai_solo["ask_micro_recall"], ai_solo["partial_rate"]) == (1, 0.5, 0.5)
    assert {(p["stratum"], p["treatment"]) for p in report["paired"]} == {
        (s, t) for s in ("main", "ai_enriched") for t in ("conventions", "reconciled")}


def test_execute_dispatches_every_mocked_cell_and_score_requires_real_seals(root, monkeypatch, capsys):
    assert cli(root, "study", "run", "ladder", "--mock") == 0
    capsys.readouterr()
    mock_runs = {path.name for path in sealed(root)}
    assert len(mock_runs) == 9

    dispatched = []

    async def review(case, inputs, *, archive_root, mock, **kwargs):
        assert not mock
        dispatched.append(inputs.generation_id)
        with RunArchive(archive_root, inputs.generation_id) as archive:
            archive.prepare_inputs(inputs)
            return archive.accept_review(Review(case_id=case.case_id, generation_id=inputs.generation_id)).review

    hooks = RuntimeHooks(review=review, judge=lambda *args, **kwargs: pytest.fail)
    assert cli(root, "study", "score", "ladder", "--execute", hooks=hooks) == 2
    assert "9 generation(s) are not sealed" in capsys.readouterr().err
    monkeypatch.setattr("ape_review.workspaces.reviewed_workspace_ready", lambda *args, **kwargs: True)
    assert cli(root, "study", "run", "ladder", "--execute", hooks=hooks) == 0
    assert set(dispatched) == mock_runs
    assert cli(root, "study", "run", "ladder", "--execute", hooks=hooks) == 0
    assert len(dispatched) == 9
    for gid in mock_runs:
        assert RunArchive.load_verified(root / "runs" / gid)[1].review.findings == []
        assert len(RunArchive.load_verified(root / "runs/.mock" / gid)[1].review.findings) == MOCK_ITEMS


class FakeLean:
    """`lake setup-file` and `lean --json` stand-ins: every file compiles cleanly."""

    async def __call__(self, command, cwd, timeout):
        if list(command[:2]) == ["lake", "setup-file"]:
            return json.dumps({"name": "Mathlib.Foo", "options": {}}) + "\n", "", 0
        return "", "", 0


def test_workspace_task_registers_its_tool_session_and_records_verified_edits(tmp_path, monkeypatch):
    from fastmcp import FastMCP

    workspace = tmp_path / "reviewed"
    (workspace / "Mathlib").mkdir(parents=True)
    (workspace / "Mathlib/Foo.lean").write_text("namespace Foo\n\ntheorem qux : True := trivial\n\nend Foo\n")
    monkeypatch.setattr(verifier, "ColdLeanVerifier", functools.partial(verifier.ColdLeanVerifier, runner=FakeLean()))
    task = create_task_from_data({
        "task_type": REVIEW_WORKSPACE_TASK_TYPE, "task_id": "t", "prompt": "Review it.",
        "workspace_root": str(workspace), "output_schema_json": json.dumps(SoloSubmission.model_json_schema()),
        "review_tools": ["lean_verify_edit", "declaration_search"], "changed_files": ["Mathlib/Foo.lean"],
        "cutoff_at": CUTOFF, "exclude_pr": 101}, ApeAgentConfig())
    mcp = FastMCP("review")

    async def scenario():
        await task.register_task_tools(mcp)
        names = {tool.name for tool in await mcp.list_tools()}
        found = await mcp.call_tool("declaration_search", {"query": "Foo.qux"})
        edited = await mcp.call_tool("lean_verify_edit", {"path": "Mathlib/Foo.lean", "declaration": "Foo.qux",
                                                          "new_declaration": "theorem qux : True := by trivial"})
        return names, found.structured_content, edited.structured_content

    names, found, edited = asyncio.run(scenario())
    assert names == {"lean_verify_edit", "declaration_search", "submit_result"}
    assert found["results"][0]["metadata"].items() >= {"path": "Mathlib/Foo.lean", "in_pr": True}.items()
    assert edited["outcome"] == "compiled"
    [edit] = task.verified_edits
    assert edit.ok and edit.path == "Mathlib/Foo.lean" and "+theorem qux : True := by trivial" in edit.patch


def test_the_module_cli_prints_its_help():
    done = subprocess.run([sys.executable, "-m", "ape_review.cli", "--help"], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=ROOT, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "ape-review" in done.stdout and "study" in done.stdout
