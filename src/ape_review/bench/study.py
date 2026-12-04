"""Plan a study's generation matrix and cost before spending, then run what is outstanding.

The plan is the full matrix arm × model × scaffold × case × sample. A wrapper arm (`parent_arm`)
reviews the parent arm's accepted draft for the same model, scaffold, case and sample, so its
cell carries that cell's `generation_id`; the parent is never regenerated. Cells whose generation
is already sealed in the archive are counted as cached and not run again.

How a generation id is computed and how one cell is executed belong to the runtime; both are
passed in, so the planner is testable without it.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from pydantic import Field

from ape_review.archive import ArchiveModeError
from ape_review.bench.gold import GoldReference, require_references
from ape_review.bench.scorer import (
    JudgeRunner,
    ReadingResult,
    UnscoreableReview,
    expected_reading_id,
    packet_signature,
    score_packet_with_runner,
    verify_scoreable_archive,
)
from ape_review.schema import PRInput, Review, StrictModel


class SpendRefused(RuntimeError):
    """A command that would spend was called without `execute=True` or `mock=True`."""


class ArmLike(Protocol):
    name: str
    parent_arm: str | None


class StudyLike(Protocol):
    """The parts of `ape_review.config.StudyConfig` the planner reads."""

    study_id: str
    models: Sequence[str]
    scaffolds: Sequence[str]
    samples: int
    cutoff_policy: str
    arms: Sequence[Any]


class GenerationIdentity(Protocol):
    def __call__(self, *, arm: Any, model: str, scaffold: str, case: PRInput, sample_index: int,
                 cutoff_at: str | None, parent_generation_id: str | None) -> str: ...


class StudyPlanCell(StrictModel):
    arm: str
    model: str
    scaffold: str
    case_id: str
    sample_index: int
    generation_id: str
    parent_generation_id: str | None
    already_cached: bool
    cutoff_at: str | None


class CostModel(StrictModel):
    """Per-session estimates, from the live smoke2 sessions (2026-12): a workspace session (solo,
    or a conventions or history arm's review) used about 600k tokens, a wrapper's reread of a sealed
    draft (`parent_arm`, no workspace) about 150k. Notional USD scales with tokens."""

    tokens_per_session: int = Field(default=600_000, gt=0)
    tokens_per_wrapper_session: int = Field(default=150_000, gt=0)
    tokens_per_window: int = Field(default=20_000_000, gt=0)
    usd_per_session: float = Field(default=3.0, ge=0)
    usd_per_wrapper_session: float = Field(default=0.75, ge=0)


class StudyPlan(StrictModel):
    study_id: str
    cells: list[StudyPlanCell]
    total_sessions: int
    cached_sessions: int
    outstanding_sessions: int
    estimated_tokens: int
    estimated_five_hour_windows: float
    estimated_cost_usd: float
    total_cases: int = 0
    #: Cases whose reviewed workspace is on disk; `None` when the planner was not asked to check.
    workspaces_ready: int | None = None
    #: Case ids with no reviewed workspace, in case order.
    missing_workspaces: list[str] = Field(default_factory=list)

    def outstanding(self) -> list[StudyPlanCell]:
        return [cell for cell in self.cells if not cell.already_cached]

    def arm_of(self) -> dict[str, str]:
        return {cell.generation_id: cell.arm for cell in self.cells}


def arm_order(arms: Sequence[Any]) -> list[Any]:
    """Arms with every parent before its wrappers (stable otherwise); refuses cycles."""
    by_name = {arm.name: arm for arm in arms}
    ordered: list[Any] = []
    placed: set[str] = set()
    while len(ordered) < len(arms):
        ready = [a for a in arms if a.name not in placed and (a.parent_arm is None or a.parent_arm in placed)]
        if not ready:
            stuck = sorted(set(by_name) - placed)
            raise ValueError(f"arms {stuck} have an unknown or cyclic parent_arm")
        ordered += ready
        placed |= {a.name for a in ready}
    return ordered


def archived_in(archive_root: Path, *, mock: bool = False, refuse_mismatch: bool = False) -> Callable[[str], bool]:
    """`is_cached` for a run archive: a generation counts only once it is sealed and accepted."""

    def is_cached(generation_id: str) -> bool:
        try:
            verify_scoreable_archive(Path(archive_root) / generation_id, mock=mock)
        except ArchiveModeError:
            if refuse_mismatch:
                raise
            return False
        except UnscoreableReview:
            return False
        return True

    return is_cached


def plan_study(
    study: StudyLike,
    cases: Sequence[PRInput],
    *,
    generation_id_for: GenerationIdentity,
    is_cached: Callable[[str], bool],
    cutoffs: Mapping[str, str | None] | None = None,
    cost: CostModel | None = None,
    workspace_ready: Callable[[PRInput], bool] | None = None,
) -> StudyPlan:
    """The whole matrix with cache state and a cost estimate. Makes no model call.

    With a cutoff policy other than `none`, every case needs a cutoff: a partial map is refused.
    `workspace_ready(case)`, when given, says whether the case's reviewed workspace is on disk;
    the plan counts and names the missing ones but is not refused for them (a mock run needs none).
    """
    cost = cost or CostModel()
    cutoff_of = {c.case_id: None for c in cases} if study.cutoff_policy == "none" else dict(cutoffs or {})
    if missing := sorted(c.case_id for c in cases if c.case_id not in cutoff_of or
                         (study.cutoff_policy != "none" and cutoff_of[c.case_id] is None)):
        raise ValueError(f"cutoff policy {study.cutoff_policy!r} has no cutoff for {missing}")

    cells: list[StudyPlanCell] = []
    generation: dict[tuple[str, str, str, str, int], str] = {}
    for arm in arm_order(study.arms):
        for model in study.models:
            for scaffold in study.scaffolds:
                for case in cases:
                    cutoff_at = cutoff_of[case.case_id]
                    for sample_index in range(study.samples):
                        parent = (None if arm.parent_arm is None else
                                  generation[(arm.parent_arm, model, scaffold, case.case_id, sample_index)])
                        gid = generation_id_for(arm=arm, model=model, scaffold=scaffold, case=case,
                                                sample_index=sample_index, cutoff_at=cutoff_at,
                                                parent_generation_id=parent)
                        generation[(arm.name, model, scaffold, case.case_id, sample_index)] = gid
                        cells.append(StudyPlanCell(arm=arm.name, model=model, scaffold=scaffold,
                                                   case_id=case.case_id, sample_index=sample_index,
                                                   generation_id=gid, parent_generation_id=parent,
                                                   already_cached=is_cached(gid), cutoff_at=cutoff_at))

    if len({c.generation_id for c in cells}) != len(cells):
        raise ValueError("two cells share a generation id; the identity misses a matrix axis")
    pending = [c for c in cells if not c.already_cached]
    outstanding = len(pending)
    wrappers = sum(c.parent_generation_id is not None for c in pending)
    tokens = (outstanding - wrappers) * cost.tokens_per_session + wrappers * cost.tokens_per_wrapper_session
    usd = (outstanding - wrappers) * cost.usd_per_session + wrappers * cost.usd_per_wrapper_session
    missing = [] if workspace_ready is None else [c.case_id for c in cases if not workspace_ready(c)]
    return StudyPlan(study_id=study.study_id, cells=cells, total_sessions=len(cells),
                     total_cases=len(cases), missing_workspaces=missing,
                     workspaces_ready=None if workspace_ready is None else len(cases) - len(missing),
                     cached_sessions=len(cells) - outstanding, outstanding_sessions=outstanding,
                     estimated_tokens=tokens,
                     estimated_five_hour_windows=round(tokens / cost.tokens_per_window, 2),
                     estimated_cost_usd=round(usd, 2))


CellExecutor = Callable[[StudyPlanCell], Awaitable[Any]]
#: `(event, cell, payload)`: `started` (payload None), `done` (the result), `failed` (the
#: exception) or `skipped_parent_failed` (the exception recorded for a wrapper never run).
CellEventHook = Callable[[str, StudyPlanCell, Any], None]


async def run_study(
    plan: StudyPlan,
    execute_cell: CellExecutor,
    *,
    max_concurrency: int = 4,
    execute: bool = False,
    mock: bool = False,
    bucket_limits: Mapping[str, int] | None = None,
    buckets_for: Callable[[StudyPlanCell], Sequence[str]] | None = None,
    on_event: CellEventHook | None = None,
) -> dict[str, Any]:
    """Run the outstanding cells as a work-conserving pool over the parent-to-wrapper DAG.

    A cell is ready once its parent is sealed (cached, or done in this run): a wrapper starts the
    moment its own parent finishes, never waiting on unrelated cells. Whenever a slot frees, every
    ready cell that fits is launched: at most `max_concurrency` at once, and at most
    `bucket_limits[b]` in each bucket `b` that `buckets_for(cell)` names (unlisted buckets are
    uncapped), so a full bucket never holds back cells in another.

    Returns `{generation_id: result or exception}`. A failed cell does not stop its siblings; its
    wrappers, at any depth, are recorded as failed without being run or taking a slot.
    """
    if not (execute or mock):
        raise SpendRefused("run_study spends on model calls; pass execute=True (or mock=True)")
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be positive")
    limits = dict(bucket_limits or {})
    if bad := sorted(name for name, cap in limits.items() if cap < 1):
        raise ValueError(f"bucket limits must be positive: {bad}")

    outstanding = plan.outstanding()
    pending = {cell.generation_id for cell in outstanding}
    ready: list[StudyPlanCell] = []
    waiting: dict[str, list[StudyPlanCell]] = defaultdict(list)  # parent generation -> its wrappers
    for cell in outstanding:
        if cell.parent_generation_id in pending:
            waiting[cell.parent_generation_id].append(cell)
        else:
            ready.append(cell)

    results: dict[str, Any] = {}
    active_global = 0
    active_buckets: dict[str, int] = defaultdict(int)
    wake = asyncio.Condition()
    tasks: set[asyncio.Task] = set()

    def emit(event: str, cell: StudyPlanCell, payload: Any) -> None:
        if on_event is not None:
            on_event(event, cell, payload)

    def buckets(cell: StudyPlanCell) -> tuple[str, ...]:
        return tuple(dict.fromkeys(buckets_for(cell))) if buckets_for else ()

    def fits(cell: StudyPlanCell) -> bool:
        return active_global < max_concurrency and all(
            active_buckets[b] < limits[b] for b in buckets(cell) if b in limits)

    def skip_wrappers_of(parent: str) -> None:
        for child in waiting.pop(parent, []):
            results[child.generation_id] = error = RuntimeError(f"parent generation {parent} failed")
            emit("skipped_parent_failed", child, error)
            skip_wrappers_of(child.generation_id)

    async def run_one(cell: StudyPlanCell) -> None:
        nonlocal active_global
        try:
            result = await execute_cell(cell)
        except Exception as exc:  # recorded, so one failure does not stop the study
            result = exc
        async with wake:
            active_global -= 1
            for bucket in buckets(cell):
                active_buckets[bucket] -= 1
            results[cell.generation_id] = result
            try:
                if isinstance(result, BaseException):
                    emit("failed", cell, result)
                    skip_wrappers_of(cell.generation_id)
                else:
                    emit("done", cell, result)
                    ready.extend(waiting.pop(cell.generation_id, []))
            finally:
                wake.notify_all()

    try:
        async with wake:
            while len(results) < len(outstanding):
                for cell in [c for c in ready if fits(c)]:
                    if not fits(cell):  # an earlier launch in this pass took the room
                        continue
                    ready.remove(cell)
                    active_global += 1
                    for bucket in buckets(cell):
                        active_buckets[bucket] += 1
                    emit("started", cell, None)
                    tasks.add(asyncio.create_task(run_one(cell)))
                if crashed := [t for t in tasks if t.done() and not t.cancelled() and t.exception()]:
                    raise crashed[0].exception()  # an `on_event` hook raised; nothing is left consistent
                if active_global == 0 and len(results) < len(outstanding):
                    raise RuntimeError(f"{len(outstanding) - len(results)} cell(s) can never become ready")
                await wake.wait()
    finally:
        for task in tasks:
            task.cancel()
    return results


#: `(arm, reading)` keyed by `reading_id`: the readings a resumed `score_study` already holds.
ExistingReadings = Mapping[str, tuple[str, ReadingResult]]


async def score_study(
    plan: StudyPlan,
    cases: Sequence[PRInput],
    gold: Mapping[str, GoldReference],
    *,
    archive_root: Path,
    runner: JudgeRunner,
    rubrics: Sequence[str],
    reading_budgets: Sequence[int | None],
    judge_identity: dict[str, Any],
    mock: bool = False,
    single_review: bool = False,
    anchor: str | None = None,
    seed: int = 0,
    max_concurrency: int = 4,
    num_readers: int = 1,
    existing_readings: ExistingReadings | None = None,
    on_reading: Callable[[str, ReadingResult], None] | None = None,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> list[tuple[str, ReadingResult]]:
    """`(arm, reading)` for every sealed cell × rubric × budget × reader. Refuses before any judge
    call if a cell is not sealed or a case has no reference.

    A packet holds one model/scaffold/case/sample's arms together (fixed composition, optionally
    with an anchor arm), or one arm alone when `single_review`. Each of `num_readers` readers is
    a separate judge call with its own `reader_index` (part of the reading id) and its own alias
    order (seed `seed + reader_index`).

    Resumable: a packet whose every reading id (`expected_reading_id`) is in `existing_readings`
    is not judged again. A packet with only some cached (a new arm joined it) is judged whole, as
    the blinding needs, but keeps its cached readings and returns only the new ones beside them.
    Deduplicated by slice: budgets that produce byte-for-byte identical slices for the same
    `(case, rubric, reader)` share a single judge call; each budget still stamps its own reading
    id and `reading_budget` on the returned reading. Resume dedup also crosses budgets: when
    `existing_readings` already holds a complete reading set for one budget in a slice-equivalent
    group (e.g. `@5` on disk, `uncapped` missing but produces the same slice), the missing budget
    reuses the cached verdicts without calling the judge again.
    Each new reading goes to `on_reading` as its packet finishes; `on_progress(finished, total,
    cached)` follows every packet. A failed packet does not stop the others: once all finish, a
    `RuntimeError` names how many failed, after every success has been streamed.
    """
    if num_readers < 1:
        raise ValueError("num_readers must be positive")
    require_references([case.case_id for case in cases], dict(gold))
    if missing := [cell.generation_id for cell in plan.outstanding()]:
        raise UnscoreableReview(f"{len(missing)} generation(s) are not sealed in {archive_root}; run them first")
    case_of = {case.case_id: case for case in cases}
    packets: dict[tuple, dict[str, Review]] = defaultdict(dict)
    for cell in plan.cells:
        key = (cell.model, cell.scaffold, cell.case_id, cell.sample_index, cell.arm if single_review else "")
        packets[key][cell.arm] = verify_scoreable_archive(Path(archive_root) / cell.generation_id, mock=mock)

    existing = dict(existing_readings or {})
    jobs = [(key[2], reviews, rubric, budget, reader) for key, reviews in packets.items() for rubric in rubrics
            for budget in reading_budgets for reader in range(num_readers)]
    gate = asyncio.Semaphore(max_concurrency)
    finished, cached = 0, 0
    #: `(case_id, rubric, reader, signature) -> future of {slot: ReadingResult}` so budgets whose
    #: slice is identical call the judge once per packet. The future shares verdicts across every
    #: budget in the group; each budget stamps its own `reading_id` and `reading_budget`.
    judge_cache: dict[tuple, asyncio.Future] = {}
    loop = asyncio.get_running_loop()
    # Resume dedup: if a job with the same signature already has every slot's reading in
    # `existing_readings`, seed the dedup cache with those verdicts so a missing identical-slice
    # budget (e.g. @5 on disk, uncapped missing) reuses them without calling the judge again.
    for case_id, reviews, rubric, budget, reader in jobs:
        ids = {slot: expected_reading_id(generation_id=review.generation_id, gold=gold[case_id],
                                         rubric=rubric, reading_budget=budget,
                                         judge_identity=judge_identity, reader_index=reader)
               for slot, review in reviews.items()}
        if not all(rid in existing for rid in ids.values()):
            continue
        sig_key = (case_id, rubric, reader, packet_signature(reviews, budget))
        if sig_key in judge_cache:
            continue
        seeded = loop.create_future()
        seeded.set_result({slot: existing[ids[slot]][1] for slot in reviews})
        judge_cache[sig_key] = seeded

    def progress(was_cached: bool) -> None:
        nonlocal finished, cached
        finished, cached = finished + 1, cached + was_cached
        if on_progress is not None:
            on_progress(finished, len(jobs), cached)

    async def read(case_id: str, reviews: dict[str, Review], rubric: str, budget: int | None, reader: int):
        ids = {slot: expected_reading_id(generation_id=review.generation_id, gold=gold[case_id], rubric=rubric,
                                         reading_budget=budget, judge_identity=judge_identity, reader_index=reader)
               for slot, review in reviews.items()}
        if all(rid in existing for rid in ids.values()):
            progress(True)
            return [existing[rid] for rid in ids.values()]
        sig_key = (case_id, rubric, reader, packet_signature(reviews, budget))
        fut = judge_cache.get(sig_key)
        is_leader = fut is None
        if is_leader:
            fut = asyncio.get_running_loop().create_future()
            judge_cache[sig_key] = fut
        try:
            if is_leader:
                async with gate:
                    try:
                        base_readings = await score_packet_with_runner(
                            case_of[case_id], gold[case_id], reviews, runner=runner, rubric=rubric,
                            reading_budget=budget, seed=seed + reader, judge_identity=judge_identity,
                            reader_index=reader, single_review=single_review,
                            anchor=None if single_review else anchor)
                    except BaseException as exc:
                        fut.set_exception(exc)
                        raise
                    fut.set_result(base_readings)
            else:
                base_readings = await fut
            found = []
            for slot in reviews:  # arm order, as a cached packet returns it
                base = base_readings[slot]
                reading = (base if base.reading_id == ids[slot] and base.reading_budget == budget
                           else base.model_copy(update={"reading_id": ids[slot], "reading_budget": budget}))
                if reading.reading_id in existing:
                    found.append(existing[reading.reading_id])
                    continue
                found.append((slot, reading))
                if on_reading is not None:
                    on_reading(slot, reading)
            return found
        finally:
            progress(False)

    groups = await asyncio.gather(*(read(*job) for job in jobs), return_exceptions=True)
    if failures := [(job, group) for job, group in zip(jobs, groups, strict=True) if isinstance(group, BaseException)]:
        (case_id, _, rubric, budget, reader), error = failures[0]
        raise RuntimeError(f"{len(failures)} of {len(jobs)} packet(s) failed (readings of the rest are kept); "
                           f"first: {case_id} {rubric} @{budget} reader {reader}: {type(error).__name__}: {error}")
    return [item for group in groups for item in group]
