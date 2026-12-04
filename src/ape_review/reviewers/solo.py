"""The baseline: one agent reviews the PR like a Mathlib maintainer, with the core tools."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from pydantic import Field

from ape_review.protocols import CaseRuntime, StudyRuntime
from ape_review.reviewers.base import register_reviewer
from ape_review.runtime import assemble_review, pr_prompt_values, render_prompt
from ape_review.schema import Finding, PRInput, Review, StrictModel, Target


class SoloConfig(StrictModel):
    prompt_file: Path = Path("prompts/solo.md")
    enable_history: bool = False
    enable_zulip: bool = False
    enable_compare_client: bool = False


class SoloFindingInput(StrictModel):
    """One finding as the model submits it: where, why, and what to change."""

    path: str | None = Field(default=None, description="File in the reviewed head; omit for a PR-level finding.")
    line_start: int | None = Field(default=None, description="First line in the reviewed head.")
    line_end: int | None = Field(default=None, description="Last line in the reviewed head.")
    claim: str = Field(pattern=r"\S", description="Why the author should change this.")
    suggested_fix: str = Field(pattern=r"\S", description="What to ask the author to change, or the question to ask.")

    def to_finding(self) -> Finding:
        return Finding(target=anchored_target(self.path, self.line_start, self.line_end),
                       claim=self.claim, suggested_fix=self.suggested_fix)


class SoloSubmission(StrictModel):
    findings: list[SoloFindingInput] = Field(description="Most important first; empty when nothing needs to change.")
    message: str = Field(default="", description="A short overall note to the author; may be empty.")


def anchored_target(path: str | None, line_start: int | None, line_end: int | None) -> Target:
    """The most precise valid target; a bad span degrades to the file, then to the PR, never dropping the finding."""

    path = path.strip() if path and path.strip() else None
    for candidate in ({"path": path, "line_start": line_start, "line_end": line_end},
                      {"path": path, "line_start": line_start}, {"path": path}):
        try:
            return Target(**candidate)
        except ValueError:
            continue
    return Target()


def optional_tools(config) -> list[str]:
    """The ablatable tools a config's `enable_*` flags switch on, beyond the core workspace set."""

    toggles = {"history_search": config.enable_history, "zulip_search": config.enable_zulip,
               "lean_compare_client": config.enable_compare_client}
    return [name for name, on in toggles.items() if on]


@register_reviewer
class SoloReviewer:
    name: ClassVar[str] = "solo"
    design_version: ClassVar[str] = "solo/1"
    config_class: ClassVar[type[SoloConfig]] = SoloConfig

    def __init__(self, config: SoloConfig):
        self.config = config

    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None:
        return None

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review:
        submission = await ctx.agent(
            "review", prompt=render_prompt(self.config.prompt_file, pr_prompt_values(pr)),
            output_type=SoloSubmission, tools=optional_tools(self.config), use_workspace=True)
        return assemble_review(pr, ctx, message=submission.message,
                               findings=[item.to_finding() for item in submission.findings])
