"""Solo review, told which conventions from earlier maintainer reviews may apply to this diff.

Three steps: a selector ranks the catalogue's conventions by applicability to the diff; in the
filtered modes a second pass judges each one against the code; the review step is the solo
prompt followed by the delivered conventions (`prompts/conventions_deliver.md`). The selector's
order is the rank and is never re-sorted. The catalogue must be cut before this PR's cutoff and
cite nothing from the PR.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from ape_review.knowledge import ConventionCatalogue, ConventionEntry, load_catalogue
from ape_review.protocols import CaseRuntime, StudyRuntime
from ape_review.reviewers.base import register_reviewer
from ape_review.reviewers.solo import SoloSubmission, optional_tools
from ape_review.runtime import assemble_review, pr_prompt_values, render_prompt
from ape_review.schema import PRInput, Review, StrictModel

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
        path = self.config.catalogue_path
        if path is None:
            raise ValueError("the conventions reviewer needs a catalogue_path")
        if ctx.cutoff_at is None:  # a live PR: no future to leak
            return ConventionCatalogue.model_validate_json(Path(path).read_text(encoding="utf-8"))
        return load_catalogue(path, as_of=ctx.cutoff_at, exclude_pr=pr.pr_number)

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review:
        config, values = self.config, pr_prompt_values(pr)
        catalogue = self.catalogue(pr, ctx)
        entries = {entry.id: entry for entry in catalogue.entries}

        # The delivery modes share their selection: one select step per model, scaffold, case and sample.
        selection = await ctx.shared_agent(
            "conventions_select", {"catalogue_digest": catalogue.source_digest,
                                   "catalogue_cutoff_at": catalogue.cutoff_at, "max_selected": SELECTION_POOL},
            "select", output_type=ConventionSelection, prompt=render_prompt(
                config.select_prompt_file, {**values, "max_selected": SELECTION_POOL,
                                            "catalogue": "\n".join(map(_rule, catalogue.entries))}))
        ranked = _ranked(selection, entries)
        intermediate = [{"step": "select", "catalogue_cutoff_at": catalogue.cutoff_at,
                         "catalogue_digest": catalogue.source_digest,
                         "selected": [{"rank": n, "id": item.id, "why": item.why} for n, item in enumerate(ranked, 1)],
                         "unknown_ids": [item.id for item in selection.selected if item.id not in entries]}]

        if config.delivery_mode == "raw_sentences":
            delivered = [(item.id, _rule(entries[item.id])) for item in ranked]
        else:
            verdicts = await self._filter(ranked, entries, values, ctx)
            intermediate.append({"step": "filter", "verdicts": [verdicts[item.id].model_dump() for item in ranked]})
            dropped = {"followed": config.drop_followed, "unresolved": config.drop_unresolved, "suspected": False}
            kept = [item for item in ranked if not dropped[verdicts[item.id].status]]
            if config.delivery_mode == "ranked_cap":
                kept = kept[:config.max_conventions]
            delivered = [(item.id, _note(entries[item.id], verdicts[item.id])) for item in kept]
        intermediate.append({"step": "deliver", "mode": config.delivery_mode, "delivered": [i for i, _ in delivered]})

        prompt = render_prompt(config.solo_prompt_file, values)
        if delivered:
            prompt += "\n\n" + render_prompt(config.deliver_prompt_file,
                                             {"conventions": "\n".join(text for _, text in delivered)})
        submission = await ctx.agent("review", prompt=prompt, output_type=SoloSubmission,
                                     tools=optional_tools(config), use_workspace=True)
        return assemble_review(pr, ctx, message=submission.message, intermediate=intermediate,
                               findings=[item.to_finding() for item in submission.findings])

    async def _filter(self, ranked, entries, values, ctx) -> dict[str, ConventionVerdict]:
        """One verdict per ranked convention; one the pass did not return counts as unresolved."""

        if not ranked:
            return {}
        report = await ctx.agent("filter", output_type=ConventionVerdicts, use_workspace=True, prompt=render_prompt(
            self.config.filter_prompt_file, {**values, "conventions": "\n".join(_rule(entries[i.id]) for i in ranked)}))
        given: dict[str, ConventionVerdict] = {}
        for verdict in report.verdicts:
            given.setdefault(verdict.id, verdict)
        return {item.id: given.get(item.id) or ConventionVerdict(id=item.id, status="unresolved",
                                                                 why="The filter pass returned no verdict.")
                for item in ranked}
