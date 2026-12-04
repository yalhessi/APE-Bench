"""Lean verification for reviewers: edit requests, declaration/span splicing, a cold backend.

`ColdLeanVerifier` compiles with `lean --json` in Lake's environment for a read-only reviewed
workspace.
What it reports, and why each rule exists:

* An edit request is complete or refused; nothing incomplete is compiled as unchanged.
* A compile check with no edit carries no `success`: nothing was verified.
* Outcomes are four-way. "Compiles" never comes from an empty error list: a killed or
  crashed Lean (no diagnostics) is an `environment_failure`, a timeout a `timeout`.
* Errors and warnings are split by message text into those the edit introduced and those
  already in the file, against a baseline compiled once per file.
* `#print axioms` on the edited declarations: `sorryAx` or a custom axiom is never `compiled`.
* A client snippet is compared on base and head only when every module it imports is
  current in the reviewed workspace; otherwise the answer is `inconclusive`.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import tempfile
import threading
import time
import weakref
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Literal

from ape.toolkits.code.lean.lean_parser import extract_proof_blocks
from ape.toolkits.execute.lean.core.verification import uses_module_system
from ape.toolkits.execute.lean.utils.process_ops import run_command

from ape_review.protocols import ClientCompareResult, VerifyResult


class EditRequestError(ValueError):
    """An edit request that cannot be applied as given."""


# --- paths and requests --------------------------------------------------------------------

_PATH_PREFIX_RE = re.compile(r"^(?:target/|a/|b/|\./|/)+")


def normalize_rel_path(path: str) -> str:
    """One spelling per file: `target/X`, `a/X`, `b/X`, `./X` and `X` all become `X`."""

    return _PATH_PREFIX_RE.sub("", str(path).strip().replace("\\", "/"))


EditMode = Literal["as_is", "declaration", "span"]


def validate_edit_request(
    *,
    path: str | None,
    declaration: str | None = None,
    new_declaration: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    replacement: str | None = None,
    as_is: bool = False,
    line_count: int | None = None,
) -> EditMode:
    """Return the request's mode, or raise `EditRequestError` naming what is missing.

    `replacement=""` over a valid span deletes those lines. `line_count`, when given, bounds
    the span by the file's length.
    """

    if not path or not normalize_rel_path(path):
        raise EditRequestError("path is required")
    has_span = line_start is not None or line_end is not None or replacement is not None
    if as_is:
        if declaration is not None or new_declaration is not None or has_span:
            raise EditRequestError("as_is=True compiles the file unchanged; it takes no edit")
        return "as_is"
    if declaration is not None or new_declaration is not None:
        if not (declaration or "").strip():
            raise EditRequestError("new_declaration needs the name of the declaration it replaces")
        if not (new_declaration or "").strip():
            raise EditRequestError(
                f"declaration {declaration!r} given with an empty new_declaration; "
                "give the full replacement declaration (delete lines with a span instead)")
        if has_span:
            raise EditRequestError("give either a declaration edit or a line span, not both")
        return "declaration"
    if not has_span:
        raise EditRequestError(
            "no edit given; pass a declaration edit, a line span, or as_is=True")
    if line_start is None and line_end is None:
        raise EditRequestError("replacement given with no line_start/line_end span")
    if line_start is None:
        raise EditRequestError("line_end given without line_start")
    if line_end is None:
        raise EditRequestError("line_start given without line_end")
    if replacement is None:
        raise EditRequestError('a span needs a replacement (replacement="" deletes the lines)')
    _check_span(line_start, line_end, line_count)
    return "span"


def _check_span(line_start: int, line_end: int, line_count: int | None) -> None:
    if line_start < 1 or line_end < line_start or (line_count is not None and line_end > line_count):
        bound = f" (the file has {line_count} lines)" if line_count is not None else ""
        raise EditRequestError(f"span {line_start}..{line_end} is out of range{bound}")


# --- splicing ------------------------------------------------------------------------------

_MODIFIERS = frozenset({"private", "public", "protected", "noncomputable", "unsafe", "partial",
                        "nonrec", "local", "scoped", "meta"})


def _strip_decoration(text: str) -> str | None:
    """Consume leading `@[...]` blocks and modifier words; None if a bracket never closes."""

    rest = text.strip()
    while rest:
        if rest.startswith("@["):
            depth = 0
            for index, char in enumerate(rest):
                depth += {"[": 1, "]": -1}.get(char, 0)
                if depth == 0 and char == "]":
                    break
            else:
                return None
            rest = rest[index + 1:].lstrip()
        elif rest.split(None, 1)[0] in _MODIFIERS:
            rest = rest[len(rest.split(None, 1)[0]):].lstrip()
        else:
            break
    return rest


def _has_decoration(text: str) -> bool:
    head = text.lstrip()
    return head.startswith("@[") or (bool(head.split()) and head.split(None, 1)[0] in _MODIFIERS)


def _line_start(src: str, pos: int) -> int:
    return src.rfind("\n", 0, pos) + 1


def _decoration_start(src: str, keyword: int) -> int:
    """Start of the attributes and modifiers on the keyword's line and the lines just above."""

    line = _line_start(src, keyword)
    lead = src[line:keyword]
    if lead.strip() and _strip_decoration(lead) != "":
        return keyword
    cursor = line if lead.strip() else keyword
    while (start := _line_start(src, cursor)) > 0:
        previous = _line_start(src, start - 1)
        segment = src[previous:start - 1]
        if not segment.strip() or _strip_decoration(segment) != "":
            break
        cursor = previous
    return cursor


def _docstring_start(src: str, decoration: int) -> int:
    """Start of the `/-- ... -/` immediately above the declaration, else `decoration`."""

    before = src[:_line_start(src, decoration)].rstrip()
    if not before.endswith("-/"):
        return decoration
    opening = before.rfind("/--")
    if opening == -1 or "-/" in before[opening + 3:-2] or src[_line_start(src, opening):opening].strip():
        return decoration
    return _line_start(src, opening)


def _split_docstring(text: str) -> tuple[str, str]:
    body = text.strip()
    if body.startswith("/--") and (end := body.find("-/", 3)) != -1:
        return body[:end + 2], body[end + 2:].lstrip()
    return "", body


def _trimmed_end(src: str, start: int, end: int) -> int:
    """End of a declaration's own text: trailing blank lines and column-0 comments belong next."""

    lines = src[start:end].splitlines(keepends=True)
    while len(lines) > 1 and (not lines[-1].strip() or lines[-1].startswith("--")):
        lines.pop()
    return start + len("".join(lines).rstrip())


def _line_of(src: str, pos: int) -> int:
    return src.count("\n", 0, pos) + 1


def _find_declaration(source: str, declaration: str):
    name = declaration.strip().strip("`").removeprefix("_root_.")
    decls = [d for d in extract_proof_blocks(source) if d.fullname or d.name]
    exact = [d for d in decls if d.fullname == name]
    matches = exact or [d for d in decls if name == d.name or (d.fullname or "").endswith("." + name)]
    if not matches:
        raise EditRequestError(f"declaration `{name}` not found")
    if len(matches) > 1:
        options = ", ".join(sorted({d.fullname or d.name for d in matches}))
        raise EditRequestError(f"`{name}` is ambiguous; use the full name (one of: {options})")
    return matches[0]


def splice_declaration(source: str, declaration: str, new_declaration: str) -> tuple[str, int, int, int]:
    """Replace one whole declaration; return `(edited, line_start, line_end, line_delta)`.

    The span is the replaced region's 1-indexed lines in `source`. The file's docstring and its
    attributes/modifiers are kept when the replacement omits them, and replaced -- never
    doubled -- when the replacement supplies its own.
    """

    if not new_declaration.strip():
        raise EditRequestError("new_declaration is empty")
    found = _find_declaration(source, declaration)
    keyword = found.header_span[0]
    decoration = _decoration_start(source, keyword)
    doc = _docstring_start(source, decoration)
    end = _trimmed_end(source, keyword, found.body_span[1])
    new_doc, new_body = _split_docstring(new_declaration)
    file_doc, file_decoration = source[doc:decoration], source[decoration:keyword]
    head = (new_doc + "\n" if new_doc else file_doc) + ("" if _has_decoration(new_body) else file_decoration)
    replaced = head + new_body.rstrip()
    edited = source[:doc] + replaced + source[end:]
    line_start, line_end = _line_of(source, doc), _line_of(source, end)
    return edited, line_start, line_end, replaced.count("\n") - (line_end - line_start)


def splice_span(source: str, line_start: int, line_end: int, replacement: str) -> tuple[str, int]:
    """Replace 1-indexed inclusive lines; return `(edited, line_delta)`. `""` deletes them."""

    lines = source.splitlines(keepends=True)
    _check_span(line_start, line_end, len(lines))
    new_lines = replacement.splitlines(keepends=True)
    if new_lines and not new_lines[-1].endswith("\n") and lines[line_end - 1].endswith("\n"):
        new_lines[-1] += "\n"
    edited = "".join(lines[:line_start - 1] + new_lines + lines[line_end:])
    return edited, len(new_lines) - (line_end - line_start + 1)


def declarations_in_lines(source: str, first: int, last: int) -> list[str]:
    """Full names of the named declarations whose keyword lies on lines `first..last`."""

    names = []
    for decl in extract_proof_blocks(source):
        if decl.fullname and first <= _line_of(source, decl.header_span[0]) <= last:
            names.append(decl.fullname)
    return names


@dataclass(frozen=True)
class PreparedEdit:
    """One edit request applied to one file of a workspace."""

    rel_path: str
    mode: EditMode
    original: str
    edited: str
    line_start: int | None = None
    line_end: int | None = None
    line_delta: int = 0
    declarations: tuple[str, ...] = ()

    @property
    def patch(self) -> str:
        return "".join(difflib.unified_diff(
            self.original.splitlines(keepends=True), self.edited.splitlines(keepends=True),
            fromfile=f"a/{self.rel_path}", tofile=f"b/{self.rel_path}"))


def prepare_edit(
    workspace_root: Path,
    *,
    path: str,
    declaration: str | None = None,
    new_declaration: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    replacement: str | None = None,
    as_is: bool = False,
) -> PreparedEdit:
    """Validate a request, read the file and splice it; raises `EditRequestError`."""

    mode = validate_edit_request(path=path, declaration=declaration, new_declaration=new_declaration,
                                 line_start=line_start, line_end=line_end,
                                 replacement=replacement, as_is=as_is)
    rel = normalize_rel_path(path)
    if ".." in PurePosixPath(rel).parts:
        raise EditRequestError(f"path {path!r} leaves the workspace")
    file = workspace_root / rel
    if not file.is_file():
        raise EditRequestError(f"no file {rel} in the reviewed workspace")
    stat = file.stat()
    return _prepared(str(file), stat.st_mtime_ns, stat.st_size, stat.st_ino, rel, mode, declaration,
                     new_declaration, line_start, line_end, replacement)


@lru_cache(maxsize=32)
def _prepared(file: str, mtime_ns: int, size: int, inode: int, rel: str, mode: EditMode,
              declaration: str | None, new_declaration: str | None, line_start: int | None,
              line_end: int | None, replacement: str | None) -> PreparedEdit:
    """One request against one version of a file, spliced once: the verifier and the session's
    edit record prepare the same request, and only the first reads and parses the file."""

    original = Path(file).read_text(encoding="utf-8")
    if mode == "as_is":
        return PreparedEdit(rel, mode, original, original)
    if mode == "declaration":
        edited, start, end, delta = splice_declaration(original, declaration, new_declaration)
    else:
        start, end = line_start, line_end
        edited, delta = splice_span(original, start, end, replacement)
    names = declarations_in_lines(edited, start, end + delta) if end + delta >= start else []
    return PreparedEdit(rel, mode, original, edited, start, end, delta, tuple(names))


# --- compiling -----------------------------------------------------------------------------

#: `(command, cwd, timeout) -> (stdout, stderr, returncode)`; -15 means timed out.
Runner = Callable[[Sequence[str], Path, float], Awaitable[tuple[str, str, int]]]

ACCEPTED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
KILLED_EXIT_CODES = frozenset({137, -9})
TIMEOUT_EXIT_CODE = -15
MAX_MESSAGES = 20

_AXIOMS_RE = re.compile(r"'(?P<name>.+?)' depends on axioms: \[(?P<axioms>[^\]]*)\]")
#: Lean v4.27-v4.29 refuses `#print axioms` in `module` files (v4.34 lifted it).
_MODULE_AXIOM_REFUSAL_RE = re.compile(r"cannot use `#print axioms` in a `module`")
#: The `sorry` axiom's native warning; Lean switched from `'sorry'` to `` `sorry` `` mid-2025.
_DECLARATION_USES_SORRY_RE = re.compile(r"declaration uses [`']sorry[`']")
#: `set_option warn.sorry false` (or whitespace-equivalent) silences the sorry warning, so the
#: module-refusal fallback cannot rely on seeing it.
_WARN_SORRY_FALSE_RE = re.compile(r"\bset_option\s+warn\.sorry\s+false\b")
_HEADER_ITEM_RE = re.compile(  # trivia, `module`/`prelude`, or one import; block comments do not nest here
    r"\s+|--[^\n]*|/-.*?-/|(?:module|prelude)\b"
    r"|(?:public\s+|private\s+)?(?:meta\s+)?import\s+(?:all\s+)?(?P<module>\S+)", re.S)
_NO_EDIT_WARRANT = ("No edit was applied: this reports whether the file compiles as it stands. "
                    "It is not evidence for any proposed change.")


async def run_lean(command: Sequence[str], cwd: Path, timeout: float,
                   env: Mapping[str, str] | None = None) -> tuple[str, str, int]:
    """The default `Runner`; `env` is laid over this process's environment."""

    return await run_command(list(command), cwd=cwd, timeout=timeout, env=dict(env) if env else None)


#: A `KEY=value` line of `lake env`'s output.
_ENV_LINE_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>.*)$")
#: Workspaces whose Lean environment, `leanOptions` and baselines stay shared in this process.
SHARED_WORKSPACES = 32


class _Shared:
    """Values shared by every verifier on one workspace, with an `asyncio.Lock` per name.

    A lock belongs to the event loop that uses it, so locks are kept per running loop.
    """

    def __init__(self) -> None:
        self.values: dict = {}
        self._locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def lock(self, name) -> asyncio.Lock:
        return self._locks.setdefault(asyncio.get_running_loop(), {}).setdefault(name, asyncio.Lock())


_SHARED: OrderedDict[tuple, _Shared] = OrderedDict()
_SHARED_LOCK = threading.Lock()


def _shared(key: tuple) -> _Shared:
    """The process-wide `_Shared` for `key`, kept for the `SHARED_WORKSPACES` most recently used."""

    with _SHARED_LOCK:
        shared = _SHARED.setdefault(key, _Shared())
        _SHARED.move_to_end(key)
        while len(_SHARED) > SHARED_WORKSPACES:
            _SHARED.popitem(last=False)
        return shared


def parse_lake_env(stdout: str) -> dict[str, str] | None:
    """The environment `lake env` prints, or None unless it names the `lean` binary and `LEAN_PATH`."""

    env = {m["key"]: m["value"] for line in stdout.splitlines() if (m := _ENV_LINE_RE.match(line))}
    return env if env.get("LEAN") and "LEAN_PATH" in env else None


@dataclass(frozen=True)
class Message:
    severity: str
    text: str
    line: int | None = None

    def render(self) -> str:
        return f"{self.line}: {self.text}" if self.line is not None else self.text


@dataclass(frozen=True)
class Diagnostics:
    returncode: int
    messages: tuple[Message, ...] = ()
    stderr: str = ""

    def of(self, severity: str) -> list[Message]:
        return [m for m in self.messages if m.severity == severity]

    @property
    def outcome(self) -> Literal["compiled", "compile_errors", "environment_failure", "timeout"]:
        if self.returncode == TIMEOUT_EXIT_CODE:
            return "timeout"
        if self.returncode in KILLED_EXIT_CODES:
            return "environment_failure"
        if self.of("error"):
            return "compile_errors"
        return "compiled" if self.returncode == 0 else "environment_failure"

    def forbidden_axioms(self) -> list[str]:
        found: dict[str, None] = {}
        for message in self.of("information"):
            for match in _AXIOMS_RE.finditer(message.text):
                for axiom in (a.strip() for a in match["axioms"].split(",")):
                    if axiom and axiom not in ACCEPTED_AXIOMS:
                        found.setdefault(axiom, None)
        return list(found)


def parse_diagnostics(stdout: str, stderr: str, returncode: int) -> Diagnostics:
    """Lean's `--json` lines; anything else on stdout is ignored."""

    messages = []
    for line in stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and "data" in item:
            severity = {"info": "information"}.get(item.get("severity"), item.get("severity"))
            messages.append(Message(severity, str(item["data"]).strip(), (item.get("pos") or {}).get("line")))
    return Diagnostics(returncode, tuple(messages), stderr)


def split_messages(current: Iterable[Message], baseline: Iterable[Message]) -> tuple[list[str], list[str]]:
    """`(introduced, preexisting)`, matched by text: line numbers move when a file is edited."""

    remaining = Counter(m.text for m in baseline)
    introduced, preexisting = [], []
    for message in current:
        if remaining[message.text] > 0:
            remaining[message.text] -= 1
            preexisting.append(message.render())
        else:
            introduced.append(message.render())
    return introduced[:MAX_MESSAGES], preexisting[:MAX_MESSAGES]


def parse_imports(code: str) -> list[str]:
    """Modules named in a Lean header, before its first command."""

    modules, pos = [], 0
    while match := _HEADER_ITEM_RE.match(code, pos):
        if match["module"]:
            modules.append(match["module"])
        pos = match.end()
    return modules


@dataclass
class ColdLeanVerifier:
    """`LeanVerifier` backed by one Lean process per compile.

    With the default runner, every verifier on the same workspace in this process shares what
    does not depend on the edit: the Lean environment (`lake env`, resolved once per workspace,
    after which each compile runs the `lean` binary directly instead of paying for `lake env
    lean`), each library's `leanOptions` (`lake setup-file`, once per library) and each file's
    baseline (once per file). A custom `runner` keeps all of it private and compiles through
    `lake env lean`, so a stand-in runner sees every command.
    """

    workspace_root: Path
    base_workspace_root: Path | None = None
    rebuilt_modules: frozenset[str] = frozenset()
    timeout: float = 300.0
    #: None runs `run_lean` and shares the workspace cache; any other runner keeps it private.
    runner: Runner | None = None
    _state: _Shared = field(init=False, repr=False)
    _imports: dict[str, list[str] | None] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.workspace_root = Path(self.workspace_root)
        self.rebuilt_modules = frozenset(self.rebuilt_modules)
        base = os.path.realpath(self.base_workspace_root) if self.base_workspace_root else None
        self._state = _shared(("verifier", os.path.realpath(self.workspace_root), base, self.rebuilt_modules)) \
            if self._shares else _Shared()

    @property
    def _shares(self) -> bool:
        return self.runner is None

    async def _run(self, command: Sequence[str], root: Path) -> tuple[str, str, int]:
        return await (self.runner or run_lean)(command, root, self.timeout)

    @classmethod
    def from_resolution(cls, resolution, **kwargs) -> ColdLeanVerifier:
        return cls(resolution.workspace_root, resolution.base_workspace_root,
                   frozenset(resolution.rebuilt_modules), **kwargs)

    # options ---------------------------------------------------------------------------

    async def _setup_options(self, rel_path: str) -> dict[str, str]:
        """The library's `leanOptions` as `lake setup-file` reports them, cached per library.

        Asked of files whose imports are all current, so Lake never tries to rebuild in a
        read-only tree: a rebuilt module of the library, else the library root at base. A file
        reached through the overlay's symlinks resolves to no module (`_unknown`). The workspace's
        Lean environment is resolved alongside, since the first compile needs it next.
        """

        library = PurePosixPath(rel_path).parts[0].removesuffix(".lean")
        options, _env = await asyncio.gather(self._library_options(library), self._lean_env(self.workspace_root))
        return options

    async def _library_options(self, library: str) -> dict[str, str]:
        """Cached unless every attempt timed out, which says nothing about the library."""

        cached = self._state.values
        async with self._state.lock(("options", library)):
            if ("options", library) in cached:
                return cached[("options", library)]
            rebuilt = [m.replace(".", "/") + ".lean" for m in sorted(self.rebuilt_modules)
                       if m.split(".", 1)[0] == library]
            attempts = [(self.workspace_root, rel) for rel in rebuilt[:1]]
            if self.base_workspace_root is not None:
                attempts.append((self.base_workspace_root, f"{library}.lean"))
            options: dict[str, str] = {}
            codes = []
            for root, candidate in attempts:
                stdout, _stderr, code = await self._run(["lake", "setup-file", candidate], root)
                codes.append(code)
                setup = _last_json(stdout) if code == 0 else {}
                if setup.get("options") and setup.get("name") != "_unknown":
                    options = {k: _option_value(v) for k, v in setup["options"].items()}
                    break
            if options or not codes or any(code != TIMEOUT_EXIT_CODE for code in codes):
                cached[("options", library)] = options
            return options

    async def _lean_env(self, root: Path) -> dict[str, str] | None:
        """The environment `lake env` gives Lean in `root`, resolved once per workspace in this
        process; None (compile through `lake env lean`) if it cannot be resolved or the runner
        is custom. A timed-out resolution is retried; any other failure is final."""

        if not self._shares:
            return None
        state = _shared(("lean_env", os.path.realpath(root)))
        async with state.lock("env"):
            if "env" not in state.values:
                stdout, _stderr, code = await run_lean(["lake", "env"], root, self.timeout)
                if code == TIMEOUT_EXIT_CODE:
                    return None
                state.values["env"] = parse_lake_env(stdout) if code == 0 else None
            return state.values["env"]

    async def _compile(self, code: str, options: dict[str, str], *, root: Path | None = None) -> Diagnostics:
        options = dict(options)
        if uses_module_system(code):
            options.setdefault("experimental.module", "true")
        flags = [part for key, value in options.items() for part in ("-D", f"{key}={value}")]
        root = root or self.workspace_root
        env = await self._lean_env(root)
        with tempfile.TemporaryDirectory(prefix="ape-review-lean-") as scratch:
            file = Path(scratch) / "Review.lean"
            file.write_text(code, encoding="utf-8")
            arguments = [*flags, "--json", str(file)]
            if env is not None:
                stdout, stderr, code_ = await run_lean([env["LEAN"], *arguments], root, self.timeout, env=env)
            else:
                stdout, stderr, code_ = await self._run(["lake", "env", "lean", *arguments], root)
        return parse_diagnostics(stdout, stderr, code_)

    async def _compile_checked(self, code: str, declarations: Sequence[str],
                               options: dict[str, str]) -> tuple[Diagnostics, int | None, str | None]:
        """Compile with `#print axioms` appended for `declarations` (`with_axiom_checks`).

        Returns the raw diagnostics, the code's own last line, and the exact source Lean saw.
        `last` and `source` are `None` when no checks were appended. The caller must pass the
        result through `settle_axiom_checks` with the edit's baseline messages so an unrelated
        preexisting `sorry` elsewhere in the file never rejects a clean edit.
        """

        if not declarations:
            return await self._compile(code, options), None, None
        text, last = with_axiom_checks(code, declarations)
        return await self._compile(text, options), last, text

    def seed_baseline(self, rel_path: str, baseline: Diagnostics) -> None:
        """Record an already-computed baseline for `rel_path` without overwriting a cached one."""

        if baseline.outcome in ("compiled", "compile_errors"):
            self._state.values.setdefault(("baseline", rel_path), baseline)

    async def _baseline(self, rel_path: str, source: str, options: dict[str, str]) -> Diagnostics:
        """The unedited file's diagnostics, compiled once per file; a run with no answer is retried."""

        async with self._state.lock(("baseline", rel_path)):
            if ("baseline", rel_path) in self._state.values:
                return self._state.values[("baseline", rel_path)]
            baseline = await self._compile(source, options)
            if baseline.outcome in ("compiled", "compile_errors"):
                self._state.values[("baseline", rel_path)] = baseline
            return baseline

    async def _snippet_options(self) -> dict[str, str]:
        options = await self._setup_options("Mathlib.lean")
        return {k: v for k, v in options.items() if ".linter." not in f".{k}"}

    # verification ----------------------------------------------------------------------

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
    ) -> VerifyResult:
        started = time.monotonic()
        mode = "as_is_compile_check" if as_is else "verified_edit"
        no_success = None if as_is else False
        try:
            edit = await asyncio.to_thread(
                prepare_edit, self.workspace_root, path=path, declaration=declaration,
                new_declaration=new_declaration, line_start=line_start, line_end=line_end,
                replacement=replacement, as_is=as_is)
            options = await self._setup_options(edit.rel_path)
            baseline_run = self._baseline(edit.rel_path, edit.original, options)
            if as_is:
                current = baseline = await baseline_run
            else:
                checked = edit.declarations if check_axioms else ()
                baseline, (current_raw, last, source) = await asyncio.gather(
                    baseline_run, self._compile_checked(edit.edited, checked, options))
                current = (settle_axiom_checks(current_raw, last, checked, baseline.messages, source)
                           if last is not None else current_raw)
        except EditRequestError as exc:
            return VerifyResult(mode=mode, outcome="invalid_request", success=no_success, error=str(exc))
        except Exception as exc:  # noqa: BLE001 -- any failure to run Lean is the tool's, not the edit's
            return VerifyResult(mode=mode, outcome="tool_error", success=no_success,
                                error=f"{type(exc).__name__}: {exc}", wall_seconds=time.monotonic() - started)
        result = edit_result(mode, current, baseline, as_is=as_is, check_axioms=check_axioms)
        result.wall_seconds = time.monotonic() - started
        return result

    async def verify_snippet(self, *, code: str, check_axioms: bool = True) -> VerifyResult:
        started = time.monotonic()
        if not code.strip():
            return VerifyResult(mode="snippet", outcome="invalid_request", success=False, error="code is empty")
        try:
            names = tuple(d.fullname for d in extract_proof_blocks(code) if d.fullname)
            checked = names if check_axioms else ()
            current_raw, last, source = await self._compile_checked(code, checked,
                                                                    await self._snippet_options())
            current = (settle_axiom_checks(current_raw, last, checked, source=source)
                       if last is not None else current_raw)
            stale = await asyncio.to_thread(self.stale_modules, parse_imports(code))
        except Exception as exc:  # noqa: BLE001
            return VerifyResult(mode="snippet", outcome="tool_error", success=False,
                                error=f"{type(exc).__name__}: {exc}", wall_seconds=time.monotonic() - started)
        result = snippet_result(current, stale, check_axioms=check_axioms)
        result.wall_seconds = time.monotonic() - started
        return result

    async def compare_client(self, *, code: str) -> ClientCompareResult:
        if not code.strip():
            return ClientCompareResult(status="invalid_request", reason="code is empty")
        if self.base_workspace_root is None:
            return ClientCompareResult(status="inconclusive", reason="no base workspace to compare against")
        try:
            stale = await asyncio.to_thread(self.stale_modules, parse_imports(code))
            if stale:
                return ClientCompareResult(status="inconclusive", reason=(
                    f"the snippet's imports reach modules that depend on this PR's changes but were "
                    f"not rebuilt ({_listing(stale)}); import the changed modules directly to compare"))
            options = await self._snippet_options()
            base, head = await asyncio.gather(self._compile(code, options, root=self.base_workspace_root),
                                              self._compile(code, options))
        except Exception as exc:  # noqa: BLE001
            return ClientCompareResult(status="tool_error", reason=f"{type(exc).__name__}: {exc}")
        for side, diagnostics in (("base", base), ("head", head)):
            if diagnostics.outcome not in ("compiled", "compile_errors"):
                return ClientCompareResult(status="inconclusive",
                                           reason=f"the {side} compile ended in {diagnostics.outcome}")
        return ClientCompareResult(
            status="compared",
            base_compiles=base.outcome == "compiled", head_compiles=head.outcome == "compiled",
            base_errors=[m.render() for m in base.of("error")][:MAX_MESSAGES],
            head_errors=[m.render() for m in head.of("error")][:MAX_MESSAGES])

    # import coverage -------------------------------------------------------------------

    def _module_imports(self, module: str) -> list[str] | None:
        """A workspace module's imports; None for modules outside it (toolchain, packages)."""

        if module not in self._imports:
            file = self.workspace_root / (module.replace(".", "/") + ".lean")
            self._imports[module] = parse_imports(file.read_text(encoding="utf-8")) if file.is_file() else None
        return self._imports[module]

    def _closure(self, roots: Iterable[str]) -> set[str]:
        seen, queue = set(), deque(roots)
        while queue:
            module = queue.popleft()
            if module in seen:
                continue
            seen.add(module)
            queue.extend(self._module_imports(module) or ())
        return seen

    def stale_modules(self, imports: Sequence[str]) -> list[str]:
        """Modules reachable from `imports` that depend on a changed module but were not rebuilt.

        `lake build +M` brings M's whole import closure up to date, so the closure of the
        changed modules is current; any other module that reaches a changed one still holds
        the base commit's build.
        """

        if not self.rebuilt_modules:
            return []
        reachable = self._closure(imports)
        importers: dict[str, list[str]] = {}
        for module in reachable:
            for dependency in self._module_imports(module) or ():
                importers.setdefault(dependency, []).append(module)
        dependents = set(self.rebuilt_modules & reachable)
        queue = deque(dependents)
        while queue:
            for importer in importers.get(queue.popleft(), ()):
                if importer not in dependents:
                    dependents.add(importer)
                    queue.append(importer)
        return sorted(dependents - self._closure(self.rebuilt_modules))


def with_axiom_checks(code: str, declarations: Sequence[str]) -> tuple[str, int]:
    """`code` with `#print axioms` appended for `declarations`, and the code's own last line.

    `last` is the last line of `code.rstrip()` (its real content), so appended `#print axioms`
    lines are strictly `> last` even when the source ends in trailing blank lines; otherwise
    `settle_axiom_checks` would read a refusal on an appended line as a source error.
    """

    prefix = code.rstrip()
    last = prefix.count("\n") + 1
    if not declarations:
        return code, last
    checks = "\n".join(f"#print axioms {name}" for name in declarations)
    return f"{prefix}\n\n{checks}\n", last


def settle_axiom_checks(diagnostics: Diagnostics, last: int,
                        declarations: Sequence[str],
                        baseline_messages: Sequence[Message] = (),
                        source: str = "") -> Diagnostics:
    """Attribute errors on lines past `last` (the appended checks) to the check, not the code.

    Dropped when the code has errors of its own (they are its echo), otherwise kept as a
    warning that the check failed. When Lean's module-system refuses `#print axioms`
    (v4.27-v4.29 `module` files), synthesize a `sorryAx` axioms line for each checked
    declaration so `forbidden_axioms` catches the `sorry` the refusal would otherwise mask:
    attributed only when the edit introduced a `declaration uses 'sorry'` warning (strictly more
    than the baseline's count, so a preexisting `sorry` elsewhere in the file never rejects a
    clean edit), or the source silences the sorry warning with `set_option warn.sorry false` (we
    cannot tell whether a `sorry` is hidden, so pessimistically reject).
    """

    own = [m for m in diagnostics.messages if not (m.severity == "error" and (m.line or 0) > last)]
    if len(own) == len(diagnostics.messages) or any(m.severity == "error" for m in own):
        return replace(diagnostics, messages=tuple(own))
    dropped = [m for m in diagnostics.messages if m not in own]
    failed = [Message("warning", f"axiom check failed: {m.text}", m.line) for m in dropped]
    synthesized: tuple[Message, ...] = ()
    if declarations and any(_MODULE_AXIOM_REFUSAL_RE.search(m.text) for m in dropped):
        baseline_sorry = sum(1 for m in baseline_messages
                             if m.severity == "warning" and _DECLARATION_USES_SORRY_RE.search(m.text))
        current_sorry = sum(1 for m in own
                            if m.severity == "warning" and _DECLARATION_USES_SORRY_RE.search(m.text))
        introduced_sorry = current_sorry > baseline_sorry
        warn_sorry_suppressed = bool(_WARN_SORRY_FALSE_RE.search(source))
        if introduced_sorry or warn_sorry_suppressed:
            synthesized = tuple(Message("information", f"'{name}' depends on axioms: [sorryAx]", last)
                                for name in declarations)
    returncode = 0 if diagnostics.returncode == 1 else diagnostics.returncode
    return replace(diagnostics, returncode=returncode, messages=tuple(own) + synthesized + tuple(failed))


def edit_result(mode, current: Diagnostics, baseline: Diagnostics, *, as_is: bool,
                check_axioms: bool) -> VerifyResult:
    """An edit's (or as-is check's) result: `current` split against the unedited `baseline`."""

    result = _result(mode, current, baseline=baseline, check_axioms=check_axioms and not as_is)
    if as_is:
        result.success, result.warrant = None, _NO_EDIT_WARRANT
    elif baseline.outcome in ("timeout", "environment_failure"):
        result.environment_note = (f"the unedited file's baseline compile ended in {baseline.outcome}; "
                                   "every message is attributed to the edit")
    return result


def snippet_result(current: Diagnostics, stale: Sequence[str], *, check_axioms: bool) -> VerifyResult:
    """A snippet's result, naming imported modules that still hold the base commit's build."""

    result = _result("snippet", current, baseline=None, check_axioms=check_axioms)
    if stale:
        result.environment_note = (
            "This snippet imports modules that depend on this PR's changes but were not rebuilt "
            f"({_listing(stale)}); they still hold the base commit's declarations.")
    return result


def _result(mode, current: Diagnostics, *, baseline: Diagnostics | None, check_axioms: bool) -> VerifyResult:
    before = baseline.messages if baseline and baseline.outcome in ("compiled", "compile_errors") else ()
    errors = split_messages(current.of("error"), [m for m in before if m.severity == "error"])
    warnings = split_messages(current.of("warning"), [m for m in before if m.severity == "warning"])
    outcome = current.outcome
    forbidden = current.forbidden_axioms() if check_axioms else []
    if forbidden and outcome == "compiled":
        outcome = "compile_errors"
        errors = (errors[0] + [f"the checked declarations depend on forbidden axioms: {', '.join(forbidden)}"],
                  errors[1])
    result = VerifyResult(
        mode=mode, outcome=outcome,
        compiles={"compiled": True, "compile_errors": False}.get(outcome),
        success=outcome == "compiled",
        introduced_errors=errors[0], preexisting_errors=errors[1],
        introduced_warnings=warnings[0], preexisting_warnings=warnings[1],
        forbidden_axioms=forbidden)
    if outcome == "compile_errors" and not result.introduced_errors:
        result.environment_note = ("every error was already in the file before the edit; it describes "
                                   "this environment, not a failure of the PR to build")
    if outcome == "environment_failure":
        result.error = f"Lean exited {current.returncode} without a usable answer: {current.stderr.strip()[-500:]}"
    if outcome == "timeout":
        result.error = "Lean timed out"
    return result


def _last_json(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return {}
    return {}


def _option_value(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _listing(modules: Sequence[str], limit: int = 5) -> str:
    more = f", and {len(modules) - limit} more" if len(modules) > limit else ""
    return ", ".join(modules[:limit]) + more
