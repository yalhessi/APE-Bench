"""Paper tables from readings: recall by stratum and budget, quiet-PR burden, paired deltas.

Estimator rules (plan §7.2):

* Strata are reported separately. The main draw and the AI-enriched stratum are never pooled
  unweighted; there is no pooled row.
* Recall is reported per ask (micro) and per PR (macro). A quiet PR (zero asks) has no recall and
  counts only towards burden: mean findings shown per quiet PR.
* The headline counts `reached` only (`partial_credit=0.0`): a partial recovery is not half a
  recovery (docs/research/project-assessment-2026-11-12.md). `partial_rate`, the ask-micro share
  of partial verdicts, is reported beside it instead of being folded in.
* Repetitions (samples, readers) of one arm on one case are averaged per ask before anything else,
  so a bootstrap that resamples PRs within a stratum keeps arms, asks and repetitions together.
* Paired gain/loss counts are per ask, on "reached" in a majority of that arm's readings.
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import mean

from ape_review.bench.gold import GoldError, GoldReference, StratumMeta, require_references
from ape_review.bench.scorer import ReadingResult
from ape_review.schema import StrictModel

STRATA = ("main", "ai_enriched")


@dataclass
class CaseScore:
    """One arm on one case at one rubric and budget, repetitions averaged."""

    credit: dict[str, float] = field(default_factory=dict)  # ask_id -> mean credit
    reached: dict[str, bool] = field(default_factory=dict)  # ask_id -> reached in a majority
    partial: dict[str, float] = field(default_factory=dict)  # ask_id -> share of readings judged partial
    findings: float = 0.0  # mean findings shown
    #: Per-reader raw counts for micro precision across cases: `reader_index -> (distinct reached
    #: finding indices, findings shown)`. An arm row sums these across cases per reader before
    #: dividing, so a 1-ask PR with 1 finding never outweighs a 9-finding PR in precision.
    reader_precision: dict[int, tuple[int, int]] = field(default_factory=dict)

    @property
    def asks(self) -> int:
        return len(self.credit)

    @property
    def recall(self) -> float:
        return sum(self.credit.values()) / self.asks


class ArmRow(StrictModel):
    group: str | None = None
    stratum: str
    rubric: str
    budget: int | None
    arm: str
    prs: int
    prs_with_asks: int
    asks: int
    ask_micro_recall: float | None
    pr_macro_recall: float | None
    partial_rate: float | None  # ask-micro share of partial verdicts, never in the recall above
    #: Volume-weighted micro ask-precision: for each reader, `sum of distinct reached finding
    #: indices across PRs / sum of findings shown across PRs` (readers with no shown findings are
    #: skipped), averaged across readers. `None` when no reader was shown any findings in the
    #: stratum. A 1-finding PR never outweighs a 9-finding PR.
    ask_precision: float | None
    quiet_prs: int
    quiet_burden: float | None  # mean findings per quiet PR
    mean_findings: float | None  # mean findings per PR, all PRs


class PairedRow(StrictModel):
    group: str | None = None
    stratum: str
    rubric: str
    budget: int | None
    baseline: str
    treatment: str
    prs_with_asks: int
    delta_micro: float
    ci_micro: tuple[float, float]
    delta_macro: float
    ci_macro: tuple[float, float]
    retained: int
    gained: int
    lost: int
    both_missed: int


class StudyReport(StrictModel):
    rows: list[ArmRow]
    paired: list[PairedRow]
    partial_credit: float
    n_boot: int
    seed: int

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"

    def to_markdown(self) -> str:
        groups = list(dict.fromkeys(r.group for r in self.rows))
        if groups == [None] or not groups:
            return _render_tables(self.rows, self.paired)
        sections = []
        for group in groups:
            g_rows = [r for r in self.rows if r.group == group]
            g_paired = [p for p in self.paired if p.group == group]
            sections.append(f"## {group}\n\n{_render_tables(g_rows, g_paired).rstrip()}")
        return "\n\n".join(sections) + "\n"


def _render_tables(rows: Sequence[ArmRow], paired: Sequence[PairedRow]) -> str:
    lines = ["| stratum | rubric | budget | arm | PRs (asks) | asks | ask-micro | PR-macro | partial | "
             "ask-precision | quiet PRs | findings/quiet PR | findings/PR |", "|" + "---|" * 13]
    lines += [f"| {r.stratum} | {r.rubric} | {budget_label(r.budget)} | {r.arm} | {r.prs} ({r.prs_with_asks}) "
              f"| {r.asks} | {_num(r.ask_micro_recall)} | {_num(r.pr_macro_recall)} | {_num(r.partial_rate)} "
              f"| {_num(r.ask_precision)} | {r.quiet_prs} "
              f"| {_num(r.quiet_burden)} | {_num(r.mean_findings)} |" for r in rows]
    if paired:
        lines += ["", "| stratum | rubric | budget | treatment − baseline | Δ ask-micro [95% CI] | "
                  "Δ PR-macro [95% CI] | retained | gained | lost | both missed |", "|" + "---|" * 10]
        lines += [f"| {p.stratum} | {p.rubric} | {budget_label(p.budget)} | {p.treatment} − {p.baseline} "
                  f"| {p.delta_micro:+.3f} [{p.ci_micro[0]:+.3f}, {p.ci_micro[1]:+.3f}] "
                  f"| {p.delta_macro:+.3f} [{p.ci_macro[0]:+.3f}, {p.ci_macro[1]:+.3f}] "
                  f"| {p.retained} | {p.gained} | {p.lost} | {p.both_missed} |" for p in paired]
    return "\n".join(lines) + "\n"


def budget_label(budget: int | None) -> str:
    return "uncapped" if budget is None else f"@{budget}"


def _num(value: float | None) -> str:
    return "–" if value is None else f"{value:.3f}"


def _budget_order(budget: int | None) -> tuple[bool, int]:
    return (budget is None, budget or 0)


# --- Aggregation -------------------------------------------------------------------------------


def score_cases(
    readings: Sequence[ReadingResult],
    gold: Mapping[str, GoldReference],
    arm_of: Mapping[str, str],
    *,
    partial_credit: float,
) -> dict[tuple[str, int | None, str], dict[str, CaseScore]]:
    """`{(rubric, budget, arm): {case_id: CaseScore}}`, refusing readings that do not match gold."""
    require_references({r.case_id for r in readings}, dict(gold))
    if unknown := sorted({r.generation_id for r in readings} - set(arm_of)):
        raise ValueError(f"no arm for generation(s) {unknown}")
    credit_of = {"reached": 1.0, "partial": partial_credit, "no": 0.0}

    grouped: dict[tuple[str, int | None, str, str], list[ReadingResult]] = defaultdict(list)
    for r in readings:
        expected = {ask.ask_id for ask in gold[r.case_id].asks}
        if {v.ask_id for v in r.verdicts} != expected or len(r.verdicts) != len(expected):
            raise GoldError(f"reading {r.reading_id} does not cover exactly the asks of {r.case_id}")
        grouped[(r.rubric, r.reading_budget, arm_of[r.generation_id], r.case_id)].append(r)

    scores: dict[tuple[str, int | None, str], dict[str, CaseScore]] = defaultdict(dict)
    for (rubric, budget, arm, case_id), group in grouped.items():
        score = CaseScore(findings=mean(r.finding_count for r in group))
        for ask in gold[case_id].asks:
            verdicts = [next(v.verdict for v in r.verdicts if v.ask_id == ask.ask_id) for r in group]
            score.credit[ask.ask_id] = mean(credit_of[v] for v in verdicts)
            score.reached[ask.ask_id] = sum(v == "reached" for v in verdicts) * 2 > len(verdicts)
            score.partial[ask.ask_id] = mean(v == "partial" for v in verdicts)
        for r in group:
            distinct = len({v.finding_index for v in r.verdicts if v.verdict == "reached"})
            score.reader_precision[r.reader_index] = (distinct, r.finding_count)
        scores[(rubric, budget, arm)][case_id] = score
    return dict(scores)


def _micro(cases: Sequence[CaseScore]) -> float:
    return sum(sum(c.credit.values()) for c in cases) / sum(c.asks for c in cases)


def _macro(cases: Sequence[CaseScore]) -> float:
    return mean(c.recall for c in cases)


def _micro_ask_precision(cases: Mapping[str, CaseScore]) -> float | None:
    """Micro precision across cases, averaged across readers; skips readers with no shown findings."""
    by_reader: dict[int, list[int]] = defaultdict(lambda: [0, 0])  # reader -> [reached, shown]
    for case in cases.values():
        for reader, (reached, shown) in case.reader_precision.items():
            by_reader[reader][0] += reached
            by_reader[reader][1] += shown
    per_reader = [reached / shown for reached, shown in by_reader.values() if shown]
    return mean(per_reader) if per_reader else None


def arm_row(stratum: str, rubric: str, budget: int | None, arm: str, cases: Mapping[str, CaseScore]) -> ArmRow:
    asked = [c for c in cases.values() if c.asks]
    quiet = [c for c in cases.values() if not c.asks]
    return ArmRow(
        stratum=stratum, rubric=rubric, budget=budget, arm=arm, prs=len(cases), prs_with_asks=len(asked),
        asks=sum(c.asks for c in asked),
        ask_micro_recall=_micro(asked) if asked else None,
        pr_macro_recall=_macro(asked) if asked else None,
        partial_rate=sum(sum(c.partial.values()) for c in asked) / sum(c.asks for c in asked) if asked else None,
        ask_precision=_micro_ask_precision(cases),
        quiet_prs=len(quiet), quiet_burden=mean(c.findings for c in quiet) if quiet else None,
        mean_findings=mean(c.findings for c in cases.values()) if cases else None,
    )


def bootstrap_paired_delta(
    baseline: Mapping[str, CaseScore],
    treatment: Mapping[str, CaseScore],
    *,
    statistic: str = "micro",
    n_boot: int = 2000,
    seed: int = 0,
) -> tuple[float, tuple[float, float]]:
    """Treatment − baseline recall and a percentile 95% CI from resampling PRs.

    Pass one stratum's PRs with asks; both arms must cover the same PRs. Each draw takes whole
    PRs, so both arms, every ask and every repetition of a drawn PR move together.
    """
    if set(baseline) != set(treatment):
        raise ValueError(f"paired arms cover different PRs: {sorted(set(baseline) ^ set(treatment))}")
    case_ids = sorted(baseline)
    if not case_ids:
        raise ValueError("no PRs with asks to compare")
    stat = {"micro": _micro, "macro": _macro}[statistic]

    def delta(ids: Sequence[str]) -> float:
        return stat([treatment[c] for c in ids]) - stat([baseline[c] for c in ids])

    rng = random.Random(seed)
    draws = sorted(delta(rng.choices(case_ids, k=len(case_ids))) for _ in range(n_boot))
    return delta(case_ids), (draws[int(0.025 * (n_boot - 1))], draws[int(0.975 * (n_boot - 1))])


def paired_counts(baseline: Mapping[str, CaseScore], treatment: Mapping[str, CaseScore]) -> dict[str, int]:
    counts = dict.fromkeys(("retained", "gained", "lost", "both_missed"), 0)
    for case_id, base in baseline.items():
        for ask_id, hit in base.reached.items():
            treat = treatment[case_id].reached[ask_id]
            key = ("retained" if treat else "lost") if hit else ("gained" if treat else "both_missed")
            counts[key] += 1
    return counts


def build_report(
    readings: Sequence[ReadingResult],
    gold: Mapping[str, GoldReference],
    strata: Mapping[str, StratumMeta],
    arm_of: Mapping[str, str],
    *,
    group_of: Mapping[str, str] | None = None,
    baseline: str | None = None,
    treatments: Sequence[str] | None = None,
    partial_credit: float = 0.0,
    n_boot: int = 2000,
    seed: int = 0,
) -> StudyReport:
    """Per-arm rows for every stratum × rubric × budget, and baseline-paired deltas.

    When `group_of` maps each `generation_id` to a group (e.g. model or model / scaffold in a
    multi-model study), each group is scored and paired against `baseline` independently so models
    are never pooled into one arm row.
    """
    if missing := sorted({r.case_id for r in readings} - set(strata)):
        raise GoldError(f"no stratum for case(s) {missing}")
    if group_of is None:
        partitions: list[tuple[str | None, list[ReadingResult]]] = [(None, list(readings))]
    else:
        if unknown := sorted({r.generation_id for r in readings} - set(group_of)):
            raise ValueError(f"no group for generation(s) {unknown}")
        by_group: dict[str, list[ReadingResult]] = defaultdict(list)
        for r in readings:
            by_group[group_of[r.generation_id]].append(r)
        order = list(dict.fromkeys(group_of.values()))
        partitions = [(g, by_group[g]) for g in order if g in by_group]

    rows: list[ArmRow] = []
    paired: list[PairedRow] = []
    for group, group_readings in partitions:
        scores = score_cases(group_readings, gold, arm_of, partial_credit=partial_credit)
        arms = sorted({arm for (_, _, arm) in scores})
        if baseline is not None and baseline not in arms:
            where = f" in group {group!r}" if group is not None else ""
            raise ValueError(f"baseline arm {baseline!r} has no readings{where}; arms: {arms}")
        compared = [] if baseline is None else [a for a in (treatments or arms) if a != baseline]
        keys = sorted({(rubric, budget) for (rubric, budget, _) in scores}, key=lambda k: (k[0], _budget_order(k[1])))
        for stratum in STRATA:
            for rubric, budget in keys:
                by_arm = {arm: {c: s for c, s in scores.get((rubric, budget, arm), {}).items()
                                if strata[c].stratum == stratum} for arm in arms}
                rows += [arm_row(stratum, rubric, budget, arm, cases).model_copy(update={"group": group})
                         for arm, cases in by_arm.items() if cases]
                base = {c: s for c, s in by_arm.get(baseline, {}).items() if s.asks}
                if not base:
                    continue
                for arm in compared:
                    treat = {c: s for c, s in by_arm[arm].items() if s.asks}
                    d_micro, ci_micro = bootstrap_paired_delta(base, treat, statistic="micro", n_boot=n_boot, seed=seed)
                    d_macro, ci_macro = bootstrap_paired_delta(base, treat, statistic="macro", n_boot=n_boot, seed=seed)
                    paired.append(PairedRow(group=group, stratum=stratum, rubric=rubric, budget=budget,
                                            baseline=baseline, treatment=arm, prs_with_asks=len(base),
                                            delta_micro=d_micro, ci_micro=ci_micro, delta_macro=d_macro,
                                            ci_macro=ci_macro, **paired_counts(base, treat)))
    return StudyReport(rows=rows, paired=paired, partial_credit=partial_credit, n_boot=n_boot, seed=seed)
