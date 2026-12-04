"""Reviewer protocol and explicit registry."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel

from ape_review.protocols import CaseRuntime, StudyRuntime
from ape_review.schema import PRInput, Review


class Reviewer(Protocol):
    """Protocol implemented by every reviewing strategy."""

    name: ClassVar[str]
    design_version: ClassVar[str]
    config_class: ClassVar[type[BaseModel]]
    config: BaseModel

    async def prepare(self, cases: Sequence[PRInput], ctx: StudyRuntime) -> None: ...

    async def review(self, pr: PRInput, ctx: CaseRuntime) -> Review: ...


_REVIEWERS: dict[str, type[Any]] = {}


def register_reviewer(cls: type[Any]) -> type[Any]:
    name = getattr(cls, "name", None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Reviewer class {cls.__name__} must define a non-empty class attribute `name`")
    if name in _REVIEWERS and _REVIEWERS[name] is not cls:
        raise ValueError(f"Reviewer {name!r} is already registered by {_REVIEWERS[name].__name__}")
    _REVIEWERS[name] = cls
    return cls


def get_reviewer_class(name: str) -> type[Any]:
    if name not in _REVIEWERS:
        raise KeyError(f"Unknown reviewer {name!r}. Registered: {sorted(_REVIEWERS)}")
    return _REVIEWERS[name]


def build_reviewer(name: str, config: dict[str, Any] | None = None) -> Any:
    cls = get_reviewer_class(name)
    validated = cls.config_class.model_validate(config or {})
    return cls(validated)


def list_reviewers() -> list[str]:
    return sorted(_REVIEWERS)
