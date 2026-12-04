"""Solo review, told which conventions from earlier maintainer reviews may apply to this diff.

Three steps: a selector ranks the catalogue's conventions by applicability to the diff; in the
filtered modes a second pass judges each one against the code; the review step is the solo
prompt followed by the delivered conventions (`prompts/conventions_deliver.md`). The selector's
order is the rank and is never re-sorted. The catalogue must be cut before this PR's cutoff and
cite nothing from the PR.

`conventions_fixed` skips the first two steps: it delivers, as raw sentences, the conventions a
plain JSON file names for each PR, each checked against the same cutoff-gated catalogue. What the
file holds, and so whether the arm is deployable, is the study's business; this module reads no
reference.

Both reviewers expose `selection(pr, ctx)`, everything before the review step, so a selection can
be run and measured on its own through the same code path.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from ape_review.knowledge import ConventionCatalogue, ConventionEntry, load_catalogue
from ape_review.protocols import CaseRuntime, StudyRuntime
from ape_review.reviewers.base import register_reviewer
from ape_review.reviewers.solo import SoloSubmission, optional_tools
from ape_review.runtime import assemble_review, pr_prompt_values, render_prompt
from ape_review.schema import PRInput, Review, StrictModel, sha256_bytes

#: How many conventions the selector may return; delivery modes then filter and cap.
SELECTION_POOL = 25


class ConventionsConfig(StrictModel):
    """`raw_sentences` delivers every selected rule as written; `filtered_notes` delivers the
    filter pass's notes on the conventions it keeps; `ranked_cap` does the same, keeping only
    the `max_conventions` best-ranked."""

    solo_prompt_file: Path = Path("prompts/solo.md")
    select_prompt_file: Path = Path("prompts/conventions_select.md")
    filter_prompt_file: Path = Path("prompts/conventions_filter.md")
    deliver_prompt_file: Path = Path("prompts/conventions_deliver.md")
    catalogue_path: Path | None = None
    delivery_mode: Literal["raw_sentences", "filtered_notes", "ranked_cap"] = "ranked_cap"
    max_conventions: int = Field(default=8, ge=1, le=25)
    drop_followed: bool = True
    drop_unresolved: bool = False
    enable_history: bool = False
    enable_zulip: bool = False
    enable_compare_client: bool = False


class SelectedConvention(StrictModel):
    id: str
    why: str = Field(pattern=r"\S", description="Where in the diff the convention's situation occurs.")


class ConventionSelection(StrictModel):
    selected: list[SelectedConvention] = Field(description="Most applicable first.")


class ConventionVerdict(StrictModel):
    id: str
    status: Literal["suspected", "unresolved", "followed"]
    where: str = Field(default="", description="The site in the reviewed head, as path:line.")
    why: str = Field(pattern=r"\S")


class ConventionVerdicts(StrictModel):
    verdicts: list[ConventionVerdict]


def _rule(entry: ConventionEntry) -> str:
    when = f" When: {entry.situation}" if entry.situation else ""
    kind = f" ({entry.kind})" if entry.kind else ""
    return f"- `{entry.id}`{kind} {entry.rule}{when}"


def _note(entry: ConventionEntry, verdict: ConventionVerdict) -> str:
    where = f" at {verdict.where}" if verdict.where else ""
    return f"{_rule(entry)}\n  Judged {verdict.status}{where}: {verdict.why}"


def _ranked(selection: ConventionSelection, entries: dict[str, ConventionEntry]) -> list[SelectedConvention]:
    """The selector's order, keeping the first mention of each known convention."""

    ranked: dict[str, SelectedConvention] = {}
    for item in selection.selected:
        if item.id in entries:
            ranked.setdefault(item.id, item)
    return list(ranked.values())[:SELECTION_POOL]


def load_case_catalogue(path: Path | None, pr: PRInput, ctx: CaseRuntime) -> ConventionCatalogue:
    """The catalogue at `path` as this PR's review may see it: cut before the cutoff and citing
    nothing from the PR (`load_catalogue`), or read whole for a live PR, which has no future.

    The cutoff is `ctx.cutoff_at` alone, for every conventions reviewer. `PRInput` carries no
    opening time to fall back on, so a frozen PR is gated only through its run's `cutoff_at`
    (a study under `pr_opening` refuses to plan a case without one); with none, the PR is read as
    live."""

    if path is None:
        raise ValueError("the conventions reviewer needs a catalogue_path")
    if ctx.cutoff_at is None:  # a live PR: no future to leak
        return ConventionCatalogue.model_validate_json(Path(path).read_text(encoding="utf-8"))
    return load_catalogue(path, as_of=ctx.cutoff_at, exclude_pr=pr.pr_number)


@dataclass
class ConventionSelectionResult:
    """Everything before the review step: the `intermediate` records a review keeps, and the
    `(id, text)` of each convention delivered to the review prompt, in order."""

    intermediate: list[dict] = field(default_factory=list)
    delivered: list[tuple[str, str]] = field(default_factory=list)


def conventions_review_prompt(pr: PRInput, solo_prompt_file: Path, deliver_prompt_file: Path,
                              delivered: Sequence[tuple[str, str]]) -> str:
    """The solo prompt, followed by the delivered conventions when there are any."""

    prompt = render_prompt(solo_prompt_file, pr_prompt_values(pr))
    if delivered:
        prompt += "\n\n" + render_prompt(deliver_prompt_file, {"conventions": "\n".join(text for _, text in delivered)})
    return prompt


async def review_with_conventions(pr: PRInput, ctx: CaseRuntime, config, chosen: ConventionSelectionResult) -> Review:
    """The review step over a selection, sealed with the selection's `intermediate` records."""

    prompt = conventions_review_prompt(pr, config.solo_prompt_file, config.deliver_prompt_file, chosen.delivered)
    submission = await ctx.agent("review", prompt=prompt, output_type=SoloSubmission,
                                 tools=optional_tools(config), use_workspace=True)
    return assemble_review(pr, ctx, message=submission.message, intermediate=chosen.intermediate,
                           findings=[item.to_finding() for item in submission.findings])


@register_reviewer
class ConventionReviewer:
    name: ClassVar[str] = "conventions"
    design_version: ClassVar[str] = "conventions/1"
    config_class: ClassVar[type[ConventionsConfig]] = ConventionsConfig

    def __init__(self, config: ConventionsConfig):
        self.config = config

    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None:
        return None

    def catalogue(self, pr: PRInput, ctx: CaseRuntime) -> ConventionCatalogue:
        return load_case_catalogue(self.config.catalogue_path, pr, ctx)

    async def select(self, pr: PRInput, ctx: CaseRuntime,
                     catalogue: ConventionCatalogue) -> tuple[list[SelectedConvention], dict]:
        """The selector's ranking of `catalogue` for this diff, and its `select` record.

        The delivery modes share it: one select step per model, scaffold, case and sample."""

        entries = {entry.id: entry for entry in catalogue.entries}
        selection = await ctx.shared_agent(
            "conventions_select", {"catalogue_digest": catalogue.source_digest,
                                   "catalogue_cutoff_at": catalogue.cutoff_at, "max_selected": SELECTION_POOL},
            "select", output_type=ConventionSelection, prompt=render_prompt(
                self.config.select_prompt_file, {**pr_prompt_values(pr), "max_selected": SELECTION_POOL,
                                                 "catalogue": "\n".join(map(_rule, catalogue.entries))}))
        ranked = _ranked(selection, entries)
        record = {"step": "select", "catalogue_cutoff_at": catalogue.cutoff_at,
                  "catalogue_digest": catalogue.source_digest,
                  "selected": [{"rank": n, "id": item.id, "why": item.why} for n, item in enumerate(ranked, 1)],
                  "unknown_ids": [item.id for item in selection.selected if item.id not in entries]}
        return ranked, record

    async def filter(self, pr: PRInput, ctx: CaseRuntime, ranked: Sequence[SelectedConvention],
                     entries: Mapping[str, ConventionEntry]) -> dict[str, ConventionVerdict]:
        """One verdict per ranked convention; one the pass did not return counts as unresolved."""

        if not ranked:
            return {}
        report = await ctx.agent("filter", output_type=ConventionVerdicts, use_workspace=True, prompt=render_prompt(
            self.config.filter_prompt_file,
            {**pr_prompt_values(pr), "conventions": "\n".join(_rule(entries[i.id]) for i in ranked)}))
        given: dict[str, ConventionVerdict] = {}
        for verdict in report.verdicts:
            given.setdefault(verdict.id, verdict)
        return {item.id: given.get(item.id) or ConventionVerdict(id=item.id, status="unresolved",
                                                                 why="The filter pass returned no verdict.")
                for item in ranked}

    def selection_uses_workspace(self) -> bool:
        """Whether `selection` reads the reviewed workspace: the filter pass does."""
        return self.config.delivery_mode != "raw_sentences"

    async def selection(self, pr: PRInput, ctx: CaseRuntime) -> ConventionSelectionResult:
        """Select, filter when the delivery mode asks for it, and cap: everything but the review."""

        config = self.config
        catalogue = await asyncio.to_thread(self.catalogue, pr, ctx)
        entries = {entry.id: entry for entry in catalogue.entries}
        ranked, record = await self.select(pr, ctx, catalogue)
        intermediate = [record]
        if config.delivery_mode == "raw_sentences":
            delivered = [(item.id, _rule(entries[item.id])) for item in ranked]
        else:
            verdicts = await self.filter(pr, ctx, ranked, entries)
            intermediate.append({"step": "filter", "verdicts": [verdicts[item.id].model_dump() for item in ranked]})
            dropped = {"followed": config.drop_followed, "unresolved": config.drop_unresolved, "suspected": False}
            kept = [item for item in ranked if not dropped[verdicts[item.id].status]]
            if config.delivery_mode == "ranked_cap":
                kept = kept[:config.max_conventions]
            delivered = [(item.id, _note(entries[item.id], verdicts[item.id])) for item in kept]
        intermediate.append({"step": "deliver", "mode": config.delivery_mode, "delivered": [i for i, _ in delivered]})
        return ConventionSelectionResult(intermediate=intermediate, delivered=delivered)

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review:
        return await review_with_conventions(pr, ctx, self.config, await self.selection(pr, ctx))


# --- a fixed selection ----------------------------------------------------------------------------


class FixedConventionsConfig(StrictModel):
    """`selections_path` is a JSON file of each PR's conventions, in delivery order, and nothing
    else: `{case_id: [ids]}` or `{"prs": {"<pr number>": [ids]}}`. An empty list delivers nothing;
    a PR the file does not name is refused."""

    catalogue_path: Path
    selections_path: Path
    solo_prompt_file: Path = Path("prompts/solo.md")
    deliver_prompt_file: Path = Path("prompts/conventions_deliver.md")
    enable_history: bool = False
    enable_zulip: bool = False
    enable_compare_client: bool = False


def parse_fixed_selections(raw: bytes, path: Path | str = "selections") -> dict[str, list[str]]:
    """`{case id or PR number: [convention ids]}` from a selections file's bytes.

    Only the two clean shapes are read: `{"prs": {...}}` with no other key, or a bare mapping of
    id lists. Anything beside the selection (a selection key's `ask_links`, provenance, counts) is
    refused, so a reviewer is never pointed at a file that carries the maintainer asks; so is a list
    that names a convention twice."""

    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected {{case_id: [ids]}} or {{'prs': {{pr: [ids]}}}}")
    if "prs" in data:
        if extra := sorted(set(data) - {"prs"}):
            raise ValueError(f"{path}: a selections file holds only 'prs', not {extra}; point the arm at the "
                             "exported oracle_selections.json, never at a selection key")
        data = data["prs"]
        if not isinstance(data, dict):
            raise ValueError(f"{path}: 'prs' must map each PR to a list of convention ids")
    for key, ids in data.items():
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"{path}: {key!r} must map to a list of convention ids")
        if len(set(ids)) != len(ids):
            raise ValueError(f"{path}: {key!r} names a convention more than once: {ids}")
    return data


def load_fixed_selections(path: Path) -> dict[str, list[str]]:
    return parse_fixed_selections(Path(path).read_bytes(), path)


def selection_for_case(selections: Mapping[str, list[str]], case_id: str, pr_number: int | None) -> list[str] | None:
    """The ids a `{case id or PR number: [ids]}` mapping names for a case, by case id first; None
    when it names neither."""

    for key in (case_id, None if pr_number is None else str(pr_number)):
        if key is not None and key in selections:
            return list(selections[key])
    return None


def fixed_selection_for(selections: Mapping[str, list[str]], pr: PRInput, path: Path | str = "selections") -> list[str]:
    """The ids `selections` names for `pr`; a missing PR is an error, never an empty selection."""

    ids = selection_for_case(selections, pr.case_id, pr.pr_number)
    if ids is None:
        raise ValueError(f"{path} names no selection for {pr.case_id} (PR {pr.pr_number}); "
                         "an explicit [] is how a file says a PR gets no conventions")
    return ids


@register_reviewer
class FixedConventionReviewer:
    name: ClassVar[str] = "conventions_fixed"
    design_version: ClassVar[str] = "conventions_fixed/1"
    config_class: ClassVar[type[FixedConventionsConfig]] = FixedConventionsConfig

    def __init__(self, config: FixedConventionsConfig):
        self.config = config

    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None:
        return None

    def selection_uses_workspace(self) -> bool:
        return False

    async def selection(self, pr: PRInput, ctx: CaseRuntime) -> ConventionSelectionResult:
        """The file's conventions for this PR, each found in the cutoff-gated catalogue; no model call."""

        config = self.config
        catalogue = await asyncio.to_thread(load_case_catalogue, config.catalogue_path, pr, ctx)
        entries = {entry.id: entry for entry in catalogue.entries}
        raw = await asyncio.to_thread(Path(config.selections_path).read_bytes)  # read once: parsed and digested
        ids = fixed_selection_for(parse_fixed_selections(raw, config.selections_path), pr, config.selections_path)
        if unknown := [i for i in ids if i not in entries]:
            raise ValueError(f"{config.selections_path}: {pr.case_id} selects {unknown}, not in the catalogue "
                             f"this PR's review may see (cut {catalogue.cutoff_at})")
        intermediate = [
            {"step": "select", "source": "fixed", "catalogue_cutoff_at": catalogue.cutoff_at,
             "catalogue_digest": catalogue.source_digest,
             "selections_digest": sha256_bytes(raw),
             "selected": [{"rank": n, "id": i} for n, i in enumerate(ids, 1)], "unknown_ids": []},
            {"step": "deliver", "mode": "raw_sentences", "delivered": ids}]
        return ConventionSelectionResult(intermediate=intermediate, delivered=[(i, _rule(entries[i])) for i in ids])

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review:
        return await review_with_conventions(pr, ctx, self.config, await self.selection(pr, ctx))
