"""One revision turn over an accepted parent review, with the edits its draft left unused.

The parent is the standalone solo arm's accepted review, loaded rather than regenerated, so a
reconciled review and its equal-budget control (`ordinary_reread_control`: the same turn over
the same draft, with every evidence and instruction section of the prompt off) differ only in
what the turn is shown.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from pydantic import Field

from ape_review.protocols import CaseRuntime, StudyRuntime
from ape_review.reviewers.base import register_reviewer
from ape_review.reviewers.solo import SoloFindingInput, anchored_target
from ape_review.runtime import assemble_review, pr_prompt_values, render_prompt
from ape_review.schema import Finding, PRInput, Review, StrictModel, VerifiedEdit


class ReconcileConfig(StrictModel):
    prompt_file: Path = Path("prompts/reconcile.md")
    surface_dropped_edits: bool = True
    require_minimal_fallbacks: bool = True
    verify_negative_claims: bool = False
    ordinary_reread_control: bool = False


class EditCitingFindingInput(SoloFindingInput):
    edit_id: str | None = Field(default=None, description="The compiled edit this finding rests on, if any.")


class ReconciledFindingInput(EditCitingFindingInput):
    fallback: str | None = Field(default=None, description="The smallest change that still addresses the concern.")


class ReconcileSubmission(StrictModel):
    findings: list[ReconciledFindingInput] = Field(description="Most important first; empty when nothing needs to change.")
    message: str = Field(default="", description="A short overall note to the author; may be empty.")


class EditCitingSubmission(StrictModel):
    findings: list[EditCitingFindingInput] = Field(description="Most important first; empty when nothing needs to change.")
    message: str = Field(default="", description="A short overall note to the author; may be empty.")


class RereadSubmission(StrictModel):
    findings: list[SoloFindingInput] = Field(description="Most important first; empty when nothing needs to change.")
    message: str = Field(default="", description="A short overall note to the author; may be empty.")


def submission_type(config: ReconcileConfig) -> type[StrictModel]:
    """The answer schema the turn is given: a field exists only when the prompt asks for it.

    The reread control answers in the draft's own shape (no `fallback`, no `edit_id`), so its
    schema cannot invite a fallback or an edit id the treatment's prompt alone asks for; without
    minimal fallbacks the treatment keeps `edit_id` and drops `fallback`."""

    if config.ordinary_reread_control:
        return RereadSubmission
    return ReconcileSubmission if config.require_minimal_fallbacks else EditCitingSubmission


def _compiled(edit: VerifiedEdit) -> bool:
    return edit.ok and edit.outcome == "compiled"


def _cites(finding: Finding, edit: VerifiedEdit) -> bool:
    """A finding uses an edit when it carries its patch or id, or targets lines the edit changed."""

    if finding.patch == edit.patch or edit.edit_id in finding.evidence:
        return True
    target = finding.target
    if target.path != edit.path or target.line_start is None or edit.line_start is None:
        return False
    return target.line_start <= (edit.line_end or edit.line_start) and edit.line_start <= (target.line_end or target.line_start)


def dropped_edits(parent: Review) -> list[VerifiedEdit]:
    """Compiled edits from the parent's session that none of its findings uses."""

    return [e for e in parent.verified_edits if _compiled(e) and not any(_cites(f, e) for f in parent.findings)]


def _span(path: str | None, start: int | None, end: int | None) -> str:
    if path is None:
        return "PR-level"
    return f"`{path}`" + (f" lines {start}–{end or start}" if start else "")


def _draft(parent: Review) -> str:
    items = [f"{n}. {_span(f.target.path, f.target.line_start, f.target.line_end)}\n"
             f"   Claim: {f.claim}\n   Suggested fix: {f.suggested_fix}" for n, f in enumerate(parent.findings, 1)]
    note = f"\n\nOverall note: {parent.message}" if parent.message.strip() else ""
    return ("\n".join(items) if items else "(no findings)") + note


def _edit(edit: VerifiedEdit) -> str:
    where = _span(edit.path, edit.line_start, edit.line_end)
    decl = f", declaration `{edit.declaration}`" if edit.declaration else ""
    return f"- `{edit.edit_id}` in {where}{decl}:\n\n````diff\n{edit.patch.rstrip()}\n````"


@register_reviewer
class ReconciledReviewer:
    name: ClassVar[str] = "reconciled"
    design_version: ClassVar[str] = "reconciled/1"
    config_class: ClassVar[type[ReconcileConfig]] = ReconcileConfig

    def __init__(self, config: ReconcileConfig):
        self.config = config

    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None:
        return None

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review:
        config, parent = self.config, ctx.load_parent_review()
        if parent.case_id != pr.case_id:
            raise ValueError(f"parent review is for {parent.case_id}, not {pr.case_id}")
        control = config.ordinary_reread_control
        surfaced = [] if control or not config.surface_dropped_edits else dropped_edits(parent)
        flags = {"surface_dropped_edits": bool(surfaced),
                 "require_minimal_fallbacks": config.require_minimal_fallbacks and not control,
                 "verify_negative_claims": config.verify_negative_claims and not control}
        prompt = render_prompt(config.prompt_file, flags=flags, values={
            **pr_prompt_values(pr), "draft": _draft(parent), "dropped_edits": "\n\n".join(map(_edit, surfaced))})
        submission = await ctx.agent("reconcile", prompt=prompt, output_type=submission_type(config),
                                     use_workspace=flags["verify_negative_claims"])

        compiled = {e.edit_id: e for e in parent.verified_edits if _compiled(e)}
        findings = []
        for item in submission.findings:
            edit = compiled.get(getattr(item, "edit_id", None) or "")
            findings.append(Finding(
                target=anchored_target(item.path, item.line_start, item.line_end), claim=item.claim,
                suggested_fix=item.suggested_fix, fallback=getattr(item, "fallback", None),
                patch=edit.patch if edit else None, verification="compiled" if edit else "unchecked",
                evidence=[edit.edit_id] if edit else []))
        edits = {e.edit_id: e for e in [*parent.verified_edits, *ctx.verified_edits]}
        intermediate = [
            {"step": "parent", "generation_id": parent.generation_id, "findings": len(parent.findings),
             "verified_edits": len(parent.verified_edits)},
            {"step": "reconcile", "mode": "ordinary_reread" if control else "reconcile",
             "surfaced_edits": [e.edit_id for e in surfaced]}]
        return assemble_review(pr, ctx, findings=findings, message=submission.message,
                               intermediate=intermediate, verified_edits=list(edits.values()))
