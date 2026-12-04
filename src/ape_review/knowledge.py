"""Time-gated access to maintainer review history and the conventions induced from it.

Every query names the moment the reviewer stands at (`as_of`) and the PR under review
(`exclude_pr`). An item is visible only if it was created *and* last edited before `as_of`,
belongs to another PR, and does not reference the excluded PR. A convention catalogue is usable
only if it was cut before `as_of` and cites nothing from the excluded PR.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field

from ape_review.protocols import SearchHit, StudyRuntime
from ape_review.runtime import render_prompt
from ape_review.schema import StrictModel, sha256_json

ConventionKind = Literal["substantive", "naming", "formatting"]
#: `#12345`, `.../pull/12345`, `PR 12345`, `pr:12345`: how a text or a ref names a PR.
_PR_REFERENCE = re.compile(r"(?:#|/pull/|\bpr[\s:#/-]?)(\d{2,7})\b", re.IGNORECASE)


class ConventionEntry(StrictModel):
    id: str
    rule: str
    situation: str = ""
    #: None for a catalogue that never classified its rules (the frozen August catalogue).
    kind: ConventionKind | None = "substantive"
    source_refs: list[str] = Field(default_factory=list)
    latest_timestamp: str


class ConventionCatalogue(StrictModel):
    cutoff_at: str
    entries: list[ConventionEntry]
    source_digest: str


class HistoryExcerpt(StrictModel):
    ref_id: str
    pr_number: int
    source: Literal["inline_comment", "review_body", "issue_comment", "zulip"]
    author: str
    created_at: str
    updated_at: str | None = None
    path: str | None = None
    text: str


def parse_timestamp(value: str | datetime) -> datetime:
    """An aware UTC datetime; a naive value is read as UTC, an unparsable one is an error."""

    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def referenced_prs(text: str) -> list[int]:
    return [int(n) for n in _PR_REFERENCE.findall(text)]


def is_eligible(item_created_at: str, item_updated_at: str | None, item_pr: int | None, *,
                as_of: datetime, exclude_pr: int | None, referenced_prs: Sequence[int] = ()) -> bool:
    """True only for an item created and last edited before `as_of`, from another PR,
    that does not reference `exclude_pr`."""

    as_of = parse_timestamp(as_of)
    if parse_timestamp(item_created_at) >= as_of:
        return False
    if item_updated_at is not None and parse_timestamp(item_updated_at) >= as_of:
        return False
    if exclude_pr is None:
        return True
    return item_pr != exclude_pr and exclude_pr not in referenced_prs


def _require_as_of(as_of: datetime | None) -> datetime:
    if as_of is None:
        raise ValueError("history access needs an as_of cutoff; refusing an ungated read")
    return parse_timestamp(as_of)


def _excerpt_eligible(item: HistoryExcerpt, as_of: datetime, exclude_pr: int | None) -> bool:
    return is_eligible(item.created_at, item.updated_at, item.pr_number, as_of=as_of,
                       exclude_pr=exclude_pr, referenced_prs=referenced_prs(item.text))


def load_catalogue(path: Path, *, as_of: datetime | None, exclude_pr: int | None,
                   excerpts: Iterable[HistoryExcerpt] = ()) -> ConventionCatalogue:
    """A catalogue usable by a PR reviewed at `as_of`, or `ValueError` saying why it is not.

    Refused when cut at or after `as_of`, when an entry is dated at or after it, or when an
    entry cites `exclude_pr` -- by number in a ref, or through a ref to one of `excerpts`.
    """

    as_of = _require_as_of(as_of)
    catalogue = ConventionCatalogue.model_validate_json(Path(path).read_text(encoding="utf-8"))
    if parse_timestamp(catalogue.cutoff_at) >= as_of:
        raise ValueError(f"catalogue {path} is cut at {catalogue.cutoff_at}, not before {as_of.isoformat()}")
    by_ref = {item.ref_id: item for item in excerpts}
    for entry in catalogue.entries:
        if parse_timestamp(entry.latest_timestamp) >= as_of:
            raise ValueError(f"catalogue {path}: {entry.id} is dated {entry.latest_timestamp}, after the cutoff")
        cited = {n for ref in entry.source_refs for n in referenced_prs(ref)}
        cited |= {by_ref[ref].pr_number for ref in entry.source_refs if ref in by_ref}
        if exclude_pr is not None and exclude_pr in cited:
            raise ValueError(f"catalogue {path}: {entry.id} cites the PR under review (#{exclude_pr})")
        stale = [ref for ref in entry.source_refs
                 if ref in by_ref and not _excerpt_eligible(by_ref[ref], as_of, exclude_pr)]
        if stale:
            raise ValueError(f"catalogue {path}: {entry.id} cites items not visible at the cutoff: {stale}")
    return catalogue


class HistoryStore:
    """Maintainer review excerpts (inline comments, review bodies, PR/issue discussion, Zulip)."""

    def __init__(self, excerpts: Iterable[HistoryExcerpt]):
        self.excerpts = sorted(excerpts, key=lambda item: parse_timestamp(item.created_at))

    @classmethod
    def from_jsonl(cls, path: Path) -> HistoryStore:
        """The store in a JSONL file, parsed once per version of the file and then shared:
        every review session granted the same corpus reads one store, which no caller mutates."""

        stat = Path(path).stat()
        return _load_history(os.path.realpath(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def eligible_excerpts(self, *, as_of: datetime | None = None,
                          exclude_pr: int | None) -> list[HistoryExcerpt]:
        """Visible excerpts, oldest first."""

        as_of = _require_as_of(as_of)
        return [item for item in self.excerpts if _excerpt_eligible(item, as_of, exclude_pr)]

    def search(self, query: str, *, as_of: datetime | None = None, exclude_pr: int | None,
               limit: int = 20) -> list[SearchHit]:
        """Visible excerpts sharing the most query terms, most recent first among ties."""

        terms = set(re.findall(r"\w+", query.lower()))
        scored = []
        for item in self.eligible_excerpts(as_of=as_of, exclude_pr=exclude_pr):
            words = re.findall(r"\w+", item.text.lower())
            score = sum(words.count(term) for term in terms)
            if score:
                scored.append((score, parse_timestamp(item.created_at), item))
        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [SearchHit(source="zulip" if item.source == "zulip" else "history", ref_id=item.ref_id,
                          title=f"#{item.pr_number} {item.source}" + (f" on {item.path}" if item.path else ""),
                          snippet=item.text[:1200], timestamp=item.created_at,
                          metadata={"pr_number": item.pr_number, "author": item.author, "path": item.path})
                for _, _, item in scored[:limit]]

    def catalogue_for_cutoff(self, catalogue_path: Path, *, as_of: datetime | None = None,
                             exclude_pr: int | None) -> ConventionCatalogue:
        """`load_catalogue`, also refusing refs to this store's excerpts that are not visible."""

        return load_catalogue(catalogue_path, as_of=as_of, exclude_pr=exclude_pr, excerpts=self.excerpts)


@lru_cache(maxsize=8)
def _load_history(path: str, mtime_ns: int, size: int, inode: int) -> HistoryStore:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return HistoryStore(HistoryExcerpt.model_validate_json(line) for line in lines if line.strip())


# --- inducing a catalogue -------------------------------------------------------------------------


class ExtractedConvention(StrictModel):
    rule: str = Field(pattern=r"\S")
    situation: str = ""
    kind: ConventionKind = "substantive"
    source_refs: list[str] = Field(min_length=1)


class ExtractedConventions(StrictModel):
    conventions: list[ExtractedConvention]


def _excerpt_block(item: HistoryExcerpt) -> str:
    where = f" on `{item.path}`" if item.path else ""
    return f"### [{item.ref_id}] {item.created_at[:10]}, #{item.pr_number} {item.source}{where}\n\n{item.text.strip()}\n"


async def induce_catalogue(store: HistoryStore, ctx: StudyRuntime, *, cutoff_at: datetime,
                           exclude_pr: int | None = None,
                           prompt_file: Path = Path("prompts/conventions_extract.md"),
                           max_excerpts: int = 400) -> ConventionCatalogue:
    """Conventions extracted from the `max_excerpts` most recent excerpts visible at `cutoff_at`.

    An extracted convention keeps only its refs to those excerpts and is dropped without one, so
    the catalogue can only cite what the model was shown. Cached on the excerpts and prompt.
    """

    excerpts = store.eligible_excerpts(as_of=cutoff_at, exclude_pr=exclude_pr)[-max_excerpts:]
    shown = {item.ref_id: item for item in excerpts}
    digest = sha256_json([item.model_dump(mode="json") for item in excerpts])
    prompt = render_prompt(prompt_file, {"cutoff_at": parse_timestamp(cutoff_at).date().isoformat(),
                                         "excerpts": "\n".join(map(_excerpt_block, excerpts))})

    async def build() -> ConventionCatalogue:
        extracted = await ctx.agent("conventions_extract", prompt=prompt, output_type=ExtractedConventions)
        entries = []
        for item in extracted.conventions:
            refs = [ref for ref in dict.fromkeys(item.source_refs) if ref in shown]
            if not refs:
                continue
            latest = max(parse_timestamp(shown[ref].updated_at or shown[ref].created_at) for ref in refs)
            entries.append(ConventionEntry(id=f"C{len(entries) + 1:04d}", rule=item.rule,
                                           situation=item.situation, kind=item.kind,
                                           source_refs=refs, latest_timestamp=latest.isoformat()))
        return ConventionCatalogue(cutoff_at=parse_timestamp(cutoff_at).isoformat(), entries=entries,
                                   source_digest=digest)

    key = {"cutoff_at": parse_timestamp(cutoff_at).isoformat(), "exclude_pr": exclude_pr,
           "source_digest": digest, "prompt": prompt}
    return await ctx.cache("conventions_catalogue", key, build)

