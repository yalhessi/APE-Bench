"""True-prefix ask matching: what a judge sees, what it must answer, and what is refused.

Three rules keep a reading honest:

* **Archive only.** A review is scored only from a harness-sealed run directory; an off-harness
  dump has no `inputs.json` digest and is refused (`verify_scoreable_archive`).
* **True prefix.** At budget k the judge reads `findings[:k]` and nothing else: no later findings,
  verified-edit log, intermediate outputs or trace. `@5` is never inferred from an uncapped reading.
* **Blind and complete.** Reviews are shown under shuffled aliases `R1..Rk`, and a judge answer
  that omits, repeats or invents an ask is refused rather than partially scored.
"""

from __future__ import annotations

import json
import random
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from ape_review.bench.gold import GoldError, GoldReference
from ape_review.protocols import StudyRuntime
from ape_review.schema import Finding, PRInput, Review, StrictModel, sha256_bytes, sha256_json

try:  # Stage 2A owns the identity; fall back to its exact formula until it merges.
    from ape_review.config import reading_id as _reading_id
except ImportError:  # pragma: no cover - exercised only before config.py merges
    def _reading_id(**payload: Any) -> str:
        return sha256_json({"identity": "reading", **payload})


class UnscoreableReview(ValueError):
    """A review cannot be scored: it is not sealed by the harness, or its reading is incomplete."""


#: The keys of every finding a judge reads. `verification` and `evidence` are the harness's
#: epistemic record; showing them would also let a judge tell treatment arms from solo.
AUTHOR_FACING = ("target", "claim", "suggested_fix")


def author_facing_fix(finding: Finding) -> str:
    """The suggested fix as the author reads it, with any minimal fallback and compiled patch
    inline at its end, so a treatment arm's finding has the same keys as a solo one."""
    text = finding.suggested_fix
    if finding.fallback:
        text += f"\n\nMinimal fallback: {finding.fallback}"
    if finding.patch:
        text += f"\n\nCompiled patch:\n```diff\n{finding.patch.rstrip()}\n```"
    return text


def _shown_count(review: Review, budget: int | None) -> int:
    """The number of findings a judge sees at `budget`; refuses a non-positive int budget."""
    if budget is not None and budget < 1:
        raise ValueError(f"reading budget must be positive or None, got {budget}")
    return len(review.findings) if budget is None else min(budget, len(review.findings))


def slice_review_for_budget(review: Review, budget: int | None, *, include_message: bool = True) -> dict[str, Any]:
    """The author-facing prefix a judge reads at `budget` (None = every finding).

    Every finding has exactly the keys `index` and `AUTHOR_FACING`, whichever arm wrote it."""
    shown = review.findings[:_shown_count(review, budget)]
    findings = [
        {"index": index, "target": finding.target.model_dump(mode="json", exclude_none=True),
         "claim": finding.claim, "suggested_fix": author_facing_fix(finding)}
        for index, finding in enumerate(shown, start=1)
    ]
    return {"message": review.message, "findings": findings} if include_message else {"findings": findings}


# --- Archive gate ------------------------------------------------------------------------------


def verify_scoreable_archive(run_dir: Path) -> Review:
    """The accepted review of a harness-sealed run directory, or `UnscoreableReview`.

    Requires `inputs.json`, `review.json` and an accepted `archive.json` whose digests match both.
    """
    run_dir = Path(run_dir)
    try:
        from ape_review.archive import RunArchive
    except ImportError:  # pragma: no cover - exercised only before archive.py merges
        return _verify_sealed_files(run_dir)
    try:
        _, record = RunArchive.load_verified(run_dir)
    except Exception as exc:  # ArchiveIntegrityError, or a parse error on a foreign directory
        raise UnscoreableReview(f"{run_dir}: {exc}") from exc
    assert record.review is not None
    return record.review


def _verify_sealed_files(run_dir: Path) -> Review:
    """Minimal stand-in for `RunArchive.load_verified` with the same on-disk contract."""
    names = ("inputs.json", "review.json", "archive.json")
    if missing := [name for name in names if not (run_dir / name).is_file()]:
        raise UnscoreableReview(f"{run_dir}: not a harness archive, missing {missing}")
    inputs_bytes, review_bytes, record_bytes = ((run_dir / name).read_bytes() for name in names)
    try:
        record, inputs = json.loads(record_bytes), json.loads(inputs_bytes)
        review = Review.model_validate_json(review_bytes)
    except (ValueError, ValidationError) as exc:
        raise UnscoreableReview(f"{run_dir}: unreadable archive: {exc}") from exc
    if record.get("status") != "accepted":
        raise UnscoreableReview(f"{run_dir}: not an accepted review")
    if record.get("inputs_sha256") != sha256_bytes(inputs_bytes):
        raise UnscoreableReview(f"{run_dir}: inputs.json does not match its archived digest")
    if record.get("review_sha256") != sha256_bytes(review_bytes):
        raise UnscoreableReview(f"{run_dir}: review.json does not match its archived digest")
    ids = {run_dir.name, record.get("generation_id"), inputs.get("generation_id"), review.generation_id}
    if len(ids) != 1:
        raise UnscoreableReview(f"{run_dir}: generation ids disagree: {sorted(map(str, ids))}")
    return review


# --- Verdicts and readings ---------------------------------------------------------------------


class AskVerdict(StrictModel):
    ask_id: str
    verdict: Literal["reached", "partial", "no"]
    finding_index: int | None = Field(default=None, ge=1)  # 1-based, within the shown prefix
    rationale: str = ""

    @model_validator(mode="after")
    def _cites_a_finding_unless_no(self) -> AskVerdict:
        if (self.verdict == "no") != (self.finding_index is None):
            raise ValueError(f"{self.ask_id}: a {self.verdict!r} verdict "
                             f"{'must not' if self.verdict == 'no' else 'must'} cite a finding")
        return self


class ReadingResult(StrictModel):
    """One judge's reading of one review against one reference at one rubric and budget."""

    reading_id: str
    generation_id: str
    case_id: str
    rubric: str
    reading_budget: int | None
    reader_index: int
    verdicts: list[AskVerdict]
    finding_count: int  # findings shown at this budget


class SoundnessCount(StrictModel):
    """Mechanical checks of proposed patches, with every denominator explicit.

    `checkable` findings carry a patch or a mechanical verdict; `inconclusive` = checkable but
    neither compiled nor refuted. A failed patch can coexist with a correct concern.
    """

    total_findings: int
    checkable: int
    compiled: int
    refuted: int
    inconclusive: int


def compute_soundness(review: Review) -> SoundnessCount:
    checkable = [f for f in review.findings if f.patch is not None or f.verification in ("compiled", "failed")]
    compiled = sum(f.verification == "compiled" for f in checkable)
    refuted = sum(f.verification == "failed" for f in checkable)
    return SoundnessCount(total_findings=len(review.findings), checkable=len(checkable), compiled=compiled,
                          refuted=refuted, inconclusive=len(checkable) - compiled - refuted)


def reference_sha256(gold: GoldReference) -> str:
    return sha256_json(gold.model_dump(mode="json"))


def expected_reading_id(*, generation_id: str, gold: GoldReference, rubric: str, reading_budget: int | None,
                        judge_identity: dict[str, Any], reader_index: int) -> str:
    """The id a reading of `generation_id` will carry, known before the judge is called; the one
    formula `score_packet_with_runner` stamps and a resumed `score_study` looks up."""
    return _reading_id(generation_id=generation_id, reference_sha256=reference_sha256(gold), rubric_id=rubric,
                       reading_budget=reading_budget, judge_identity={**judge_identity, "reader_index": reader_index})


def packet_signature(reviews: Mapping[str, Review], reading_budget: int | None) -> tuple[tuple[str, str, int], ...]:
    """The shape a packet would take at `reading_budget`: `(slot, generation_id, findings shown)`
    for each slot.

    Two budgets share a signature when every arm's slice is byte-for-byte identical, which
    requires both the same generation (so the actual finding bytes match) and the same shown
    count. Keying on `generation_id` is what keeps a two-model study from collapsing Model A's
    and Model B's reviews of the same PR onto one judge call when their finding counts happen
    to match.
    """
    return tuple((slot, review.generation_id, _shown_count(review, reading_budget))
                 for slot, review in sorted(reviews.items()))


# --- Packets -----------------------------------------------------------------------------------


def build_matching_packet(
    pr: PRInput,
    gold: GoldReference,
    reviews_by_slot: Mapping[str, Review],
    *,
    rubric: str,
    reading_budget: int | None,
    seed: int,
    single_review: bool = False,
    anchor: str | None = None,
    include_message: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """A blinded packet for one PR and its `(payload, {alias: slot})` unblinding map.

    Slots (arm names, or arm/sample labels) are shown as `R1..Rk` in an order drawn from `seed`.
    `single_review` packets hold exactly one review; a fixed-composition packet may name an
    `anchor` slot that must be present in every packet.
    """
    if gold.case_id != pr.case_id:
        raise GoldError(f"reference {gold.case_id!r} is not for case {pr.case_id!r}")
    if not reviews_by_slot:
        raise ValueError("a packet needs at least one review")
    if single_review and len(reviews_by_slot) != 1:
        raise ValueError(f"single-review packet given {len(reviews_by_slot)} reviews")
    if anchor is not None and anchor not in reviews_by_slot:
        raise ValueError(f"anchor slot {anchor!r} is missing from the packet")
    for slot, review in reviews_by_slot.items():
        if review.case_id != pr.case_id:
            raise ValueError(f"slot {slot!r} reviews {review.case_id!r}, not {pr.case_id!r}")

    slots = sorted(reviews_by_slot)
    random.Random(f"{seed}:{pr.case_id}").shuffle(slots)
    unblind = {f"R{n}": slot for n, slot in enumerate(slots, start=1)}
    payload = {
        "case_id": pr.case_id,
        "rubric": rubric,
        "reading_budget": reading_budget,
        "pr": {"title": pr.title.text, "description": pr.description.text, "diff": pr.diff},
        "asks": [ask.model_dump(mode="json", include={"ask_id", "path", "line_start", "line_end", "text"})
                 for ask in gold.asks],
        "reviews": [{"alias": alias, **slice_review_for_budget(reviews_by_slot[slot], reading_budget,
                                                                include_message=include_message)}
                    for alias, slot in unblind.items()],
    }
    return payload, unblind


#: `(packet payload) -> {alias: [verdict objects]}`. A mock in tests; `runtime_judge` in production.
JudgeRunner = Callable[[dict[str, Any]], Awaitable[Mapping[str, list[dict[str, Any]]]]]


class PacketVerdicts(StrictModel):
    """A judge's answer: verdicts by review alias."""

    verdicts: dict[str, list[AskVerdict]]


def runtime_judge(ctx: StudyRuntime, brief: str, *, step: str = "match") -> JudgeRunner:
    """A judge run as one `ctx.agent` session over `packet.json` (a PacketSessionTask under APE)."""

    async def run(payload: dict[str, Any]) -> Mapping[str, list[dict[str, Any]]]:
        answer = await ctx.agent(step, prompt=brief, output_type=PacketVerdicts,
                                 files={"packet.json": json.dumps(payload, indent=2, ensure_ascii=False)})
        return {alias: [v.model_dump() for v in verdicts] for alias, verdicts in answer.verdicts.items()}

    return run


def _validated_verdicts(alias: str, raw: Any, gold: GoldReference, shown: int) -> list[AskVerdict]:
    try:
        verdicts = [AskVerdict.model_validate(item) for item in raw]
    except (TypeError, ValidationError) as exc:
        raise UnscoreableReview(f"{gold.case_id} {alias}: malformed verdicts: {exc}") from exc
    given = [v.ask_id for v in verdicts]
    expected = {ask.ask_id for ask in gold.asks}
    if len(set(given)) != len(given) or set(given) != expected:
        raise UnscoreableReview(f"{gold.case_id} {alias}: verdicts must cover each ask exactly once; "
                                f"missing {sorted(expected - set(given))}, extra {sorted(set(given) - expected)}")
    if bad := [v.ask_id for v in verdicts if v.finding_index is not None and v.finding_index > shown]:
        raise UnscoreableReview(f"{gold.case_id} {alias}: {bad} cite findings beyond the {shown} shown")
    return verdicts


async def score_packet_with_runner(
    pr: PRInput,
    gold: GoldReference,
    reviews_by_slot: Mapping[str, Review],
    *,
    runner: JudgeRunner,
    rubric: str,
    reading_budget: int | None,
    seed: int,
    judge_identity: dict[str, Any],
    reader_index: int = 0,
    single_review: bool = False,
    anchor: str | None = None,
) -> dict[str, ReadingResult]:
    """Readings by slot. A quiet PR has nothing to match and is read without calling the judge."""
    payload, unblind = build_matching_packet(pr, gold, reviews_by_slot, rubric=rubric,
                                             reading_budget=reading_budget, seed=seed,
                                             single_review=single_review, anchor=anchor)
    shown = {entry["alias"]: len(entry["findings"]) for entry in payload["reviews"]}
    answers: Mapping[str, Any] = await runner(payload) if gold.asks else {alias: [] for alias in unblind}
    if set(answers) != set(unblind):
        raise UnscoreableReview(f"{pr.case_id}: judge answered for {sorted(answers)}, expected {sorted(unblind)}")

    readings: dict[str, ReadingResult] = {}
    for alias, slot in unblind.items():
        review = reviews_by_slot[slot]
        readings[slot] = ReadingResult(
            reading_id=expected_reading_id(generation_id=review.generation_id, gold=gold, rubric=rubric,
                                           reading_budget=reading_budget, judge_identity=judge_identity,
                                           reader_index=reader_index),
            generation_id=review.generation_id,
            case_id=pr.case_id,
            rubric=rubric,
            reading_budget=reading_budget,
            reader_index=reader_index,
            verdicts=_validated_verdicts(alias, answers[alias], gold, shown[alias]),
            finding_count=shown[alias],
        )
    return readings
