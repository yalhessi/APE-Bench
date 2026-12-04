"""The set exporter on a synthetic release: gold stays out of the cases, withheld text is emptied,
cutoffs precede the review, and a pinned set is reproduced byte for byte. The corpus exporter:
history rows become gated excerpts and the frozen catalogue is cut at the latest of them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ape_review.bench.export import (
    CorpusSources,
    ExportError,
    ExportSources,
    ReleaseSources,
    SetSpec,
    build_corpus,
    build_set,
    export_corpus,
    export_set,
    file_changes,
)
from ape_review.bench.gold import GOLD_KEYS, load_cases, load_gold_references, load_strata
from ape_review.knowledge import HistoryStore, load_catalogue, parse_timestamp
from ape_review.schema import sha256_bytes

ASK_TEXT = "Please drop the hypothesis `h`; it is unused."
NOT_ASK_TEXT = "Thanks, looks good."
SPLIT_TEXT = "I wonder whether this belongs elsewhere."


def diff_for(name: str) -> str:
    return (f"diff --git a/Mathlib/{name}.lean b/Mathlib/{name}.lean\n--- a/Mathlib/{name}.lean\n"
            f"+++ b/Mathlib/{name}.lean\n@@ -1,3 +1,3 @@\n-- old comment\n--- removed comment\n+theorem x : True := trivial\n"
            f" end\n")


def episode(pr: int, description: dict) -> dict:
    diff = diff_for(f"F{pr}")
    return {"pr_number": pr, "repo": "leanprover-community/mathlib4", "base_sha": f"{pr}b" * 10,
            "reviewed_head_sha": f"{pr}h" * 10, "patch_sha256": sha256_bytes(diff.encode()), "diff": diff,
            "changed_files": [f"Mathlib/F{pr}.lean"], "round_index": 1, "schema_version": "episode1",
            "episode_id": f"e{pr}", "source_projection_sha256": "s",
            "title": {"provenance": "source_current_value_unverified", "text": f"feat: PR {pr}", "omission_reason": None},
            "description": description}


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture
def sources(tmp_path) -> ExportSources:
    release, adjudication, prs = tmp_path / "release", tmp_path / "adj", tmp_path / "pull_requests"
    write_jsonl(release / "input/episodes.jsonl", [
        episode(1, {"provenance": "review_time_verified", "text": "A verified description.", "omission_reason": None}),
        # A withheld description that still carries text in the source must reach the reviewer empty.
        episode(2, {"provenance": "legacy_post_edit_risk_omitted", "text": "EDITED LATER: obsolete, see #9",
                    "omission_reason": "cannot recover"}),
        episode(3, {"provenance": "absent", "text": None, "omission_reason": None}),
    ])
    write_jsonl(release / "derived/evaluation_strata.jsonl", [
        {"pr_number": 1, "stratum": "ai", "ai_evidence": ["description"], "author": "someone", "month": "2025-10"},
        {"pr_number": 2, "stratum": "main:2025-11", "ai_evidence": [], "author": "else", "month": "2025-11"},
        {"pr_number": 3, "stratum": "main:2025-12", "ai_evidence": [], "author": "other", "month": "2025-12"}])
    write_jsonl(release / "gold/episode_boundaries.jsonl", [
        {"pr_number": pr, "reviewed_head_sha": f"{pr}h" * 10, "review_started_at": "2025-10-10T00:00:00Z"}
        for pr in (1, 2, 3)])
    rows = [{"cid": "v0000", "pr": 1, "event_id": "ev0", "kind": "review_comment", "author": "maint", "path": "Mathlib/F1.lean",
             "line": 2, "body": ASK_TEXT},
            {"cid": "v0001", "pr": 1, "event_id": "ev1", "kind": "review", "author": "maint", "path": None, "line": None,
             "body": NOT_ASK_TEXT},
            {"cid": "v0002", "pr": 2, "event_id": "ev2", "kind": "issue_comment", "author": "maint", "path": None,
             "line": None, "body": SPLIT_TEXT}]
    feedback = tmp_path / "feedback.json"
    feedback.write_text(json.dumps({"rows": rows}))
    write_jsonl(adjudication / "events.jsonl", [{"cid": f"c{n:03d}", "event_id": f"ev{n}"} for n in range(3)])
    write_jsonl(adjudication / "reader_A.jsonl", [{"cid": "c000", "is_ask": "ask"}, {"cid": "c001", "is_ask": "not_ask"},
                                                  {"cid": "c002", "is_ask": "ask"}])
    write_jsonl(adjudication / "reader_B.jsonl", [{"cid": "c000", "is_ask": "ask"}, {"cid": "c001", "is_ask": "not_ask"},
                                                  {"cid": "c002", "is_ask": "not_ask"}])
    for pr in (1, 2, 3):
        (prs / "pr" / str(pr)).mkdir(parents=True)
        (prs / "pr" / str(pr) / "pr.json").write_text(json.dumps({"created_at": f"2025-10-0{pr}T12:00:00Z"}))
    return ExportSources(releases={"val": ReleaseSources(release_dir=release, adjudication_dir=adjudication,
                                                         feedback_json=feedback)},
                         pull_requests_dir=prs)


SPEC = SetSpec(name="tiny", pr_numbers=[1, 2, 3], default_exposure="gold_read", exposure={3: "worked_example"})


def test_withheld_and_absent_descriptions_reach_the_reviewer_empty(sources, tmp_path):
    export_set(SPEC, sources, tmp_path / "out")
    cases = {c.pr_number: c for c in load_cases(tmp_path / "out/tiny/cases.jsonl")}
    assert (cases[1].description.status, cases[1].description.text) == ("review_time_verified", "A verified description.")
    assert (cases[2].description.status, cases[2].description.text) == ("withheld", "")
    assert (cases[3].description.status, cases[3].description.text) == ("absent", "")
    assert all(c.title.status == "current_unverified" and c.title.text for c in cases.values())
    assert "EDITED LATER" not in (tmp_path / "out/tiny/cases.jsonl").read_text()


def test_gold_never_enters_the_cases_and_the_manifest_pins_every_file(sources, tmp_path):
    manifest = export_set(SPEC, sources, tmp_path / "out")
    out = tmp_path / "out/tiny"
    text = (out / "cases.jsonl").read_text()
    assert ASK_TEXT not in text and "maint" not in text and "ai_enriched" not in text
    assert all(not GOLD_KEYS & json.loads(line).keys() for line in text.splitlines())
    load_cases(out / "cases.jsonl", expected_sha256=manifest["files"]["cases.jsonl"])
    for name, digest in manifest["files"].items():
        assert sha256_bytes((out / name).read_bytes()) == digest
    gold = {g.pr_number: g for g in load_gold_references(out / "gold.jsonl").values()}
    assert [a.text for a in gold[1].asks] == [ASK_TEXT]  # both readers said ask
    assert gold[2].asks == [] and gold[3].asks == []  # a split label is not an ask
    strata = {s.pr_number: s for s in load_strata(out / "strata.jsonl").values()}
    assert (strata[1].stratum, strata[1].ai_evidence, strata[3].exposure) == ("ai_enriched", True, "worked_example")
    assert manifest["counts"]["asks"] == 1 and manifest["counts"]["no_ask_controls"] == 2


def test_cutoffs_are_pr_openings_strictly_before_the_review(sources, tmp_path):
    export_set(SPEC, sources, tmp_path / "out")
    cutoffs = json.loads((tmp_path / "out/tiny/cutoffs.json").read_text())
    assert sorted(cutoffs.values()) == ["2025-10-01T12:00:00Z", "2025-10-02T12:00:00Z", "2025-10-03T12:00:00Z"]
    assert all(value < "2025-10-10T00:00:00Z" for value in cutoffs.values())
    late = Path(sources.pull_requests_dir) / "pr/2/pr.json"
    late.write_text(json.dumps({"created_at": "2025-10-10T00:00:00Z"}))  # opened as the review started
    with pytest.raises(ExportError, match="not before its review started"):
        build_set(SPEC, sources)


def test_a_pinned_set_is_reproduced_and_never_silently_rewritten(sources, tmp_path):
    first = export_set(SPEC, sources, tmp_path / "out")
    assert export_set(SPEC, sources, tmp_path / "out") == first
    (tmp_path / "out/tiny/cases.jsonl").write_text("{}\n")
    with pytest.raises(ExportError, match="would change"):
        export_set(SPEC, sources, tmp_path / "out")
    assert export_set(SPEC, sources, tmp_path / "out", force=True) == first


def test_a_tampered_diff_or_an_unknown_pr_is_refused(sources, tmp_path):
    with pytest.raises(ExportError, match="not in the release"):
        build_set(SetSpec(name="x", pr_numbers=[1, 99], default_exposure="unseen"), sources)
    path = Path(sources.releases["val"].release_dir) / "input/episodes.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["diff"] += "+tampered\n"
    write_jsonl(path, rows)
    with pytest.raises(ExportError, match="patch_sha256"):
        build_set(SPEC, sources)


def test_file_changes_count_removed_comments_and_detect_new_files():
    [changed] = file_changes(diff_for("A"))
    assert (changed.path, changed.status, changed.additions, changed.deletions) == ("Mathlib/A.lean", "modified", 1, 2)
    added = "diff --git a/B.lean b/B.lean\n--- /dev/null\n+++ b/B.lean\n@@ -0,0 +1,2 @@\n+a\n+b\n"
    deleted = "diff --git a/C.lean b/C.lean\n--- a/C.lean\n+++ /dev/null\n@@ -1 +0,0 @@\n-c\n"
    assert [(c.path, c.status, c.additions, c.deletions) for c in file_changes(added + deleted)] == [
        ("B.lean", "added", 2, 0), ("C.lean", "deleted", 0, 1)]


# --- the knowledge corpus ------------------------------------------------------------------------


def comment(cid: int, pr: int, created: str, updated: str, body: str = "Squeeze this simp.") -> dict:
    return {"body": body, "comment_id": cid, "commenter": "maint", "created_at": created, "updated_at": updated,
            "diff_hunk": "@@ -1 +1 @@\n+  simp", "path": f"Mathlib/P{pr}.lean", "pr_number": pr}


@pytest.fixture
def corpus(tmp_path) -> ExportSources:
    history, catalogue = tmp_path / "corpus/excerpts.jsonl", tmp_path / "corpus/catalogue.json"
    write_jsonl(history, [comment(101, 11, "2025-06-01T00:00:00Z", "2025-06-01T00:00:05Z"),
                          # created earlier but edited last: the edit sets the cut
                          comment(102, 12, "2025-06-02T00:00:00Z", "2025-08-19T09:43:53Z"),
                          comment(103, 13, "2025-08-19T09:43:52Z", "2025-08-19T09:43:52Z")])
    catalogue.write_text(json.dumps([{"id": "C0001", "principle": "Squeeze non-terminal simps.", "source_ids": [101, 103]},
                                     {"id": "C0002", "principle": "Name the motive `motive`.", "source_ids": [102]}]))
    return ExportSources(releases={}, pull_requests_dir=tmp_path,
                         corpora={"aug": CorpusSources(excerpts_jsonl=history, catalogue_json=catalogue)})


def test_a_corpus_cuts_its_catalogue_at_the_latest_excerpt_and_cites_excerpts_by_pr(corpus, tmp_path):
    manifest = export_corpus("aug", corpus, tmp_path / "out")
    out = tmp_path / "out/aug"
    store = HistoryStore.from_jsonl(out / "history.jsonl")
    assert [(e.ref_id, e.pr_number, e.source, e.author) for e in store.excerpts] == [
        ("mathlib4#11:r101", 11, "inline_comment", "maint"), ("mathlib4#12:r102", 12, "inline_comment", "maint"),
        ("mathlib4#13:r103", 13, "inline_comment", "maint")]
    assert store.excerpts[0].text.startswith("Squeeze this simp.\n\nOn the diff:\n````diff\n@@ -1 +1 @@")
    catalogue = load_catalogue(out / "catalogue.json", as_of=parse_timestamp("2025-08-19T16:42:55Z"),
                               exclude_pr=28649, excerpts=store.excerpts)
    assert parse_timestamp(catalogue.cutoff_at) == parse_timestamp("2025-08-19T09:43:53Z")
    assert [(e.id, e.rule, e.kind, e.source_refs) for e in catalogue.entries] == [
        ("C0001", "Squeeze non-terminal simps.", None, ["mathlib4#11:r101", "mathlib4#13:r103"]),
        ("C0002", "Name the motive `motive`.", None, ["mathlib4#12:r102"])]
    assert parse_timestamp(catalogue.entries[0].latest_timestamp) == parse_timestamp("2025-08-19T09:43:52Z")
    assert manifest["counts"] == {"excerpts": 3, "excerpt_prs": 3, "conventions": 2, "cited_excerpts": 3}
    assert manifest["timestamps"]["max_updated_at"] == "2025-08-19T09:43:53Z"
    for name, digest in manifest["files"].items():
        assert sha256_bytes((out / name).read_bytes()) == digest
    # A case opened at the cut (not after it) cannot use the catalogue; one citing its PR neither.
    with pytest.raises(ValueError, match="not before"):
        load_catalogue(out / "catalogue.json", as_of=parse_timestamp("2025-08-19T09:43:53Z"), exclude_pr=None)
    with pytest.raises(ValueError, match="cites the PR under review"):
        load_catalogue(out / "catalogue.json", as_of=parse_timestamp("2025-09-01T00:00:00Z"), exclude_pr=12)
    assert export_corpus("aug", corpus, tmp_path / "out") == manifest  # reproduced byte for byte


def test_a_corpus_refuses_a_convention_citing_a_comment_outside_its_history(corpus):
    path = Path(corpus.corpora["aug"].catalogue_json)
    path.write_text(json.dumps([{"id": "C0001", "principle": "x", "source_ids": [101, 999]}]))
    with pytest.raises(ExportError, match=r"cites comments \[999\] outside the history"):
        build_corpus("aug", corpus.corpora["aug"])


# --- a set across releases, on frozen ask lists, after a corpus -----------------------------------


@pytest.fixture
def two_releases(sources, corpus, tmp_path) -> ExportSources:
    """`val` as above plus `post`: PR 4, scored on a frozen ask list two readers agree with."""

    post = tmp_path / "post"
    write_jsonl(post / "input/episodes.jsonl", [
        episode(4, {"provenance": "review_time_verified", "text": "Post description.", "omission_reason": None})])
    write_jsonl(post / "derived/evaluation_strata.jsonl", [
        {"pr_number": 4, "stratum": "main:2026-07", "ai_evidence": [], "author": "a", "month": "2026-07"}])
    write_jsonl(post / "gold/episode_boundaries.jsonl", [
        {"pr_number": 4, "reviewed_head_sha": "4h" * 10, "review_started_at": "2026-07-20T00:00:00Z"}])
    (post / "feedback.json").write_text(json.dumps({"rows": [
        {"cid": "p0000", "pr": 4, "event_id": "pe0", "kind": "issue_comment", "author": "m", "path": None,
         "line": None, "body": "Why rename?"},
        {"cid": "p0001", "pr": 4, "event_id": "pe1", "kind": "issue_comment", "author": "m", "path": None,
         "line": None, "body": "bors merge"}]}))
    for reader in "AB":
        write_jsonl(post / f"labels.{reader}.jsonl", [{"cid": "p0000", "is_ask": "ask"},
                                                      {"cid": "p0001", "is_ask": "not_ask"}])
    (post / "asks.json").write_text(json.dumps({"asks": {"4": ["p0000"]}}))
    (Path(sources.pull_requests_dir) / "pr/4").mkdir(parents=True)
    (Path(sources.pull_requests_dir) / "pr/4/pr.json").write_text(json.dumps({"created_at": "2026-07-19T00:00:00Z"}))
    # The validation PRs' own ask list, matching what the readers agree on (only v0000 on PR 1).
    val = sources.releases["val"]
    (tmp_path / "val_asks.json").write_text(json.dumps({"asks": {"1": ["v0000"], "2": [], "3": []}}))
    return ExportSources(
        releases={"val": val, "val_listed": val.model_copy(update={"asks_json": tmp_path / "val_asks.json"}),
                  "post": ReleaseSources(release_dir=post, feedback_json=post / "feedback.json",
                                         reader_labels=[post / "labels.A.jsonl", post / "labels.B.jsonl"],
                                         asks_json=post / "asks.json")},
        pull_requests_dir=sources.pull_requests_dir, corpora=corpus.corpora)


SPAN = SetSpec(name="span", pr_numbers=[1, 2, 4], default_exposure="pilot_run", releases=["val_listed", "post"],
               withhold_unverified_titles=True, corpus="aug")


def test_a_set_spans_releases_on_their_ask_lists_with_titles_withheld(two_releases, tmp_path):
    manifest = export_set(SPAN, two_releases, tmp_path / "out")
    out = tmp_path / "out/span"
    cases = {c.pr_number: c for c in load_cases(out / "cases.jsonl", expected_sha256=manifest["files"]["cases.jsonl"])}
    assert [c.reviewed_head_sha for c in cases.values()] == ["1h" * 10, "2h" * 10, "4h" * 10]
    assert all((c.title.status, c.title.text) == ("withheld", "") for c in cases.values())
    assert "feat: PR" not in (out / "cases.jsonl").read_text()
    assert cases[4].description.text == "Post description."
    gold = {g.pr_number: [a.ask_id for a in g.asks] for g in load_gold_references(out / "gold.jsonl").values()}
    assert gold == {1: ["v0000"], 2: [], 4: ["p0000"]}
    assert {s.pr_number: s.exposure for s in load_strata(out / "strata.jsonl").values()} == {
        1: "pilot_run", 2: "pilot_run", 4: "pilot_run"}
    assert manifest["release_of"] == {"1": "val_listed", "2": "val_listed", "4": "post"}
    assert manifest["ask_rules"]["post"].startswith("the frozen ask list asks.json, equal on every PR to: all 2")
    assert manifest["corpus"]["catalogue_cutoff_at"] == "2025-08-19T09:43:53+00:00"
    assert {"post/asks", "post/labels_0", "val_listed/events", "aug/catalogue"} <= manifest["sources"].keys()
    assert manifest["counts"]["asks"] == 2 and manifest["counts"]["title_status"] == {"withheld": 3}


def test_an_ask_list_the_readers_disagree_with_or_that_omits_a_pr_is_refused(two_releases, tmp_path):
    asks = Path(two_releases.releases["post"].asks_json)
    asks.write_text(json.dumps({"asks": {"4": ["p0000", "p0001"]}}))
    with pytest.raises(ExportError, match="disagrees with the readers"):
        build_set(SPAN, two_releases)
    asks.write_text(json.dumps({"asks": {}}))
    with pytest.raises(ExportError, match="PR 4: not in the ask list"):
        build_set(SPAN, two_releases)


def test_a_case_opened_before_the_corpus_cut_or_in_two_releases_is_refused(two_releases):
    (Path(two_releases.pull_requests_dir) / "pr/1/pr.json").write_text(json.dumps({"created_at": "2025-08-19T09:43:53Z"}))
    with pytest.raises(ExportError, match="not after the catalogue's cut"):
        build_set(SPAN, two_releases)
    with pytest.raises(ExportError, match="more than one release"):
        build_set(SPAN.model_copy(update={"releases": ["val", "val_listed", "post"]}), two_releases)


def test_a_convention_citing_an_excerpt_from_a_case_is_refused(two_releases):
    history = Path(two_releases.corpora["aug"].excerpts_jsonl)
    rows = [json.loads(line) for line in history.read_text().splitlines()]
    rows[1]["pr_number"] = 4  # an earlier comment on the case's own PR
    write_jsonl(history, rows)
    with pytest.raises(ExportError, match=r"PR 4: C0002 cites \['mathlib4#4:r102'\]"):
        build_set(SPAN, two_releases)
