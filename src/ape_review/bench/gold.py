"""Maintainer-ask references, sampling strata and the frozen case loader.

The only module that reads gold. It lives in `ape_review.bench`, which nothing in the core tool
imports (enforced by `tests/ape_review/test_isolation_and_lints.py`), so a reviewer can run with
the reference physically unavailable.

A reference is a production step of its own: only a completed reference can establish that a PR
has zero asks. A case with no reference is therefore refused, never scored as quiet.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import Field, ValidationError, model_validator

from ape_review.schema import PRInput, StrictModel, sha256_bytes


class GoldError(ValueError):
    """A reference, strata or case file is missing, malformed or inconsistent."""


class MaintainerAsk(StrictModel):
    """One change a maintainer asked the author to make, as agreed by the reference readers."""

    ask_id: str = Field(min_length=1)
    path: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    text: str = Field(pattern=r"\S")
    is_inline: bool = True
    reviewer_id: str = ""
    source_event_id: str | None = None


class GoldReference(StrictModel):
    """The completed reference for one case. An empty `asks` list is a quiet PR."""

    case_id: str = Field(min_length=1)
    pr_number: int
    asks: list[MaintainerAsk] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ask_ids(self) -> GoldReference:
        ids = [ask.ask_id for ask in self.asks]
        if len(set(ids)) != len(ids):
            raise ValueError(f"{self.case_id}: duplicate ask ids {sorted(ids)}")
        return self

    @property
    def is_quiet(self) -> bool:
        return not self.asks


class StratumMeta(StrictModel):
    """Reporting metadata for one case: which draw it came from and what has been read of it."""

    case_id: str = Field(min_length=1)
    pr_number: int
    stratum: Literal["main", "ai_enriched"]
    ai_evidence: bool = False
    exposure: Literal["unseen", "gold_read", "worked_example", "pilot_run"] = "unseen"
    created_month: str = ""


#: Keys that carry reference or reporting data and must never reach a reviewer's input.
GOLD_KEYS = frozenset({
    "asks", "gold", "reference", "references", "maintainer_asks", "feedback", "review_comments",
    "ai_evidence", "ai_authored", "exposure", "stratum", "author", "author_hash", "metadata",
})

M = TypeVar("M", bound=StrictModel)


def _read_jsonl(path: Path) -> Iterable[tuple[int, dict[str, Any]]]:
    path = Path(path)
    if not path.is_file():
        raise GoldError(f"{path} does not exist")
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GoldError(f"{path}:{number}: not JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise GoldError(f"{path}:{number}: expected an object, got {type(row).__name__}")
        yield number, row


def _load_keyed(path: Path, cls: type[M]) -> dict[str, M]:
    loaded: dict[str, M] = {}
    for number, row in _read_jsonl(path):
        try:
            item = cls.model_validate(row)
        except ValidationError as exc:
            raise GoldError(f"{path}:{number}: not a valid {cls.__name__}: {exc}") from exc
        case_id = item.case_id  # type: ignore[attr-defined]
        if case_id in loaded:
            raise GoldError(f"{path}:{number}: duplicate case {case_id!r}")
        loaded[case_id] = item
    return loaded


def load_gold_references(path: Path) -> dict[str, GoldReference]:
    """References by case id, from a JSONL file of `GoldReference` objects."""
    return _load_keyed(path, GoldReference)


def load_strata(path: Path) -> dict[str, StratumMeta]:
    """Strata by case id, from a JSONL file of `StratumMeta` objects."""
    return _load_keyed(path, StratumMeta)


def require_references(case_ids: Iterable[str], gold: dict[str, GoldReference]) -> None:
    """Refuse scoring when any case lacks a completed reference."""
    missing = sorted(set(case_ids) - set(gold))
    if missing:
        raise GoldError(f"no reference for {len(missing)} case(s), so they cannot be scored: {missing}")


def load_cases(
    cases_jsonl: Path,
    *,
    expected_sha256: str | None = None,
    pr_numbers: Sequence[int] | None = None,
) -> list[PRInput]:
    """The frozen reviewer inputs, checked against their digest and free of gold.

    A row carrying any of `GOLD_KEYS` is refused rather than stripped: a case file with gold in
    it was built wrongly and should be rebuilt, not repaired on read. Any other unknown key is
    refused by `PRInput` itself. `pr_numbers` selects cases and must all be present.
    """
    cases_jsonl = Path(cases_jsonl)
    if not cases_jsonl.is_file():
        raise GoldError(f"{cases_jsonl} does not exist")
    if expected_sha256 is not None:
        actual = sha256_bytes(cases_jsonl.read_bytes())
        if actual != expected_sha256:
            raise GoldError(f"{cases_jsonl} has sha256 {actual}, expected {expected_sha256}")

    cases: list[PRInput] = []
    for number, row in _read_jsonl(cases_jsonl):
        leaked = sorted(GOLD_KEYS & row.keys())
        if leaked:
            raise GoldError(f"{cases_jsonl}:{number}: reviewer input carries gold keys {leaked}")
        try:
            cases.append(PRInput.model_validate(row))
        except ValidationError as exc:
            raise GoldError(f"{cases_jsonl}:{number}: not a valid PRInput: {exc}") from exc

    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise GoldError(f"{cases_jsonl}: duplicate case ids")
    if pr_numbers is None:
        return cases
    wanted = set(pr_numbers)
    absent = sorted(wanted - {case.pr_number for case in cases})
    if absent:
        raise GoldError(f"{cases_jsonl}: no case for PR(s) {absent}")
    return [case for case in cases if case.pr_number in wanted]
