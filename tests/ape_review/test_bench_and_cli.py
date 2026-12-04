"""Benchmark scoring, reporting, study planning and the CLI's spending guard."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from pydantic import BaseModel

from ape_review.bench.gold import (
    GoldError,
    GoldReference,
    MaintainerAsk,
    StratumMeta,
    load_cases,
    load_gold_references,
    require_references,
)
from ape_review.bench.report import build_report, bootstrap_paired_delta, score_cases
from ape_review.bench.scorer import (
    AskVerdict,
    ReadingResult,
    UnscoreableReview,
    build_matching_packet,
    compute_soundness,
    packet_signature,
    score_packet_with_runner,
    slice_review_for_budget,
    verify_scoreable_archive,
)
from ape_review.bench.study import CostModel, SpendRefused, arm_order, plan_study, run_study, score_study
from ape_review.cli import RuntimeHooks, main, mock_judge
from ape_review.reviewers.base import register_reviewer
from ape_review.schema import (
    Finding,
    PRInput,
    Review,
    StepTrace,
    Target,
    TextProvenance,
    VerifiedEdit,
    sha256_bytes,
    sha256_json,
)

# --- Fixtures ----------------------------------------------------------------------------------


def make_pr(case_id: str = "mathlib4#1@abc", pr_number: int = 1) -> PRInput:
    return PRInput(case_id=case_id, pr_number=pr_number, base_sha="b" * 40, reviewed_head_sha="h" * 40,
                   patch_sha256="p" * 64, title=TextProvenance(text="feat: a lemma"),
                   description=TextProvenance(text="", status="withheld"),
                   diff=f"--- a/X{pr_number}.lean\n+++ b/X{pr_number}.lean\n", changed_files=[])


def make_review(case_id: str, generation_id: str, n: int, *, tag: str = "") -> Review:
    return Review(
        case_id=case_id, generation_id=generation_id, message=f"overall {tag}",
        findings=[Finding(target=Target(path="X.lean", line_start=i), claim=f"claim {tag}#{i}",
                          suggested_fix=f"fix {tag}#{i}", verification="compiled" if i == 1 else "unchecked",
                          evidence=[f"secret evidence {tag}"]) for i in range(1, n + 1)],
        verified_edits=[VerifiedEdit(edit_id="e1", path="X.lean", patch="SECRET-PATCH", outcome="compiled", ok=True)],
        intermediate=[{"scout": "SECRET-LEAD"}],
        trace=[StepTrace(step="SECRET-STEP", model="opus")],
    )


def make_gold(case_id: str, n_asks: int, pr_number: int = 1) -> GoldReference:
    return GoldReference(case_id=case_id, pr_number=pr_number,
                         asks=[MaintainerAsk(ask_id=f"{case_id}/a{i}", text=f"ask {i}") for i in range(n_asks)])


def seal(root: Path, review: Review, *, mock: bool = False) -> Path:
    """A run directory in the archive's on-disk contract (inputs, review, sealed digests)."""
    run_dir = root / review.generation_id
    run_dir.mkdir(parents=True)
    inputs = {"generation_id": review.generation_id, "reviewer": "solo", "reviewer_id": "r", "case_id": review.case_id,
              "pr_number": None, "base_sha": "b", "reviewed_head_sha": "h", "patch_sha256": "p",
              "cutoff_at": None, "prompts": {}, "tool_schemas": {}, "corpus_digests": {},
              "parent_generation_id": None, "effective_config": {}, "models": {}, "scaffolds": {},
              "sample_index": 0}
    if mock:
        inputs["mock"] = True
    (run_dir / "inputs.json").write_text(json.dumps(inputs))
    (run_dir / "review.json").write_text(review.model_dump_json())
    record = {"generation_id": review.generation_id, "status": "accepted", "error": None, "retryable": False,
              "inputs_sha256": sha256_bytes((run_dir / "inputs.json").read_bytes()),
              "review_sha256": sha256_bytes((run_dir / "review.json").read_bytes())}
    (run_dir / "archive.json").write_text(json.dumps(record))
    return run_dir


class _DummyConfig(BaseModel):
    prompt_file: str | None = None


@register_reviewer
class DummyReviewer:
    name: ClassVar[str] = "bench-test-dummy"
    design_version: ClassVar[str] = "dummy/1"
    config_class: ClassVar[type[BaseModel]] = _DummyConfig

    def __init__(self, config: BaseModel) -> None:
        self.config = config


# --- True prefix and blinding ------------------------------------------------------------------


def test_budget_prefix_shows_only_the_first_k_author_facing_findings():
    review = make_review("c", "g", 8)
    shown = slice_review_for_budget(review, 5)
    assert [f["index"] for f in shown["findings"]] == [1, 2, 3, 4, 5]
    assert set(shown) == {"message", "findings"}
    text = json.dumps(shown)
    for hidden in ("claim #6", "claim #8", "SECRET", "verification", "evidence"):
        assert hidden not in text
    assert len(slice_review_for_budget(review, None)["findings"]) == 8
    assert "message" not in slice_review_for_budget(review, 5, include_message=False)
    with pytest.raises(ValueError):
        slice_review_for_budget(review, 0)


def test_fallbacks_and_patches_are_inline_so_every_arm_shows_the_same_keys():
    solo = make_review("c", "g-solo", 2)
    treated = solo.model_copy(update={"generation_id": "g-rec", "findings": [
        solo.findings[0].model_copy(update={"fallback": "Rename only.", "patch": "-a\n+b\n"}),
        solo.findings[1]]})
    shown, plain = slice_review_for_budget(treated, None), slice_review_for_budget(solo, None)
    keys = {frozenset(f) for view in (shown, plain) for f in view["findings"]}
    assert keys == {frozenset({"index", "target", "claim", "suggested_fix"})}
    first = shown["findings"][0]["suggested_fix"]
    assert first.startswith("fix #1") and "Minimal fallback: Rename only." in first and "-a\n+b" in first
    assert shown["findings"][1] == plain["findings"][1]


def test_packet_hides_arm_names_and_shuffles_aliases_by_seed():
    pr, gold = make_pr(), make_gold("mathlib4#1@abc", 2)
    slots = {name: make_review(pr.case_id, f"gen-{name}", 7, tag=tag)
             for name, tag in (("solo-arm", "x"), ("reconcile-arm", "y"), ("conventions-arm", "z"))}
    payload, unblind = build_matching_packet(pr, gold, slots, rubric="issue_v1", reading_budget=5, seed=3)
    text = json.dumps(payload)
    assert "-arm" not in text and "gen-" not in text and "SECRET" not in text
    assert set(unblind) == {"R1", "R2", "R3"} and set(unblind.values()) == set(slots)
    assert all(len(r["findings"]) == 5 for r in payload["reviews"])
    again, unblind_again = build_matching_packet(pr, gold, slots, rubric="issue_v1", reading_budget=5, seed=3)
    assert (again, unblind_again) == (payload, unblind)
    orders = {tuple(build_matching_packet(pr, gold, slots, rubric="i", reading_budget=5, seed=s)[1].values())
              for s in range(20)}
    assert len(orders) > 1


def test_packet_composition_rules():
    pr, gold = make_pr(), make_gold("mathlib4#1@abc", 1)
    two = {"a": make_review(pr.case_id, "ga", 1), "b": make_review(pr.case_id, "gb", 1)}
    with pytest.raises(ValueError, match="single-review"):
        build_matching_packet(pr, gold, two, rubric="i", reading_budget=5, seed=0, single_review=True)
    with pytest.raises(ValueError, match="anchor"):
        build_matching_packet(pr, gold, two, rubric="i", reading_budget=5, seed=0, anchor="solo")
    with pytest.raises(GoldError):
        build_matching_packet(pr, make_gold("other", 1), two, rubric="i", reading_budget=5, seed=0)


def _score(runner, *, n_asks=2, n_findings=7, budget=5):
    pr = make_pr()
    gold = make_gold(pr.case_id, n_asks)
    slots = {"solo": make_review(pr.case_id, "g-solo", n_findings), "treat": make_review(pr.case_id, "g-treat", 3)}
    return asyncio.run(score_packet_with_runner(pr, gold, slots, runner=runner, rubric="issue_v1",
                                                reading_budget=budget, seed=1, judge_identity={"model": "m"}))


def _runner(make_answer):
    calls = []

    async def run(payload):
        calls.append(payload)
        return {r["alias"]: make_answer(r, payload["asks"]) for r in payload["reviews"]}

    run.calls = calls
    return run


def test_complete_verdicts_are_unblinded_to_their_slot():
    def answer(review, asks):
        first = {"ask_id": asks[0]["ask_id"], "verdict": "reached", "finding_index": 2}
        return [first] + [{"ask_id": a["ask_id"], "verdict": "no"} for a in asks[1:]]

    readings = _score(_runner(answer))
    assert set(readings) == {"solo", "treat"}
    assert readings["solo"].generation_id == "g-solo" and readings["solo"].finding_count == 5
    assert readings["treat"].finding_count == 3
    assert readings["solo"].reading_id != readings["treat"].reading_id


@pytest.mark.parametrize("answer, match", [
    (lambda r, asks: [{"ask_id": asks[0]["ask_id"], "verdict": "no"}], "exactly once"),
    (lambda r, asks: [{"ask_id": a["ask_id"], "verdict": "no"} for a in asks] + [{"ask_id": "x", "verdict": "no"}],
     "exactly once"),
    (lambda r, asks: [{"ask_id": a["ask_id"], "verdict": "no"} for a in asks] * 2, "exactly once"),
    (lambda r, asks: [{"ask_id": a["ask_id"], "verdict": "reached", "finding_index": 6} for a in asks], "beyond"),
    (lambda r, asks: [{"ask_id": a["ask_id"], "verdict": "reached"} for a in asks], "malformed"),
])
def test_incomplete_or_invalid_verdicts_are_refused(answer, match):
    with pytest.raises(UnscoreableReview, match=match):
        _score(_runner(answer))


def test_a_judge_that_drops_a_review_is_refused():
    async def run(payload):
        return {"R1": [{"ask_id": a["ask_id"], "verdict": "no"} for a in payload["asks"]]}

    with pytest.raises(UnscoreableReview, match="answered for"):
        _score(run)


def test_quiet_pr_is_read_without_calling_the_judge():
    runner = _runner(lambda r, asks: pytest.fail("judge called on a quiet PR"))
    readings = _score(runner, n_asks=0)
    assert runner.calls == [] and all(r.verdicts == [] for r in readings.values())


def test_packet_signature_groups_budgets_that_slice_the_same_findings():
    """Two budgets share a signature iff every arm's shown slice is byte-for-byte identical."""
    reviews = {"solo": make_review("c", "g-solo", 3), "treat": make_review("c", "g-treat", 7)}
    # At budget 5, treat shows 5; at budget 10 and None, treat shows 7. solo shows 3 at every budget.
    assert packet_signature(reviews, 5) == (("solo", "g-solo", 3), ("treat", "g-treat", 5))
    assert packet_signature(reviews, 10) == (("solo", "g-solo", 3), ("treat", "g-treat", 7))
    assert packet_signature(reviews, None) == packet_signature(reviews, 10)
    assert packet_signature(reviews, None) != packet_signature(reviews, 5)
    # Every arm under its own finding count: signatures collapse across all budgets.
    short = {"solo": make_review("c", "g-solo", 2), "treat": make_review("c", "g-treat", 3)}
    assert packet_signature(short, 5) == packet_signature(short, 10) == packet_signature(short, None)
    # Two different generations with the same finding count must NOT collapse: dedup across models
    # would hand Model B's reading_id to Model A's verdicts.
    model_a = {"solo": make_review("c", "g-model-a", 3)}
    model_b = {"solo": make_review("c", "g-model-b", 3)}
    assert packet_signature(model_a, None) != packet_signature(model_b, None)


def test_verdicts_cite_a_finding_exactly_when_credited():
    with pytest.raises(ValueError):
        AskVerdict(ask_id="a", verdict="no", finding_index=1)
    with pytest.raises(ValueError):
        AskVerdict(ask_id="a", verdict="partial")


# --- Gold, cases and the archive gate ----------------------------------------------------------


def test_missing_or_malformed_gold_blocks_scoring(tmp_path):
    with pytest.raises(GoldError, match="no reference"):
        require_references(["c1", "c2"], {"c1": make_gold("c1", 1)})
    with pytest.raises(GoldError, match="does not exist"):
        load_gold_references(tmp_path / "absent.jsonl")
    bad = tmp_path / "gold.jsonl"
    bad.write_text(json.dumps({"case_id": "c1", "pr_number": 1, "asks": [{"ask_id": "a"}]}) + "\n")
    with pytest.raises(GoldError, match=":1: not a valid GoldReference"):
        load_gold_references(bad)
    good = tmp_path / "good.jsonl"
    good.write_text(make_gold("c1", 0).model_dump_json() + "\n")
    assert load_gold_references(good)["c1"].is_quiet


def test_case_loader_checks_digest_filters_and_refuses_gold(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text("".join(make_pr(f"c{n}", n).model_dump_json() + "\n" for n in (1, 2, 3)))
    digest = sha256_bytes(path.read_bytes())
    assert [c.case_id for c in load_cases(path, expected_sha256=digest, pr_numbers=[3, 1])] == ["c1", "c3"]
    with pytest.raises(GoldError, match="sha256"):
        load_cases(path, expected_sha256="0" * 64)
    with pytest.raises(GoldError, match=r"no case for PR\(s\) \[9\]"):
        load_cases(path, pr_numbers=[1, 9])
    leaky = tmp_path / "leaky.jsonl"
    leaky.write_text(json.dumps({**make_pr().model_dump(mode="json"), "asks": []}) + "\n")
    with pytest.raises(GoldError, match="gold keys"):
        load_cases(leaky)


def test_only_sealed_archives_are_scoreable(tmp_path):
    review = make_review("c", "gen1", 2)
    run_dir = seal(tmp_path, review)
    assert verify_scoreable_archive(run_dir) == review

    dump = tmp_path / "gen2"
    dump.mkdir()
    (dump / "review.json").write_text(make_review("c", "gen2", 1).model_dump_json())
    with pytest.raises(UnscoreableReview):
        verify_scoreable_archive(dump)

    (run_dir / "review.json").write_text(make_review("c", "gen1", 3).model_dump_json())
    with pytest.raises(UnscoreableReview):
        verify_scoreable_archive(run_dir)


def test_soundness_counts_have_explicit_denominators():
    review = Review(case_id="c", generation_id="g", findings=[
        Finding(claim="a", suggested_fix="f", patch="p1", verification="compiled"),
        Finding(claim="b", suggested_fix="f", patch="p2", verification="failed"),
        Finding(claim="c", suggested_fix="f", patch="p3"),
        Finding(claim="d", suggested_fix="f"),
    ])
    assert compute_soundness(review).model_dump() == {
        "total_findings": 4, "checkable": 3, "compiled": 1, "refuted": 1, "inconclusive": 1}


def test_assembled_findings_are_verified_against_the_edits_compiled_at_their_location():
    from ape_review.runtime import assemble_review

    edits = [VerifiedEdit(edit_id="e1", path="target/Mathlib/A.lean", line_start=10, line_end=12, patch="-a\n+b",
                          outcome="compiled", ok=True),
             VerifiedEdit(edit_id="e2", path="Mathlib/A.lean", line_start=40, patch="-c\n+d",
                          outcome="compile_errors", ok=False),
             VerifiedEdit(edit_id="e3", path="Mathlib/B.lean", line_start=5, patch="-e\n+f",
                          outcome="timeout", ok=False),
             VerifiedEdit(edit_id="e4", path="Mathlib/C.lean", line_start=7, patch="-g\n+h",
                          outcome="compile_errors", ok=False)]
    findings = [Finding(target=Target(path="Mathlib/A.lean", line_start=11), claim="in e1", suggested_fix="f"),
                Finding(target=Target(path="Mathlib/A.lean", line_start=39, line_end=41), claim="e2", suggested_fix="f"),
                Finding(target=Target(path="Mathlib/B.lean", line_start=5), claim="timed out", suggested_fix="f"),
                Finding(target=Target(path="Mathlib/C.lean"), claim="file-level", suggested_fix="f"),
                Finding(target=Target(path="Mathlib/A.lean", line_start=20), claim="no edit", suggested_fix="f"),
                Finding(claim="PR-level", suggested_fix="f")]
    ctx = SimpleNamespace(generation_id="g", verified_edits=edits, trace=[])
    review = assemble_review(make_pr(), ctx, findings=findings)

    assert [(f.verification, f.evidence) for f in review.findings] == [
        ("compiled", ["e1"]), ("failed", ["e2"]), ("unchecked", ["e3"]), ("failed", ["e4"]),
        ("unchecked", []), ("unchecked", [])]
    assert compute_soundness(review).model_dump() == {
        "total_findings": 6, "checkable": 3, "compiled": 1, "refuted": 2, "inconclusive": 0}


# --- Report ------------------------------------------------------------------------------------


def reading(case_id: str, gid: str, verdicts: dict[str, str], *, findings: int = 3, budget=5, reader=0):
    return ReadingResult(
        reading_id=sha256_json([case_id, gid, budget, reader]), generation_id=gid, case_id=case_id,
        rubric="issue_v1", reading_budget=budget, reader_index=reader, finding_count=findings,
        verdicts=[AskVerdict(ask_id=a, verdict=v, finding_index=None if v == "no" else 1) for a, v in verdicts.items()])


@pytest.fixture
def study_readings():
    """main: m1 (2 asks), m2 (1 ask), quiet q1; ai_enriched: e1 (3 asks). Arms base and treat."""
    gold = {"m1": make_gold("m1", 2), "m2": make_gold("m2", 1), "q1": make_gold("q1", 0), "e1": make_gold("e1", 3)}
    strata = {c: StratumMeta(case_id=c, pr_number=1, stratum="ai_enriched" if c == "e1" else "main") for c in gold}
    hit = {"base": {"m1/a0", "e1/a0", "e1/a1", "e1/a2"}, "treat": {"m1/a1", "m2/a0", "e1/a0", "e1/a1", "e1/a2"}}
    readings, arm_of = [], {}
    for arm in ("base", "treat"):
        for case_id, ref in gold.items():
            gid = f"{arm}-{case_id}"
            arm_of[gid] = arm
            verdicts = {a.ask_id: "reached" if a.ask_id in hit[arm] else "no" for a in ref.asks}
            readings.append(reading(case_id, gid, verdicts, findings=4 if case_id == "q1" else 2))
    return readings, gold, strata, arm_of


def test_report_keeps_strata_separate_and_quiet_prs_out_of_recall(study_readings):
    readings, gold, strata, arm_of = study_readings
    report = build_report(readings, gold, strata, arm_of, baseline="base", n_boot=200)
    assert {r.stratum for r in report.rows} == {"main", "ai_enriched"}
    main = next(r for r in report.rows if r.stratum == "main" and r.arm == "base")
    assert (main.prs, main.prs_with_asks, main.asks, main.quiet_prs) == (3, 2, 3, 1)
    assert main.ask_micro_recall == pytest.approx(1 / 3)
    assert main.pr_macro_recall == pytest.approx((1 / 2 + 0) / 2)  # q1 excluded, not counted as 0 or 1
    assert main.quiet_burden == 4 and main.mean_findings == pytest.approx(8 / 3)
    pooled_micro = (1 + 3) / (3 + 3)
    assert main.ask_micro_recall != pytest.approx(pooled_micro)
    assert all(r.ask_micro_recall != pytest.approx(pooled_micro) for r in report.rows if r.arm == "base")


def test_paired_counts_and_deterministic_bootstrap(study_readings):
    readings, gold, strata, arm_of = study_readings
    report = build_report(readings, gold, strata, arm_of, baseline="base", n_boot=500, seed=7)
    main = next(p for p in report.paired if p.stratum == "main")
    assert (main.retained, main.gained, main.lost, main.both_missed) == (0, 2, 1, 0)
    assert main.delta_micro == pytest.approx(1 / 3)
    assert main.ci_micro[0] <= main.delta_micro <= main.ci_micro[1]
    enriched = next(p for p in report.paired if p.stratum == "ai_enriched")
    assert (enriched.retained, enriched.delta_micro, enriched.ci_micro) == (3, 0, (0, 0))
    again = build_report(readings, gold, strata, arm_of, baseline="base", n_boot=500, seed=7)
    assert again == report
    markdown = report.to_markdown()
    assert "| main |" in markdown and "treat − base" in markdown and "@5" in markdown
    assert json.loads(report.to_json())["seed"] == 7


def test_repetitions_are_averaged_per_ask_and_resampled_together(study_readings):
    _, gold, _, _ = study_readings
    readings = [reading("m1", "s0", {"m1/a0": "reached", "m1/a1": "no"}),
                reading("m1", "s1", {"m1/a0": "partial", "m1/a1": "no"}, reader=1)]
    scores = score_cases(readings, gold, {"s0": "arm", "s1": "arm"}, partial_credit=0.5)
    case = scores[("issue_v1", 5, "arm")]["m1"]
    assert case.credit == {"m1/a0": 0.75, "m1/a1": 0.0}
    assert case.reached == {"m1/a0": False, "m1/a1": False}  # reached in 1 of 2 readings is not a majority
    with pytest.raises(ValueError, match="different PRs"):
        bootstrap_paired_delta({"m1": case}, {"m2": case})


def test_headline_counts_reached_only_and_reports_partial_beside_it(study_readings):
    _, gold, strata, _ = study_readings
    readings = [reading("m1", "g", {"m1/a0": "reached", "m1/a1": "partial"})]
    report = build_report(readings, gold, strata, {"g": "arm"}, n_boot=10)
    [row] = report.rows
    assert report.partial_credit == 0.0
    assert (row.ask_micro_recall, row.pr_macro_recall, row.partial_rate) == (0.5, 0.5, 0.5)
    weighted = build_report(readings, gold, strata, {"g": "arm"}, partial_credit=0.5, n_boot=10).rows[0]
    assert (weighted.ask_micro_recall, weighted.partial_rate) == (0.75, 0.5)
    assert "| partial |" in report.to_markdown()


def test_ask_precision_counts_distinct_matched_findings_over_findings_shown(study_readings):
    """ask-precision = distinct reached finding indices / finding_count, micro across PRs,
    averaged across readers. On one PR, macro and micro give the same answer."""
    _, gold, strata, _ = study_readings
    # Two readers on one case: reader 0 matches two asks to the same finding (1 distinct index),
    # reader 1 matches two asks to two distinct findings (2 distinct indices). 4 findings shown.
    verdicts0 = [AskVerdict(ask_id="e1/a0", verdict="reached", finding_index=1),
                 AskVerdict(ask_id="e1/a1", verdict="reached", finding_index=1),
                 AskVerdict(ask_id="e1/a2", verdict="no")]
    verdicts1 = [AskVerdict(ask_id="e1/a0", verdict="reached", finding_index=1),
                 AskVerdict(ask_id="e1/a1", verdict="reached", finding_index=3),
                 AskVerdict(ask_id="e1/a2", verdict="partial", finding_index=2)]
    readings = [
        ReadingResult(reading_id="r0", generation_id="g", case_id="e1", rubric="issue_v1",
                      reading_budget=None, reader_index=0, finding_count=4, verdicts=verdicts0),
        ReadingResult(reading_id="r1", generation_id="g", case_id="e1", rubric="issue_v1",
                      reading_budget=None, reader_index=1, finding_count=4, verdicts=verdicts1),
    ]
    report = build_report(readings, gold, strata, {"g": "arm"}, n_boot=10)
    [row] = report.rows
    assert row.ask_precision == pytest.approx((1 / 4 + 2 / 4) / 2)
    assert "ask-precision" in report.to_markdown()


def test_ask_precision_is_micro_not_macro_across_prs_in_a_stratum(study_readings):
    """A PR with 1-of-1 findings must not outweigh a PR with 0-of-9: micro divides sums, not means.

    One reader, two PRs in the main stratum. PR m1: reached finding 1, finding_count 1 → 1/1.
    PR m2: no reached finding, finding_count 9 → 0/9. Micro: (1+0) / (1+9) = 0.1 (not 0.5)."""
    _, gold, strata, _ = study_readings
    readings = [
        ReadingResult(reading_id="r_m1", generation_id="g_m1", case_id="m1", rubric="issue_v1",
                      reading_budget=None, reader_index=0, finding_count=1,
                      verdicts=[AskVerdict(ask_id="m1/a0", verdict="reached", finding_index=1),
                                AskVerdict(ask_id="m1/a1", verdict="no")]),
        ReadingResult(reading_id="r_m2", generation_id="g_m2", case_id="m2", rubric="issue_v1",
                      reading_budget=None, reader_index=0, finding_count=9,
                      verdicts=[AskVerdict(ask_id="m2/a0", verdict="no")]),
    ]
    arm_of = {"g_m1": "arm", "g_m2": "arm"}
    report = build_report(readings, gold, strata, arm_of, n_boot=10)
    main_row = next(r for r in report.rows if r.stratum == "main")
    assert main_row.ask_precision == pytest.approx(0.1)  # (1+0) / (1+9); NOT (1.0 + 0.0) / 2 = 0.5


def test_ask_precision_is_none_for_zero_finding_reviews(study_readings):
    _, gold, strata, _ = study_readings
    reading = ReadingResult(reading_id="r0", generation_id="g", case_id="e1", rubric="issue_v1",
                            reading_budget=None, reader_index=0, finding_count=0,
                            verdicts=[AskVerdict(ask_id=f"e1/a{i}", verdict="no") for i in range(3)])
    report = build_report([reading], gold, strata, {"g": "arm"}, n_boot=10)
    [row] = report.rows
    assert row.ask_precision is None
    assert "| – |" in report.to_markdown()


def test_ask_precision_skips_readers_with_no_shown_findings_in_the_stratum(study_readings):
    """Per-reader denominators sum across PRs; a reader with zero total shown findings is skipped."""
    _, gold, strata, _ = study_readings
    # Reader 0 sees findings on e1; reader 1 sees nothing (finding_count=0 on e1).
    r0 = ReadingResult(reading_id="r0", generation_id="g", case_id="e1", rubric="issue_v1",
                      reading_budget=None, reader_index=0, finding_count=2,
                      verdicts=[AskVerdict(ask_id="e1/a0", verdict="reached", finding_index=1),
                                AskVerdict(ask_id="e1/a1", verdict="no"),
                                AskVerdict(ask_id="e1/a2", verdict="no")])
    r1 = ReadingResult(reading_id="r1", generation_id="g", case_id="e1", rubric="issue_v1",
                      reading_budget=None, reader_index=1, finding_count=0,
                      verdicts=[AskVerdict(ask_id=f"e1/a{i}", verdict="no") for i in range(3)])
    report = build_report([r0, r1], gold, strata, {"g": "arm"}, n_boot=10)
    [row] = report.rows
    assert row.ask_precision == pytest.approx(0.5)  # 1/2 from reader 0; reader 1 skipped


def test_report_refuses_missing_gold_or_strata(study_readings):
    readings, gold, strata, arm_of = study_readings
    with pytest.raises(GoldError, match="no reference"):
        build_report(readings, {k: v for k, v in gold.items() if k != "m1"}, strata, arm_of)
    with pytest.raises(GoldError, match="no stratum"):
        build_report(readings, gold, {k: v for k, v in strata.items() if k != "e1"}, arm_of)


# --- Study planning and running ----------------------------------------------------------------


def arm(name, parent=None):
    return SimpleNamespace(name=name, reviewer="bench-test-dummy", config={}, parent_arm=parent,
                           role_models={}, role_scaffolds={})


def make_study(**overrides):
    base = dict(study_id="s", cases="cs", models=["opus"], scaffolds=["cc"], samples=2, cutoff_policy="none",
                scorer=None, arms=[arm("reconcile", "solo"), arm("solo")])
    return SimpleNamespace(**{**base, **overrides})


def fake_identity(*, arm, model, scaffold, case, sample_index, cutoff_at, parent_generation_id):
    return sha256_json([arm.name, model, scaffold, case.case_id, sample_index, cutoff_at, parent_generation_id])[:16]


def test_plan_links_wrappers_to_parent_generations_and_counts_cache():
    cases = [make_pr("c1", 1), make_pr("c2", 2)]
    probe = plan_study(make_study(), cases, generation_id_for=fake_identity, is_cached=lambda g: False)
    solo = {(c.case_id, c.sample_index): c.generation_id for c in probe.cells if c.arm == "solo"}
    cached = set(list(solo.values())[:3])
    plan = plan_study(make_study(), cases, generation_id_for=fake_identity, is_cached=cached.__contains__,
                      cost=CostModel(tokens_per_session=1000, tokens_per_wrapper_session=250,
                                     tokens_per_window=2000, usd_per_session=0.5, usd_per_wrapper_session=0.25))
    assert [c.arm for c in plan.cells] == ["solo"] * 4 + ["reconcile"] * 4
    for cell in plan.cells:
        expected = None if cell.arm == "solo" else solo[(cell.case_id, cell.sample_index)]
        assert cell.parent_generation_id == expected
    assert (plan.total_sessions, plan.cached_sessions, plan.outstanding_sessions) == (8, 3, 5)
    # one outstanding solo session at the full rate, four wrapper rereads at the wrapper rate
    assert (plan.estimated_tokens, plan.estimated_five_hour_windows, plan.estimated_cost_usd) == (2000, 1.0, 1.5)


def test_plan_counts_and_names_cases_without_a_reviewed_workspace():
    cases = [make_pr("c1", 1), make_pr("c2", 2), make_pr("c3", 3)]
    plan = plan_study(make_study(), cases, generation_id_for=fake_identity, is_cached=lambda g: False,
                      workspace_ready=lambda case: case.case_id != "c2")
    assert (plan.workspaces_ready, plan.total_cases, plan.missing_workspaces) == (2, 3, ["c2"])
    unchecked = plan_study(make_study(), cases, generation_id_for=fake_identity, is_cached=lambda g: False)
    assert unchecked.workspaces_ready is None and unchecked.missing_workspaces == []


def test_plan_refuses_cyclic_arms_and_missing_cutoffs():
    with pytest.raises(ValueError, match="cyclic"):
        arm_order([arm("a", "b"), arm("b", "a")])
    cases = [make_pr("c1", 1), make_pr("c2", 2)]
    with pytest.raises(ValueError, match=r"no cutoff for \['c2'\]"):
        plan_study(make_study(cutoff_policy="pr_opening"), cases, generation_id_for=fake_identity,
                   is_cached=lambda g: False, cutoffs={"c1": "2025-06-01T00:00:00Z"})


def test_run_refuses_without_execute_and_runs_parents_first_within_the_bound():
    cases = [make_pr(f"c{n}", n) for n in range(4)]
    plan = plan_study(make_study(samples=1), cases, generation_id_for=fake_identity, is_cached=lambda g: False)
    with pytest.raises(SpendRefused):
        asyncio.run(run_study(plan, lambda cell: None))

    order, active, peak = [], [0], [0]

    async def execute(cell):
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        await asyncio.sleep(0.01)
        active[0] -= 1
        order.append(cell.arm)
        if cell.case_id == "c0" and cell.arm == "solo":
            raise RuntimeError("boom")
        return cell.generation_id

    results = asyncio.run(run_study(plan, execute, max_concurrency=2, mock=True))
    assert order[:4] == ["solo"] * 4 and peak[0] == 2
    assert len(order) == 7  # the wrapper of the failed c0 solo cell never ran
    assert sum(isinstance(r, Exception) for r in results.values()) == 2


def test_a_wrapper_starts_when_its_own_parent_finishes_not_when_its_level_does():
    plan = plan_study(make_study(samples=1), [make_pr("c1", 1), make_pr("c2", 2)],
                      generation_id_for=fake_identity, is_cached=lambda g: False)
    log = []

    async def scenario():
        release = asyncio.Event()

        async def execute(cell):
            log.append(("start", cell.arm, cell.case_id))
            if (cell.arm, cell.case_id) == ("solo", "c2"):
                await release.wait()
            log.append(("end", cell.arm, cell.case_id))
            if (cell.arm, cell.case_id) == ("reconcile", "c1"):
                release.set()  # only now may the slow c2 solo finish
            return cell.generation_id

        return await asyncio.wait_for(run_study(plan, execute, max_concurrency=4, mock=True), timeout=5)

    results = asyncio.run(scenario())
    assert log.index(("end", "reconcile", "c1")) < log.index(("end", "solo", "c2"))
    assert len(results) == 4 and not any(isinstance(r, Exception) for r in results.values())


def test_a_full_bucket_does_not_hold_back_ready_cells_in_another():
    study = make_study(models=["sub", "prov"], samples=1, arms=[arm("solo")])
    plan = plan_study(study, [make_pr(f"c{n}", n) for n in range(3)], generation_id_for=fake_identity,
                      is_cached=lambda g: False)
    assert [c.model for c in plan.cells] == ["sub"] * 3 + ["prov"] * 3  # subscription cells queue first
    route = {"sub": "route:subscription", "prov": "route:provider"}
    active, peak, started = {"sub": 0, "prov": 0}, {"sub": 0, "prov": 0, "all": 0}, []

    async def execute(cell):
        active[cell.model] += 1
        peak[cell.model] = max(peak[cell.model], active[cell.model])
        peak["all"] = max(peak["all"], sum(active.values()))
        await asyncio.sleep(0.02)
        active[cell.model] -= 1

    def on_event(event, cell, payload):
        if event == "started":
            started.append(cell.model)

    asyncio.run(run_study(plan, execute, max_concurrency=4, mock=True, on_event=on_event,
                          bucket_limits={"route:subscription": 1, "route:provider": 2},
                          buckets_for=lambda cell: [route[cell.model]]))
    assert started[:3] == ["sub", "prov", "prov"] and len(started) == 6
    assert peak == {"sub": 1, "prov": 2, "all": 3}
    with pytest.raises(ValueError, match="positive"):
        asyncio.run(run_study(plan, execute, mock=True, bucket_limits={"route:provider": 0}))


def test_a_failed_parent_fails_its_wrappers_at_every_depth_without_running_them():
    study = make_study(samples=1, arms=[arm("polish", "reconcile"), arm("reconcile", "solo"), arm("solo")])
    plan = plan_study(study, [make_pr("c1", 1), make_pr("c2", 2)], generation_id_for=fake_identity,
                      is_cached=lambda g: False)
    ran, events = [], []

    async def execute(cell):
        ran.append((cell.arm, cell.case_id))
        if (cell.arm, cell.case_id) == ("solo", "c1"):
            raise RuntimeError("boom")

    results = asyncio.run(run_study(plan, execute, mock=True,
                                    on_event=lambda e, cell, _: events.append((e, cell.arm, cell.case_id))))
    assert sorted(ran) == [("polish", "c2"), ("reconcile", "c2"), ("solo", "c1"), ("solo", "c2")]
    assert {("skipped_parent_failed", "reconcile", "c1"), ("skipped_parent_failed", "polish", "c1"),
            ("failed", "solo", "c1")} <= set(events)
    by_cell = {(c.arm, c.case_id): results[c.generation_id] for c in plan.cells}
    assert "parent generation" in str(by_cell[("reconcile", "c1")]) and by_cell[("polish", "c2")] is None


def test_score_study_skips_cached_packets_streams_new_readings_and_keeps_them_when_one_fails(tmp_path):
    cases = [make_pr("c1", 1), make_pr("c2", 2)]
    plan = plan_study(make_study(samples=1), cases, generation_id_for=fake_identity, is_cached=lambda g: True)
    for cell in plan.cells:  # 6 findings so @5 and uncapped produce distinct slices (no dedup here)
        seal(tmp_path, make_review(cell.case_id, cell.generation_id, 6))
    gold = {"c1": make_gold("c1", 2), "c2": make_gold("c2", 1, 2)}
    calls, streamed, progress = [], [], []

    async def judge(payload):
        calls.append((payload["case_id"], payload["reading_budget"]))
        if fail_on == (payload["case_id"], payload["reading_budget"]):
            raise RuntimeError("judge crashed")
        return await mock_judge(payload)

    def score(existing=None):
        streamed.clear()
        calls.clear()
        return asyncio.run(score_study(
            plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1"], reading_budgets=[5, None],
            judge_identity={"model": "m"}, anchor="solo", existing_readings=existing,
            on_reading=lambda arm_name, reading: streamed.append((arm_name, reading)),
            on_progress=lambda *counts: progress.append(counts)))

    fail_on = None
    first = score()
    assert len(calls) == 4 and len(first) == 8 and sorted(streamed, key=str) == sorted(first, key=str)

    from_c1 = {r.reading_id: (a, r) for a, r in first if r.case_id == "c1"}
    again = score(from_c1)
    assert set(calls) == {("c2", 5), ("c2", None)} and len(calls) == 2 and progress[-1] == (4, 4, 2)
    assert {r.case_id for _, r in streamed} == {"c2"} and len(streamed) == 4
    assert sorted(r.reading_id for _, r in again) == sorted(r.reading_id for _, r in first)

    assert score({r.reading_id: (a, r) for a, r in first}) == first and calls == [] and streamed == []

    fail_on = ("c2", None)
    with pytest.raises(RuntimeError, match=r"1 of 4 packet\(s\) failed.*judge crashed"):
        score()
    assert len(streamed) == 6  # the three packets that succeeded, two arms each, already handed over


def test_score_study_deduplicates_identical_sliced_packets_across_budgets(tmp_path):
    """Budgets whose slice is identical share one judge call, and stamp their own reading_ids."""
    cases = [make_pr("c1", 1)]
    plan = plan_study(make_study(samples=1), cases, generation_id_for=fake_identity, is_cached=lambda g: True)
    for cell in plan.cells:  # 3 findings per review: slices at @5, @10 and uncapped are identical
        seal(tmp_path, make_review(cell.case_id, cell.generation_id, 3))
    gold = {"c1": make_gold("c1", 2)}
    calls, streamed = [], []

    async def judge(payload):
        calls.append((payload["case_id"], payload["rubric"], payload["reading_budget"]))
        return await mock_judge(payload)

    scored = asyncio.run(score_study(
        plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1"],
        reading_budgets=[5, 10, None], judge_identity={"model": "m"}, anchor="solo",
        on_reading=lambda arm, reading: streamed.append((arm, reading))))

    assert len(calls) == 1  # one judge call covers all three budgets
    ids_by_budget = {budget: {r.reading_id for _, r in scored if r.reading_budget == budget}
                     for budget in (5, 10, None)}
    assert len(ids_by_budget[5]) == len(ids_by_budget[10]) == len(ids_by_budget[None]) == 2  # 2 arms
    assert ids_by_budget[5].isdisjoint(ids_by_budget[10])
    assert ids_by_budget[5].isdisjoint(ids_by_budget[None])
    # Verdicts are shared across budgets, only reading_id and reading_budget differ
    by_budget = {b: sorted((r.generation_id, [v.model_dump() for v in r.verdicts], r.finding_count)
                           for _, r in scored if r.reading_budget == b) for b in (5, 10, None)}
    assert by_budget[5] == by_budget[10] == by_budget[None]
    assert len(streamed) == 6  # 2 arms × 3 budgets, all new readings streamed


def test_score_study_shares_a_judge_call_across_budgets_but_still_calls_the_judge_per_rubric(tmp_path):
    """Different rubrics never share a judge call; only budgets with identical slices do."""
    cases = [make_pr("c1", 1)]
    plan = plan_study(make_study(samples=1), cases, generation_id_for=fake_identity, is_cached=lambda g: True)
    for cell in plan.cells:
        seal(tmp_path, make_review(cell.case_id, cell.generation_id, 2))
    gold = {"c1": make_gold("c1", 1)}
    calls = []

    async def judge(payload):
        calls.append((payload["rubric"], payload["reading_budget"]))
        return await mock_judge(payload)

    asyncio.run(score_study(
        plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1", "resolution_v1"],
        reading_budgets=[5, None], judge_identity={"model": "m"}, anchor="solo"))

    rubrics_called = {c[0] for c in calls}
    assert rubrics_called == {"issue_v1", "resolution_v1"}  # one call per rubric, budgets deduped
    assert len(calls) == 2


def test_score_study_resume_dedup_reuses_cached_identical_slice_across_budgets(tmp_path):
    """If `@5` readings are in `existing_readings` and `uncapped` is missing but produces an
    identical slice (review has ≤ 5 findings), the missing budget reuses the cached verdicts
    without calling the judge again."""
    cases = [make_pr("c1", 1)]
    plan = plan_study(make_study(samples=1), cases, generation_id_for=fake_identity, is_cached=lambda g: True)
    for cell in plan.cells:  # 3 findings per review: @5 and uncapped share one signature
        seal(tmp_path, make_review(cell.case_id, cell.generation_id, 3))
    gold = {"c1": make_gold("c1", 2)}

    calls = []

    async def judge(payload):
        calls.append((payload["case_id"], payload["reading_budget"]))
        return await mock_judge(payload)

    # Prime the readings at @5 only.
    at_5 = asyncio.run(score_study(
        plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1"],
        reading_budgets=[5], judge_identity={"model": "m"}, anchor="solo"))
    assert len(calls) == 1
    existing = {r.reading_id: (a, r) for a, r in at_5}

    # Now score @5 AND uncapped. Only @5 is in existing; uncapped would produce identical slices.
    calls.clear()
    scored = asyncio.run(score_study(
        plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1"],
        reading_budgets=[5, None], judge_identity={"model": "m"}, anchor="solo",
        existing_readings=existing))
    assert calls == []  # 0 judge calls: resume dedup served uncapped from the cached @5 verdicts
    # Each budget emitted one reading per arm; verdicts and finding_count match across budgets.
    by_budget = {b: sorted((r.generation_id, [v.model_dump() for v in r.verdicts], r.finding_count)
                           for _, r in scored if r.reading_budget == b) for b in (5, None)}
    assert by_budget[5] == by_budget[None]
    # Uncapped readings have their own reading_ids, distinct from the @5 ones.
    ids_by_budget = {b: {r.reading_id for _, r in scored if r.reading_budget == b} for b in (5, None)}
    assert ids_by_budget[5].isdisjoint(ids_by_budget[None])


def test_score_study_never_dedups_across_two_models_with_equal_finding_counts(tmp_path):
    """Two models reviewing the same PR with the same finding count must NOT share a judge call:
    their packets contain different reviews (different `generation_id`), so each gets its own
    judge call and each `ReadingResult` keeps its own generation and its own verdicts."""
    cases = [make_pr("c1", 1)]
    study = make_study(samples=1, models=["model_a", "model_b"], arms=[arm("solo")])
    plan = plan_study(study, cases, generation_id_for=fake_identity, is_cached=lambda g: True)
    assert {c.model for c in plan.cells} == {"model_a", "model_b"}
    gen_by_model = {c.model: c.generation_id for c in plan.cells}
    assert gen_by_model["model_a"] != gen_by_model["model_b"]

    # Equal finding counts (3 each) but different finding bytes: pre-dedup bug collapsed these
    # onto one judge call and handed Model A's verdicts back under Model B's reading_id.
    for cell in plan.cells:
        seal(tmp_path, make_review(cell.case_id, cell.generation_id, 3, tag=cell.model))
    gold = {"c1": make_gold("c1", 2)}
    calls = []

    async def judge(payload):
        calls.append(payload)
        return await mock_judge(payload)

    scored = asyncio.run(score_study(
        plan, cases, gold, archive_root=tmp_path, runner=judge, rubrics=["issue_v1"],
        reading_budgets=[None], judge_identity={"model": "m"}, single_review=True))

    assert len(calls) == 2  # one per model
    by_arm_reading = sorted((arm_name, r.generation_id) for arm_name, r in scored)
    assert by_arm_reading == [("solo", gen_by_model["model_a"]), ("solo", gen_by_model["model_b"])]
    # Reading ids are distinct per model (reading_id depends on generation_id).
    assert len({r.reading_id for _, r in scored}) == 2
    # The judge saw different finding bytes for each model (the tag is woven into claim text).
    seen_claims = {payload["reviews"][0]["findings"][0]["claim"] for payload in calls}
    assert len(seen_claims) == 2


# --- CLI ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [
    ["study", "run", "s"],
    ["study", "score", "s", "--out", "r.jsonl"],
    ["study", "run", "s", "--mock", "--execute"],
    ["pr", "--case-file", "x", "--model", "m", "--scaffold", "s"],
])
def test_cli_refuses_spending_commands_without_execute_or_mock(argv, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2
    assert "--execute" in capsys.readouterr().err


def test_cli_pr_dry_run_on_a_local_repository(tmp_path, capsys):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / "A.lean").write_text("theorem a : True := trivial\n")
    git("add", "A.lean")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "head")
    code = main(["pr", "--repo", str(tmp_path), "--base", "HEAD~1", "--head", "HEAD", "--configs-root", str(CONFIGS),
                 "--reviewer", "bench-test-dummy", "--model", "opus_5_5", "--scaffold", "claude_code_sub", "--dry-run"])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["case_id"].startswith("local@") and summary["changed_files"] == 1
    assert len(summary["generation_id"]) == 64 and summary["sealed"] is False


def test_cli_pr_hands_the_resolved_inputs_to_the_review_hook(tmp_path, capsys):
    path = tmp_path / "case.jsonl"
    path.write_text(make_pr().model_dump_json() + "\n")
    seen = {}

    async def review(pr, inputs, **kwargs):
        seen.update(kwargs, inputs=inputs)
        return Review(case_id=pr.case_id, generation_id=inputs.generation_id)

    hooks = RuntimeHooks(review=review, judge=None)
    argv = ["pr", "--case-file", str(path), "--reviewer", "bench-test-dummy", "--model", "opus_5_5",
            "--scaffold", "claude_code_sub", "--configs-root", str(CONFIGS), "--archive-root", str(tmp_path / "runs")]
    assert main([*argv, "--mock", "--json"], hooks=hooks) == 0
    assert seen["mock"] is True and seen["inputs"].reviewer == "bench-test-dummy"
    assert json.loads(capsys.readouterr().out)["generation_id"] == seen["inputs"].generation_id
    assert main([*argv, "--model", "no_such_model", "--execute"], hooks=hooks) == 2  # refused before any spend
    assert "no models config" in capsys.readouterr().err


CONFIGS = Path(__file__).resolve().parents[2] / "configs"


@pytest.fixture
def fake_config(tmp_path):
    """Real flat configs: one study, two arms of the dummy reviewer, two cases (one quiet), gold and strata."""
    cases = [make_pr("c1", 1), make_pr("c2", 2)]
    (tmp_path / "cases.jsonl").write_text("".join(c.model_dump_json() + "\n" for c in cases))
    (tmp_path / "gold.jsonl").write_text(make_gold("c1", 2).model_dump_json() + "\n"
                                         + make_gold("c2", 0, 2).model_dump_json() + "\n")
    (tmp_path / "strata.jsonl").write_text("".join(
        StratumMeta(case_id=c.case_id, pr_number=c.pr_number, stratum="main").model_dump_json() + "\n"
        for c in cases))
    configs = {
        "models/m.yaml": {"name": "m", "model_name": "m"},
        "scaffolds/s.yaml": {"name": "s", "scaffold_type": "ape_agent"},
        "cases/cs.yaml": {"name": "cs", "cases_jsonl": str(tmp_path / "cases.jsonl"),
                          "gold_path": str(tmp_path / "gold.jsonl"), "strata_path": str(tmp_path / "strata.jsonl")},
        "studies/s.yaml": {"study_id": "s", "cases": "cs", "models": ["m"], "scaffolds": ["s"], "cutoff_policy": "none",
                           "scorer": {"matcher_model": "m", "matcher_scaffold": "s", "rubrics": ["issue_v1"],
                                      "reading_budgets": [5, None], "anchor_arm": "solo"},
                           "arms": [{"name": "reconcile", "reviewer": "bench-test-dummy", "parent_arm": "solo",
                                     "config": {"prompt_file": None}},
                                    {"name": "solo", "reviewer": "bench-test-dummy"}]},
    }
    for name, data in configs.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(json.dumps(data))  # JSON is YAML
    return tmp_path


def test_cli_plan_score_and_report_end_to_end_with_a_mock_judge(fake_config, capsys):
    root = ["--configs-root", str(fake_config), "--archive-root", str(fake_config / "runs"),
            "--studies-root", str(fake_config / "studies")]
    assert main(["study", "plan", "s", "--json", *root]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["outstanding_sessions"] == 4

    out = fake_config / "readings.jsonl"
    assert main(["study", "score", "s", "--out", str(out), "--mock", *root]) == 2
    assert "not sealed" in capsys.readouterr().err  # missing archives block scoring

    for cell in plan["cells"]:
        seal(fake_config / "runs/.mock", make_review(cell["case_id"], cell["generation_id"], 6), mock=True)
    assert main(["study", "plan", "s", "--mock", *root]) == 0
    assert "4 cached, 0 outstanding" in capsys.readouterr().out

    assert main(["study", "score", "s", "--out", str(out), "--mock", *root]) == 0
    assert "wrote 16 readings" in capsys.readouterr().out
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(rows) == 2 * 2 * 2 * 2  # arms × cases × budgets × the default two readers
    assert {r["reading"]["reader_index"] for r in rows} == {0, 1}
    assert len({r["reading"]["reading_id"] for r in rows}) == len(rows)
    assert {r["reading"]["finding_count"] for r in rows} == {5, 6}

    assert main(["study", "report", "s", "--readings", str(out), "--baseline", "solo", "--format", "json",
                 "--n-boot", "50", *root]) == 0
    report = json.loads(capsys.readouterr().out)
    solo_at_5 = next(r for r in report["rows"] if r["arm"] == "solo" and r["budget"] == 5)
    assert (solo_at_5["ask_micro_recall"], solo_at_5["partial_rate"]) == (0.5, 0.5)  # the mock judge's pattern
    assert (solo_at_5["quiet_prs"], solo_at_5["quiet_burden"]) == (1, 5.0)
    assert {p["treatment"] for p in report["paired"]} == {"reconcile"}


@pytest.mark.parametrize("legacy", [False, True], ids=["marked-traceless", "legacy-trace"])
def test_real_plan_run_and_score_refuse_a_misplaced_mock_seal(fake_config, capsys, legacy):
    root = ["--configs-root", str(fake_config), "--archive-root", str(fake_config / "runs"),
            "--studies-root", str(fake_config / "studies")]
    assert main(["study", "plan", "s", "--json", *root]) == 0
    cell = json.loads(capsys.readouterr().out)["cells"][0]
    review = Review(case_id=cell["case_id"], generation_id=cell["generation_id"],
                    trace=[StepTrace(step="review", model="mock")] if legacy else [])
    path = seal(fake_config / "runs", review, mock=not legacy)
    before = {p.name: p.read_bytes() for p in path.iterdir()}
    assert main(["study", "status", "s", "--json", *root]) == 0
    assert json.loads(capsys.readouterr().out)["cached_sessions"] == 0
    hooks = RuntimeHooks(review=pytest.fail, judge=pytest.fail)
    for command in ("run", "score"):
        assert main(["study", command, "s", "--execute", *root], hooks=hooks) == 1
        error = capsys.readouterr().err
        assert "refusing mock review in execute mode" in error and str(path) in error
    assert before == {p.name: p.read_bytes() for p in path.iterdir()}


def test_cli_plan_reports_workspaces_and_run_refuses_execute_without_one(fake_config, capsys):
    from ape_review.workspaces import compute_workspace_key

    workspaces = fake_config / "workspaces"
    built = workspaces / compute_workspace_key(make_pr("c1", 1).base_sha, make_pr("c1", 1).diff)
    built.mkdir(parents=True)
    (built / "lakefile.lean").write_text("")
    root = ["--configs-root", str(fake_config), "--archive-root", str(fake_config / "runs"),
            "--workspaces-root", str(workspaces), "--studies-root", str(fake_config / "studies")]
    calls = []

    async def review(pr, inputs, **kwargs):
        calls.append(kwargs)
        return Review(case_id=pr.case_id, generation_id=inputs.generation_id)

    hooks = RuntimeHooks(review=review, judge=None)
    assert main(["study", "plan", "s", *root], hooks=hooks) == 0
    out = capsys.readouterr().out
    assert "workspaces: 1/2 ready; missing #2" in out and "--execute would be refused" in out
    assert main(["study", "run", "s", "--execute", *root], hooks=hooks) == 2
    assert "no reviewed workspace for #2" in capsys.readouterr().err and calls == []
    assert main(["study", "run", "s", "--mock", *root], hooks=hooks) == 0  # a mock run needs no workspace
    assert len(calls) == 4 and all(c["workspaces_root"] == workspaces for c in calls)



def test_cli_run_sizes_its_pool_from_the_study_and_the_flag_overrides_the_global_cap(fake_config, capsys,
                                                                                     monkeypatch):
    import ape_review.bench.study as study_module

    study_path = fake_config / "studies/s.yaml"
    study_path.write_text(json.dumps({**json.loads(study_path.read_text()), "execution": {
        "max_concurrency": 5, "per_model_concurrency": {"m": 2}, "per_route_concurrency": {"provider": 3}}}))
    seen = []

    async def fake_run_study(plan, execute_cell, **kwargs):
        seen.append(kwargs)
        return {}

    monkeypatch.setattr(study_module, "run_study", fake_run_study)
    root = ["--configs-root", str(fake_config), "--archive-root", str(fake_config / "runs"),
            "--studies-root", str(fake_config / "studies")]
    assert main(["study", "plan", "s", *root]) == 0
    assert "pool: max=5, routes=provider:3, models=m:2, judge=8" in capsys.readouterr().out
    assert main(["study", "run", "s", "--mock", *root]) == 0
    assert main(["study", "run", "s", "--mock", "--max-concurrency", "1", *root]) == 0
    assert [kw["max_concurrency"] for kw in seen] == [5, 1]
    assert seen[0]["bucket_limits"] == {"route:provider": 3, "model:m": 2}
    assert seen[0]["buckets_for"](SimpleNamespace(model="m")) == ["route:provider", "model:m"]


def test_cli_score_resumes_after_a_failed_packet_and_report_defaults_to_the_study(fake_config, capsys):
    root = ["--configs-root", str(fake_config), "--archive-root", str(fake_config / "runs"),
            "--studies-root", str(fake_config / "studies")]
    assert main(["study", "plan", "s", "--json", *root]) == 0
    for cell in json.loads(capsys.readouterr().out)["cells"]:
        seal(fake_config / "runs/.mock", make_review(cell["case_id"], cell["generation_id"], 6), mock=True)
    study_dir = fake_config / "studies/.mock/s"
    assert main(["study", "report", "s", *root]) == 2
    assert "no readings at" in capsys.readouterr().err

    calls, judge_dirs = [], []

    def flaky_judge(scorer, *, judge_dir, **kwargs):
        judge_dirs.append(judge_dir)

        async def judge(payload):
            calls.append(payload["reading_budget"])
            if payload["reading_budget"] is None and len(judge_dirs) == 1:
                raise RuntimeError("judge session died")
            return await mock_judge(payload)
        return judge

    hooks = RuntimeHooks(review=None, judge=flaky_judge)
    assert main(["study", "score", "s", "--mock", *root], hooks=hooks) == 1
    err = capsys.readouterr().err
    # 2 cases × 2 budgets × 2 readers; c1's uncapped packets failed, the rest (two arms each) are on disk
    assert "2 of 8 packet(s) failed" in err and "wrote 12 readings" in err
    assert len((study_dir / "readings.jsonl").read_text().splitlines()) == 12
    assert json.loads((study_dir / "status.json").read_text())["readings_count"] == 12

    calls.clear()
    assert main(["study", "score", "s", "--mock", *root], hooks=hooks) == 0
    assert calls == [None, None] and "wrote 4 readings" in capsys.readouterr().out  # only the failed packets
    assert judge_dirs == [study_dir / "judge"] * 2 and (study_dir / "judge").is_dir()

    assert main(["study", "report", "s", "--mock", "--format", "json", "--n-boot", "20", *root]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {p["treatment"] for p in report["paired"]} == {"reconcile"}  # baseline: the scorer's anchor arm
    assert (study_dir / "report.md").is_file() and json.loads((study_dir / "report.json").read_text()) == report

    elsewhere = fake_config / "copy.jsonl"
    elsewhere.write_text((study_dir / "readings.jsonl").read_text() * 2)  # duplicated lines count once
    (study_dir / "report.md").unlink()
    out = fake_config / "r.md"
    assert main(["study", "report", "s", "--readings", str(elsewhere), "--out", str(out), "--n-boot", "20",
                 *root]) == 0
    assert capsys.readouterr().out == "" and out.read_text().startswith("|")
    assert not (study_dir / "report.md").exists()  # another readings file never overwrites the study's report


def test_grouped_report_keeps_models_separate_and_pairs_within_each_model():
    gold = {"c1": make_gold("c1", 2)}
    strata = {"c1": StratumMeta(case_id="c1", stratum="main", pr_number=1)}

    def reading(gid: str, verdicts: list[str]) -> ReadingResult:
        return ReadingResult(
            reading_id=f"r-{gid}", generation_id=gid, case_id="c1", rubric="issue_v1",
            reading_budget=None, reader_index=0, finding_count=2,
            verdicts=[AskVerdict(ask_id=f"c1/a{i}", verdict=v, finding_index=1 if v != "no" else None)
                      for i, v in enumerate(verdicts)])

    readings = [
        reading("m1-solo", ["reached", "no"]),
        reading("m1-treat", ["reached", "reached"]),
        reading("m2-solo", ["no", "no"]),
        reading("m2-treat", ["no", "no"]),
    ]
    arm_of = {"m1-solo": "solo", "m1-treat": "treat", "m2-solo": "solo", "m2-treat": "treat"}
    group_of = {"m1-solo": "opus", "m1-treat": "opus", "m2-solo": "sol", "m2-treat": "sol"}
    report = build_report(readings, gold, strata, arm_of, group_of=group_of, baseline="solo", n_boot=50, seed=0)

    by_key = {(r.group, r.arm): r.ask_micro_recall for r in report.rows}
    assert by_key == {("opus", "solo"): 0.5, ("opus", "treat"): 1.0, ("sol", "solo"): 0.0, ("sol", "treat"): 0.0}
    paired_by_group = {p.group: p.delta_micro for p in report.paired}
    assert paired_by_group == {"opus": 0.5, "sol": 0.0}
    md = report.to_markdown()
    assert "## opus" in md and "## sol" in md and md.index("## opus") < md.index("## sol")

