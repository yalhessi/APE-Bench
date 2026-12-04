"""`ape-review`: review one PR, or plan, run, score and report a study.

    ape-review pr (--case-file F [--case-id ID] | --repo R --base B --head H)
                  --reviewer solo --model M --scaffold S [--cutoff ISO] [--parent GENERATION_ID]
                  (--dry-run | --mock | --execute)
    ape-review study plan   STUDY [--cutoffs F] [--mock] [--json]
    ape-review study status STUDY [--mock] [--json]
    ape-review study run    STUDY (--mock | --execute) [--max-concurrency N]
    ape-review study score  STUDY (--mock | --execute) [--out READINGS.jsonl] [--max-concurrency N]
    ape-review study report STUDY [--mock] [--readings READINGS.jsonl] [--baseline ARM] [--format md|json] [--out F]
    ape-review study selection STUDY [--key KEY.json] [--format md|json] [--run (--mock | --execute)]

Spending is opt-in: `pr`, `study run` and `study score` need `--execute`, or `--mock` for a
zero-spend pass through the same path (`runtime.mock_answer` answers every step; the mock judge
credits a fixed pattern). `study plan` and `study report` never spend, nor does `study selection`
without `--run`: it scores the convention selections sealed reviews recorded against the case set's
selection key. With `--run` it runs only the convention arms' selection (select, and the filter
where the arm has one; never the review step or the judge) and needs `--mock` or `--execute`. Exit status 2 is a usage
error, 1 a refused or failed run.

Real reviews are sealed under `--archive-root/<generation_id>/`, mock reviews under
`--archive-root/.mock/<generation_id>/` (`inputs.json`, `review.json`,
`archive.json`), whose id `config.run_inputs` computes for planning, caching and running alike; a
sealed generation is never run again.

A study owns `--studies-root/<study_id>/` (under `.mock/` for a mock run or score). It holds
the resolved configs, plan, live
status, `cells/` links to its sealed runs, judge traces, `readings.jsonl` (appended as packets
are read, so `score` resumes) and `report.md`/`report.json`. `run` and `score` size their pools
from the study's `execution:` block; `--max-concurrency` overrides the global cap.

`ape_review.bench` (and with it the gold references) is imported only inside the `study`
commands, so `ape-review pr` runs with the benchmark absent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from ape_review.archive import ArchiveError, RunArchive, RunInputs, mode_root
from ape_review.runtime import LocalRuntime, case_runtime, load_prompt, review_archived, scaffold_config
from ape_review.schema import FileChange, PRInput, Review, TextProvenance, sha256_bytes

class CliError(Exception):
    """A refusal reported to the user with exit status 2."""


@dataclass
class RuntimeHooks:
    """What the CLI spends through: `review(pr, inputs, *, archive_root, mock)` seals one
    generation; `judge(scorer, *, mock, configs_root, archive_root, judge_dir)` returns a judge
    runner whose sessions leave their traces under `judge_dir`."""

    review: Callable[..., Awaitable[Review]]
    judge: Callable[..., Callable[[dict[str, Any]], Awaitable[Any]]]


def _config() -> Any:
    try:
        return import_module("ape_review.config")
    except ImportError as exc:
        raise CliError("this command reads configs/ and needs ape_review.config") from exc


# --- Inputs ------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise CliError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def pr_input_from_git(repo: Path, base: str, head: str) -> PRInput:
    """A local PR between two commits; title and description are absent."""
    base_sha, head_sha = (_git(repo, "rev-parse", f"{ref}^{{commit}}").strip() for ref in (base, head))
    diff = _git(repo, "diff", "--no-color", f"{base_sha}..{head_sha}")
    status_of = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}
    counts = {}
    for line in _git(repo, "diff", "--numstat", "--no-renames", f"{base_sha}..{head_sha}").splitlines():
        added, deleted, path = line.split("\t", 2)
        counts[path] = (int(added) if added != "-" else 0, int(deleted) if deleted != "-" else 0)
    changed = []
    for line in _git(repo, "diff", "--name-status", "--no-renames", f"{base_sha}..{head_sha}").splitlines():
        status, path = line.split("\t", 1)
        added, deleted = counts.get(path, (0, 0))
        changed.append(FileChange(path=path, status=status_of.get(status[0], "modified"),
                                  additions=added, deletions=deleted))
    absent = TextProvenance(text="", status="absent")
    return PRInput(case_id=f"local@{head_sha[:12]}", base_sha=base_sha, reviewed_head_sha=head_sha,
                   patch_sha256=sha256_bytes(diff.encode("utf-8")), title=absent, description=absent,
                   diff=diff, changed_files=changed)


def _load_pr(args: argparse.Namespace) -> PRInput:
    if args.case_file:
        lines = Path(args.case_file).read_text(encoding="utf-8").splitlines()
        cases = [PRInput.model_validate_json(line) for line in lines if line.strip()]
        chosen = [c for c in cases if args.case_id in (None, c.case_id)]
        if len(chosen) != 1:
            raise CliError(f"{args.case_file}: --case-id must select exactly one of {[c.case_id for c in cases]}")
        return chosen[0]
    if not (args.repo and args.base and args.head):
        raise CliError("give --case-file, or all of --repo, --base and --head")
    return pr_input_from_git(Path(args.repo), args.base, args.head)


def _load_study(args: argparse.Namespace) -> tuple[Any, Any, list[PRInput]]:
    from ape_review.bench.gold import load_cases

    cfg = _config()
    study = cfg.load_study(args.study, args.configs_root)
    case_set = cfg.load_case_set(study.cases, args.configs_root)
    cases = load_cases(case_set.cases_jsonl, expected_sha256=case_set.cases_sha256, pr_numbers=case_set.pr_numbers)
    return study, case_set, cases


def arm_inputs(configs_root: Path, *, arm: Any, model: str, scaffold: str, case: PRInput, sample_index: int,
               cutoff_at: str | None, parent_generation_id: str | None,
               corpora: dict[str, Path] | None = None) -> RunInputs:
    """One study cell's `RunInputs`; planning takes its `generation_id`, running writes it whole."""
    return _config().run_inputs(
        reviewer=arm.reviewer, reviewer_config=arm.config, model=model, scaffold=scaffold, case=case,
        configs_root=configs_root, role_models=arm.role_models, role_scaffolds=arm.role_scaffolds,
        sample_index=sample_index, cutoff_at=cutoff_at, parent_generation_id=parent_generation_id,
        corpora=corpora)


def _workspace_ready(args: argparse.Namespace) -> Callable[[PRInput], bool]:
    from ape_review.workspaces import reviewed_workspace_ready

    return lambda case: reviewed_workspace_ready(case, workspaces_root=args.workspaces_root)


def _plan(args: argparse.Namespace, study: Any, case_set: Any, cases: list[PRInput], *,
          refuse_mismatch: bool = False) -> Any:
    from ape_review.bench.study import archived_in, plan_study

    path = args.cutoffs or case_set.cutoffs_path
    cutoffs = json.loads(Path(path).read_text(encoding="utf-8")) if path else None
    corpora = case_set.corpora()
    is_cached = archived_in(args.runs_root, mock=args.mock, refuse_mismatch=refuse_mismatch)
    return plan_study(
        study, cases, cutoffs=cutoffs, is_cached=is_cached,
        generation_id_for=lambda **cell: arm_inputs(args.configs_root, corpora=corpora, **cell).generation_id,
        workspace_ready=_workspace_ready(args))


def _study_dir(args: argparse.Namespace, study: Any) -> Any:
    from ape_review.bench.study_dir import StudyDir

    # Selection-only runs already keep their traces and scorecards in per-mode directories.
    mock = args.mock and args.study_command != "selection"
    return StudyDir(mode_root(args.studies_root, mock=mock), study.study_id)


def _record_plan(args: argparse.Namespace, study: Any, case_set: Any, plan: Any) -> Any:
    """Write the study's manifest, plan and status and link its cached cells; the StudyDir."""
    study_dir = _study_dir(args, study)
    study_dir.write_manifest(study, case_set)
    study_dir.write_plan(plan)
    study_dir.sync_links(plan, args.runs_root)
    study_dir.write_status(study_dir.status(plan, args.runs_root))
    return study_dir


def _pool(study: Any, configs_root: Path) -> tuple[dict[str, int], Callable[[Any], list[str]]]:
    """`(bucket_limits, buckets_for)` for `run_study`: a cell takes a slot of its model's route
    and of its model, capped by the study's `execution` block."""
    execution = study.execution
    route_of = {model: _config().load_model(model, configs_root).route for model in study.models}
    limits = {**{f"route:{route}": cap for route, cap in execution.per_route_concurrency.items()},
              **{f"model:{model}": cap for model, cap in execution.per_model_concurrency.items()}}
    return limits, lambda cell: [f"route:{route_of[cell.model]}", f"model:{cell.model}"]


def _cap(args: argparse.Namespace, default: int) -> int:
    """`--max-concurrency` when given, else the study's own setting."""
    return default if args.max_concurrency is None else args.max_concurrency


def _pool_line(study: Any, args: argparse.Namespace) -> str:
    execution = study.execution

    def caps(mapping: dict[str, int]) -> str:
        return " ".join(f"{key}:{value}" for key, value in sorted(mapping.items())) or "none"

    return (f"pool: max={_cap(args, execution.max_concurrency)}, routes={caps(execution.per_route_concurrency)}, "
            f"models={caps(execution.per_model_concurrency)}, judge={_cap(args, execution.judge_concurrency)}")


class _Progress:
    """One line per event on stderr: `[12/80 done | 8 running | 0 failed | 04:12] done opus_5_5/solo #30458`."""

    def __init__(self) -> None:
        self.started = time.monotonic()

    def line(self, counts: str, what: str) -> None:
        minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
        print(f"[{counts} | {minutes:02d}:{seconds:02d}] {what}", file=sys.stderr, flush=True)


def _named(case_ids: Sequence[str], cases: Sequence[PRInput]) -> str:
    pr_of = {c.case_id: c.pr_number for c in cases}
    return ", ".join(f"#{pr_of[i]}" if pr_of.get(i) is not None else i for i in case_ids)


def _execute_blockers(study: Any, case_set: Any, cases: list[PRInput], plan: Any) -> list[str]:
    """Why `study run --execute` would fail before its first model call: an outstanding case with
    no reviewed workspace, or an arm switching on a search tool the case set has no corpus for."""
    needed = {cell.case_id for cell in plan.outstanding()}
    problems = []
    if missing := [case_id for case_id in plan.missing_workspaces if case_id in needed]:
        problems.append(f"no reviewed workspace for {_named(missing, cases)}")
    corpora = case_set.corpora()
    for arm in study.arms:
        for tool, flag in _config().CORPUS_TOOL_FLAGS.items():
            if arm.config.get(flag) and tool not in corpora:
                problems.append(f"arm {arm.name!r} sets {flag} but case set {case_set.name!r} names no corpus for {tool}")
    return problems


def format_review(review: Review, run_dir: Path) -> str:
    """The review as its author would read it, findings in order."""
    lines = [f"{len(review.findings)} finding(s); sealed in {run_dir}", ""]
    for n, finding in enumerate(review.findings, 1):
        target = finding.target
        where = target.path or "(whole PR)"
        if target.line_start is not None:
            where += f":{target.line_start}" + (f"-{target.line_end}" if target.line_end not in (None, target.line_start) else "")
        lines += [f"{n}. {where}", f"   {finding.claim}", f"   Fix: {finding.suggested_fix}"]
        if finding.fallback:
            lines.append(f"   Smallest fix: {finding.fallback}")
        if finding.patch:
            lines += ["   Compiled patch:", *(f"     {line}" for line in finding.patch.rstrip().splitlines())]
    if review.message.strip():
        lines += ["", review.message.strip()]
    return "\n".join(lines)


# --- Commands ----------------------------------------------------------------------------------


def _close_lean_servers() -> None:
    """Kill the persistent Lean servers a `verifier_backend: server` run started (none otherwise)."""

    module = sys.modules.get("ape_review.verifier_server")
    if module is not None:
        module.close_default_pool()


def cmd_pr(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    pr = _load_pr(args)
    inputs = _config().run_inputs(
        reviewer=args.reviewer, reviewer_config=json.loads(args.reviewer_config or "{}"), model=args.model,
        scaffold=args.scaffold, case=pr, configs_root=args.configs_root, cutoff_at=args.cutoff,
        parent_generation_id=args.parent)
    run_dir = args.runs_root / inputs.generation_id
    if args.dry_run:
        try:
            RunArchive.load_verified(run_dir, mock=False)
            sealed = True
        except ArchiveError:
            sealed = False
        print(json.dumps({"generation_id": inputs.generation_id, "case_id": pr.case_id,
                          "patch_sha256": pr.patch_sha256, "changed_files": len(pr.changed_files),
                          "reviewer": args.reviewer, "reviewer_config": inputs.effective_config,
                          "model": args.model, "scaffold": args.scaffold,
                          "sealed": sealed}, indent=2))
        return 0
    try:
        review = asyncio.run(hooks.review(pr, inputs, archive_root=args.archive_root, mock=args.mock,
                                          workspaces_root=args.workspaces_root))
    finally:
        _close_lean_servers()
    print(review.model_dump_json(indent=2) if args.json else format_review(review, run_dir))
    return 0


def cmd_plan(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    study, case_set, cases = _load_study(args)
    plan = _plan(args, study, case_set, cases)
    study_dir = _record_plan(args, study, case_set, plan)
    if args.json:
        print(plan.model_dump_json(indent=2))
        return 0
    print(f"{plan.study_id}: {plan.total_sessions} sessions, {plan.cached_sessions} cached, "
          f"{plan.outstanding_sessions} outstanding; ~{plan.estimated_tokens:,} tokens, "
          f"~{plan.estimated_five_hour_windows} five-hour windows, ~${plan.estimated_cost_usd}")
    print(_pool_line(study, args))
    print(f"workspaces: {plan.workspaces_ready}/{plan.total_cases} ready"
          + (f"; missing {_named(plan.missing_workspaces, cases)}" if plan.missing_workspaces else ""))
    for problem in _execute_blockers(study, case_set, cases, plan):
        print(f"--execute would be refused: {problem}")
    print(f"study dir: {study_dir.path}")
    return 0


def cmd_status(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    """Where a study stands, from the archive and its directory. Writes nothing."""
    study, case_set, cases = _load_study(args)
    plan = _plan(args, study, case_set, cases)
    study_dir = _study_dir(args, study)
    by_cell: dict[str, dict[str, int]] = {}
    for cell in plan.cells:
        counts = by_cell.setdefault(f"{cell.model} × {cell.arm}", {"cached": 0, "outstanding": 0})
        counts["cached" if cell.already_cached else "outstanding"] += 1
    last_run = study_dir.read_status()
    summary = {"study_id": plan.study_id, "total_sessions": plan.total_sessions,
               "cached_sessions": plan.cached_sessions, "outstanding_sessions": plan.outstanding_sessions,
               "by_model_arm": by_cell, "workspaces_ready": plan.workspaces_ready, "total_cases": plan.total_cases,
               "readings_count": len(study_dir.load_readings()), "report_ready": study_dir.report_ready,
               "study_dir": str(study_dir.path),
               "last_update": None if last_run is None else last_run.model_dump(
                   mode="json", include={"updated_at", "running_sessions", "failed_sessions", "failed_cells"})}
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    print(f"{plan.study_id}: {plan.cached_sessions}/{plan.total_sessions} cached, "
          f"{plan.outstanding_sessions} outstanding")
    width = max(map(len, by_cell))
    for name, counts in by_cell.items():
        print(f"  {name:<{width}}  {counts['cached']} cached, {counts['outstanding']} outstanding")
    print(f"workspaces: {plan.workspaces_ready}/{plan.total_cases} ready")
    print(f"readings: {summary['readings_count']} in {study_dir.readings_path}")
    print(f"report: {'ready' if study_dir.report_ready else 'not written'} ({study_dir.report_md_path})")
    if last_run is not None:
        print(f"last update {last_run.updated_at}: {last_run.running_sessions} running, "
              f"{last_run.failed_sessions} failed")
    print(f"study dir: {study_dir.path}")
    return 0


def cmd_run(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    from ape_review.bench.study import run_study

    study, case_set, cases = _load_study(args)
    plan = _plan(args, study, case_set, cases, refuse_mismatch=True)
    if args.execute and (problems := _execute_blockers(study, case_set, cases, plan)):
        raise CliError("refusing --execute: " + "; ".join(problems))
    case_of, arm_of = {c.case_id: c for c in cases}, {a.name: a for a in study.arms}
    corpora = case_set.corpora()

    async def execute(cell: Any) -> Review:
        case = case_of[cell.case_id]
        inputs = arm_inputs(args.configs_root, arm=arm_of[cell.arm], model=cell.model, scaffold=cell.scaffold,
                            case=case, sample_index=cell.sample_index, cutoff_at=cell.cutoff_at,
                            parent_generation_id=cell.parent_generation_id, corpora=corpora)
        if inputs.generation_id != cell.generation_id:
            raise RuntimeError(f"{cell.arm}/{cell.case_id}: configs changed since planning; plan again")
        return await hooks.review(case, inputs, archive_root=args.archive_root, mock=args.mock,
                                  workspaces_root=args.workspaces_root, corpora=corpora)

    study_dir = _record_plan(args, study, case_set, plan)
    bucket_limits, buckets_for = _pool(study, args.configs_root)
    counts = {"running": 0, "done": 0}
    failed: dict[str, str] = {}
    readings_count = len(study_dir.load_readings())  # a run adds none
    progress = _Progress()

    def on_event(event: str, cell: Any, payload: Any) -> None:
        if event == "started":
            counts["running"] += 1
        else:
            if event in ("done", "failed"):
                counts["running"] -= 1
            if event == "done":
                counts["done"] += 1
            else:
                failed[cell.generation_id] = str(payload)
            study_dir.link_cell(cell, args.runs_root)  # a recorded failure has an archive.json too
        study_dir.write_status(study_dir.status(plan, args.runs_root, running=counts["running"],
                                                done=counts["done"], failed_cells=failed,
                                                readings_count=readings_count))
        progress.line(f"{counts['done']}/{plan.outstanding_sessions} done | {counts['running']} running | "
                      f"{len(failed)} failed", f"{event} {cell.model}/{cell.arm} {_named([cell.case_id], cases)}")

    try:
        results = asyncio.run(run_study(plan, execute, max_concurrency=_cap(args, study.execution.max_concurrency),
                                        execute=args.execute, mock=args.mock, bucket_limits=bucket_limits,
                                        buckets_for=buckets_for, on_event=on_event))
    finally:
        _close_lean_servers()
    failed = {gid: str(r) for gid, r in results.items() if isinstance(r, BaseException)}
    study_dir.write_status(study_dir.status(plan, args.runs_root, done=len(results) - len(failed),
                                            failed_cells=failed, readings_count=readings_count))
    print(json.dumps({"ran": len(results), "cached": plan.cached_sessions, "failed": failed,
                      "study_dir": str(study_dir.path)}, indent=2))
    return 1 if failed else 0


async def mock_judge(payload: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """A zero-spend judge with a fixed pattern, so every report column is exercised: against each
    review's first shown finding the first ask is `reached`, the second `partial`, the rest `no`."""
    def verdict(n: int, ask: dict[str, Any], shown: int) -> dict[str, Any]:
        credit = ("reached", "partial")[n] if n < 2 and shown else None
        return {"ask_id": ask["ask_id"], "verdict": credit or "no", "finding_index": 1 if credit else None}

    return {r["alias"]: [verdict(n, ask, len(r["findings"])) for n, ask in enumerate(payload["asks"])]
            for r in payload["reviews"]}


def runtime_judge_hook(scorer: Any, *, mock: bool, configs_root: Path, archive_root: Path,
                       judge_dir: Path | None = None) -> Any:
    """The judge `study score` reads with: `mock_judge`, or one packet session per reading through
    `LocalRuntime` under the scorer's matcher model and scaffold, briefed by `prompts/match_<rubric>.md`,
    its traces under `judge_dir` (the study's `judge/`)."""
    if mock:
        return mock_judge
    from ape_review.bench.scorer import runtime_judge

    cfg = _config()
    role = scaffold_config(cfg.load_model(scorer.matcher_model, configs_root),
                           cfg.load_scaffold(scorer.matcher_scaffold, configs_root))
    ctx = LocalRuntime(cache_dir=archive_root / ".cache", generation_id="judge", role_configs={"default": role},
                       run_dir=judge_dir or archive_root / ".judge")
    runners = {rubric: runtime_judge(ctx, load_prompt(f"prompts/match_{rubric}.md"), step=f"match_{rubric}")
               for rubric in scorer.rubrics}
    return lambda payload: runners[payload["rubric"]](payload)


DEFAULT_HOOKS = RuntimeHooks(review=review_archived, judge=runtime_judge_hook)


def cmd_score(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    from ape_review.bench.gold import load_gold_references
    from ape_review.bench.study import score_study

    study, case_set, cases = _load_study(args)
    scorer = study.scorer
    if scorer is None or case_set.gold_path is None:
        raise CliError(f"{study.study_id}: scoring needs a scorer block and the case set's gold_path")
    gold = load_gold_references(case_set.gold_path)
    plan = _plan(args, study, case_set, cases, refuse_mismatch=True)
    study_dir = _study_dir(args, study)
    out = args.out or study_dir.readings_path
    existing = study_dir.load_readings(out)
    study_dir.judge_dir.mkdir(parents=True, exist_ok=True)
    runner = hooks.judge(scorer, mock=args.mock, configs_root=args.configs_root, archive_root=args.archive_root,
                         judge_dir=study_dir.judge_dir)
    written: list[str] = []
    progress, judged = _Progress(), [0]

    def on_reading(arm: str, reading: Any) -> None:
        study_dir.append_reading(arm, reading, out)
        written.append(reading.reading_id)

    def on_progress(finished: int, total: int, cached: int) -> None:
        if finished - cached != judged[0] or finished == total:  # every judged packet, and the last
            judged[0] = finished - cached
            progress.line(f"{finished}/{total} packets | {cached} cached", f"{len(written)} new readings")

    try:
        scored = asyncio.run(score_study(
            plan, cases, gold, archive_root=args.runs_root, mock=args.mock, runner=runner, rubrics=scorer.rubrics,
            reading_budgets=scorer.reading_budgets, single_review=scorer.single_review, anchor=scorer.anchor_arm,
            judge_identity={"model": scorer.matcher_model, "scaffold": scorer.matcher_scaffold, "mock": args.mock,
                            "prompts": {rubric: sha256_bytes(load_prompt(f"prompts/match_{rubric}.md").encode("utf-8"))
                                        for rubric in scorer.rubrics}},
            seed=args.seed, max_concurrency=_cap(args, study.execution.judge_concurrency),
            num_readers=scorer.num_readers, existing_readings=existing, on_reading=on_reading,
            on_progress=on_progress))
    except RuntimeError as exc:  # some packets failed; the readings of the rest are on disk
        print(f"ape-review: {exc}\nwrote {len(written)} readings to {out}; score again to retry the rest",
              file=sys.stderr)
        return 1
    finally:
        study_dir.write_status(study_dir.status(plan, args.runs_root))
    print(f"wrote {len(written)} readings to {out}; {len(scored) - len(written)} were already there")
    return 0


def _report_groups(args: argparse.Namespace, study: Any, case_set: Any, cases: list[PRInput],
                   generation_ids: Sequence[str]) -> dict[str, str] | None:
    """For a multi-model or multi-scaffold study, map each generation id to its model / scaffold
    group so `study report` scores and pairs each model independently instead of pooling them."""
    multi_model, multi_scaffold = len(study.models) > 1, len(study.scaffolds) > 1
    if not (multi_model or multi_scaffold):
        return None
    plan = _plan(args, study, case_set, cases)
    cell_of = {cell.generation_id: cell for cell in plan.cells}
    if not all(gid in cell_of for gid in generation_ids):
        return None
    label = (lambda c: f"{c.model} / {c.scaffold}") if (multi_model and multi_scaffold) else (
        (lambda c: c.model) if multi_model else (lambda c: c.scaffold))
    return {cell.generation_id: label(cell) for cell in plan.cells}


def cmd_report(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    from ape_review.bench.gold import load_gold_references, load_strata
    from ape_review.bench.report import build_report

    study, case_set, cases = _load_study(args)
    if case_set.gold_path is None or case_set.strata_path is None:
        raise CliError(f"{case_set.name}: reporting needs gold_path and strata_path")
    study_dir = _study_dir(args, study)
    path = args.readings or study_dir.readings_path
    if not Path(path).is_file():
        raise CliError(f"no readings at {path}; run `ape-review study score {args.study}` first")
    rows = list(study_dir.load_readings(path).values())
    arm_of = {reading.generation_id: arm for arm, reading in rows}
    group_of = _report_groups(args, study, case_set, cases, list(arm_of))
    baseline = args.baseline or study.baseline_arm or (study.scorer.anchor_arm if study.scorer else None)
    report = build_report([reading for _, reading in rows], load_gold_references(case_set.gold_path),
                          load_strata(case_set.strata_path), arm_of, group_of=group_of, baseline=baseline,
                          n_boot=args.n_boot, seed=args.seed)
    markdown, json_text = report.to_markdown(), report.to_json()
    if Path(path).resolve() == study_dir.readings_path.resolve():  # the study's own readings
        study_dir.write_report(markdown, json_text)
        if (status := study_dir.read_status()) is not None:
            study_dir.write_status(status.model_copy(update={"report_ready": True, "readings_count": len(rows)}))
    text = json_text if args.format == "json" else markdown
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


def cmd_selection(args: argparse.Namespace, hooks: RuntimeHooks) -> int:
    """Score each convention arm's selection against a selection key, stage by stage
    (`bench.selection`): from the study's sealed reviews, or with `--run` from selection-only runs.

    A selection-only run executes the arm's own `selection()` under the cell's own identity (its
    parent generation included), so its select step shares the `conventions_select` cache with the
    full reviews. `--execute` takes a sealed cell's selection from its review instead of running it
    again, unless the mock sealed that review; `--mock` runs every cell. Each trace is kept as
    `selection/<mode>/traces/<generation_id>.json` (mode `mock` or `run`, never mixed) and read back
    on the next run, attributed to the current plan's cell. Blocking file work runs off the loop.
    """
    from ape_review.bench.selection import (
        SelectionTrace,
        archived_traces,
        load_selection_key,
        score_selection,
        selection_trace,
    )
    from ape_review.bench.study import run_study
    from ape_review.reviewers import build_reviewer, get_reviewer_class

    if args.run != (args.mock or args.execute):
        raise CliError("--run needs --mock or --execute, and --mock or --execute needs --run")
    study, case_set, cases = _load_study(args)
    key_path = args.key or case_set.selection_key_path
    if key_path is None:
        raise CliError(f"{case_set.name} names no selection_key_path; give --key")
    key = load_selection_key(Path(key_path))
    selecting = {arm.name for arm in study.arms if hasattr(get_reviewer_class(arm.reviewer), "selection")}
    if not selecting:
        raise CliError(f"{study.study_id} has no arm whose reviewer makes a convention selection")
    plan = _plan(args, study, case_set, cases)
    cells = [cell for cell in plan.cells if cell.arm in selecting]
    case_of, arm_of = {c.case_id: c for c in cases}, {a.name: a for a in study.arms}
    pr_of = {c.case_id: c.pr_number for c in cases}
    study_dir = _study_dir(args, study)

    def label(cell: Any) -> str:
        return f"{cell.model}/{cell.arm}/{_named([cell.case_id], cases)}"

    if not args.run:
        source = "archive"
        traces, unsealed = archived_traces(cells, args.runs_root, pr_of=pr_of)
        missing = [label(cell) for cell in unsealed]
    else:
        source = "mock" if args.mock else "run"
        traces, todo = [], []
        for cell in cells:
            if (saved := study_dir.read_selection_trace(source, cell.generation_id)) is not None:
                traces.append(SelectionTrace.model_validate(saved).for_cell(
                    cell, pr_number=pr_of.get(cell.case_id), source=source))
                continue
            if args.execute and cell.already_cached:  # its sealed review already recorded the selection
                sealed = archived_traces([cell], args.runs_root, pr_of=pr_of)[0]
                if sealed and sealed[0].source == "archive":  # never a review the mock sealed
                    traces += sealed
                    continue
            todo.append(cell.model_copy(update={"already_cached": False}))
        corpora = case_set.corpora()

        def reviewer_for(cell: Any) -> tuple[Any, Any]:
            inputs = arm_inputs(args.configs_root, arm=arm_of[cell.arm], model=cell.model, scaffold=cell.scaffold,
                                case=case_of[cell.case_id], sample_index=cell.sample_index, cutoff_at=cell.cutoff_at,
                                parent_generation_id=cell.parent_generation_id, corpora=corpora)
            if inputs.generation_id != cell.generation_id:
                raise RuntimeError(f"{cell.arm}/{cell.case_id}: configs changed since planning; plan again")
            return inputs, build_reviewer(inputs.reviewer, inputs.effective_config)

        if args.execute and (blocked := [label(c) for c in todo if c.case_id in plan.missing_workspaces
                                         and reviewer_for(c)[1].selection_uses_workspace()]):
            raise CliError(f"refusing --execute: no reviewed workspace for the filter of {', '.join(blocked)}")

        def runtime_for(cell: Any) -> tuple[Any, Any, Any]:
            inputs, reviewer = reviewer_for(cell)
            parent = None
            if cell.parent_generation_id is not None:  # the sealed parent, as review_archived reads it
                try:
                    parent = RunArchive.load_verified(args.runs_root / cell.parent_generation_id, mock=args.mock)[1].review
                except Exception:  # a selection never reads its parent; an unsealed one is not needed
                    parent = None
            ctx = case_runtime(case_of[cell.case_id], inputs, archive_root=args.archive_root, mock=args.mock,
                               workspaces_root=args.workspaces_root, corpora=corpora, parent_review=parent,
                               run_dir=None if args.mock else study_dir.selection_sessions_dir(cell.generation_id),
                               workspace=reviewer.selection_uses_workspace())
            return inputs, reviewer, ctx

        async def select(cell: Any) -> SelectionTrace:
            inputs, reviewer, ctx = await asyncio.to_thread(runtime_for, cell)
            case = case_of[cell.case_id]
            chosen = await reviewer.selection(case, ctx)
            trace = selection_trace(cell, pr_number=case.pr_number, effective_config=inputs.effective_config,
                                    intermediate=chosen.intermediate, source=source,
                                    steps=[step.model_dump(mode="json") for step in ctx.trace])
            await asyncio.to_thread(study_dir.write_selection_trace, source, trace)
            return trace

        progress, done = _Progress(), [0]

        def on_event(event: str, cell: Any, payload: Any) -> None:
            done[0] += event in ("done", "failed")
            progress.line(f"{done[0]}/{len(todo)} selections", f"{event} {label(cell)}"
                          + (f": {payload}" if event == "failed" else ""))

        bucket_limits, buckets_for = _pool(study, args.configs_root)
        try:
            results = asyncio.run(run_study(
                plan.model_copy(update={"cells": todo}), select, execute=args.execute, mock=args.mock,
                max_concurrency=_cap(args, study.execution.max_concurrency), bucket_limits=bucket_limits,
                buckets_for=buckets_for, on_event=on_event)) if todo else {}
        finally:
            _close_lean_servers()
        traces += [result for result in results.values() if isinstance(result, SelectionTrace)]
        missing = [label(cell) for cell in todo if not isinstance(results.get(cell.generation_id), SelectionTrace)]

    order = {cell.generation_id: n for n, cell in enumerate(cells)}
    traces.sort(key=lambda trace: order[trace.generation_id])
    card = score_selection(study.study_id, traces, key, key_path=str(key_path), missing=missing)
    markdown, json_text = card.to_markdown(), card.to_json()
    study_dir.write_selection_scorecard(source, markdown, json_text)
    print(json_text if args.format == "json" else markdown, end="")
    return 1 if args.run and missing else 0


# --- Parser ------------------------------------------------------------------------------------


def _spend_flags(parser: argparse.ArgumentParser, *, dry_run: bool = False) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    if dry_run:
        group.add_argument("--dry-run", action="store_true", help="resolve inputs and configs; no model call")
    group.add_argument("--mock", action="store_true", help="zero-spend pass through the same path")
    group.add_argument("--execute", action="store_true", help="spend on model calls")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--configs-root", type=Path, default=Path("configs"))
    common.add_argument("--archive-root", type=Path, default=Path(".ape/ape_review/runs"))
    common.add_argument("--workspaces-root", type=Path,
                        help="reviewed workspaces directory (default: the Lean toolkit's)")
    parser = argparse.ArgumentParser(prog="ape-review", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    pr = commands.add_parser("pr", parents=[common], help="review one PR")
    pr.add_argument("--case-file", type=Path)
    pr.add_argument("--case-id")
    pr.add_argument("--repo")
    pr.add_argument("--base")
    pr.add_argument("--head")
    pr.add_argument("--reviewer", default="solo")
    pr.add_argument("--reviewer-config", help="reviewer settings as a JSON object")
    pr.add_argument("--model", required=True, help="name under configs/models")
    pr.add_argument("--scaffold", required=True, help="name under configs/scaffolds")
    pr.add_argument("--cutoff", help="ISO time no retrieved history may postdate (default: none, a live PR)")
    pr.add_argument("--parent", help="generation id of the sealed review a wrapper reviewer revises")
    pr.add_argument("--json", action="store_true", help="print the review as JSON")
    _spend_flags(pr, dry_run=True)
    pr.set_defaults(handler=cmd_pr)

    study = commands.add_parser("study", help="plan, run, score or report a study").add_subparsers(
        dest="study_command", required=True)
    for name, handler, spends in (("plan", cmd_plan, False), ("status", cmd_status, False),
                                  ("run", cmd_run, True), ("score", cmd_score, True), ("report", cmd_report, False),
                                  ("selection", cmd_selection, False)):
        sub = study.add_parser(name, parents=[common])
        sub.add_argument("study", help="study name under configs/studies, or a YAML path")
        sub.add_argument("--studies-root", type=Path, default=Path(".ape/ape_review/studies"),
                         help="where each study keeps its directory")
        sub.add_argument("--cutoffs", type=Path, help="JSON {case_id: ISO cutoff}; overrides the case set's")
        sub.add_argument("--max-concurrency", type=int, help="global cap on concurrent sessions "
                         "(default: the study's execution.max_concurrency, or judge_concurrency for score)")
        sub.add_argument("--seed", type=int, default=0)
        if spends:
            _spend_flags(sub)
        elif name != "selection":
            sub.add_argument("--mock", action="store_true", help="inspect the study's mock artifacts")
        sub.set_defaults(handler=handler)
    study.choices["plan"].add_argument("--json", action="store_true")
    study.choices["status"].add_argument("--json", action="store_true")
    study.choices["score"].add_argument("--out", type=Path, help="readings file (default: the study's readings.jsonl)")
    report = study.choices["report"]
    report.add_argument("--readings", type=Path, help="readings file (default: the study's readings.jsonl)")
    report.add_argument("--baseline", help="default: the study's baseline_arm, else the scorer's anchor_arm")
    report.add_argument("--format", choices=("md", "json"), default="md")
    report.add_argument("--out", type=Path)
    report.add_argument("--n-boot", type=int, default=2000)
    selection = study.choices["selection"]
    selection.add_argument("--key", type=Path, help="selection key JSON (default: the case set's selection_key_path)")
    selection.add_argument("--format", choices=("md", "json"), default="md")
    selection.add_argument("--run", action="store_true",
                           help="run the convention arms' selection only (select and filter), with --mock or --execute")
    spend = selection.add_mutually_exclusive_group()
    spend.add_argument("--mock", action="store_true", help="zero-spend selection run")
    spend.add_argument("--execute", action="store_true", help="spend on the selection steps")
    return parser


def main(argv: Sequence[str] | None = None, *, hooks: RuntimeHooks = DEFAULT_HOOKS) -> int:
    args = build_parser().parse_args(argv)
    args.runs_root = mode_root(args.archive_root, mock=args.mock)
    try:
        return args.handler(args, hooks)
    except (CliError, ValueError, KeyError, FileNotFoundError) as exc:
        print(f"ape-review: {exc}", file=sys.stderr)
        return 2
    except ArchiveError as exc:
        print(f"ape-review: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
