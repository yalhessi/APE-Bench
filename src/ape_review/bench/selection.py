"""Score convention selection on its own, against a selection key, stage by stage.

A convention arm's review records its selection in `intermediate`: the selector's ranking
(`select`, at most the pool of 25), the filter's verdict on each (`filter`, when the arm filters)
and what reached the review prompt (`deliver`, after any cap). Given a key (`{pr or case id:
[convention ids]}`, the conventions each PR's review should be told), a key convention counts at a
stage while it survives it:

* **after select**: in the selector's ranking;
* **after filter**: and not dropped by the filter (`followed` when the arm drops those, and
  `unresolved` when it drops those; an arm without a filter keeps everything);
* **delivered**: and in the review prompt, after the cap.

A key convention the filter dropped is a *false drop*, split by the verdict that dropped it
(`followed` or `unresolved`); separately, every key convention the filter *marked* `followed` is
counted whether or not the arm drops on that verdict. One the filter kept and the cap cut is a
*cap loss* (with its selector rank). Over every selected convention: the unresolved rate, the
filter drop rate (dropped at the filter / selected) and the total drop rate ((selected -
delivered) / selected: filter and cap together). Also rules delivered per PR, and the ranking's
recall@5, recall@8 and MRR (per trace with a non-empty key, 1 / the rank of its first key
convention, 0 if none).

Scores are kept per model × scaffold × arm and summed over cases and samples; each per-PR row
names its scaffold and sample. The traces come from sealed reviews (`archived_traces`, zero spend)
or from selection-only runs, which execute the reviewer's own `selection()` (select and filter,
never the review step; the CLI runs them through `run_study`'s pool) and are kept under the study
directory's `selection/`. Either way `score_selection` reads only the trace and the key.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ape_review.archive import RunArchive
from ape_review.bench.study import StudyPlanCell
from ape_review.reviewers.conventions import selection_for_case
from ape_review.schema import Review, StrictModel

#: The cut-offs `recall@k` is reported at.
RANK_CUTOFFS = (5, 8)

#: Where a trace came from: a sealed review (`archive`), a sealed review every step of which the
#: mock answered (`mock_archive`), or a selection-only run (`mock`, `run`).
TraceSource = Literal["archive", "mock_archive", "mock", "run"]


class SelectionTrace(StrictModel):
    """One cell's selection as its review (or a selection-only run) recorded it, with the delivery
    policy its arm ran under."""

    arm: str
    model: str
    scaffold: str
    case_id: str
    pr_number: int | None = None
    sample_index: int = 0
    generation_id: str
    source: TraceSource
    delivery_mode: str | None = None
    drop_followed: bool = True
    drop_unresolved: bool = False
    #: The arm's cap on delivered conventions (`ranked_cap`), else None.
    cap: int | None = None
    intermediate: list[dict[str, Any]]
    #: Each step's trace (model, tokens, cost) for a selection-only run; empty for a sealed review.
    steps: list[dict[str, Any]] = Field(default_factory=list)

    def for_cell(self, cell: StudyPlanCell, *, pr_number: int | None, source: TraceSource) -> SelectionTrace:
        """This trace attributed to `cell` of the current plan: a saved trace is keyed by generation id
        alone, which two arms (or studies) of identical settings share, so its own labels are not trusted."""

        if self.generation_id != cell.generation_id:
            raise ValueError(f"trace {self.generation_id} is not cell {cell.generation_id}")
        return self.model_copy(update={"arm": cell.arm, "model": cell.model, "scaffold": cell.scaffold,
                                       "case_id": cell.case_id, "pr_number": pr_number,
                                       "sample_index": cell.sample_index, "source": source})


def has_selection(intermediate: Sequence[Mapping[str, Any]]) -> bool:
    return any(record.get("step") == "select" for record in intermediate)


def is_mock_review(review: Review) -> bool:
    """Every step of the review was answered by the mock (a `--mock` run sealed it)."""
    return bool(review.trace) and all(step.model == "mock" for step in review.trace)


def selection_trace(cell: StudyPlanCell, *, pr_number: int | None, effective_config: Mapping[str, Any],
                    intermediate: Sequence[Mapping[str, Any]], source: TraceSource,
                    steps: Sequence[Mapping[str, Any]] = ()) -> SelectionTrace:
    """A cell's trace, its drop and cap policy read from the arm's effective config."""

    mode = effective_config.get("delivery_mode")
    return SelectionTrace(
        arm=cell.arm, model=cell.model, scaffold=cell.scaffold, case_id=cell.case_id, pr_number=pr_number,
        sample_index=cell.sample_index, generation_id=cell.generation_id, source=source, delivery_mode=mode,
        drop_followed=effective_config.get("drop_followed", True),
        drop_unresolved=effective_config.get("drop_unresolved", False),
        cap=effective_config.get("max_conventions") if mode == "ranked_cap" else None,
        intermediate=[dict(record) for record in intermediate], steps=[dict(step) for step in steps])


def archived_traces(cells: Iterable[StudyPlanCell], archive_root: Path, *,
                    pr_of: Mapping[str, int | None]) -> tuple[list[SelectionTrace], list[StudyPlanCell]]:
    """`(traces, unsealed cells)`: the selection of every sealed, accepted cell whose review recorded
    one (a solo review records none and is skipped), each run loaded once through the archive's
    digest checks. A review the mock sealed is kept, labelled `mock_archive`."""

    traces, unsealed = [], []
    for cell in cells:
        try:
            inputs, record = RunArchive.load_verified(Path(archive_root) / cell.generation_id)
        except Exception:  # missing, failed, tampered or foreign: not a sealed review
            unsealed.append(cell)
            continue
        review = record.review
        if review is None or not has_selection(review.intermediate):
            continue
        traces.append(selection_trace(cell, pr_number=pr_of.get(cell.case_id),
                                      source="mock_archive" if is_mock_review(review) else "archive",
                                      effective_config=inputs.effective_config, intermediate=review.intermediate))
    return traces, unsealed


# --- the key ---------------------------------------------------------------------------------------


def load_selection_key(path: Path) -> dict[str, list[str]]:
    """`{case id or PR number: [convention ids]}` from a selection key: the `prs` of an exported
    `selection_key.json` (its `ask_links`, provenance and counts are not read), or a bare mapping."""

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "prs" in data:
        data = data["prs"]
    if not isinstance(data, dict) or not all(
            isinstance(ids, list) and all(isinstance(i, str) for i in ids) for ids in data.values()):
        raise ValueError(f"{path}: expected {{'prs': {{pr: [ids]}}}} or {{case_id: [ids]}}")
    return {key: list(ids) for key, ids in data.items()}


# --- scoring ---------------------------------------------------------------------------------------


class KeyLoss(StrictModel):
    """A key convention at a stage, with its selector rank and, at the filter, its verdict."""

    case_id: str
    pr_number: int | None
    sample_index: int = 0
    id: str
    rank: int
    status: str | None = None
    why: str = ""


class PRSelection(StrictModel):
    case_id: str
    pr_number: int | None
    scaffold: str
    sample_index: int
    key: list[str]
    selected: list[str]
    after_filter: list[str]
    delivered: list[str]
    has_filter: bool
    verdict_counts: dict[str, int]
    filter_dropped: int
    cap_dropped: int
    missed_at_select: list[str]
    #: Key conventions the filter marked `followed`, dropped or not.
    marked_followed: list[KeyLoss]
    #: Key conventions the filter dropped, with the verdict that dropped each.
    dropped_by_filter: list[KeyLoss]
    dropped_by_cap: list[KeyLoss]
    #: Selector rank of each key convention it selected.
    key_ranks: dict[str, int]
    unknown_ids: list[str] = Field(default_factory=list)


def score_trace(trace: SelectionTrace, key: Sequence[str]) -> PRSelection:
    records = {record["step"]: record for record in trace.intermediate}
    if "select" not in records:
        raise ValueError(f"{trace.generation_id}: no select record")
    ranked = [(int(item["rank"]), item["id"]) for item in records["select"]["selected"]]
    rank_of = {cid: rank for rank, cid in ranked}
    selected = [cid for _, cid in ranked]
    has_filter = "filter" in records
    verdicts = {v["id"]: v for v in records.get("filter", {}).get("verdicts", [])}

    def status(cid: str) -> str | None:  # the reviewer counts a missing verdict as unresolved
        return verdicts.get(cid, {}).get("status", "unresolved") if has_filter else None

    dropped_on = {"followed": trace.drop_followed, "unresolved": trace.drop_unresolved}
    after_filter = [cid for cid in selected if not dropped_on.get(status(cid) or "", False)]
    delivered = list(records.get("deliver", {}).get("delivered", []))
    counts: dict[str, int] = {}
    for cid in selected if has_filter else ():
        counts[status(cid)] = counts.get(status(cid), 0) + 1
    in_key, kept, shown = set(key), set(after_filter), set(delivered)

    def at(cid: str) -> KeyLoss:
        return KeyLoss(case_id=trace.case_id, pr_number=trace.pr_number, sample_index=trace.sample_index, id=cid,
                       rank=rank_of[cid], status=status(cid), why=verdicts.get(cid, {}).get("why", ""))

    key_selected = [cid for cid in selected if cid in in_key]
    return PRSelection(
        case_id=trace.case_id, pr_number=trace.pr_number, scaffold=trace.scaffold, sample_index=trace.sample_index,
        key=list(key), selected=selected, after_filter=after_filter, delivered=delivered, has_filter=has_filter,
        verdict_counts=counts, filter_dropped=len(selected) - len(after_filter), cap_dropped=len(kept - shown),
        missed_at_select=[cid for cid in key if cid not in rank_of],
        marked_followed=[at(cid) for cid in key_selected if status(cid) == "followed"],
        dropped_by_filter=[at(cid) for cid in key_selected if cid not in kept],
        dropped_by_cap=[at(cid) for cid in key_selected if cid in kept and cid not in shown],
        key_ranks={cid: rank_of[cid] for cid in key if cid in rank_of},
        unknown_ids=list(records["select"].get("unknown_ids", [])))


def _rate(hits: int, total: int) -> float | None:
    return None if total == 0 else round(hits / total, 4)


class ArmSelectionScore(StrictModel):
    """One model × scaffold × arm's selection against the key, summed over its cases and samples."""

    model: str
    scaffold: str
    arm: str
    #: Traces scored (cases × samples) and the distinct cases among them.
    traces: int
    prs_in_key: int
    sources: list[str]
    key_pairs: int
    after_select: int
    after_filter: int
    delivered: int
    recall_after_select: float | None
    recall_after_filter: float | None
    recall_delivered: float | None
    has_filter: bool
    #: Key conventions the filter dropped (`false_drops`), and those split by the dropping verdict.
    false_drops: list[KeyLoss]
    false_drops_followed: int
    false_drops_unresolved: int
    #: Key conventions the filter marked `followed`, whether or not the arm drops them.
    key_marked_followed: list[KeyLoss]
    verdicts: int
    followed: int
    unresolved: int
    unresolved_rate: float | None
    selected: int
    filter_dropped: int
    filter_drop_rate: float | None
    total_dropped: int
    total_drop_rate: float | None
    cap_dropped: int
    cap_losses: list[KeyLoss]
    delivered_per_pr: float
    recall_at: dict[str, float | None]
    mrr: float | None
    unknown_ids: int
    per_pr: list[PRSelection]


def score_arm(model: str, scaffold: str, arm: str,
              rows: Sequence[tuple[SelectionTrace, PRSelection]]) -> ArmSelectionScore:
    scored = [pr for _, pr in rows]
    pairs = sum(len(pr.key) for pr in scored)
    with_key = [pr for pr in scored if pr.key]

    def kept(stage: str) -> int:
        return sum(len(set(pr.key) & set(getattr(pr, stage))) for pr in scored)

    def reciprocal(pr: PRSelection) -> float:
        return 1 / min(pr.key_ranks.values()) if pr.key_ranks else 0.0

    def verdict(name: str) -> int:
        return sum(pr.verdict_counts.get(name, 0) for pr in scored)

    selected = sum(len(pr.selected) for pr in scored)
    verdicts = sum(sum(pr.verdict_counts.values()) for pr in scored)
    filter_dropped = sum(pr.filter_dropped for pr in scored)
    total_dropped = selected - sum(len(pr.delivered) for pr in scored)
    has_filter = any(pr.has_filter for pr in scored)
    false_drops = [loss for pr in scored for loss in pr.dropped_by_filter]
    hits = {stage: kept(stage) for stage in ("selected", "after_filter", "delivered")}
    return ArmSelectionScore(
        model=model, scaffold=scaffold, arm=arm, traces=len(rows), prs_in_key=len({pr.case_id for pr in scored}),
        sources=sorted({trace.source for trace, _ in rows}), key_pairs=pairs,
        after_select=hits["selected"], after_filter=hits["after_filter"], delivered=hits["delivered"],
        recall_after_select=_rate(hits["selected"], pairs), recall_after_filter=_rate(hits["after_filter"], pairs),
        recall_delivered=_rate(hits["delivered"], pairs), has_filter=has_filter,
        false_drops=false_drops, false_drops_followed=sum(loss.status == "followed" for loss in false_drops),
        false_drops_unresolved=sum(loss.status == "unresolved" for loss in false_drops),
        key_marked_followed=[loss for pr in scored for loss in pr.marked_followed],
        verdicts=verdicts, followed=verdict("followed"), unresolved=verdict("unresolved"),
        unresolved_rate=_rate(verdict("unresolved"), verdicts) if has_filter else None,
        selected=selected, filter_dropped=filter_dropped,
        filter_drop_rate=_rate(filter_dropped, selected) if has_filter else None,
        total_dropped=total_dropped, total_drop_rate=_rate(total_dropped, selected),
        cap_dropped=sum(pr.cap_dropped for pr in scored),
        cap_losses=[loss for pr in scored for loss in pr.dropped_by_cap],
        delivered_per_pr=round(sum(len(pr.delivered) for pr in scored) / len(scored), 2) if scored else 0.0,
        recall_at={str(k): _rate(sum(rank <= k for pr in scored for rank in pr.key_ranks.values()), pairs)
                   for k in RANK_CUTOFFS},
        mrr=round(sum(map(reciprocal, with_key)) / len(with_key), 4) if with_key else None,
        unknown_ids=sum(len(pr.unknown_ids) for pr in scored), per_pr=scored)


class SelectionScorecard(StrictModel):
    study_id: str
    key_path: str
    key_prs: int
    key_prs_with_conventions: int
    key_pairs: int
    arms: list[ArmSelectionScore]
    #: Traces whose PR the key does not name; scored nowhere.
    not_in_key: list[str] = Field(default_factory=list)
    #: Selection cells with no trace (not sealed, or a failed selection run).
    missing: list[str] = Field(default_factory=list)

    def to_json(self) -> str:
        return self.model_dump_json(indent=2) + "\n"

    def to_markdown(self) -> str:
        return render_markdown(self)


def score_selection(study_id: str, traces: Sequence[SelectionTrace], key: Mapping[str, list[str]], *,
                    key_path: str = "", missing: Sequence[str] = ()) -> SelectionScorecard:
    """Every model × scaffold × arm's selection against `key`, in the order the traces first name them."""

    groups: dict[tuple[str, str, str], list[tuple[SelectionTrace, PRSelection]]] = {}
    not_in_key = []
    for trace in traces:
        ids = selection_for_case(key, trace.case_id, trace.pr_number)
        if ids is None:
            not_in_key.append(f"{trace.model}/{trace.scaffold}/{trace.arm}/{trace.case_id}#{trace.sample_index}")
            continue
        groups.setdefault((trace.model, trace.scaffold, trace.arm), []).append((trace, score_trace(trace, ids)))
    return SelectionScorecard(
        study_id=study_id, key_path=key_path, key_prs=len(key), key_prs_with_conventions=sum(map(bool, key.values())),
        key_pairs=sum(map(len, key.values())), not_in_key=not_in_key, missing=list(missing),
        arms=[score_arm(model, scaffold, arm, rows) for (model, scaffold, arm), rows in groups.items()])


# --- Markdown --------------------------------------------------------------------------------------


def _frac(hits: int, total: int) -> str:
    return f"{hits}/{total} ({100 * hits / total:.1f}%)" if total else f"{hits}/0"


def _pr(item: KeyLoss | PRSelection, samples: bool = False) -> str:
    name = f"#{item.pr_number}" if item.pr_number is not None else item.case_id
    return f"{name} s{item.sample_index}" if samples else name


def _losses(losses: Sequence[KeyLoss], *, status: bool, samples: bool) -> str:
    if not losses:
        return "none"
    return ", ".join(f"{_pr(loss, samples)} {loss.id} (rank {loss.rank}" + (f", {loss.status})" if status else ")")
                     for loss in losses)


def _num(value: float | None, digits: int = 3) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def render_markdown(card: SelectionScorecard) -> str:
    scaffolds = len({arm.scaffold for arm in card.arms}) > 1
    samples = any(pr.sample_index for arm in card.arms for pr in arm.per_pr)
    head = ["model", *(["scaffold"] if scaffolds else []), "arm", "source", "PRs", "after select", "after filter",
            "delivered", "key marked followed", "false drops (followed+unresolved)", "unresolved", "filter drops",
            "total drops", "cap losses (key/all)", "rules/PR", "R@5", "R@8", "MRR"]
    lines = [f"# Convention selection: {card.study_id}", "",
             f"Key: `{card.key_path}`: {card.key_pairs} conventions on {card.key_prs_with_conventions} of "
             f"{card.key_prs} PRs. A key convention counts at a stage while it survives it: in the selector's "
             "ranking (after select), not dropped by the filter (after filter), in the review prompt after the "
             "cap (delivered). Filter drops are of everything selected; total drops add the cap. "
             "R@k and MRR read the selector's ranking.", "",
             "| " + " | ".join(head) + " |",
             "|" + "|".join("---" if n < 3 + scaffolds else "---:" for n in range(len(head))) + "|"]
    for arm in card.arms:
        filtered = arm.has_filter
        prs = f"{arm.prs_in_key}" + (f" ({arm.traces} traces)" if arm.traces != arm.prs_in_key else "")
        cells = [arm.model, *([arm.scaffold] if scaffolds else []), arm.arm, "+".join(arm.sources), prs,
                 _frac(arm.after_select, arm.key_pairs), _frac(arm.after_filter, arm.key_pairs),
                 _frac(arm.delivered, arm.key_pairs),
                 str(len(arm.key_marked_followed)) if filtered else "—",
                 f"{len(arm.false_drops)} ({arm.false_drops_followed}+{arm.false_drops_unresolved})" if filtered else "—",
                 _frac(arm.unresolved, arm.verdicts) if filtered else "—",
                 _frac(arm.filter_dropped, arm.selected) if filtered else "—",
                 _frac(arm.total_dropped, arm.selected),
                 f"{len(arm.cap_losses)}/{arm.cap_dropped}", f"{arm.delivered_per_pr:.1f}",
                 _num(arm.recall_at["5"]), _num(arm.recall_at["8"]), _num(arm.mrr)]
        lines.append("| " + " | ".join(cells) + " |")
    for arm in card.arms:
        title = " × ".join([arm.model, *([arm.scaffold] if scaffolds else []), arm.arm])
        lines += ["", f"## {title}", ""]
        if arm.has_filter:
            lines.append(f"- False drops (key conventions the filter dropped): "
                         f"{_losses(arm.false_drops, status=True, samples=samples)}")
            if marked_kept := [x for x in arm.key_marked_followed if x not in arm.false_drops]:
                lines.append(f"- Marked followed but kept (the arm keeps `followed`): "
                             f"{_losses(marked_kept, status=False, samples=samples)}")
        lines.append(f"- Cap losses (key conventions the filter kept and the cap cut): "
                     f"{_losses(arm.cap_losses, status=False, samples=samples)}")
        if arm.unknown_ids:
            lines.append(f"- Ids the selector returned that the catalogue does not hold: {arm.unknown_ids}")
        lines += ["", "| PR | " + ("sample | " if samples else "") + "key | selected | missed at select "
                  "| dropped by filter | dropped by cap | delivered (key/all) |",
                  "|---|" + ("---:|" if samples else "") + "---:|---:|---|---|---|---:|"]
        for pr in arm.per_pr:
            def ids(values: Iterable[str]) -> str:
                return ", ".join(values) or "—"
            lines.append(
                f"| {_pr(pr)} | " + (f"{pr.sample_index} | " if samples else "") + f"{len(pr.key)} | {len(pr.selected)} "
                f"| {ids(pr.missed_at_select)} | {ids(f'{loss.id} ({loss.status})' for loss in pr.dropped_by_filter)} "
                f"| {ids(f'{loss.id} (rank {loss.rank})' for loss in pr.dropped_by_cap)} "
                f"| {len(set(pr.key) & set(pr.delivered))}/{len(pr.delivered)} |")
    if card.not_in_key:
        lines += ["", f"Not in the key, not scored: {', '.join(card.not_in_key)}"]
    if card.missing:
        lines += ["", f"Selection cells with no trace: {len(card.missing)} ({', '.join(card.missing[:10])}"
                  + (", ..." if len(card.missing) > 10 else "") + ")"]
    return "\n".join(lines) + "\n"
