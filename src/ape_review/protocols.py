"""Core runtime and verifier protocols decoupling Reviewers from APE and Lean internals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel, Field

from ape_review.schema import Review, StepTrace, StrictModel, VerifiedEdit

T = TypeVar("T", bound=BaseModel)

VerifyOutcome = Literal[
    "compiled",
    "compile_errors",
    "environment_failure",
    "timeout",
    "invalid_request",
    "tool_error",
]


class VerifyResult(StrictModel):
    """Result of a single Lean verification call (edit, as-is check, or snippet)."""

    mode: Literal["verified_edit", "as_is_compile_check", "snippet"]
    outcome: VerifyOutcome
    compiles: bool | None = None
    success: bool | None = None  # Explicitly None on as_is_compile_check!
    warrant: str | None = None
    error: str | None = None
    introduced_errors: list[str] = Field(default_factory=list)
    preexisting_errors: list[str] = Field(default_factory=list)
    introduced_warnings: list[str] = Field(default_factory=list)
    preexisting_warnings: list[str] = Field(default_factory=list)
    forbidden_axioms: list[str] = Field(default_factory=list)
    environment_note: str | None = None
    wall_seconds: float = 0.0


class ClientCompareResult(StrictModel):
    """Differential check of one Lean client snippet against base vs reviewed head."""

    status: Literal["compared", "inconclusive", "invalid_request", "tool_error"]
    base_compiles: bool | None = None
    head_compiles: bool | None = None
    base_errors: list[str] = Field(default_factory=list)
    head_errors: list[str] = Field(default_factory=list)
    reason: str | None = None


class LeanVerifier(Protocol):
    """Swappable Lean verification backend (cold process first; persistent server later)."""

    workspace_root: Path
    base_workspace_root: Path | None
    rebuilt_modules: frozenset[str]

    async def verify_edit(
        self,
        *,
        path: str,
        declaration: str | None = None,
        new_declaration: str | None = None,
        line_start: int | None = None,
        line_end: int | None = None,
        replacement: str | None = None,
        as_is: bool = False,
        check_axioms: bool = True,
    ) -> VerifyResult: ...

    async def verify_snippet(
        self,
        *,
        code: str,
        check_axioms: bool = True,
    ) -> VerifyResult: ...

    async def compare_client(
        self,
        *,
        code: str,
    ) -> ClientCompareResult: ...


class SearchHit(StrictModel):
    source: Literal["history", "zulip", "declaration"]
    ref_id: str
    title: str = ""
    snippet: str
    timestamp: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class StudyRuntime(Protocol):
    """Study-level runtime passed to Reviewer.prepare()."""

    async def cache(self, name: str, key: Any, build: Callable[[], Awaitable[T]]) -> T: ...

    async def agent(
        self,
        step: str,
        *,
        prompt: str,
        output_type: type[T],
        system_prompt: str = "",
        files: dict[str, str] | None = None,
        role: str = "default",
    ) -> T: ...


class CaseRuntime(Protocol):
    """Per-PR runtime passed to Reviewer.review()."""

    generation_id: str
    cutoff_at: datetime | None
    workspace_root: Path | None
    verified_edits: list[VerifiedEdit]
    trace: list[StepTrace]

    @property
    def lean(self) -> LeanVerifier: ...

    async def agent(
        self,
        step: str,
        *,
        prompt: str,
        output_type: type[T],
        system_prompt: str = "",
        tools: Sequence[str] = (),
        use_workspace: bool = False,
        files: dict[str, str] | None = None,
        role: str = "default",
    ) -> T: ...

    async def cache(self, name: str, key: Any, build: Callable[[], Awaitable[T]]) -> T: ...

    async def shared_agent(
        self,
        name: str,
        key: Any,
        step: str,
        *,
        prompt: str,
        output_type: type[T],
        system_prompt: str = "",
        role: str = "default",
    ) -> T:
        """`agent`, run once for every generation of the same model, scaffold, case and sample
        that asks with the same `key` and prompt; the others reuse its answer."""
        ...

    def load_parent_review(self) -> Review:
        """Load the accepted parent Review when this arm wraps an earlier arm."""
        ...
