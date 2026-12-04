"""The fixed-selection conventions reviewer, the oracle selection export, and the selection-only
evaluator (`ape_review.bench.selection`, `ape-review study selection`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
# Shared helpers of the conventions tests (pytest puts this directory on the path).
import test_export
from test_runtime_and_reviewers import PR_CUTOFF, Script, make_pr, mock_runtime, run, write_catalogue

from ape_review import runtime
from ape_review.config import load_study, run_inputs
from ape_review.reviewers.conventions import (
    ConventionReviewer,
    ConventionsConfig,
    FixedConventionReviewer,
    FixedConventionsConfig,
)
from ape_review.runtime import render_prompt
from ape_review.schema import PRInput, TextProvenance, sha256_json

ROOT = Path(__file__).resolve().parents[2]
# The export tests' fixtures: a release and a corpus to export a set from.
sources, corpus, two_releases = test_export.sources, test_export.corpus, test_export.two_releases


def write_selections(tmp_path: Path, data, name: str = "selections.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def fixed(tmp_path: Path, selections, **config) -> FixedConventionReviewer:
    return FixedConventionReviewer(FixedConventionsConfig(
        catalogue_path=write_catalogue(tmp_path), selections_path=write_selections(tmp_path, selections), **config))


# --- conventions_fixed ----------------------------------------------------------------------------


def test_fixed_delivers_the_files_conventions_in_its_order_with_the_raw_prompt(tmp_path):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    review = run(fixed(tmp_path, {"prs": {"42814": ["C0007", "C0002", "C0011"]}}).review(make_pr(), ctx))

    assert [step for step, _ in script.calls] == ["review"]  # no select, no filter
    select, deliver = review.intermediate
    assert select["step"] == "select" and select["source"] == "fixed"
    assert [(s["rank"], s["id"]) for s in select["selected"]] == [(1, "C0007"), (2, "C0002"), (3, "C0011")]
    assert deliver == {"step": "deliver", "mode": "raw_sentences", "delivered": ["C0007", "C0002", "C0011"]}

    # The same three rules selected by `conventions_raw` give the very same review prompt.
    raw_script = Script(select={"selected": [{"id": i, "why": "w"} for i in ("C0007", "C0002", "C0011")]},
                        review={"findings": []})
    (tmp_path / "raw").mkdir()
    raw_ctx = mock_runtime(tmp_path / "raw", raw_script, cutoff_at=PR_CUTOFF)
    run(ConventionReviewer(ConventionsConfig(catalogue_path=write_catalogue(tmp_path),
                                             delivery_mode="raw_sentences")).review(make_pr(), raw_ctx))
    assert ctx.rendered_prompts["review"] == raw_ctx.rendered_prompts["review"]


def test_fixed_reads_a_case_id_keyed_file_and_grants_the_tools_it_enables(tmp_path):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    reviewer = fixed(tmp_path, {make_pr().case_id: ["C0003"], "1": ["C0001"]}, enable_history=True)
    review = run(reviewer.review(make_pr(), ctx))
    assert review.intermediate[-1]["delivered"] == ["C0003"]
    assert review.trace[0].tools[-1] == "history_search"


def test_fixed_refuses_a_pr_the_file_does_not_name(tmp_path):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    with pytest.raises(ValueError, match="names no selection for"):
        run(fixed(tmp_path, {"prs": {"99999": ["C0001"]}}).review(make_pr(), ctx))
    assert script.calls == []


def test_an_explicit_empty_selection_leaves_the_solo_prompt_untouched(tmp_path):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    review = run(fixed(tmp_path, {"prs": {"42814": []}}).review(make_pr(), ctx))
    assert review.intermediate[-1]["delivered"] == []
    assert ctx.rendered_prompts["review"] == render_prompt("prompts/solo.md", runtime.pr_prompt_values(make_pr()))


def test_fixed_refuses_a_convention_the_gated_catalogue_does_not_hold(tmp_path):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    with pytest.raises(ValueError, match=r"selects \['C0099'\], not in the catalogue"):
        run(fixed(tmp_path, {"prs": {"42814": ["C0001", "C0099"]}}).review(make_pr(), ctx))
    assert script.calls == []


@pytest.mark.parametrize("cutoff", ["2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"])
def test_fixed_keeps_the_catalogue_cutoff_gate(tmp_path, cutoff):
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    reviewer = FixedConventionReviewer(FixedConventionsConfig(
        catalogue_path=write_catalogue(tmp_path, cutoff=cutoff),
        selections_path=write_selections(tmp_path, {"prs": {"42814": ["C0001"]}})))
    with pytest.raises(ValueError, match="not before"):
        run(reviewer.review(make_pr(), ctx))
    assert script.calls == []


@pytest.mark.parametrize("data, match", [([["C0001"]], "expected"), ({"42814": "C0001"}, "list of convention ids"),
                                         ({"prs": ["C0001"]}, "'prs' must map"),
                                         ({"42814": ["C0001", "C0001"]}, "more than once")])
def test_fixed_refuses_a_malformed_selections_file(tmp_path, data, match):
    ctx = mock_runtime(tmp_path, Script(), cutoff_at=PR_CUTOFF)
    with pytest.raises(ValueError, match=match):
        run(fixed(tmp_path, data).review(make_pr(), ctx))


@pytest.mark.parametrize("extra", [{"ask_links": {"v1": {"pr": "42814", "conventions": ["C0001"]}}},
                                   {"set": "nov10", "deployable": False}])
def test_fixed_refuses_a_selection_key_or_anything_beside_the_selection(tmp_path, extra):
    """A gold-bearing `selection_key.json` (maintainer ask ids, provenance) is never a reviewer input."""
    script = Script(review={"findings": []})
    ctx = mock_runtime(tmp_path, script, cutoff_at=PR_CUTOFF)
    with pytest.raises(ValueError, match="holds only 'prs'.*never at a selection key"):
        run(fixed(tmp_path, {"prs": {"42814": ["C0001"]}, **extra}).review(make_pr(), ctx))
    assert script.calls == []


def test_fixed_reads_its_file_once_and_records_the_digest_of_the_bytes_it_parsed(tmp_path, monkeypatch):
    from ape_review.schema import sha256_bytes

    reviewer = fixed(tmp_path, {"prs": {"42814": ["C0001"]}})
    path = Path(reviewer.config.selections_path)
    versions = [json.dumps({"prs": {"42814": ["C0002"]}}).encode(), json.dumps({"prs": {"42814": ["C0003"]}}).encode()]
    real_read_bytes, reads = Path.read_bytes, []

    def read_bytes(self):  # the file changes between any two reads
        if self == path:
            reads.append(self)
            return versions[len(reads) - 1]
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(AssertionError(self))
                        if self == path else real_read_bytes(self).decode())
    review = run(reviewer.review(make_pr(), mock_runtime(tmp_path, Script(review={"findings": []}),
                                                         cutoff_at=PR_CUTOFF)))
    select = review.intermediate[0]
    assert len(reads) == 1
    assert [s["id"] for s in select["selected"]] == ["C0002"]
    assert select["selections_digest"] == sha256_bytes(versions[0])


def test_fixed_and_the_selector_share_one_cutoff_contract(tmp_path):
    """Both gate the catalogue on the run's `cutoff_at` and nothing else: `PRInput` has no opening
    time to fall back on, so without a cutoff the PR is read as live and the whole catalogue (here
    cut after the PR) is visible to both; with one, both refuse it."""
    assert "created_at" not in PRInput.model_fields
    late = write_catalogue(tmp_path, cutoff="2026-03-01T00:00:00Z")
    selections = write_selections(tmp_path, {"prs": {"42814": ["C0001"]}})
    reviewers = [FixedConventionReviewer(FixedConventionsConfig(catalogue_path=late, selections_path=selections)),
                 ConventionReviewer(ConventionsConfig(catalogue_path=late, delivery_mode="raw_sentences"))]
    answers = {"select": {"selected": [{"id": "C0001", "why": "w"}]}}
    for reviewer in reviewers:
        live = run(reviewer.selection(make_pr(), mock_runtime(tmp_path, Script(**answers))))
        assert live.intermediate[-1]["delivered"] == ["C0001"]
        with pytest.raises(ValueError, match="not before"):
            run(reviewer.selection(make_pr(), mock_runtime(tmp_path, Script(**answers), cutoff_at=PR_CUTOFF)))


def test_the_selections_file_enters_the_generation_identity(tmp_path):
    catalogue = write_catalogue(tmp_path)

    def gid(selections) -> str:
        path = write_selections(tmp_path, selections)
        return run_inputs(reviewer="conventions_fixed", model="opus_5_5", scaffold="claude_code_sub", case=make_pr(),
                          reviewer_config={"catalogue_path": str(catalogue), "selections_path": str(path)},
                          configs_root=ROOT / "configs").generation_id

    assert gid({"prs": {"42814": ["C0001"]}}) != gid({"prs": {"42814": ["C0002"]}})


def test_the_conventions_config_keeps_the_fields_the_sealed_runs_were_identified_by():
    """A field added to `ConventionsConfig` enters every conventions arm's `reviewer_id` (identities
    hash the effective config) and would orphan every sealed conventions run."""
    assert list(ConventionsConfig().model_dump()) == [
        "solo_prompt_file", "select_prompt_file", "filter_prompt_file", "deliver_prompt_file", "catalogue_path",
        "delivery_mode", "max_conventions", "drop_followed", "drop_unresolved", "enable_history", "enable_zulip",
        "enable_compare_client"]


# From the sealed cells for PR 28649 in the two Nov10 studies.
SEALED_ARMS = {
    ("conventions_raw", "opus_5_5"): (
        "9178216f357b8b5368bce50004e99986bb164b399d5e44042bae27b9e97a7ee5",
        "fe180a6d992354c5b99726edc04c0652581e60e04fb6d07c54dea25d6e0ecee8"),
    ("conventions_raw", "elm_gpt_6_2_sol"): (
        "037e792ec75698e902c362966f0a5ee17d1c5d8480b6cd903d09a2b499f7f936",
        "042510c9f9214d62f18359298a0145481d3e063b612a96feb2560a207a5a20e5"),
    ("conventions_ranked", "opus_5_5"): (
        "ae00f870656f9ba9aa438399225715aa0f246702a67eeab9e6d8f6bd481fe43e",
        "3d82c7f008f33cfb032f980e2291df6966267345b070a7b1035e6c539cda024b"),
    ("conventions_oracle", "opus_5_5"): (
        "ff24f662a3a5cf9be97b9d462ac72888fc80f17c4cb95068935629dce86ab2e1",
        "85eca66f799e9bbe7ac99727604aba1949222355afe4917a139daf8182cdf1db"),
}


@pytest.mark.parametrize(("arm", "model"), sorted(SEALED_ARMS))
def test_the_sealed_conventions_arms_keep_their_pinned_identities(arm, model, monkeypatch):
    # Replay with the corpus digests from inputs.json even on a checkout without the exported files.
    digests = {
        "catalogue.json": "2033f640139a806a3f12bbc7c3ce09bd5ab8480997acac2934e32124e4d66068",
        "oracle_selections.json": "f41e72b3a099a0c1e9844753970b33af2b990f39a23c2cdadcf4e55cf83e0e67",
    }
    monkeypatch.setattr("ape_review.config.file_digest", lambda path: digests[Path(path).name])
    study = load_study("nov10_two_model_repl" if arm == "conventions_ranked" else "nov10_four_arm_oracle",
                       ROOT / "configs")
    spec = next(a for a in study.arms if a.name == arm)
    case = make_pr().model_copy(update={
        "case_id": "mathlib4#28649@d44c2a8887c5",
        "patch_sha256": "16c44a922fe63f5894d6068f3f1e674548c77bdb9694d30935e306284243661a",
        "title": TextProvenance(status="withheld"), "description": TextProvenance(status="absent")})
    inputs = run_inputs(reviewer=spec.reviewer, reviewer_config=spec.config, case=case,
                        model=model, scaffold="claude_code_sub", configs_root=ROOT / "configs",
                        cutoff_at="2025-08-19T16:42:55Z")
    assert (inputs.reviewer_id, inputs.generation_id) == SEALED_ARMS[arm, model]


NOV10_CASES = ROOT / "data/ape_review_sets/nov10/cases.jsonl"
RUNS = ROOT / ".ape/ape_review/runs"


@pytest.mark.skipif(not (NOV10_CASES.is_file() and RUNS.is_dir()),
                    reason="needs the exported nov10 set and the shared run archive")
@pytest.mark.parametrize(("study", "matrix_digest"), [
    ("nov10_two_model_repl", "c28e624d69cc1baa544cd7f051e2bd8cbc9e5857f4f70f02c92dfd55d48d3172"),
    ("nov10_four_arm_oracle", "276036ac58a9313c497cbafee176aa307c0b9d2fc92b3bb35d5f0faed16e96c6"),
])
def test_sealed_nov10_matrices_are_still_fully_cached(study, matrix_digest, tmp_path, monkeypatch, capsys):
    from ape_review.cli import main

    monkeypatch.chdir(ROOT)
    assert main(["study", "plan", study, "--json", "--studies-root", str(tmp_path)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (plan["total_sessions"], plan["cached_sessions"]) == (80, 80)
    fields = ("arm", "model", "scaffold", "case_id", "sample_index", "generation_id")
    assert sha256_json(sorted([c[key] for key in fields] for c in plan["cells"])) == matrix_digest


# --- the oracle selection export ------------------------------------------------------------------


@pytest.fixture
def key_sources(tmp_path):
    from ape_review.bench.export import CorpusSources, ExportSources, SelectionKeySources

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "excerpts.jsonl").write_text(json.dumps(
        {"body": "Squeeze this simp.", "comment_id": 101, "commenter": "m", "created_at": "2025-06-01T00:00:00Z",
         "updated_at": "2025-06-01T00:00:00Z", "diff_hunk": "", "path": "Mathlib/A.lean", "pr_number": 11}) + "\n")
    (corpus / "catalogue.json").write_text(json.dumps([{"id": f"C000{i}", "principle": f"Rule {i}.",
                                                        "source_ids": [101]} for i in (1, 2, 3)]))
    (tmp_path / "exact.json").write_text(json.dumps({"prs": {"2": [], "1": ["C0002", "C0001"]}}))
    (tmp_path / "scoring.json").write_text(json.dumps(
        {"v1": {"conventions": ["C0002"], "missed_by_solo": True, "pr": "1"}}))
    return ExportSources(releases={}, pull_requests_dir=tmp_path,
                         corpora={"aug": CorpusSources(excerpts_jsonl=corpus / "excerpts.jsonl",
                                                       catalogue_json=corpus / "catalogue.json")},
                         selection_keys={"pair": SelectionKeySources(selection_json=tmp_path / "exact.json",
                                                                     scoring_key_json=tmp_path / "scoring.json")})


PAIR = {"name": "pair", "pr_numbers": [1, 2], "default_exposure": "pilot_run", "corpus": "aug"}


def test_the_selection_key_export_writes_the_oracle_file_and_a_labelled_key(key_sources, tmp_path):
    from ape_review.bench.export import SetSpec, build_selection_key
    from ape_review.reviewers.conventions import load_fixed_selections

    files = build_selection_key(SetSpec(**PAIR), key_sources)
    assert json.loads(files["oracle_selections.json"]) == {"prs": {"1": ["C0002", "C0001"], "2": []}}
    key = json.loads(files["selection_key.json"])
    assert key["deployable"] is False and "non-deployable" in key["rule"]
    assert key["prs"] == {"1": ["C0002", "C0001"], "2": []}
    assert key["ask_links"] == {"v1": {"pr": "1", "conventions": ["C0002"], "missed_by_solo": True}}
    assert key["counts"] == {"prs": 2, "prs_with_conventions": 1, "pairs": 2, "asks_linked": 1}
    assert build_selection_key(SetSpec(**PAIR), key_sources) == files  # deterministic
    path = tmp_path / "oracle.json"
    path.write_text(files["oracle_selections.json"])
    assert load_fixed_selections(path) == {"1": ["C0002", "C0001"], "2": []}


@pytest.mark.parametrize("exact, scoring, match", [
    ({"prs": {"1": ["C0001"]}}, {}, "the selection names PRs"),
    ({"prs": {"1": ["C0009"], "2": []}}, {}, r"\['C0009'\] are not in the aug catalogue"),
    ({"prs": {"1": [], "2": []}}, {"p": {"conventions": ["C0001"], "pr": "7"}}, "PR 7, not in pair"),
])
def test_the_selection_key_export_refuses_a_key_that_does_not_fit_the_set(key_sources, tmp_path, exact, scoring, match):
    from ape_review.bench.export import ExportError, SetSpec, build_selection_key

    (tmp_path / "exact.json").write_text(json.dumps(exact))
    (tmp_path / "scoring.json").write_text(json.dumps(scoring))
    with pytest.raises(ExportError, match=match):
        build_selection_key(SetSpec(**PAIR), key_sources)


def test_exporting_a_set_writes_its_selection_key_when_the_source_is_present(two_releases, tmp_path):
    from ape_review.bench.export import SelectionKeySources, export_set

    exact, scoring = tmp_path / "span_exact.json", tmp_path / "span_scoring.json"
    with_key = two_releases.model_copy(update={"selection_keys": {
        "span": SelectionKeySources(selection_json=exact, scoring_key_json=scoring)}})
    out = tmp_path / "out/span"
    export_set(test_export.SPAN, with_key, tmp_path / "out")  # no source selection: no key
    assert not (out / "selection_key.json").exists() and (out / "cases.jsonl").is_file()
    exact.write_text(json.dumps({"prs": {"1": ["C0001"], "2": [], "4": ["C0002"]}}))
    scoring.write_text(json.dumps({"v0000": {"pr": "1", "conventions": ["C0001"], "missed_by_solo": True}}))
    manifest = export_set(test_export.SPAN, with_key, tmp_path / "out")
    assert "selection_key.json" not in manifest["files"]  # the pinned set manifest is unchanged
    key = json.loads((out / "selection_key.json").read_text())
    assert sorted(key["sources"]) == ["catalogue", "excerpts", "scoring_key", "selection"]
    assert json.loads((out / "oracle_selections.json").read_text()) == {"prs": {"1": ["C0001"], "2": [], "4": ["C0002"]}}


# --- the selection evaluator ----------------------------------------------------------------------


def trace(case_id, ranked, *, pr=None, verdicts=None, delivered=None, cap=None, drop_followed=True,
          drop_unresolved=False, model="m", scaffold="s", arm="ranked", sample=0):
    from ape_review.bench.selection import SelectionTrace

    intermediate = [{"step": "select", "selected": [{"rank": n, "id": i, "why": "w"} for n, i in enumerate(ranked, 1)],
                     "unknown_ids": []}]
    if verdicts is not None:
        intermediate.append({"step": "filter", "verdicts": [
            {"id": i, "status": verdicts.get(i, "suspected"), "where": "", "why": f"why {i}"} for i in ranked]})
    intermediate.append({"step": "deliver", "mode": "x", "delivered": list(ranked if delivered is None else delivered)})
    return SelectionTrace(arm=arm, model=model, scaffold=scaffold, case_id=case_id, pr_number=pr, sample_index=sample,
                          generation_id=f"g-{case_id}-{scaffold}-{sample}", source="archive",
                          delivery_mode="ranked_cap" if cap else "raw_sentences", cap=cap,
                          drop_followed=drop_followed, drop_unresolved=drop_unresolved, intermediate=intermediate)


def test_the_scorecard_counts_each_stage_false_drops_cap_losses_and_ranking():
    from ape_review.bench.selection import score_selection

    key = {"1": ["A", "B", "C"], "2": ["D"], "3": []}
    traces = [
        # PR 1: A (rank 1) kept; B (rank 3) dropped `followed`; C never selected; Z dropped `followed`;
        # X unresolved and kept; the cap of 2 keeps A and X and cuts Y.
        trace("c1", ["A", "Z", "B", "X", "Y"], pr=1, verdicts={"Z": "followed", "B": "followed", "X": "unresolved"},
              delivered=["A", "X"], cap=2),
        # PR 2: D (rank 6) kept by the filter, cut by the cap.
        trace("c2", ["P", "Q", "R", "S", "T", "D"], pr=2, verdicts={}, delivered=["P", "Q"], cap=2),
        trace("c3", ["P"], pr=3, verdicts={}, delivered=["P"], cap=2),
        trace("c4", ["P"], pr=4, verdicts={}, cap=2),  # the key does not name PR 4
    ]
    card = score_selection("s", traces, key, key_path="k.json")
    (arm,) = card.arms
    assert (arm.key_pairs, arm.after_select, arm.after_filter, arm.delivered) == (4, 3, 2, 1)
    assert (arm.recall_after_select, arm.recall_after_filter, arm.recall_delivered) == (0.75, 0.5, 0.25)
    assert [(loss.id, loss.rank, loss.status, loss.why) for loss in arm.false_drops] == [("B", 3, "followed", "why B")]
    assert (arm.false_drops_followed, arm.false_drops_unresolved) == (1, 0)
    assert [(loss.pr_number, loss.id, loss.rank) for loss in arm.cap_losses] == [(2, "D", 6)]
    assert (arm.verdicts, arm.followed, arm.unresolved, arm.unresolved_rate) == (12, 2, 1, round(1 / 12, 4))
    # Filter drops (Z, B) are of everything selected; total drops add the cap (Y; R, S, T, D).
    assert (arm.selected, arm.filter_dropped, arm.filter_drop_rate) == (12, 2, round(2 / 12, 4))
    assert (arm.cap_dropped, arm.total_dropped, arm.total_drop_rate) == (5, 7, round(7 / 12, 4))
    assert arm.recall_at == {"5": 0.5, "8": 0.75}  # A (1), B (3); D (6) only within 8
    assert arm.mrr == round((1 / 1 + 1 / 6) / 2, 4)  # traces with a non-empty key only
    assert arm.delivered_per_pr == round(5 / 3, 2)
    assert card.not_in_key == ["m/s/ranked/c4#0"]
    pr1 = arm.per_pr[0]
    assert (pr1.missed_at_select, [x.id for x in pr1.dropped_by_filter], pr1.dropped_by_cap) == (["C"], ["B"], [])
    assert (pr1.after_filter, pr1.scaffold, pr1.sample_index) == (["A", "X", "Y"], "s", 0)
    markdown = card.to_markdown()
    assert ("| m | ranked | archive | 3 | 3/4 (75.0%) | 2/4 (50.0%) | 1/4 (25.0%) | 1 | 1 (1+0) | 1/12 (8.3%) "
            "| 2/12 (16.7%) | 7/12 (58.3%) | 1/5 |") in markdown
    assert "#1 B (rank 3, followed)" in markdown and "#2 D (rank 6)" in markdown


def test_false_drops_name_the_verdict_and_followed_is_counted_even_when_the_arm_keeps_it():
    from ape_review.bench.selection import score_selection

    key = {"c1": ["A", "B"]}
    card = score_selection("s", [
        # Keeps `followed` (A survives, still counted as marked followed), drops `unresolved` (B).
        trace("c1", ["A", "B"], verdicts={"A": "followed", "B": "unresolved"}, delivered=["A"], cap=8,
              drop_followed=False, drop_unresolved=True),
        trace("c1", ["B", "C", "A"], arm="raw")], key)
    ranked, raw = card.arms
    assert [(x.id, x.status) for x in ranked.false_drops] == [("B", "unresolved")]
    assert (ranked.false_drops_followed, ranked.false_drops_unresolved) == (0, 1)
    assert [x.id for x in ranked.key_marked_followed] == ["A"] and ranked.followed == 1
    assert "Marked followed but kept (the arm keeps `followed`): c1 A (rank 1)" in card.to_markdown()
    assert (raw.arm, raw.has_filter, raw.after_filter, raw.unresolved_rate, raw.filter_drop_rate) == ("raw", False, 2, None, None)
    assert (raw.total_dropped, raw.total_drop_rate) == (0, 0.0)
    assert raw.mrr == 1.0 and raw.recall_at == {"5": 1.0, "8": 1.0}
    assert "| m | raw | archive | 1 | 2/2 (100.0%) | 2/2 (100.0%) | 2/2 (100.0%) | — | — | — | — | 0/3 (0.0%) |" \
        in card.to_markdown()


def test_scaffolds_are_scored_apart_and_samples_never_collapse_into_one_pr():
    from ape_review.bench.selection import score_selection

    key = {"c1": ["A"], "c2": ["B"]}
    card = score_selection("s", [
        trace("c1", ["A"], scaffold="cc"), trace("c1", ["X"], scaffold="cc", sample=1),
        trace("c2", ["B"], scaffold="cc"), trace("c1", ["A"], scaffold="codex")], key)
    cc, codex = card.arms
    assert (cc.scaffold, cc.traces, cc.prs_in_key, cc.key_pairs, cc.after_select) == ("cc", 3, 2, 3, 2)
    assert (codex.scaffold, codex.traces, codex.prs_in_key, codex.key_pairs) == ("codex", 1, 1, 1)
    assert [(pr.case_id, pr.scaffold, pr.sample_index) for pr in cc.per_pr] == [("c1", "cc", 0), ("c1", "cc", 1),
                                                                                ("c2", "cc", 0)]
    markdown = card.to_markdown()
    assert "| model | scaffold | arm |" in markdown and "| m | cc | ranked | archive | 2 (3 traces) | 2/3 (66.7%)" in markdown
    assert "## m × codex × ranked" in markdown and "| PR | sample | key |" in markdown
    assert json.loads(card.to_json())["arms"][1]["scaffold"] == "codex"


def test_the_bench_reads_a_selection_key_the_reviewer_refuses(tmp_path):
    from ape_review.bench.selection import load_selection_key
    from ape_review.reviewers.conventions import load_fixed_selections

    path = write_selections(tmp_path, {"set": "nov10", "deployable": False, "prs": {"1": ["C0002"], "2": []},
                                       "ask_links": {"v1": {"pr": "1", "conventions": ["C0002"]}}})
    assert load_selection_key(path) == {"1": ["C0002"], "2": []}
    with pytest.raises(ValueError, match="holds only 'prs'"):
        load_fixed_selections(path)


def test_archived_traces_load_each_run_once_and_label_a_mock_sealed_review(tmp_path, monkeypatch):
    from ape_review.archive import RunArchive
    from ape_review.bench import selection
    from ape_review.bench.study import StudyPlanCell
    from ape_review.schema import Review, StepTrace

    def sealed(gid: str, model: str) -> None:
        review = Review(case_id="c1", generation_id=gid, trace=[StepTrace(step="review", model=model, scaffold="x")],
                        intermediate=trace("c1", ["A"]).intermediate)
        inputs = run_inputs(reviewer="solo", reviewer_config={}, model="opus_5_5", scaffold="claude_code_sub",
                            case=make_pr(), configs_root=ROOT / "configs").model_copy(
            update={"generation_id": gid, "case_id": "c1"})
        with RunArchive(tmp_path, gid) as archive:
            archive.prepare_inputs(inputs)
            archive.accept_review(review)

    sealed("g-real", "opus"), sealed("g-mock", "mock")
    loads = []
    real = RunArchive.load_verified
    monkeypatch.setattr(RunArchive, "load_verified", staticmethod(lambda d: loads.append(d) or real(d)))
    cells = [StudyPlanCell(arm="a", model="m", scaffold="s", case_id="c1", sample_index=0, generation_id=gid,
                           parent_generation_id=None, already_cached=True, cutoff_at=None)
             for gid in ("g-real", "g-mock", "g-none")]
    traces, unsealed = selection.archived_traces(cells, tmp_path, pr_of={"c1": 1})
    assert [(t.generation_id, t.source) for t in traces] == [("g-real", "archive"), ("g-mock", "mock_archive")]
    assert [c.generation_id for c in unsealed] == ["g-none"] and len(loads) == 3


# --- `ape-review study selection` -----------------------------------------------------------------


@pytest.fixture
def selection_study(tmp_path, monkeypatch):
    """Two PRs, a catalogue, a key, and four arms: solo, conventions raw and ranked, and fixed."""
    from ape_review.reviewers.conventions import ConventionSelection, ConventionVerdicts

    cases = [make_pr(1), make_pr(2)]
    (tmp_path / "cases.jsonl").write_text("".join(c.model_dump_json() + "\n" for c in cases))
    (tmp_path / "corpus").mkdir()
    catalogue = write_catalogue(tmp_path / "corpus", n=6)
    (tmp_path / "key.json").write_text(json.dumps({"prs": {"1": ["C0002", "C0005"], "2": ["C0001"]}}))
    (tmp_path / "fixed.json").write_text(json.dumps({"prs": {"1": ["C0002", "C0005"], "2": ["C0001"]}}))
    conventions = {"catalogue_path": str(catalogue)}
    configs = {
        "models/m.yaml": {"name": "m", "model_name": "m"},
        "scaffolds/s.yaml": {"name": "s", "scaffold_type": "ape_agent"},
        "cases/cs.yaml": {"name": "cs", "cases_jsonl": str(tmp_path / "cases.jsonl"),
                          "selection_key_path": str(tmp_path / "key.json")},
        "studies/sel.yaml": {"study_id": "sel", "cases": "cs", "models": ["m"], "scaffolds": ["s"],
                             "cutoff_policy": "none", "arms": [
                                 {"name": "solo", "reviewer": "solo"},
                                 {"name": "raw", "reviewer": "conventions",
                                  "config": {**conventions, "delivery_mode": "raw_sentences"}},
                                 {"name": "ranked", "reviewer": "conventions",
                                  "config": {**conventions, "delivery_mode": "ranked_cap", "max_conventions": 2}},
                                 {"name": "oracle", "reviewer": "conventions_fixed",
                                  "config": {**conventions, "selections_path": str(tmp_path / "fixed.json")}}]},
    }
    for name, data in configs.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(json.dumps(data))
    calls: list[str] = []
    default = runtime.mock_answer

    def answer(step, prompt, output_type):
        calls.append(step)
        if output_type is ConventionSelection:  # the selector ranks C0005, C0002, C0003, C0004
            return ConventionSelection.model_validate({"selected": [
                {"id": i, "why": "w"} for i in ("C0005", "C0002", "C0003", "C0004")]})
        if output_type is ConventionVerdicts:  # the filter calls C0005 followed
            return ConventionVerdicts.model_validate({"verdicts": [
                {"id": "C0005", "status": "followed", "why": "w"}]})
        return default(step, prompt, output_type)

    monkeypatch.setattr(runtime, "mock_answer", answer)
    root = ["--configs-root", str(tmp_path), "--archive-root", str(tmp_path / "runs"),
            "--studies-root", str(tmp_path / "studies")]
    return tmp_path, root, calls


def test_study_selection_runs_only_selection_in_mock_mode_and_reads_its_traces_back(selection_study, capsys):
    from ape_review.cli import main

    tmp_path, root, calls = selection_study
    assert main(["study", "selection", "sel", "--run", *root]) == 2  # no spend flag
    assert main(["study", "selection", "sel", "--mock", *root]) == 2  # a spend flag without --run
    assert main(["study", "selection", "sel", *root]) == 0  # nothing sealed yet: every cell missing
    assert "Selection cells with no trace: 6" in capsys.readouterr().out

    assert main(["study", "selection", "sel", "--run", "--mock", "--format", "json", *root]) == 0
    card = json.loads(capsys.readouterr().out)
    # raw and ranked share one select step per case; the ranked arm adds a filter per case; no review step.
    assert sorted(calls) == ["filter", "filter", "select", "select"]
    arms = {arm["arm"]: arm for arm in card["arms"]}
    assert set(arms) == {"raw", "ranked", "oracle"}
    assert (arms["raw"]["after_select"], arms["raw"]["delivered"]) == (2, 2)  # C0002, C0005 on PR 1; C0001 missed
    assert (arms["ranked"]["after_filter"], arms["ranked"]["delivered"]) == (1, 1)
    assert [(x["pr_number"], x["id"], x["status"]) for x in arms["ranked"]["false_drops"]] == [(1, "C0005", "followed")]
    assert arms["ranked"]["cap_dropped"] == 2  # C0004 on each PR, after C0002 and C0003
    assert arms["oracle"]["recall_delivered"] == 1.0 and arms["oracle"]["mrr"] == 1.0
    saved = sorted((tmp_path / "studies/sel/selection/mock/traces").glob("*.json"))
    assert len(saved) == 6 and (tmp_path / "studies/sel/selection/mock/scorecard.md").is_file()
    assert not (tmp_path / "runs").exists() or not [p for p in (tmp_path / "runs").iterdir() if p.name != ".cache"]

    assert main(["study", "selection", "sel", "--run", "--mock", "--format", "json", *root]) == 0
    assert json.loads(capsys.readouterr().out)["arms"] == card["arms"] and len(calls) == 4  # read back, not rerun

    # A full mock run of the raw arm reuses the select step the selection run cached.
    assert main(["study", "run", "sel", "--mock", *root]) == 0
    assert calls.count("select") == 2
    capsys.readouterr()
    assert main(["study", "selection", "sel", "--format", "json", *root,
                 "--archive-root", str(tmp_path / "runs/.mock")]) == 0  # inspect the sealed mock reviews
    sealed = {arm["arm"]: arm for arm in json.loads(capsys.readouterr().out)["arms"]}
    assert {name: arm["sources"] for name, arm in sealed.items()} == dict.fromkeys(arms, ["mock_archive"])
    assert {name: arm["delivered"] for name, arm in sealed.items()} == {name: arm["delivered"] for name, arm in arms.items()}


def edit_study(tmp_path: Path, change) -> None:
    path = tmp_path / "studies/sel.yaml"
    study = json.loads(path.read_text())
    change(study)
    path.write_text(json.dumps(study))


def test_a_saved_selection_is_attributed_to_the_cell_that_reads_it_back(selection_study, capsys):
    from ape_review.cli import main

    tmp_path, root, calls = selection_study
    assert main(["study", "selection", "sel", "--run", "--mock", *root]) == 0
    capsys.readouterr()
    # A saved trace that claims another arm, or a sealed review, is still this plan's mock trace.
    saved = next((tmp_path / "studies/sel/selection/mock/traces").glob("*.json"))
    saved.write_text(json.dumps({**json.loads(saved.read_text()), "arm": "bogus", "source": "archive"}))
    edit_study(tmp_path, lambda study: study["arms"][1].update(name="raw_renamed"))  # the same generation ids
    assert main(["study", "selection", "sel", "--run", "--mock", "--format", "json", *root]) == 0
    arms = json.loads(capsys.readouterr().out)["arms"]
    assert [arm["arm"] for arm in arms] == ["raw_renamed", "ranked", "oracle"]
    assert {source for arm in arms for source in arm["sources"]} == {"mock"} and len(calls) == 4  # nothing rerun


def test_a_selection_run_keeps_a_wrapper_arms_parent_generation(selection_study, capsys):
    from ape_review.cli import main

    tmp_path, root, _ = selection_study
    edit_study(tmp_path, lambda study: study["arms"][1].update(parent_arm="solo"))
    assert main(["study", "selection", "sel", "--run", "--mock", "--format", "json", *root]) == 0
    raw = next(arm for arm in json.loads(capsys.readouterr().out)["arms"] if arm["arm"] == "raw")
    assert raw["traces"] == 2 and raw["after_select"] == 2


def test_execute_never_reuses_a_mock_sealed_review_and_keeps_its_traces_apart(selection_study, capsys, monkeypatch):
    import ape_review.cli as cli
    from ape_review.workspaces import compute_workspace_key

    tmp_path, root, _ = selection_study
    assert cli.main(["study", "run", "sel", "--mock", *root]) == 0  # seals every cell as a mock review
    workspaces = tmp_path / "workspaces"
    for pr in (make_pr(1), make_pr(2)):
        built = workspaces / compute_workspace_key(pr.base_sha, pr.diff)
        built.mkdir(parents=True, exist_ok=True)
        (built / "lakefile.lean").write_text("")
    real = cli.case_runtime
    ran = []

    def no_spend(case, inputs, **kwargs):  # --execute's path, answered by the mock
        ran.append(inputs.generation_id)
        return real(case, inputs, **{**kwargs, "mock": True})

    monkeypatch.setattr(cli, "case_runtime", no_spend)
    capsys.readouterr()
    assert cli.main(["study", "selection", "sel", "--run", "--execute", "--format", "json",
                     "--workspaces-root", str(workspaces), *root]) == 0
    arms = json.loads(capsys.readouterr().out)["arms"]
    assert len(ran) == 6 and {source for arm in arms for source in arm["sources"]} == {"run"}
    assert len(list((tmp_path / "studies/sel/selection/run/traces").glob("*.json"))) == 6
    assert not (tmp_path / "studies/sel/selection/mock").exists()

