"""Reviewer tools: the registry, one session's state, and MCP registration.

A `ToolSession` holds what a reviewer's tools share for one PR: the Lean verifier, the record
of every edit it tried (`verified_edits`), and the retrieval gate -- a mandatory cutoff and
the PR under review excluded from every search. Every call, refused or failed included, writes
one trace row.
"""

from __future__ import annotations

import inspect
import os
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from ape.toolkits.code.lean.lean_parser import extract_proof_blocks

from ape_review.protocols import LeanVerifier, SearchHit
from ape_review.schema import VerifiedEdit
from ape_review.verifier import EditRequestError, normalize_rel_path, prepare_edit

TOOL_NAMES = frozenset({"lean_verify_edit", "lean_verify", "lean_compare_client",
                        "declaration_search", "history_search", "zulip_search"})
MAX_HITS = 8
MAX_RESULT_CHARS = 6000

SearchFn = Callable[..., Awaitable[list[SearchHit]] | list[SearchHit]]
"""`(query, *, cutoff_at, exclude_pr, limit) -> list[SearchHit]`, sync or async."""


# --- declaration search --------------------------------------------------------------------

_DECL_KEYWORDS = r"(?:theorem|lemma|def|abbrev|instance|structure|class|inductive|axiom|opaque)"
_IDENT_TAIL = r"(?![\w'!?])"


@lru_cache(maxsize=16)
def _lean_files(root: str) -> tuple[str, ...]:
    """Every `.lean` file under `root`, symlinked directories followed, hidden ones skipped."""

    found = []
    for directory, dirnames, filenames in os.walk(root, followlinks=True):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        found += [os.path.relpath(os.path.join(directory, f), root) for f in sorted(filenames)
                  if f.endswith(".lean")]
    return tuple(found)


def search_declarations(
    workspace_root: Path,
    query: str,
    *,
    changed_files: Sequence[str] = (),
    limit: int = MAX_HITS,
) -> list[SearchHit]:
    """Where a declaration is defined in the reviewed workspace, by full name.

    `query` is one identifier, matched as given (Unicode and subscripts included) against
    each declaration's namespaced full name or a dotted suffix of it. The PR's changed files
    are searched first and marked `in_pr`. A hit always reports the declaration's full name.
    """

    name = query.strip().strip("`").removeprefix("_root_.")
    if not name or re.search(r"\s", name):
        raise ValueError("give one declaration name, not prose")
    leaf = name.rsplit(".", 1)[-1]
    pattern = re.compile(rf"(?m)^.*\b{_DECL_KEYWORDS}\s+[^\s:(]*{re.escape(leaf)}{_IDENT_TAIL}")
    changed = [normalize_rel_path(p) for p in changed_files if p.endswith(".lean")]
    ordered = dict.fromkeys(changed + list(_lean_files(str(workspace_root))))
    hits: list[SearchHit] = []
    for rel in ordered:
        try:
            text = (workspace_root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if leaf not in text or not pattern.search(text):
            continue
        for decl in extract_proof_blocks(text):
            full = decl.fullname or ""
            if full != name and not full.endswith("." + name):
                continue
            line = text.count("\n", 0, decl.header_span[0]) + 1
            header = text[decl.header_span[0]:decl.header_span[1]].strip()
            hits.append(SearchHit(
                source="declaration", ref_id=f"{rel}:{line}", title=full, snippet=header[:400],
                metadata={"path": rel, "line": line, "full_name": full, "kind": decl.kind,
                          "in_pr": rel in changed}))
            if len(hits) >= limit:
                return hits
    return hits


# --- session -------------------------------------------------------------------------------

def _timestamp(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _after(stamp: datetime, cutoff: datetime) -> bool:
    if (stamp.tzinfo is None) != (cutoff.tzinfo is None):
        stamp, cutoff = stamp.replace(tzinfo=None), cutoff.replace(tzinfo=None)
    return stamp > cutoff


def _render_hits(hits: Sequence[SearchHit]) -> tuple[list[dict[str, Any]], bool]:
    """Hits as dicts, snippets cut so the whole result stays within `MAX_RESULT_CHARS`."""

    budget, rendered = MAX_RESULT_CHARS, []
    for hit in hits:
        if budget <= 0:
            return rendered, True
        item = hit.model_dump()
        item["snippet"] = hit.snippet[:budget]
        budget -= len(item["snippet"]) + len(hit.title)
        rendered.append(item)
        if len(hit.snippet) > len(item["snippet"]):
            return rendered, True
    return rendered, False


@dataclass
class ToolSession:
    """The tools' shared state for one review of one PR."""

    verifier: LeanVerifier | None = None
    cutoff_at: datetime | None = None
    exclude_pr: int | None = None
    history_search_fn: SearchFn | None = None
    zulip_search_fn: SearchFn | None = None
    changed_files: Sequence[str] = ()
    trace_hook: Callable[[dict[str, Any]], None] | None = None
    verified_edits: list[VerifiedEdit] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)

    async def _traced(self, tool: str, args: dict[str, Any], call: Callable[[], Awaitable[dict[str, Any]]]):
        """Run one tool call; whatever happens, record one trace row and return a dict."""

        started = time.monotonic()
        try:
            result = await call()
        except Exception as exc:  # noqa: BLE001 -- a tool reports its failure, it never raises
            result = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
        row = {"tool": tool, "args": args, "success": result.get("success"),
               "outcome": result.get("outcome") or result.get("status"), "error": result.get("error"),
               "result_ids": result.get("result_ids", []),
               "cutoff_at": self.cutoff_at.isoformat() if self.cutoff_at else None,
               "exclude_pr": self.exclude_pr, "wall_seconds": round(time.monotonic() - started, 3)}
        self.trace.append(row)
        if self.trace_hook is not None:
            self.trace_hook(row)
        return result

    # Lean ------------------------------------------------------------------------------

    async def lean_verify_edit(self, path: str, declaration: str | None = None,
                               new_declaration: str | None = None, line_start: int | None = None,
                               line_end: int | None = None, replacement: str | None = None,
                               as_is: bool = False) -> dict[str, Any]:
        args = {"path": path, "declaration": declaration, "new_declaration": new_declaration,
                "line_start": line_start, "line_end": line_end, "replacement": replacement, "as_is": as_is}

        async def call() -> dict[str, Any]:
            result = await self.verifier.verify_edit(**args)
            if not as_is:
                self._record_edit(args, result)
            return result.model_dump(exclude_none=True)

        return await self._traced("lean_verify_edit", args, call)

    def _record_edit(self, args: dict[str, Any], result) -> None:
        """Append the attempt to `verified_edits`. A compile check without an edit is not one."""

        try:
            edit = prepare_edit(self.verifier.workspace_root, **args)
            path, patch, delta = edit.rel_path, edit.patch, edit.line_delta
            line_start, line_end = edit.line_start, edit.line_end
        except (EditRequestError, OSError):
            path, patch, delta = normalize_rel_path(args["path"] or ""), "", 0
            line_start, line_end = args["line_start"], args["line_end"]
        self.verified_edits.append(VerifiedEdit(
            edit_id=f"edit-{len(self.verified_edits) + 1}", path=path,
            declaration=args["declaration"], line_start=line_start, line_end=line_end,
            patch=patch, line_delta=delta, outcome=result.outcome, ok=result.outcome == "compiled",
            introduced_errors=result.introduced_errors, preexisting_errors=result.preexisting_errors,
            warnings=result.introduced_warnings, forbidden_axioms=result.forbidden_axioms))

    async def lean_verify(self, code: str) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return (await self.verifier.verify_snippet(code=code)).model_dump(exclude_none=True)

        return await self._traced("lean_verify", {"code": code}, call)

    async def lean_compare_client(self, code: str) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            return (await self.verifier.compare_client(code=code)).model_dump(exclude_none=True)

        return await self._traced("lean_compare_client", {"code": code}, call)

    # search ----------------------------------------------------------------------------

    async def declaration_search(self, query: str, limit: int = MAX_HITS) -> dict[str, Any]:
        async def call() -> dict[str, Any]:
            hits = search_declarations(self.verifier.workspace_root, query,
                                       changed_files=self.changed_files, limit=min(limit, MAX_HITS))
            return self._search_result(hits)

        return await self._traced("declaration_search", {"query": query, "limit": limit}, call)

    async def history_search(self, query: str, limit: int = MAX_HITS) -> dict[str, Any]:
        return await self._gated_search("history_search", self.history_search_fn, query, limit)

    async def zulip_search(self, query: str, limit: int = MAX_HITS) -> dict[str, Any]:
        return await self._gated_search("zulip_search", self.zulip_search_fn, query, limit)

    async def _gated_search(self, tool: str, search: SearchFn | None, query: str, limit: int) -> dict[str, Any]:
        """A corpus read under the gate: no cutoff, no read; nothing after it or undated, nothing
        of this PR."""

        async def call() -> dict[str, Any]:
            if self.cutoff_at is None:
                return {"success": False, "error": "no retrieval cutoff"}
            if search is None:
                return {"success": False, "error": f"{tool} has no corpus configured"}
            hits = search(query, cutoff_at=self.cutoff_at, exclude_pr=self.exclude_pr,
                          limit=min(limit, MAX_HITS))
            hits = await hits if inspect.isawaitable(hits) else hits
            kept = [hit for hit in hits if not self._leaks(hit)]
            return self._search_result(kept[:MAX_HITS], dropped=len(hits) - len(kept))

        return await self._traced(tool, {"query": query, "limit": limit}, call)

    def _leaks(self, hit: SearchHit) -> bool:
        """After the cutoff, undated (or unparseable) and so not provably before it, or this PR's."""
        stamp = _timestamp(hit.timestamp)
        late = stamp is None or _after(stamp, self.cutoff_at)
        own = self.exclude_pr is not None and hit.metadata.get("pr_number") == self.exclude_pr
        return late or own

    @staticmethod
    def _search_result(hits: Sequence[SearchHit], dropped: int = 0) -> dict[str, Any]:
        rendered, truncated = _render_hits(hits)
        result = {"success": True, "count": len(rendered), "results": rendered, "truncated": truncated,
                  "result_ids": [hit.ref_id for hit in hits[:len(rendered)]]}
        if dropped:
            result["dropped_by_gate"] = dropped
        return result


# --- MCP registration ----------------------------------------------------------------------

_DESCRIPTIONS = {
    "lean_verify_edit": (
        "Compile one file of the reviewed PR with ONE edit applied: either replace a whole "
        "declaration (`declaration` + `new_declaration`; the file's docstring and attributes are kept "
        "unless you supply your own) or replace lines `line_start..line_end` with `replacement` "
        "(`\"\"` deletes them). Errors are split into those your edit introduced and those already in "
        "the file. `as_is=True` compiles the file unchanged; that is a status check, not evidence for "
        "any change."),
    "lean_verify": (
        "Compile a standalone Lean snippet in the reviewed workspace. If its imports reach modules "
        "this PR affects but that were not rebuilt, the result says so."),
    "lean_compare_client": (
        "Compile the same client snippet against the base commit and the reviewed head, to show "
        "whether this PR breaks or enables downstream code. Returns `inconclusive` when the snippet's "
        "imports cannot be checked soundly; import the changed modules directly in that case."),
    "declaration_search": (
        "Find where a declaration is defined in the reviewed workspace (this PR applied), by full "
        "or dotted-suffix name. Hits in files this PR changes are marked `in_pr`. Give one "
        "identifier, not prose. An empty result is an answer."),
    "history_search": (
        "Search earlier Mathlib review discussion (inline comments, review bodies, PR and issue "
        "threads) dated before this review. This PR's own discussion is excluded."),
    "zulip_search": (
        "Search Lean Zulip messages dated before this review. This PR's own discussion is excluded."),
}

_CODE = Annotated[str, Field(description="Lean source, with its imports")]
_QUERY = Annotated[str, Field(description="What to search for")]
_LIMIT = Annotated[int, Field(description=f"Most results to return (at most {MAX_HITS})")]


def _tool_functions(session: ToolSession) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]]:
    async def lean_verify_edit(
        path: Annotated[str, Field(description="File path in the PR, e.g. Mathlib/Foo/Bar.lean")],
        declaration: Annotated[str | None, Field(description="Name of the declaration to replace")] = None,
        new_declaration: Annotated[str | None, Field(description="Full replacement declaration")] = None,
        line_start: Annotated[int | None, Field(description="First line to replace (1-indexed)")] = None,
        line_end: Annotated[int | None, Field(description="Last line to replace (inclusive)")] = None,
        replacement: Annotated[str | None, Field(description="Text replacing the span")] = None,
        as_is: Annotated[bool, Field(description="Compile the file unchanged")] = False,
    ) -> dict[str, Any]:
        return await session.lean_verify_edit(path, declaration, new_declaration, line_start,
                                              line_end, replacement, as_is)

    async def lean_verify(code: _CODE) -> dict[str, Any]:
        return await session.lean_verify(code)

    async def lean_compare_client(code: _CODE) -> dict[str, Any]:
        return await session.lean_compare_client(code)

    async def declaration_search(query: Annotated[str, Field(description="One declaration name")],
                                 limit: _LIMIT = MAX_HITS) -> dict[str, Any]:
        return await session.declaration_search(query, limit)

    async def history_search(query: _QUERY, limit: _LIMIT = MAX_HITS) -> dict[str, Any]:
        return await session.history_search(query, limit)

    async def zulip_search(query: _QUERY, limit: _LIMIT = MAX_HITS) -> dict[str, Any]:
        return await session.zulip_search(query, limit)

    return {fn.__name__: fn for fn in (lean_verify_edit, lean_verify, lean_compare_client,
                                       declaration_search, history_search, zulip_search)}


def _missing_backend(session: ToolSession, tool: str) -> str | None:
    if tool in ("history_search", "zulip_search"):
        return None if getattr(session, f"{tool}_fn") is not None else f"{tool} has no corpus configured"
    return None if session.verifier is not None else f"{tool} needs a Lean verifier and workspace"


def register_review_tools(mcp, session: ToolSession, enabled_tools: Sequence[str]) -> list[str]:
    """Register exactly `enabled_tools` on `mcp`; return the granted names in request order.

    An unknown name, or a requested tool the session cannot back, raises `ValueError` before
    anything is registered: a reviewer never runs with a tool silently missing.
    """

    requested = list(dict.fromkeys(enabled_tools))
    unknown = sorted(set(requested) - TOOL_NAMES)
    if unknown:
        raise ValueError(f"unknown review tools: {', '.join(unknown)}")
    missing = [reason for tool in requested if (reason := _missing_backend(session, tool))]
    if missing:
        raise ValueError("; ".join(missing))
    functions = _tool_functions(session)
    for tool in requested:
        mcp.tool(name=tool, description=_DESCRIPTIONS[tool])(functions[tool])
    return requested
