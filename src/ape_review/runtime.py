"""The bridge between a `Reviewer` and the frozen `ape` execution engine.

A reviewer asks its runtime for typed agent steps (`ctx.agent`), cached study artifacts
(`ctx.cache`) and, when it wraps an earlier arm, the accepted parent review. `LocalRuntime`
answers in one of two modes:

* **mock** -- a `mock_responder(step, prompt, output_type)` answers every step (`mock_answer` by
  default), so any reviewer runs end to end with zero API spend while the verbatim prompts are
  recorded;
* **ape** -- each step becomes one `ape` task run through `ape.orchestration.subtasks`: a
  workspace-free step is a `PacketSessionTask`, a workspace step a `ReviewWorkspaceTask`.

Prompts are plain Markdown files under `prompts/`, rendered by `render_prompt`. `review_archived`
runs one archived generation: the operation behind `ape-review pr` and `ape-review study run`.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import re
import time
import types
import typing
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TypeVar

from fastmcp.tools import Tool
from fastmcp.tools.tool import ToolResult
from pydantic import BaseModel, Field, PrivateAttr
from pydantic_core import to_jsonable_python

from ape.orchestration import subtasks
from ape.orchestration.models import TaskExecutionSpec
from ape.tasks.base import (
    BaseTaskConfig,
    BaseTaskData,
    BaseTaskResult,
    EvaluationResult,
    merge_task_modules,
    register_task,
)
from ape.tasks.lean_tasks.base import BaseLeanTask
from ape.tasks.models import WorkspaceInfo
from ape.tasks.packet_session import DIR_TOKEN, PACKET_SESSION_TASK_TYPE
from ape_review.archive import ArchiveModeError, RunArchive, RunInputs, mode_root, run_archived
from ape_review.config import REPO_ROOT, ModelConfig, ScaffoldConfig
from ape_review.protocols import CaseRuntime, LeanVerifier
from ape_review.schema import Finding, PRInput, Review, StepTrace, VerifiedEdit, sha256_bytes, sha256_json

T = TypeVar("T", bound=BaseModel)
MockResponder = Callable[[str, str, type[BaseModel]], BaseModel]

REVIEW_WORKSPACE_TASK_TYPE = "ape_review_workspace"
#: `ape`'s own read-only file tools, granted through the task config.
FRAMEWORK_TOOLS = ("file_read", "content_search", "file_search")
#: `ape_review.tools`' tools every workspace step gets; a reviewer's `tools=` adds optional ones.
CORE_REVIEW_TOOLS = ("lean_verify_edit", "lean_verify", "declaration_search")
RESULT_FILE = "result.json"
SCHEMA_FILE = "result.schema.json"

# --- prompts -----------------------------------------------------------------------------------

_SECTION = re.compile(r"\{\{#(\w+)\}\}\n?(.*?)\{\{/\1\}\}\n?", re.DOTALL)
_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def load_prompt(path: Path | str) -> str:
    """A prompt template; a relative path is read from the repository root."""

    path = Path(path)
    return (path if path.is_absolute() else REPO_ROOT / path).read_text(encoding="utf-8")


def render_prompt(path: Path | str, values: Mapping[str, Any],
                  flags: Mapping[str, bool] | None = None) -> str:
    """Render a Markdown template.

    `{{#flag}} ... {{/flag}}` keeps its body only when `flags[flag]` is true; `{{name}}` is
    replaced by `values[name]`. A section or placeholder the caller did not supply is an error,
    so a template edit can never silently render a hole. Unused values are allowed, so deleting
    a placeholder from a template is a valid ablation.
    """

    template, flags = load_prompt(path), flags or {}

    def section(match: re.Match) -> str:
        if match.group(1) not in flags:
            raise KeyError(f"{path}: section {match.group(1)!r} has no flag")
        return match.group(2) if flags[match.group(1)] else ""

    def placeholder(match: re.Match) -> str:
        if match.group(1) not in values:
            raise KeyError(f"{path}: placeholder {match.group(1)!r} has no value")
        return str(values[match.group(1)])

    return _PLACEHOLDER.sub(placeholder, _SECTION.sub(section, template))


def pr_prompt_values(pr: PRInput) -> dict[str, str]:
    """The PR fields every review prompt may show, with withheld or absent text named as such."""

    def shown(text, label: str) -> str:
        return text.text.strip() if text.status not in ("withheld", "absent") else f"({label} {text.status})"

    files = "\n".join(
        f"- `{c.path}` ({c.status}, +{c.additions}/-{c.deletions})"
        + (f" from `{c.old_path}`" if c.old_path else "")
        for c in pr.changed_files)
    return {"title": shown(pr.title, "title"), "description": shown(pr.description, "description"),
            "changed_files": files or "(none)", "diff": pr.diff}


def _edit_matches(finding: Finding, edit: VerifiedEdit) -> bool:
    """An edit on the finding's file whose lines overlap the finding's span; a file-level
    finding matches every edit on its file. A PR-level finding matches none."""

    from ape_review.verifier import normalize_rel_path

    target = finding.target
    if target.path is None or normalize_rel_path(target.path) != normalize_rel_path(edit.path):
        return False
    if target.line_start is None:
        return True
    if edit.line_start is None:
        return False
    return (target.line_start <= (edit.line_end or edit.line_start)
            and edit.line_start <= (target.line_end or target.line_start))


def mechanically_verified(finding: Finding, edits: Sequence[VerifiedEdit]) -> Finding:
    """`finding` with the harness's verdict from the edits compiled at its location.

    `compiled` if any matching edit compiled; `failed` if none did and at least one was refused
    with compile errors (a timeout or environment failure refutes nothing, so it leaves the
    verdict as it was). Every matching edit's id joins `evidence`. A verdict a reviewer already
    set from a cited edit is never downgraded."""

    matched = [edit for edit in edits if _edit_matches(finding, edit)]
    if not matched:
        return finding
    verification = finding.verification
    if any(edit.ok for edit in matched):
        verification = "compiled"
    elif verification != "compiled" and any(edit.outcome == "compile_errors" for edit in matched):
        verification = "failed"
    evidence = list(dict.fromkeys([*finding.evidence, *(edit.edit_id for edit in matched)]))
    return finding.model_copy(update={"verification": verification, "evidence": evidence})


def assemble_review(pr: PRInput, ctx: CaseRuntime, *, findings: Sequence[Finding], message: str = "",
                    intermediate: Sequence[dict[str, Any]] = (),
                    verified_edits: Sequence[VerifiedEdit] | None = None) -> Review:
    """The accepted `Review`, carrying the harness-captured edits and step traces of `ctx`, each
    finding checked against those edits (`mechanically_verified`)."""

    edits = list(ctx.verified_edits if verified_edits is None else verified_edits)
    return Review(
        case_id=pr.case_id, generation_id=ctx.generation_id, message=message,
        findings=[mechanically_verified(finding, edits) for finding in findings],
        verified_edits=edits, intermediate=list(intermediate), trace=list(ctx.trace))


# --- the generic workspace task ----------------------------------------------------------------


class ReviewWorkspaceConfig(BaseTaskConfig):
    enabled_tools: list[str] | None = Field(default_factory=lambda: list(FRAMEWORK_TOOLS))


class ReviewWorkspaceData(BaseTaskData):
    task_type: str = REVIEW_WORKSPACE_TASK_TYPE
    prompt: str
    system_prompt: str = ""
    workspace_root: str
    output_schema_json: str
    #: Registered by `ape_review.tools.register_review_tools`; refused if it is not installed.
    review_tools: list[str] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)
    # What the review tools' `ToolSession` needs: the Lean verifier's view and the search gate.
    base_workspace_root: str | None = None
    rebuilt_modules: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    cutoff_at: str | None = None
    exclude_pr: int | None = None
    #: `history_search` / `zulip_search` -> a `HistoryStore` JSONL the tool reads under the gate.
    corpora: dict[str, str] = Field(default_factory=dict)


class ReviewWorkspaceResult(BaseTaskResult):
    output: dict[str, Any] = Field(default_factory=dict)
    verified_edits: list[dict[str, Any]] = Field(default_factory=list)


class _SubmitResultTool(Tool):
    """`submit_result` whose arguments are exactly the step's output schema."""

    _task: Any = PrivateAttr(default=None)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(structured_content=await self._task.accept_submission(arguments))


class ReviewWorkspaceTask(BaseLeanTask):
    """One agent step over a read-only reviewed workspace, answering in a typed schema."""

    task_type = REVIEW_WORKSPACE_TASK_TYPE
    data_class = ReviewWorkspaceData
    task_config_class = ReviewWorkspaceConfig
    task_result_class = ReviewWorkspaceResult

    def __init__(self, data: ReviewWorkspaceData, config):
        super().__init__(data, config)
        #: Appended by `ape_review.tools`' `lean_verify_edit`; returned with the result.
        self.verified_edits: list[VerifiedEdit] = []

    @property
    def output_schema(self) -> dict[str, Any]:
        return json.loads(self.data.output_schema_json)

    @classmethod
    async def setup_attempt(cls, data, config, orchestrator_id, attempt_path=None, logger=None,
                            progress_callback=None):
        attempt_path, scratch, _, _ = await super(BaseLeanTask, cls).setup_attempt(
            data, config, orchestrator_id, attempt_path, logger, progress_callback)
        root = Path(data.workspace_root)
        if not root.is_dir():
            raise FileNotFoundError(f"reviewed workspace {root} does not exist")
        link = attempt_path / config.workspaces_dir_name / "target"
        if link.is_symlink() or link.is_file():
            link.unlink()
        if not link.exists():
            link.symlink_to(root.resolve(), target_is_directory=True)
        for name, content in data.files.items():
            path = Path(scratch.path) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        target = WorkspaceInfo(name="target", path=link, read_only_path_patterns=["**/*"])
        return attempt_path, scratch, target, None

    async def create_system_prompt(self) -> str:
        return self.data.system_prompt

    async def create_user_prompt(self) -> str:
        link = Path(self.target_workspace.path)
        where = (link.relative_to(self.workspaces_dir).as_posix()
                 if self.config.uses_relative_workspace_paths else str(link))
        return (f"{self.data.prompt}\n\nThe pull request's reviewed head is checked out read-only "
                f"at `{where}`. When you are done, call `{self.submit_tool}` with your answer.")

    async def register_task_tools(self, mcp) -> None:
        if self.data.review_tools:
            if importlib.util.find_spec("ape_review.tools") is None:
                raise RuntimeError(f"review tools {self.data.review_tools} were requested, but "
                                   "ape_review.tools is not installed; refusing to drop them")
            from ape_review import tools

            tools.register_review_tools(mcp, self.tool_session(), self.data.review_tools)
        submit = _SubmitResultTool(
            name=self.submit_tool, parameters=self.output_schema,
            description="Submit your answer. Refused, with the reasons, unless it matches the "
                        "schema; the session ends when it is accepted.")
        submit._task = self
        mcp.add_tool(submit)

    def tool_session(self):
        """The review tools' shared state: a Lean verifier on the reviewed workspace (the backend
        `metadata["verifier_backend"]` names, cold by default), this task's `verified_edits`, and
        the gate (cutoff, this PR excluded) over any granted corpus."""

        from ape_review.knowledge import HistoryStore, parse_timestamp
        from ape_review.tools import ToolSession
        from ape_review.verifier_server import make_verifier

        data = self.data

        def search(path: str):
            if not Path(path).is_file():  # refused at registration, as an unreadable corpus always was
                raise FileNotFoundError(f"corpus {path} does not exist")
            # Parsed at the first query, in the session's search thread, never on the event loop.
            return lambda query, *, cutoff_at, exclude_pr, limit: HistoryStore.from_jsonl(Path(path)).search(
                query, as_of=cutoff_at, exclude_pr=exclude_pr, limit=limit)

        return ToolSession(
            verifier=make_verifier(data.metadata.get("verifier_backend", "cold"), Path(data.workspace_root),
                                   Path(data.base_workspace_root) if data.base_workspace_root else None,
                                   data.rebuilt_modules),
            cutoff_at=parse_timestamp(data.cutoff_at) if data.cutoff_at else None,
            exclude_pr=data.exclude_pr, changed_files=data.changed_files,
            history_search_fn=search(data.corpora["history_search"]) if "history_search" in data.corpora else None,
            zulip_search_fn=search(data.corpora["zulip_search"]) if "zulip_search" in data.corpora else None,
            verified_edits=self.verified_edits)

    async def accept_submission(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from jsonschema import Draft202012Validator

        problems = [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}"
                    for e in Draft202012Validator(self.output_schema).iter_errors(arguments)]
        if problems:
            return {"success": False, "accepted": False, "problems": problems,
                    "error": "Answer refused; fix it and call again."}
        if self.termination_callback:
            await self.termination_callback(self.create_result(
                success=True, score=1.0, output=arguments,
                verified_edits=[e.model_dump(mode="json") for e in self.verified_edits]))
        return {"evaluation_result": EvaluationResult(success=True, score=1.0).model_dump(),
                "accepted": True, "message": "Answer recorded"}

    @classmethod
    def is_best_result(cls, result) -> bool:
        return bool(getattr(result, "success", False))

    @classmethod
    def aggregate_results(cls, results):
        results = [item for item in results if getattr(item, "success", False)]
        return results[0] if results else None


register_task(REVIEW_WORKSPACE_TASK_TYPE, ReviewWorkspaceTask)


# --- the runtime --------------------------------------------------------------------------------


def _segment(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError(f"{name!r} must be a simple name (letters, digits, '_', '.', '-')")
    return name


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


#: One lock per cache entry and event loop, shared by every runtime in the process, so concurrent
#: generations asking for the same entry build it once.
_CACHE_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _cache_lock(path: Path) -> asyncio.Lock:
    return _CACHE_LOCKS.setdefault(asyncio.get_running_loop(), {}).setdefault(str(path), asyncio.Lock())


class SharedStep(BaseModel):
    """A step's answer as `LocalRuntime.shared_agent` keeps it: the output and how it was made."""

    output: dict[str, Any]
    trace: StepTrace
    generation_id: str


def step_scope(inputs: RunInputs, *, mode: str) -> dict[str, Any]:
    """What, besides its prompt, makes one generation's agent step the same as another's: the
    case as shown, every role's model and scaffold (execution policy dropped), the sample, the
    mode. Two arms of one study on one case and sample share it; anything else does not."""

    return {"mode": mode, "case_id": inputs.case_id, "patch_sha256": inputs.patch_sha256,
            "pr_text_sha256": inputs.pr_text_sha256, "cutoff_at": inputs.cutoff_at,
            "models": inputs.models,
            "scaffolds": {role: {k: v for k, v in scaffold.items() if k != "runtime"}
                          for role, scaffold in inputs.scaffolds.items()},
            "sample_index": inputs.sample_index}


def _import_class(qualified: str) -> type[BaseModel]:
    module, _, name = qualified.partition(":")
    value: Any = importlib.import_module(module)
    for part in name.split("."):
        value = getattr(value, part)
    return value


class LocalRuntime:
    """`StudyRuntime` and `CaseRuntime` for one process, in mock or ape mode.

    `role_configs` maps a step's `role` to the scaffold config that runs it in ape mode; a role
    without its own entry runs under `"default"`.
    """

    def __init__(self, *, cache_dir: Path, generation_id: str = "local",
                 cutoff_at: datetime | None = None, workspace_root: Path | None = None,
                 parent_review: Review | None = None,
                 verified_edits: Sequence[VerifiedEdit] = (),
                 exclude_pr: int | None = None, changed_files: Sequence[str] = (),
                 corpora: Mapping[str, Path] | None = None,
                 mock_responder: MockResponder | None = None,
                 role_configs: Mapping[str, Any] | None = None,
                 run_dir: Path | None = None, lean: LeanVerifier | None = None,
                 verifier_backend: str = "cold", logger=None,
                 step_scope: Mapping[str, Any] | None = None):
        if (mock_responder is None) == (role_configs is None):
            raise ValueError("give exactly one of mock_responder (mock mode) or role_configs (ape mode)")
        if role_configs is not None and "default" not in role_configs:
            raise ValueError("role_configs needs a 'default' entry")
        self.cache_dir = Path(cache_dir)
        self.generation_id = generation_id
        self.cutoff_at = cutoff_at
        self.workspace_root = workspace_root
        self.verified_edits: list[VerifiedEdit] = list(verified_edits)
        self.rendered_prompts: dict[str, str] = {}
        self.trace: list[StepTrace] = []
        self.exclude_pr = exclude_pr
        self.changed_files = list(changed_files)
        self.corpora = {tool: str(path) for tool, path in (corpora or {}).items()}
        self._parent = parent_review
        self._mock = mock_responder
        self._role_configs = dict(role_configs or {})
        self._run_dir = run_dir
        self._lean = lean
        #: Execution policy only: a workspace step's tools check Lean on this backend.
        self.verifier_backend = verifier_backend
        self._logger = logger
        self._step_scope = dict(step_scope) if step_scope is not None else None

    @property
    def mode(self) -> str:
        return "mock" if self._mock is not None else "ape"

    @property
    def lean(self) -> LeanVerifier:
        if self._lean is None:
            raise RuntimeError("this runtime has no Lean verifier")
        return self._lean

    def load_parent_review(self) -> Review:
        if self._parent is None:
            raise RuntimeError("no accepted parent review was provided to this runtime")
        return self._parent

    async def cache(self, name: str, key: Any, build: Callable[[], Awaitable[T]]) -> T:
        """`build()` once per `(name, key)`; its typed JSON lives at `<cache_dir>/<name>/<sha256>.json`.

        Concurrent callers in this process wait for the one build; a failed build caches nothing.
        """

        jsonable_key = to_jsonable_python(key)
        path = self.cache_dir / _segment(name) / f"{sha256_json(jsonable_key)}.json"
        async with _cache_lock(path):
            if path.is_file():
                record = json.loads(path.read_text(encoding="utf-8"))
                return _import_class(record["type"]).model_validate(record["value"])
            value = await build()
            record = {"type": f"{type(value).__module__}:{type(value).__qualname__}",
                      "key": jsonable_key, "value": value.model_dump(mode="json")}
            _write_atomic(path, json.dumps(record, indent=2, ensure_ascii=False))
            return value

    def step_cache_key(self, step: str, *, prompt: str, output_type: type[BaseModel], system_prompt: str = "",
                       role: str = "default", **fields: Any) -> dict[str, Any] | None:
        """The key under which this generation's `step` equals another's, or None when this runtime
        was given no `step_scope` (then nothing is shared). It holds the scope (case, sample, mode)
        with `role`'s model and scaffold, the step, its exact prompt and output schema, and `fields`."""

        if self._step_scope is None:
            return None
        scope = {k: v for k, v in self._step_scope.items() if k not in ("models", "scaffolds")}
        for kind in ("models", "scaffolds"):
            if kind in self._step_scope:
                by_role = self._step_scope[kind]
                scope[kind[:-1]] = by_role.get(role, by_role.get("default"))
        return {**scope, "step": step, "role": role, **fields,
                "prompt_sha256": sha256_bytes(f"{system_prompt}\n\n{prompt}".encode("utf-8")),
                "output_schema_sha256": sha256_json(output_type.model_json_schema())}

    async def shared_agent(self, name: str, key: Any, step: str, *, prompt: str, output_type: type[T],
                           system_prompt: str = "", role: str = "default") -> T:
        """A workspace-free `agent` step run once per `step_cache_key` and kept in `cache(name, ...)`.

        The generation that runs it records it as usual; one that reuses it records the prompt it
        rendered and a trace naming the generation that paid for it (`reused_from`), at no cost.
        """

        def run() -> Awaitable[T]:
            return self.agent(step, prompt=prompt, output_type=output_type, system_prompt=system_prompt, role=role)

        full_key = self.step_cache_key(step, prompt=prompt, output_type=output_type, system_prompt=system_prompt,
                                       role=role, key=key)
        if full_key is None:
            return await run()
        ran: list[T] = []

        async def build() -> SharedStep:
            ran.append(await run())
            return SharedStep(output=ran[0].model_dump(mode="json"), trace=self.trace[-1],
                              generation_id=self.generation_id)

        shared = await self.cache(name, full_key, build)
        if ran:
            return ran[0]
        step = self._unique(step)
        self.rendered_prompts[step] = prompt
        self.trace.append(shared.trace.model_copy(update={
            "step": step, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0,
            "wall_seconds": 0.0, "reused_from": shared.trace.reused_from or shared.generation_id}))
        return output_type.model_validate(shared.output)

    async def agent(self, step: str, *, prompt: str, output_type: type[T], system_prompt: str = "",
                    tools: Sequence[str] = (), use_workspace: bool = False,
                    files: dict[str, str] | None = None, role: str = "default") -> T:
        if tools and not use_workspace:
            raise ValueError(f"step {step!r}: tools need use_workspace=True")
        step = self._unique(step)
        self.rendered_prompts[step] = prompt
        started = time.monotonic()
        if self._mock is not None:
            answer = self._mock(step, prompt, output_type)
            value = answer if isinstance(answer, output_type) else output_type.model_validate(answer)
            trace = StepTrace(step=step, model="mock", scaffold="mock")
        else:
            value, trace = await self._run_ape(step, prompt, output_type, system_prompt, tools,
                                               use_workspace, files or {}, role)
        self.trace.append(trace.model_copy(update={
            "prompt_sha256": sha256_bytes(f"{system_prompt}\n\n{prompt}".encode("utf-8")),
            "tools": [*FRAMEWORK_TOOLS, *CORE_REVIEW_TOOLS, *tools] if use_workspace else [],
            "wall_seconds": trace.wall_seconds or round(time.monotonic() - started, 3)}))
        return value

    def _unique(self, step: str) -> str:
        name, n = step, 1
        while name in self.rendered_prompts:
            n += 1
            name = f"{step}#{n}"
        return name

    def _config_for(self, role: str, *, use_workspace: bool = False):
        config = step_scaffold_config(self._role_configs.get(role, self._role_configs["default"]),
                                      use_workspace=use_workspace)
        config.execution.task_modules = merge_task_modules(config.execution.task_modules, [__name__])
        return config

    async def _run_ape(self, step, prompt, output_type, system_prompt, tools, use_workspace, files,
                       role) -> tuple[BaseModel, StepTrace]:
        config = self._config_for(role, use_workspace=use_workspace)
        schema = json.dumps(output_type.model_json_schema(), indent=2, sort_keys=True)
        task_id = f"{self.generation_id}:{step}"
        if use_workspace:
            if self.workspace_root is None:
                raise RuntimeError(f"step {step!r} needs a reviewed workspace, and none was given")
            lean = self._lean
            data = {"task_type": REVIEW_WORKSPACE_TASK_TYPE, "task_id": task_id, "prompt": prompt,
                    "system_prompt": system_prompt, "workspace_root": str(self.workspace_root),
                    "output_schema_json": schema, "review_tools": [*CORE_REVIEW_TOOLS, *tools],
                    "files": files, "changed_files": self.changed_files, "exclude_pr": self.exclude_pr,
                    "cutoff_at": self.cutoff_at.isoformat() if self.cutoff_at else None,
                    "corpora": self.corpora,
                    "base_workspace_root": str(lean.base_workspace_root)
                    if lean is not None and lean.base_workspace_root else None,
                    "rebuilt_modules": sorted(lean.rebuilt_modules) if lean is not None else [],
                    # `metadata` stays out of the task's identity: the backend is execution policy.
                    "metadata": {"verifier_backend": self.verifier_backend}}
        else:
            brief = (f"{system_prompt}\n\n{prompt}" if system_prompt else prompt) + (
                f"\n\nYour working folder is `{DIR_TOKEN}`. Write your answer there as `{RESULT_FILE}`, "
                f"JSON that validates against the schema in `{SCHEMA_FILE}`.")
            data = {"task_type": PACKET_SESSION_TASK_TYPE, "task_id": task_id, "brief": brief,
                    "files": [{"path": p, "content": c} for p, c in files.items()]
                             + [{"path": SCHEMA_FILE, "content": schema}],
                    "outputs": [{"name": RESULT_FILE, "kind": "json"}]}
        spec = TaskExecutionSpec(spec_id=step, task_type=data["task_type"], task_data=data, required=True)
        runs, _ = await subtasks.run_subtasks(
            [spec], attempt_path=self._run_dir, config=config, group=_safe(step), logger=self._logger,
            orchestrator_id=f"{_safe(self.generation_id)}-{_safe(step)}")
        child = runs[step]
        if not child.succeeded:
            raise RuntimeError(f"step {step!r} produced no accepted answer: {child.error}")
        if use_workspace:
            raw = child.result.output
            self.verified_edits.extend(VerifiedEdit.model_validate(e) for e in child.result.verified_edits)
        else:
            raw = json.loads(child.result.outputs[RESULT_FILE]["content"])
        usage = child.result.token_usage
        trace = StepTrace(
            step=step, scaffold=config.scaffold_type,
            model=step_model_name(config),
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            cached_tokens=(usage.cache_read_input_tokens or 0) if usage else 0,
            cost_usd=child.outcome.billed_cost, wall_seconds=child.outcome.wall_seconds)
        return output_type.model_validate(raw), trace


# --- mock answers --------------------------------------------------------------------------------

#: Items in every list a mock answer holds: more than the smallest reading budget (@5), so a
#: scored prefix visibly hides findings.
MOCK_ITEMS = 7


def mock_answer(step: str, prompt: str, output_type: type[T]) -> T:
    """A deterministic zero-spend answer of `output_type`: required fields only, each text naming
    its step and field, each list `MOCK_ITEMS` long, each choice its first option."""

    return output_type.model_validate(_mock_value(output_type, step))


def _mock_value(annotation: Any, label: str) -> Any:
    origin, args = typing.get_origin(annotation), typing.get_args(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {name: _mock_value(field.annotation, f"{label} {name}")
                for name, field in annotation.model_fields.items() if field.is_required()}
    if origin is list:
        return [_mock_value(args[0], f"{label} {n}") for n in range(1, MOCK_ITEMS + 1)]
    if origin is dict:
        return {}
    if origin is Literal:
        return args[0]
    if origin in (typing.Union, types.UnionType):
        return _mock_value(next(arg for arg in args if arg is not type(None)), label)
    if annotation is str:
        return label
    if annotation in (int, float, bool):
        return annotation(1)
    raise TypeError(f"no mock value for {annotation!r} ({label})")


# --- ape mode: scaffold configs from the flat configs --------------------------------------------

#: Built-ins a Claude Code review session never gets, whatever the scaffold's `tools` grant.
CLAUDE_CODE_REFUSED = ("Bash", "BashOutput", "KillShell", "WebFetch", "WebSearch", "Task", "Write",
                       "Edit", "MultiEdit", "NotebookEdit")
#: Codex features always disabled in a contained review session so every file/Lean/submit action
#: goes through APE's `mcp__core` server (`use_native_tools=True`).
CODEX_DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "browser_use", "computer_use", "image_generation",
    "apps", "plugins", "multi_agent", "memories", "hooks", "view_image", "skill_search",
    "sleep_tool", "goals",
)
#: The one write a packet step needs: its answer file in its own scratch folder. Containment
#: (`ape.scaffolds.claude_code.containment`) keeps any write inside `scratch/`.
PACKET_WRITE_TOOL = "Write"


def step_model_name(config) -> str | None:
    """The model a step ran: the pinned CLI model on a subscription route (where
    `llm_config.model_name` is None), else the model the relay or agent loop serves."""

    return (getattr(config, "claude_model", None)
            or getattr(config, "codex_model", None)
            or getattr(getattr(config, "llm_config", None), "model_name", None))


def step_scaffold_config(config, *, use_workspace: bool):
    """`config` for one step: a Claude Code packet step may `Write` (its `result.json`); a
    workspace step stays read-only. Other scaffolds are returned as a copy, unchanged."""

    config = config.model_copy(deep=True)
    if getattr(config, "scaffold_type", None) != "claude_code" or use_workspace:
        return config
    tools = list(config.tools or [])
    return config.model_copy(update={
        "tools": tools if PACKET_WRITE_TOOL in tools else [*tools, PACKET_WRITE_TOOL],
        "disallowed_tools": [t for t in config.disallowed_tools if t != PACKET_WRITE_TOOL]})


def _check_subscription_compatibility(model: ModelConfig, scaffold: ScaffoldConfig) -> None:
    if scaffold.scaffold_type == "claude_code":
        if model.provider not in (None, "anthropic"):
            raise ValueError(f"{model.name} (provider={model.provider!r}) cannot use the claude_code "
                             f"subscription route ({scaffold.name!r})")
    elif scaffold.scaffold_type == "codex":
        if model.provider not in (None, "openai"):
            raise ValueError(f"{model.name} (provider={model.provider!r}) cannot use the codex "
                             f"subscription route ({scaffold.name!r})")
    else:
        raise ValueError(f"{model.name} runs on the subscription route, which needs a claude_code "
                         f"or codex scaffold, not {scaffold.name!r} ({scaffold.scaffold_type})")


def scaffold_config(model: ModelConfig, scaffold: ScaffoldConfig):
    """The `ape` scaffold config one role runs under, from its flat model and scaffold configs.

    Every review session is contained: no on-disk settings or MCP connectors, no shell or web, and
    the plain batch preamble. A subscription-route model runs under `claude_code` (Anthropic) or
    `codex` (OpenAI).
    """

    from ape.scaffolds import get_scaffold_class

    subscription = model.route == "subscription"
    if subscription:
        _check_subscription_compatibility(model, scaffold)
    llm: dict[str, Any] = {"model_name": None if subscription else model.model_name}
    if not subscription:
        llm.update({key: value for key, value in (("reasoning_effort", model.reasoning_effort),
                                                  ("temperature", model.temperature),
                                                  ("max_tokens", model.max_tokens)) if value is not None})
        if model.openai_api == "responses":
            llm.update(openai_api="responses", openai_responses_reasoning_carryover=model.reasoning_carryover,
                       openai_responses_reasoning_summary="auto" if model.reasoning_summary else None)
    fields: dict[str, Any] = {
        "llm_config": llm, "batch_preamble": "plain", "workspace_environment": False,
        "execution": {"max_turns": scaffold.limits.max_turns,
                      "sample_max_tokens": scaffold.limits.per_case_token_cap,
                      "sample_max_cost": scaffold.limits.per_case_cost_cap}}
    if scaffold.scaffold_type == "claude_code":
        # The pinned CLI runs on both routes, so a model x harness factorial compares one harness.
        # `fast_llm_config=None` has the relay serve the CLI's background and subagent ("haiku")
        # calls with this model too, not ape's default of gpt_5_nano on a direct OpenAI key.
        fields.update(tools=scaffold.tools, disallowed_tools=list(CLAUDE_CODE_REFUSED), setting_sources=[],
                      strict_mcp_config=True, permission_mode=scaffold.permission_mode,
                      contain_to_workspace=scaffold.contain_to_workspace, cli_version=scaffold.cli_version,
                      fast_llm_config=None)
        if subscription:
            # On the relay route effort stays unset (refused there): the backend's reasoning is llm_config's.
            fields.update(claude_model=model.model_name, effort=model.reasoning_effort)
    elif scaffold.scaffold_type == "codex":
        if subscription:
            fields.update(
                sandbox_mode=scaffold.sandbox_mode or "read-only",
                web_search=False,
                network_access=False,
                use_native_tools=True,
                disabled_features=list(CODEX_DISABLED_FEATURES),
                codex_model=model.model_name,
                reasoning_effort=model.reasoning_effort,
                cli_version=scaffold.cli_version,
            )
        elif scaffold.sandbox_mode:
            fields["sandbox_mode"] = scaffold.sandbox_mode
    return get_scaffold_class(scaffold.scaffold_type).config_class.model_validate(fields)


def role_configs(inputs: RunInputs) -> dict[str, Any]:
    """Each role's `ape` scaffold config, from the model and scaffold settings `inputs` recorded."""

    return {role: scaffold_config(ModelConfig.model_validate(inputs.models.get(role, inputs.models["default"])),
                                  ScaffoldConfig.model_validate(inputs.scaffolds.get(role, inputs.scaffolds["default"])))
            for role in {*inputs.models, *inputs.scaffolds}}


def verifier_backend(inputs: RunInputs) -> str:
    """The Lean backend the default role's scaffold names (`runtime.verifier_backend`)."""

    return ScaffoldConfig.model_validate(inputs.scaffolds["default"]).runtime.verifier_backend


# --- one archived generation ---------------------------------------------------------------------


def case_runtime(pr: PRInput, inputs: RunInputs, *, archive_root: Path, mock: bool,
                 workspaces_root: Path | None = None, corpora: Mapping[str, Path] | None = None,
                 parent_review: Review | None = None, run_dir: Path | None = None,
                 workspace: bool = True) -> LocalRuntime:
    """The `LocalRuntime` one generation's steps run in: mock, or each role under the `ape` scaffold
    its recorded configs describe. Shared steps are cached under `<archive_root>/.cache`, scoped by
    `step_scope(inputs)`, so every caller of the same generation shares them. In ape mode the PR's
    reviewed workspace and its Lean verifier are resolved unless `workspace` is False (a run whose
    steps never touch the workspace)."""

    from ape_review.knowledge import parse_timestamp

    common = dict(cache_dir=Path(archive_root) / ".cache", generation_id=inputs.generation_id,
                  cutoff_at=parse_timestamp(inputs.cutoff_at) if inputs.cutoff_at else None,
                  parent_review=parent_review, exclude_pr=pr.pr_number,
                  changed_files=[change.path for change in pr.changed_files], corpora=corpora,
                  step_scope=step_scope(inputs, mode="mock" if mock else "ape"))
    if mock:
        return LocalRuntime(mock_responder=mock_answer, **common)
    backend = verifier_backend(inputs)
    if not workspace:
        return LocalRuntime(role_configs=role_configs(inputs), verifier_backend=backend, run_dir=run_dir, **common)
    from ape_review.verifier_server import make_verifier
    from ape_review.workspaces import resolve_reviewed_workspace

    resolved = resolve_reviewed_workspace(pr, workspaces_root=workspaces_root)
    return LocalRuntime(role_configs=role_configs(inputs), workspace_root=resolved.workspace_root,
                        lean=make_verifier(backend, resolved.workspace_root, resolved.base_workspace_root,
                                           resolved.rebuilt_modules),
                        verifier_backend=backend, run_dir=run_dir, **common)


async def review_archived(pr: PRInput, inputs: RunInputs, *, archive_root: Path, mock: bool,
                          workspaces_root: Path | None = None,
                          corpora: Mapping[str, Path] | None = None) -> Review:
    """Run `inputs.reviewer` on `pr` and seal the review in its mode’s archive directory.

    A sealed generation is returned without a model call. A wrapper arm's parent is the sealed,
    digest-checked review `inputs.parent_generation_id` names, never a regenerated one. `mock`
    answers every step with `mock_answer`; otherwise each role runs under the `ape` scaffold its
    recorded configs describe, over the PR's reviewed workspace.
    """

    from ape_review.reviewers import build_reviewer  # the reviewers import this module

    if (pr.case_id, pr.patch_sha256) != (inputs.case_id, inputs.patch_sha256):
        raise ValueError(f"inputs are for {inputs.case_id}, not {pr.case_id} at this patch")
    if inputs.mock and not mock:
        raise ArchiveModeError("refusing mock run inputs for execute")
    if mock:
        inputs = inputs.model_copy(update={"mock": True})
    runs_root = mode_root(archive_root, mock=mock)
    parent = (RunArchive.load_verified(runs_root / inputs.parent_generation_id, mock=mock)[1].review
              if inputs.parent_generation_id else None)
    reviewer = build_reviewer(inputs.reviewer, inputs.effective_config)

    async def produce() -> Review:
        ctx = case_runtime(pr, inputs, archive_root=archive_root, mock=mock, workspaces_root=workspaces_root,
                           corpora=corpora, parent_review=parent,
                           run_dir=None if mock else runs_root / inputs.generation_id / "ape")
        return await reviewer.review(pr, ctx)

    return await run_archived(archive_root, inputs, produce)
