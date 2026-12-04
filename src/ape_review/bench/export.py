"""Export a frozen case set (gold-free reviewer inputs, the agreed asks, strata and PR-opening
cutoffs) or a frozen knowledge corpus (maintainer history and the conventions induced from it).

Reads, never writes, the main checkout's stores:

* each named release a set draws on (`input/episodes.jsonl`, `derived/evaluation_strata.jsonl`,
  `gold/episode_boundaries.jsonl`); a set may span releases, each PR from exactly one;
* the release's round-1 feedback rows (`feedback.json`) and its blind readers' labels (the
  validation adjudication's, re-keyed to the feedback rows by event id, or labels keyed by the
  feedback ids directly); an ask is a comment **every** reader calls an ask. A release may instead
  name a frozen ask list (`asks.json`, the reference a past run was scored on); the readers, when
  present, must then agree with it PR by PR;
* each PR's `pr.json` under `data/pull_requests/pr/<n>/`, for its opening time;
* for a set tied to a knowledge corpus, the corpus sources below, to check every case postdates it.

and writes one directory per set:

    cases.jsonl   PRInput rows, refused by `load_cases` if any gold key is present
    gold.jsonl    GoldReference rows (an empty `asks` list is a no-ask control)
    strata.jsonl  StratumMeta rows
    cutoffs.json  {case_id: PR opening time}, each strictly before the round's review start
    manifest.json sha256 of every file above, counts, and the sha256 of every source read

The export is deterministic (no timestamps), so re-exporting the same sources reproduces the
pinned `cases_sha256`; a set directory whose files would change is refused unless `force`.

A corpus directory holds what a reviewer may consult, shared by every set cut after it:

    history.jsonl   HistoryExcerpt rows, each dated, for the gated `history_search` tool
    catalogue.json  a ConventionCatalogue whose `cutoff_at` is the latest excerpt timestamp
    manifest.json   sha256 of both, counts, the timestamp range, and the sources read

A set tied to a corpus may also have a diagnostic selection key, written into the set's directory
beside its other files (which it leaves alone) whenever the set is exported and the key's source
selection is present, or on its own as `<set>_selection`:

    oracle_selections.json  {"prs": {pr: [convention ids]}}, what a `conventions_fixed` arm delivers
    selection_key.json      the same selection, the maintainer asks each convention answers, and
                            the sources read; what `ape-review study selection` scores against

Both are reference-informed (chosen with the maintainer asks in view), so an arm that delivers
them is a non-deployable upper bound on convention selection, never a reviewer.

    python -m ape_review.bench.export smoke2 val_clean35 --out data/ape_review_sets
    python -m ape_review.bench.export nov10_selection --out data/ape_review_sets
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from ape_review.bench.gold import GOLD_KEYS, GoldReference, MaintainerAsk, StratumMeta, load_cases
from ape_review.knowledge import (
    ConventionCatalogue,
    ConventionEntry,
    HistoryExcerpt,
    HistoryStore,
    is_eligible,
    parse_timestamp,
    referenced_prs,
)
from ape_review.schema import FileChange, PRInput, StrictModel, TextProvenance, sha256_bytes, sha256_json

MAIN_CHECKOUT = Path("/research/projects/proofedit/ya475/APE-Bench")
PULL_REQUESTS = "data/pull_requests"
_VAL_RELEASE = "inputs/pr_review_v4/releases/val-2025-06-2026-03-v1"
_VAL_PROBE = "results/pr_review_v5/probes/model-gap-val-small12"
_POST_PROBE = "results/pr_review_v5/probes/postcutoff-2026-09-29"

#: Releases by name, as paths under the source checkout. `val`: the validation release, asks by the
#: two adjudication readers' agreement. `val_small12`: the same release scored on the November
#: replication's frozen ask list for small12. `post_2026_07_08`: the post-cutoff probe release and
#: its frozen ask list, both readers' labels keyed by feedback id.
RELEASES: dict[str, dict[str, Any]] = {
    "val": {"release_dir": _VAL_RELEASE, "feedback_json": f"{_VAL_PROBE}/feedback.json",
            "adjudication_dir": "results/pr_review_v5/adjudications/arm-coverage-val-2025-06-2026-03-v1"},
    "val_small12": {"release_dir": _VAL_RELEASE, "feedback_json": f"{_VAL_PROBE}/feedback.json",
                    "adjudication_dir": "results/pr_review_v5/adjudications/arm-coverage-val-2025-06-2026-03-v1",
                    "asks_json": f"{_VAL_PROBE}/asks.json"},
    "post_2026_07_08": {"release_dir": "inputs/probes/probe-2026-07-08-v1",
                        "feedback_json": f"{_POST_PROBE}/feedback.json",
                        "reader_labels": [f"{_POST_PROBE}/readers/labels.A.jsonl",
                                          f"{_POST_PROBE}/readers/labels.B.jsonl"],
                        "asks_json": f"{_POST_PROBE}/asks.json"},
}

#: Knowledge corpora: `{name: (inline excerpts JSONL, frozen catalogue JSON)}`. august_2025_shared is
#: the November replication's shared corpus: the 362 inline review comments dated before the first
#: validation PR opened (2025-08-19), cut for 28649 with all six validation PRs withheld, and the
#: 120 conventions the August selector froze from them.
CORPORA: dict[str, tuple[str, str]] = {
    "august_2025_shared": (".ape/october-conventions-v1/validation/28649/history/excerpts.jsonl",
                           ".ape/august-selector/catalogue.json"),
}

#: Diagnostic selection keys: `{set: (selection JSON, ask-to-convention key JSON)}`. nov10's is the
#: August selector's `exact` selection (19 PR-convention pairs over the ten PRs, chosen with the
#: maintainer asks in view) and its scoring key (which conventions each ask answers).
SELECTION_KEYS: dict[str, tuple[str, str]] = {
    "nov10": (".ape/august-selector/exact.json", ".ape/august-selector/scoring-key.json"),
}
SELECTION_KEY_SUFFIX = "_selection"

Exposure = Literal["unseen", "gold_read", "worked_example", "pilot_run"]


class ExportError(ValueError):
    """A source is missing or inconsistent, or the export would contradict itself."""


class ReleaseSources(StrictModel):
    """A frozen release, its round-1 feedback rows, and who decided which rows are asks."""

    release_dir: Path
    feedback_json: Path
    #: `reader_A/B.jsonl` labelling the adjudication's own comment ids, `events.jsonl` re-keying them.
    adjudication_dir: Path | None = None
    #: Readers' `{cid, is_ask}` rows keyed by the feedback ids directly.
    reader_labels: list[Path] = []
    #: A frozen `{"asks": {pr: [cid, ...]}}` list; every PR of a set drawn from here must be a key.
    asks_json: Path | None = None


class CorpusSources(StrictModel):
    excerpts_jsonl: Path
    catalogue_json: Path


class SelectionKeySources(StrictModel):
    #: `{"prs": {pr: [convention ids]}}`, every PR of the set a key.
    selection_json: Path
    #: `{ask_id: {"pr": pr, "conventions": [ids], "missed_by_solo": bool}}`.
    scoring_key_json: Path


class ExportSources(StrictModel):
    releases: dict[str, ReleaseSources]
    pull_requests_dir: Path
    corpora: dict[str, CorpusSources] = {}
    selection_keys: dict[str, SelectionKeySources] = {}

    @classmethod
    def under(cls, root: Path = MAIN_CHECKOUT) -> ExportSources:
        def rooted(value):
            return [root / v for v in value] if isinstance(value, list) else root / value

        return cls(releases={name: ReleaseSources(**{key: rooted(value) for key, value in paths.items()})
                             for name, paths in RELEASES.items()},
                   pull_requests_dir=root / PULL_REQUESTS,
                   corpora={name: CorpusSources(excerpts_jsonl=root / history, catalogue_json=root / catalogue)
                            for name, (history, catalogue) in CORPORA.items()},
                   selection_keys={name: SelectionKeySources(selection_json=root / selection,
                                                             scoring_key_json=root / scoring)
                                   for name, (selection, scoring) in SELECTION_KEYS.items()})


class SetSpec(StrictModel):
    """One named set: its PRs and, per PR, what has been read or run of it before (the ledger)."""

    name: str
    pr_numbers: list[int]
    default_exposure: Exposure
    exposure: dict[int, Exposure] = {}
    #: The releases its PRs come from, by `ExportSources.releases` name; each PR from exactly one.
    releases: list[str] = ["val"]
    #: Empty every title the release could not verify as the title at review time. A fetched title
    #: can postdate the review: 28922's names its successor PR.
    withhold_unverified_titles: bool = False
    #: A knowledge corpus every case must postdate: its catalogue cut strictly before each PR opened,
    #: and no convention citing an excerpt that PR's review could not see.
    corpus: str | None = None


#: The Stage 1 pre-checks (2026-12-03, §1). smoke2: two small12 development PRs, one AI-authored
#: with 4 asks and one quiet, both with a verified description. val_clean35: the 40-PR pin minus
#: 33057 (not in the release), 35571 and 26083 (reviewed state does not build) and 36784 and 37352
#: (reviewers run on them in the 2026-10-23 pilot). Every PR's gold was read by the two readers;
#: tier B PRs were also used as worked examples of input construction.
SETS: dict[str, SetSpec] = {
    "smoke2": SetSpec(name="smoke2", pr_numbers=[30458, 26185], default_exposure="pilot_run"),
    "val_clean35": SetSpec(
        name="val_clean35",
        pr_numbers=[26210, 26484, 26718, 27124, 27557, 27650, 28036, 28098, 28922, 29069, 29204, 29339,
                    29413, 29511, 30108, 30173, 31079, 31295, 31554, 32006, 32440, 32668, 32943, 33185,
                    33818, 34577, 34906, 35599, 35636, 36071, 36493, 36637, 36645, 36648, 36969],
        default_exposure="gold_read",
        exposure={pr: "worked_example" for pr in (26718, 28922, 32440, 35636, 36648)}),
    # The November two-model replication (convention-scope-2026-11-24): six small12 validation PRs
    # (27 asks) and four post-cutoff PRs (11 asks), scored on the two frozen ask lists it used. Its
    # reviewers saw no title and only review-time-verified descriptions; the shared August corpus
    # was cut before the first of them opened.
    "nov10": SetSpec(
        name="nov10",
        pr_numbers=[28649, 29842, 30458, 30641, 32875, 34091, 41930, 42184, 42814, 43167],
        default_exposure="pilot_run", releases=["val_small12", "post_2026_07_08"],
        withhold_unverified_titles=True, corpus="august_2025_shared"),
}

#: Release description provenance -> `TextProvenance.status`. Withheld or absent text is emptied.
DESCRIPTION_STATUS = {"review_time_verified": "review_time_verified",
                      "legacy_post_edit_risk_omitted": "withheld", "absent": "absent"}
TITLE_STATUS = {"source_current_value_unverified": "current_unverified"}


# --- reading -------------------------------------------------------------------------------------


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ExportError(f"{path} does not exist")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _json(path: Path) -> Any:
    if not path.is_file():
        raise ExportError(f"{path} does not exist")
    return json.loads(path.read_text(encoding="utf-8"))


def _by_pr(rows: Sequence[Mapping[str, Any]], what: str) -> dict[int, Mapping[str, Any]]:
    out: dict[int, Mapping[str, Any]] = {}
    for row in rows:
        pr = int(row["pr_number"])
        if pr in out:
            raise ExportError(f"{what}: PR {pr} appears twice")
        out[pr] = row
    return out


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- the reviewer's input -----------------------------------------------------------------------

_DIFF_GIT = re.compile(r"^diff --git a/(.+) b/(.+)$")


def file_changes(diff: str) -> list[FileChange]:
    """Each file of a unified git diff with its status and line counts.

    A file is added or deleted by its mode line or by a `/dev/null` side. Counting stops at each file's headers: a removed Lean comment (`-- x`) shows as `--- x`
    inside a hunk and is a deletion, not a header."""

    changes: list[dict[str, Any]] = []
    in_hunk = False
    for line in diff.splitlines():
        if match := _DIFF_GIT.match(line):
            changes.append({"path": match.group(2), "status": "modified", "additions": 0, "deletions": 0,
                            "old_path": None, "_a": match.group(1)})
            in_hunk = False
        elif not changes:
            continue
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk:
            if line.startswith("+"):
                changes[-1]["additions"] += 1
            elif line.startswith("-"):
                changes[-1]["deletions"] += 1
        elif line.startswith("new file mode") or line == "--- /dev/null":
            changes[-1]["status"] = "added"
        elif line.startswith("deleted file mode") or line == "+++ /dev/null":
            changes[-1].update(status="deleted", path=changes[-1]["_a"])
        elif line.startswith("rename from "):
            changes[-1].update(status="renamed", old_path=line[len("rename from "):])
    return [FileChange.model_validate({k: v for k, v in c.items() if k != "_a"}) for c in changes]


def _text(field: Mapping[str, Any], statuses: Mapping[str, str], what: str) -> TextProvenance:
    status = statuses.get(field.get("provenance"))
    if status is None:
        raise ExportError(f"{what}: unknown provenance {field.get('provenance')!r}")
    text = field.get("text") or ""
    return TextProvenance(text=text if status in ("review_time_verified", "current_unverified") else "",
                          status=status)


def case_id_for(pr_number: int, head_sha: str) -> str:
    return f"mathlib4#{pr_number}@{head_sha[:12]}"


def case_from_episode(episode: Mapping[str, Any], *, withhold_unverified_titles: bool = False) -> PRInput:
    """The reviewer's input for one release episode: no gold, no strata, no cutoff."""

    pr, diff = int(episode["pr_number"]), episode["diff"]
    if sha256_bytes(diff.encode("utf-8")) != episode["patch_sha256"]:
        raise ExportError(f"PR {pr}: the diff does not match its patch_sha256")
    changes = file_changes(diff)
    if {c.path for c in changes} != set(episode["changed_files"]):
        raise ExportError(f"PR {pr}: diff files {sorted(c.path for c in changes)} disagree with "
                          f"changed_files {sorted(episode['changed_files'])}")
    title = _text(episode["title"], TITLE_STATUS, f"PR {pr} title")
    if withhold_unverified_titles and title.status == "current_unverified":
        title = TextProvenance(text="", status="withheld")
    return PRInput(case_id=case_id_for(pr, episode["reviewed_head_sha"]), pr_number=pr,
                   base_sha=episode["base_sha"], reviewed_head_sha=episode["reviewed_head_sha"],
                   patch_sha256=episode["patch_sha256"], title=title,
                   description=_text(episode["description"], DESCRIPTION_STATUS, f"PR {pr} description"),
                   diff=diff, changed_files=changes)


# --- the reference --------------------------------------------------------------------------------


def adjudication_labels(feedback: Mapping[str, Any], reader_a: Sequence[Mapping[str, Any]],
                        reader_b: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]]
                        ) -> list[dict[str, str]]:
    """Each reader's `{feedback cid: label}`.

    The readers labelled the adjudication's own comment ids (`c000…`); `events` maps each to an
    event id, which names the same comment in the feedback rows (`v0000…`)."""

    feedback_id = {row["event_id"]: row["cid"] for row in feedback["rows"]}
    labels: list[dict[str, str]] = []
    for reader in (reader_a, reader_b):
        by_cid = {row["cid"]: row.get("is_ask") for row in reader}
        labels.append({feedback_id[e["event_id"]]: by_cid[e["cid"]]
                       for e in events if e["event_id"] in feedback_id and e["cid"] in by_cid})
    return labels


def maintainer_ask(row: Mapping[str, Any]) -> MaintainerAsk:
    line = row.get("line")
    return MaintainerAsk(ask_id=row["cid"], path=row.get("path"), line_start=int(line) if line is not None else None,
                         text=row["body"], is_inline=row.get("kind") == "review_comment",
                         reviewer_id=row.get("author") or "", source_event_id=row["event_id"])


def agreed_asks(feedback: Mapping[str, Any], labels: Sequence[Mapping[str, str]]) -> dict[int, list[MaintainerAsk]]:
    """Round-1 comments every reader labels `ask`, by PR, in feedback order."""

    out: dict[int, list[MaintainerAsk]] = {}
    for row in feedback["rows"]:
        if labels and all(label.get(row["cid"]) == "ask" for label in labels):
            out.setdefault(int(row["pr"]), []).append(maintainer_ask(row))
    return out


def release_asks(source: ReleaseSources, prs: Sequence[int]) -> tuple[dict[int, list[MaintainerAsk]], str]:
    """The asks on `prs` and the rule that chose them: the frozen ask list if the release names one
    (checked against the readers where they exist), else the readers' agreement."""

    feedback = _json(Path(source.feedback_json))
    labels = [{row["cid"]: row.get("is_ask") for row in _jsonl(Path(path))} for path in source.reader_labels]
    if source.adjudication_dir is not None:
        adjudication = Path(source.adjudication_dir)
        labels += adjudication_labels(feedback, _jsonl(adjudication / "reader_A.jsonl"),
                                      _jsonl(adjudication / "reader_B.jsonl"), _jsonl(adjudication / "events.jsonl"))
    by_readers = agreed_asks(feedback, labels)
    readers_rule = f"all {len(labels)} blind readers label the round-1 comment `ask`"
    if source.asks_json is None:
        if not labels:
            raise ExportError(f"{source.release_dir}: no readers and no ask list")
        return by_readers, readers_rule
    reference = {int(pr): ids for pr, ids in _json(Path(source.asks_json))["asks"].items()}
    rows = {row["cid"]: row for row in feedback["rows"]}
    out: dict[int, list[MaintainerAsk]] = {}
    for pr in prs:
        if pr not in reference:
            raise ExportError(f"PR {pr}: not in the ask list {source.asks_json}")
        if stray := [cid for cid in reference[pr] if cid not in rows or int(rows[cid]["pr"]) != pr]:
            raise ExportError(f"PR {pr}: asks {stray} are not round-1 feedback rows of this PR")
        if labels and (agreed := [a.ask_id for a in by_readers.get(pr, [])]) != reference[pr]:
            raise ExportError(f"PR {pr}: the ask list {reference[pr]} disagrees with the readers' {agreed}")
        out[pr] = [maintainer_ask(rows[cid]) for cid in reference[pr]]
    return out, f"the frozen ask list {Path(source.asks_json).name}" + (f", equal on every PR to: {readers_rule}"
                                                                       if labels else "")


def opening_time(pull_requests_dir: Path, pr: int) -> str:
    created = _json(Path(pull_requests_dir) / "pr" / str(pr) / "pr.json").get("created_at")
    if not created:
        raise ExportError(f"PR {pr}: pr.json has no created_at")
    return created


# --- the knowledge corpus ------------------------------------------------------------------------


def excerpt_ref(pr: int, comment_id: int) -> str:
    """`mathlib4#<pr>:r<comment id>`: the ref names its PR, so a catalogue citing it cites the PR."""
    return f"mathlib4#{pr}:r{comment_id}"


def history_excerpt(row: Mapping[str, Any]) -> HistoryExcerpt:
    """One inline review comment, followed by the diff hunk it was left on."""

    hunk = (row.get("diff_hunk") or "").rstrip()
    text = row["body"] + (f"\n\nOn the diff:\n````diff\n{hunk}\n````" if hunk else "")
    return HistoryExcerpt(ref_id=excerpt_ref(int(row["pr_number"]), int(row["comment_id"])),
                          pr_number=int(row["pr_number"]), source="inline_comment", author=row["commenter"],
                          created_at=row["created_at"], updated_at=row.get("updated_at"), path=row.get("path"),
                          text=text)


def latest_moment(item: HistoryExcerpt) -> datetime:
    return max(parse_timestamp(item.created_at), parse_timestamp(item.updated_at or item.created_at))


def convention_catalogue(conventions: Sequence[Mapping[str, Any]], excerpts: Sequence[HistoryExcerpt],
                         comment_ids: Sequence[int]) -> ConventionCatalogue:
    """The frozen `{id, principle, source_ids}` conventions over `excerpts` (whose comment ids are
    `comment_ids`), cut at the latest moment any excerpt was written or edited. The source never
    classified its rules, so `kind` is None."""

    by_comment = dict(zip(comment_ids, excerpts, strict=True))
    if len(by_comment) != len(excerpts):
        raise ExportError("history: duplicate comment ids")
    if len({c["id"] for c in conventions}) != len(conventions):
        raise ExportError("catalogue: duplicate convention ids")
    entries = []
    for convention in conventions:
        if not convention["source_ids"]:
            raise ExportError(f"catalogue: {convention['id']} cites no comment")
        if missing := [i for i in convention["source_ids"] if i not in by_comment]:
            raise ExportError(f"catalogue: {convention['id']} cites comments {missing} outside the history")
        cited = [by_comment[i] for i in dict.fromkeys(convention["source_ids"])]
        entries.append(ConventionEntry(id=convention["id"], rule=convention["principle"], kind=None,
                                       source_refs=[item.ref_id for item in cited],
                                       latest_timestamp=max(map(latest_moment, cited)).isoformat()))
    return ConventionCatalogue(cutoff_at=max(map(latest_moment, excerpts)).isoformat(), entries=entries,
                               source_digest=sha256_json([item.model_dump(mode="json") for item in excerpts]))


def corpus_models(sources: CorpusSources) -> tuple[list[HistoryExcerpt], ConventionCatalogue]:
    rows = _jsonl(Path(sources.excerpts_jsonl))
    excerpts = [history_excerpt(row) for row in rows]
    return excerpts, convention_catalogue(_json(Path(sources.catalogue_json)), excerpts,
                                          [int(row["comment_id"]) for row in rows])


def build_corpus(name: str, sources: CorpusSources) -> dict[str, str]:
    """`{file name: content}` for one knowledge corpus. Refuses before returning if any check fails."""

    excerpts, catalogue = corpus_models(sources)
    files = {"history.jsonl": _jsonl_text(excerpts), "catalogue.json": catalogue.model_dump_json(indent=2) + "\n"}
    cited = {ref for entry in catalogue.entries for ref in entry.source_refs}
    manifest = {
        "corpus": name,
        "files": {file: sha256_bytes(text.encode("utf-8")) for file, text in files.items()},
        "counts": {"excerpts": len(excerpts), "excerpt_prs": len({item.pr_number for item in excerpts}),
                   "conventions": len(catalogue.entries), "cited_excerpts": len(cited)},
        "timestamps": {"min_created_at": min(item.created_at for item in excerpts),
                       "max_created_at": max(item.created_at for item in excerpts),
                       "max_updated_at": max(item.updated_at or item.created_at for item in excerpts),
                       "cutoff_at": catalogue.cutoff_at},
        "cutoff_rule": "the latest created_at or updated_at of any excerpt; usable only by a case cut after it",
        "sources": {"excerpts": {"path": str(sources.excerpts_jsonl),
                                 "sha256": sha256_bytes(Path(sources.excerpts_jsonl).read_bytes())},
                    "catalogue": {"path": str(sources.catalogue_json),
                                  "sha256": sha256_bytes(Path(sources.catalogue_json).read_bytes())}},
    }
    files["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    return files


def export_corpus(name: str, sources: ExportSources, out_root: Path, *, force: bool = False) -> dict[str, Any]:
    """Write corpus `name` under `<out_root>/<name>/` and return its manifest. The written files
    are read back through the reviewer's own models."""

    if name not in sources.corpora:
        raise ExportError(f"no corpus named {name!r}")
    files = build_corpus(name, sources.corpora[name])
    out = _write_dir(Path(out_root) / name, files, force=force)
    HistoryStore.from_jsonl(out / "history.jsonl")
    ConventionCatalogue.model_validate_json((out / "catalogue.json").read_text(encoding="utf-8"))
    return json.loads(files["manifest.json"])


# --- a diagnostic selection key -------------------------------------------------------------------


def build_selection_key(spec: SetSpec, sources: ExportSources) -> dict[str, str]:
    """`{file name: content}` for a set's selection key. Refused unless the selection names every
    PR of the set and nothing else, and every convention it or the ask key names is in the set's
    corpus catalogue."""

    if spec.name not in sources.selection_keys:
        raise ExportError(f"{spec.name}: no selection key")
    if spec.corpus is None or spec.corpus not in sources.corpora:
        raise ExportError(f"{spec.name}: a selection key needs the set's corpus catalogue")
    source = sources.selection_keys[spec.name]
    known = {entry.id for entry in corpus_models(sources.corpora[spec.corpus])[1].entries}
    raw = _json(Path(source.selection_json))
    selection = raw.get("prs") if isinstance(raw, dict) else None
    if not isinstance(selection, dict):
        raise ExportError(f"{source.selection_json}: expected {{'prs': {{pr: [ids]}}}}")
    wanted = [str(pr) for pr in spec.pr_numbers]
    if sorted(selection) != sorted(wanted):
        raise ExportError(f"{spec.name}: the selection names PRs {sorted(selection)}, the set {sorted(wanted)}")
    asks = _json(Path(source.scoring_key_json))
    for ask_id, row in sorted(asks.items()):
        if str(row.get("pr")) not in wanted:
            raise ExportError(f"{source.scoring_key_json}: ask {ask_id} is on PR {row.get('pr')}, not in {spec.name}")
    named = {i for ids in selection.values() for i in ids} | {i for row in asks.values() for i in row["conventions"]}
    if unknown := sorted(named - known):
        raise ExportError(f"{spec.name}: conventions {unknown} are not in the {spec.corpus} catalogue")
    prs = {pr: list(selection[pr]) for pr in wanted}
    oracle = json.dumps({"prs": prs}, indent=2) + "\n"
    key = {
        "set": spec.name,
        "deployable": False,
        "rule": ("reference-informed: the conventions each PR's review should be told, chosen with the "
                 "maintainer asks in view; an arm delivering them is a non-deployable upper bound"),
        "prs": prs,
        "ask_links": {ask_id: {"pr": str(row["pr"]), "conventions": list(row["conventions"]),
                               "missed_by_solo": bool(row.get("missed_by_solo"))}
                      for ask_id, row in sorted(asks.items())},
        "counts": {"prs": len(prs), "prs_with_conventions": sum(bool(ids) for ids in prs.values()),
                   "pairs": sum(map(len, prs.values())), "asks_linked": len(asks)},
        "files": {"oracle_selections.json": sha256_bytes(oracle.encode("utf-8"))},
        "sources": {name: {"path": str(path), "sha256": sha256_bytes(Path(path).read_bytes())}
                    for name, path in (("selection", source.selection_json), ("scoring_key", source.scoring_key_json),
                                       ("excerpts", sources.corpora[spec.corpus].excerpts_jsonl),
                                       ("catalogue", sources.corpora[spec.corpus].catalogue_json))},
    }
    return {"oracle_selections.json": oracle, "selection_key.json": json.dumps(key, indent=2, sort_keys=True) + "\n"}


def export_selection_key(name: str, sources: ExportSources, out_root: Path, *, force: bool = False) -> dict[str, Any]:
    """Write set `name`'s selection key into `<out_root>/<name>/` and return it."""

    if name not in SETS:
        raise ExportError(f"no set named {name!r}")
    files = build_selection_key(SETS[name], sources)
    _write_dir(Path(out_root) / name, files, force=force)
    return json.loads(files["selection_key.json"])


# --- writing --------------------------------------------------------------------------------------


def _jsonl_text(models: Sequence[StrictModel]) -> str:
    return "".join(m.model_dump_json() + "\n" for m in models)


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _release_rows(source: ReleaseSources) -> dict[str, dict[int, Mapping[str, Any]]]:
    release = Path(source.release_dir)
    return {"episodes": _by_pr(_jsonl(release / "input/episodes.jsonl"), "episodes"),
            "strata": _by_pr(_jsonl(release / "derived/evaluation_strata.jsonl"), "strata"),
            "boundaries": _by_pr(_jsonl(release / "gold/episode_boundaries.jsonl"), "boundaries")}


def check_after_corpus(catalogue: ConventionCatalogue, excerpts: Sequence[HistoryExcerpt], pr: int,
                       opened: str) -> None:
    """Refuse a PR opened at or before the catalogue's cut, or a convention citing an excerpt the
    PR's review cannot see (dated after its opening, from it, or naming it)."""

    as_of = parse_timestamp(opened)
    if not parse_timestamp(catalogue.cutoff_at) < as_of:
        raise ExportError(f"PR {pr}: opened {opened}, not after the catalogue's cut {catalogue.cutoff_at}")
    by_ref = {item.ref_id: item for item in excerpts}
    for entry in catalogue.entries:
        hidden = [ref for ref in entry.source_refs
                  if not is_eligible(by_ref[ref].created_at, by_ref[ref].updated_at, by_ref[ref].pr_number,
                                     as_of=as_of, exclude_pr=pr, referenced_prs=referenced_prs(by_ref[ref].text))]
        if hidden:
            raise ExportError(f"PR {pr}: {entry.id} cites {hidden}, which its review cannot see")


def build_set(spec: SetSpec, sources: ExportSources) -> dict[str, str]:
    """`{file name: content}` for one set. Refuses before returning if any check fails."""

    if unknown := [name for name in spec.releases if name not in sources.releases]:
        raise ExportError(f"{spec.name}: no release named {unknown}")
    releases = {name: _release_rows(sources.releases[name]) for name in spec.releases}
    home: dict[int, str] = {}
    for pr in spec.pr_numbers:
        found = [name for name, rows in releases.items() if pr in rows["episodes"]]
        if len(found) > 1:
            raise ExportError(f"{spec.name}: PR {pr} is in more than one release: {found}")
        if found:
            home[pr] = found[0]
    if missing := [pr for pr in spec.pr_numbers if pr not in home]:
        raise ExportError(f"{spec.name}: PR(s) {missing} are not in the release")
    if len(set(spec.pr_numbers)) != len(spec.pr_numbers):
        raise ExportError(f"{spec.name}: duplicate PR numbers")
    asks: dict[int, list[MaintainerAsk]] = {}
    ask_rules: dict[str, str] = {}
    for name in spec.releases:
        prs = [pr for pr in spec.pr_numbers if home[pr] == name]
        chosen, ask_rules[name] = release_asks(sources.releases[name], prs)
        asks.update({pr: chosen.get(pr, []) for pr in prs})
    corpus = None
    if spec.corpus is not None:
        if spec.corpus not in sources.corpora:
            raise ExportError(f"{spec.name}: no corpus named {spec.corpus!r}")
        corpus = corpus_models(sources.corpora[spec.corpus])

    cases, gold, meta, cutoffs = [], [], [], {}
    for pr in spec.pr_numbers:
        rows = releases[home[pr]]
        case = case_from_episode(rows["episodes"][pr], withhold_unverified_titles=spec.withhold_unverified_titles)
        boundary = rows["boundaries"][pr]
        if boundary["reviewed_head_sha"] != case.reviewed_head_sha:
            raise ExportError(f"PR {pr}: the episode and its boundary name different reviewed heads")
        opened = opening_time(sources.pull_requests_dir, pr)
        if not parse_time(opened) < parse_time(boundary["review_started_at"]):
            raise ExportError(f"PR {pr}: opened {opened}, not before its review started "
                              f"{boundary['review_started_at']}")
        if corpus is not None:
            check_after_corpus(corpus[1], corpus[0], pr, opened)
        stratum = rows["strata"][pr]
        cases.append(case)
        gold.append(GoldReference(case_id=case.case_id, pr_number=pr, asks=asks[pr]))
        meta.append(StratumMeta(case_id=case.case_id, pr_number=pr,
                                stratum="ai_enriched" if stratum["stratum"] == "ai" else "main",
                                ai_evidence=bool(stratum.get("ai_evidence")),
                                exposure=spec.exposure.get(pr, spec.default_exposure),
                                created_month=stratum.get("month", "")))
        cutoffs[case.case_id] = opened

    files = {"cases.jsonl": _jsonl_text(cases), "gold.jsonl": _jsonl_text(gold),
             "strata.jsonl": _jsonl_text(meta), "cutoffs.json": json.dumps(cutoffs, indent=2) + "\n"}
    for number, line in enumerate(files["cases.jsonl"].splitlines(), 1):
        if leaked := sorted(GOLD_KEYS & json.loads(line).keys()):
            raise ExportError(f"{spec.name}: case {number} carries gold keys {leaked}")
    n_asks = sum(len(g.asks) for g in gold)
    ai = [g for g, m in zip(gold, meta, strict=True) if m.stratum == "ai_enriched"]
    manifest = {
        "set": spec.name,
        "files": {name: sha256_bytes(text.encode("utf-8")) for name, text in files.items()},
        "counts": {"cases": len(cases), "asks": n_asks, "cases_with_asks": sum(bool(g.asks) for g in gold),
                   "no_ask_controls": sum(not g.asks for g in gold), "ai_cases": len(ai),
                   "ai_asks": sum(len(g.asks) for g in ai),
                   "description_status": _tally(c.description.status for c in cases),
                   "title_status": _tally(c.title.status for c in cases),
                   "exposure": _tally(m.exposure for m in meta)},
        "pr_numbers": spec.pr_numbers,
        "release_of": {str(pr): home[pr] for pr in spec.pr_numbers},
        "ask_rules": ask_rules,
        "title_rule": ("titles the release could not verify at review time are withheld"
                       if spec.withhold_unverified_titles else "titles as the release fetched them"),
        "cutoff_rule": "PR opening time (pr.json created_at), strictly before review_started_at",
        "corpus": None if corpus is None else {
            "name": spec.corpus, "catalogue_cutoff_at": corpus[1].cutoff_at,
            "rule": "catalogue cut strictly before every PR opened; no convention cites an excerpt its review cannot see"},
        "sources": {name: {"path": str(path), "sha256": sha256_bytes(Path(path).read_bytes())}
                    for name, path in _source_files(spec, sources).items()},
    }
    files["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    return files


def _tally(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items()))


def _source_files(spec: SetSpec, sources: ExportSources) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for name in spec.releases:
        source = sources.releases[name]
        release = Path(source.release_dir)
        files |= {f"{name}/episodes": release / "input/episodes.jsonl",
                  f"{name}/strata": release / "derived/evaluation_strata.jsonl",
                  f"{name}/boundaries": release / "gold/episode_boundaries.jsonl",
                  f"{name}/feedback": Path(source.feedback_json)}
        if source.adjudication_dir is not None:
            adjudication = Path(source.adjudication_dir)
            files |= {f"{name}/reader_A": adjudication / "reader_A.jsonl",
                      f"{name}/reader_B": adjudication / "reader_B.jsonl", f"{name}/events": adjudication / "events.jsonl"}
        files |= {f"{name}/labels_{n}": Path(path) for n, path in enumerate(source.reader_labels)}
        if source.asks_json is not None:
            files[f"{name}/asks"] = Path(source.asks_json)
    if spec.corpus is not None:
        corpus = sources.corpora[spec.corpus]
        files |= {f"{spec.corpus}/excerpts": Path(corpus.excerpts_jsonl),
                  f"{spec.corpus}/catalogue": Path(corpus.catalogue_json)}
    return files


def _write_dir(out: Path, files: Mapping[str, str], *, force: bool) -> Path:
    """Write `files` into `out`, refusing to change an existing file unless `force`."""

    out.mkdir(parents=True, exist_ok=True)
    changed = [name for name, text in files.items()
               if (out / name).is_file() and (out / name).read_text(encoding="utf-8") != text]
    if changed and not force:
        raise ExportError(f"{out}: {changed} would change; pass force to overwrite a pinned set")
    for name, text in files.items():
        _write_atomic(out / name, text)
    return out


def has_selection_key(name: str, sources: ExportSources) -> bool:
    """Set `name` has a selection key and its source selection is on disk."""
    return name in sources.selection_keys and Path(sources.selection_keys[name].selection_json).is_file()


def export_set(spec: SetSpec, sources: ExportSources, out_root: Path, *, force: bool = False) -> dict[str, Any]:
    """Write `spec` under `<out_root>/<name>/` and return its manifest; with it, the set's selection
    key when it has one whose source is present (the manifest does not list it).

    The written `cases.jsonl` is read back through `load_cases` at its recorded digest."""

    files = build_set(spec, sources)
    out = _write_dir(Path(out_root) / spec.name, files, force=force)
    manifest = json.loads(files["manifest.json"])
    load_cases(out / "cases.jsonl", expected_sha256=manifest["files"]["cases.jsonl"])
    if has_selection_key(spec.name, sources):
        _write_dir(out, build_selection_key(spec, sources), force=force)
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ape_review.bench.export", description=__doc__.split("\n\n")[0])
    keys = [f"{name}{SELECTION_KEY_SUFFIX}" for name in sorted(SELECTION_KEYS)]
    parser.add_argument("sets", nargs="+", choices=sorted(SETS) + sorted(CORPORA) + keys, metavar="NAME",
                        help=f"case sets {sorted(SETS)}, corpora {sorted(CORPORA)} or selection keys {keys}")
    parser.add_argument("--out", type=Path, default=Path("data/ape_review_sets"))
    parser.add_argument("--source-root", type=Path, default=MAIN_CHECKOUT,
                        help="checkout holding inputs/, results/, .ape/ and data/pull_requests (read only)")
    parser.add_argument("--force", action="store_true", help="overwrite a set whose files would change")
    args = parser.parse_args(argv)
    sources = ExportSources.under(args.source_root)
    try:
        for name in args.sets:
            if name.endswith(SELECTION_KEY_SUFFIX) and name.removesuffix(SELECTION_KEY_SUFFIX) in SELECTION_KEYS:
                key = export_selection_key(name.removesuffix(SELECTION_KEY_SUFFIX), sources, args.out, force=args.force)
                print(json.dumps({"selection_key": key["set"], "dir": str(args.out / key["set"]),
                                  "files": key["files"], "counts": key["counts"]}, indent=2))
                continue
            if name in CORPORA:
                manifest = export_corpus(name, sources, args.out, force=args.force)
                print(json.dumps({"corpus": name, "dir": str(args.out / name), "files": manifest["files"],
                                  "counts": manifest["counts"], "timestamps": manifest["timestamps"]}, indent=2))
                continue
            manifest = export_set(SETS[name], sources, args.out, force=args.force)
            print(json.dumps({"set": name, "dir": str(args.out / name), "files": manifest["files"],
                              "counts": manifest["counts"],
                              "selection_key": has_selection_key(name, sources)}, indent=2))
    except ExportError as exc:
        print(f"export: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
