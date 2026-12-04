"""Gold-free domain data models for PR inputs, author-facing reviews, and verification traces."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def canonical_json_bytes(value: Any) -> bytes:
    """Deterministic UTF-8 JSON encoding for content-addressed digests."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical_json_bytes(value))


class TextProvenance(StrictModel):
    text: str = ""
    status: Literal[
        "live",
        "review_time_verified",
        "current_unverified",
        "withheld",
        "absent",
    ] = "live"


class FileChange(StrictModel):
    path: str = Field(min_length=1)
    status: Literal["added", "modified", "deleted", "renamed"]
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    old_path: str | None = None


class PRInput(StrictModel):
    """Everything a Reviewer is permitted to observe. Strictly gold-free."""

    case_id: str = Field(min_length=1)
    pr_number: int | None = None
    base_sha: str = Field(min_length=1)
    reviewed_head_sha: str = Field(min_length=1)
    patch_sha256: str = Field(min_length=1)
    title: TextProvenance
    description: TextProvenance
    diff: str
    changed_files: list[FileChange]


class Target(StrictModel):
    """Location of a finding. `path=None` represents a PR-level finding."""

    path: str | None = Field(default=None, pattern=r"\S")
    line_start: int | None = Field(default=None, strict=True, ge=1)
    line_end: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def _validate_span(self) -> Target:
        if self.line_start is not None and self.path is None:
            raise ValueError("line_start requires a non-null path")
        if self.line_end is not None:
            if self.line_start is None:
                raise ValueError("line_end requires line_start")
            if self.line_end < self.line_start:
                raise ValueError("line_end must be >= line_start")
        return self


class Finding(StrictModel):
    """One ordered author-facing finding.

    Solo reviewers emit only (target, claim, suggested_fix). Optional fields are populated
    only by explicit treatment reviewers or mechanical harness verification.
    """

    target: Target = Field(default_factory=Target)
    claim: str = Field(pattern=r"\S")
    suggested_fix: str = Field(pattern=r"\S")
    fallback: str | None = None
    patch: str | None = None
    verification: Literal["compiled", "failed", "unchecked", "not_applicable"] = "unchecked"
    evidence: list[str] = Field(default_factory=list)


class VerifiedEdit(StrictModel):
    """One harness-captured record of a `lean_verify_edit` invocation."""

    edit_id: str
    path: str
    declaration: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    patch: str
    line_delta: int = 0
    outcome: Literal["compiled", "compile_errors", "environment_failure", "timeout", "invalid_request", "tool_error"]
    ok: bool
    introduced_errors: list[str] = Field(default_factory=list)
    preexisting_errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    forbidden_axioms: list[str] = Field(default_factory=list)


class StepTrace(StrictModel):
    """Execution telemetry for one agent or tool step inside a review."""

    step: str
    model: str | None = None
    scaffold: str | None = None
    prompt_sha256: str | None = None
    tools: list[str] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    wall_seconds: float = 0.0
    #: The generation whose run of this step was reused (its answer, at no cost here); None if run here.
    reused_from: str | None = None


class Review(StrictModel):
    """Accepted output of a Reviewer on one PRInput."""

    case_id: str
    generation_id: str
    message: str = ""
    findings: list[Finding] = Field(default_factory=list)
    verified_edits: list[VerifiedEdit] = Field(default_factory=list)
    intermediate: list[dict[str, Any]] = Field(default_factory=list)
    trace: list[StepTrace] = Field(default_factory=list)
