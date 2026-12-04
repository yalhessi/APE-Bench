"""
Task Base Module.

This module provides the foundational classes for defining and executing tasks
in the APE framework:

- BaseTaskConfig: Configuration base class for task-specific settings
- BaseTaskData: Data model base class containing task input data
- EvaluationResult: Intermediate result from task evaluation
- BaseTaskResult: Final result model containing execution outcomes
- BaseTask: Base class that all task types must inherit from

The task system supports automatic attempt path management, environment setup,
and result aggregation for batch execution scenarios.
"""

import importlib
import inspect
from typing import Dict, Any, Iterable, List, TYPE_CHECKING, Optional, Callable, Awaitable
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime
import uuid
import json
import hashlib
from ape.orchestration.config import DEFAULT_MAX_CONCURRENCY
from ape.utils.logging import create_logger
from ape.utils import deep_merge

# Import data models
from ape.tasks.models import WorkspaceInfo

# Runtime import of TokenUsage to avoid Pydantic forward reference issues
from ape.llm_clients.models import TokenUsage

if TYPE_CHECKING:
    from ape.scaffolds.config import BaseScaffoldConfig
    import logging


class SemanticValidationConfig(BaseModel):
    """Configuration for semantic validation with judge-related settings."""

    enabled: bool = True
    judge_method: str = "agentic"  # "static" or "agentic"
    static_semantic_samples: int = 4
    agentic_semantic_samples: int = 3
    num_processes: int = 0  # Process count for judgment (0 = main process with async)
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY  # Maximum concurrent coroutines for judgment
    scaffold_type: str = "ape_agent"  # Scaffold used for judge tasks
    max_turns: int = 100
    judge_mode: str = "with_ground_truth"  # "generated_only" or "with_ground_truth"
    model: str = "gpt_5_mini"  # Model used for judge tasks
    runtime_type: str = "local"  # Runtime for judge tasks: "local" (default), "sandbox", "container"


class BaseTaskConfig(BaseModel):
    """Base class for task configuration - serves as a type marker.

    Note: Access control has been moved to WorkspaceInfo (ape.tasks.models.WorkspaceInfo).
    Tasks modify WorkspaceInfo's access control fields directly in setup().
    """
    model_config = ConfigDict(extra='forbid')
    # Tool configuration
    enabled_tools: Optional[List[str]] = None
    disabled_tools: Optional[List[str]] = None

    def apply_to_scaffold_config(self, scaffold_config: 'BaseScaffoldConfig') -> None:
        """Apply task configuration to scaffold configuration.

        Subclasses can override this method to apply task-level configuration
        (e.g., lean_verify) to scaffold's tools_config, ensuring the tool layer
        can use the task configuration.

        Args:
            scaffold_config: Scaffold configuration to modify (modified in-place).
        """
        pass  # Base class performs no modifications by default

#: The `json_schema_extra` key that marks a task-data field as entering `global_index` only when it
#: is set (not None). Use `knob()` to declare one.
IDENTITY_WHEN_SET = "identity_when_set"


def knob(description: str, **kwargs: Any) -> Any:
    """A task-data field that is None until a run sets it, and absent from `global_index` until then.

    `global_index` hashes the whole data model, defaults included, so declaring one ordinary new
    field moves the identity of every task of that type -- even where the field is never set --
    and every orchestrator cache and resume then misses, silently re-running work already paid
    for. A knob does not: unset, it is left out of the hash, so the tasks that do not use it keep
    the identity they had; set, it is hashed like any field, so the tasks that do use it fork, as
    they must. None means "off": read it as a falsy value, and never give it another default --
    a default that changes would change behaviour without changing the identity.
    """

    extra = dict(kwargs.pop("json_schema_extra", None) or {})
    extra[IDENTITY_WHEN_SET] = True
    return Field(default=None, description=description, json_schema_extra=extra, **kwargs)


class BaseTaskData(BaseModel):
    """Base class for task data models.

    All concrete task data models should inherit from this class.
    Provides automatic content-based hashing for deduplication.
    """
    task_type: str = Field(..., description="Task type identifier")
    task_id: str
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Task metadata")
    global_index: str = Field(default="", description="Content-based unique identifier")

    # Document databases for doc_retrieve tool
    document_databases: Optional[List[str]] = Field(
        default=None,
        description="Document database names for doc_retrieve"
    )

    def model_post_init(self, __context: Any) -> None:
        """Generate global_index after model initialization."""
        self.global_index = self.generate_global_index()

    def generate_global_index(self) -> str:
        """Generate a content-based unique identifier.

        Creates a SHA256 hash from stable content fields, excluding task_id,
        metadata, and global_index itself to ensure identical content produces
        identical hashes.

        Returns:
            A 64-character hexadecimal hash string.
        """
        exclude = {'task_id', 'metadata', 'global_index'}
        # A `knob()` field enters the identity only once it is set; see `knob`.
        for name, info in type(self).model_fields.items():
            extra = info.json_schema_extra
            if isinstance(extra, dict) and extra.get(IDENTITY_WHEN_SET) and getattr(self, name) is None:
                exclude.add(name)
        data_for_hash = self.model_dump(mode='json', exclude=exclude)
        hash_content = json.dumps(data_for_hash, sort_keys=True, ensure_ascii=False)
        hash_obj = hashlib.sha256(hash_content.encode('utf-8'))
        return hash_obj.hexdigest()


class EvaluationResult(BaseModel):
    """Intermediate result from task evaluation.

Used by evaluators to return assessment results, which are then
converted to task-specific BaseTaskResult subclasses.
    """
    model_config = ConfigDict()

    success: bool = Field(..., description="Whether the evaluation completed successfully")
    score: float = Field(..., ge=0.0, le=1.0, description="Evaluation score (0.0-1.0)")
    message: Optional[str] = Field(None, description="Status message or feedback")
    metrics: Optional[Dict[str, Any]] = Field(None, description="Quantitative metrics and evaluation data")
    nested_token_usage: Optional[TokenUsage] = Field(None, description="Token usage from nested task executions")


class BaseTaskResult(BaseModel):
    """Base class for task execution results.

    Provides standard fields for all task types. Concrete task types
    can inherit from this class and add task-specific fields.
    """
    model_config = ConfigDict()

    # Identity fields
    task_id: str = Field(..., description="Unique task identifier")
    task_type: str = Field(..., description="Task type name")
    global_index: str = Field(..., description="Content-based unique identifier")

    # Core results
    success: bool = Field(..., description="Whether the task completed successfully")
    score: float = Field(..., ge=0.0, le=1.0, description="Task completion score (0.0-1.0)")

    # Execution statistics (populated by runner)
    execution_time: Optional[float] = Field(None, ge=0.0, description="Execution time in seconds")
    error: Optional[str] = Field(None, description="Error details if task failed")
    started_at: Optional[datetime] = Field(None, description="Task start timestamp")
    completed_at: Optional[datetime] = Field(None, description="Task completion timestamp")

    # Extensible metadata
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Task-specific metadata")

    # Token usage statistics
    token_usage: Optional[TokenUsage] = Field(None, description="LLM token usage statistics")
    nested_token_usage: Optional[TokenUsage] = Field(None, description="Token usage from nested tasks")

    # Custom metrics for task-specific statistics
    custom_metrics: Optional[Dict[str, float]] = Field(None, description="Task-specific metrics")


class BaseTask:
    """Base class for all task types.

    Subclasses must define the following class variables:
        task_type: Unique string identifier for the task type
        data_class: TaskData subclass for input data
        task_config_class: TaskConfig subclass for configuration
        task_result_class: BaseTaskResult subclass for output

    Attributes:
        data: Task input data
        config: Scaffold configuration
        attempt_path: Workspace attempt path (set during setup)
        workspaces_dir: Workspaces directory path (set during setup)
        scratch_workspace: Scratch workspace reference
        target_workspace: Target workspace (optional)
        reference_workspaces: Reference workspaces (optional)
        logger: Logger instance (set during setup)
        session_replay: A `SessionReplay` directive when this attempt starts from a recorded
            conversation rather than from its prompt; set at the runtime boundary from the
            task data's `session_replay` key, never by the task (scaffolds/ape_agent/replay.py)
    """

    # Class variables to be defined by subclasses
    task_type: str = None
    data_class: type[BaseTaskData] = None
    task_config_class: type['BaseTaskConfig'] = None
    task_result_class: type['BaseTaskResult'] = BaseTaskResult
    #: The tool whose call records this task's result and ends the session, under the name the
    #: task registers it by. A scaffold names it when a turn ends with nothing submitted
    #: (`scaffolds.prompts.no_submission_prompt`), so a class that registers another one says so.
    submit_tool: str = "submit_result"

    def __init__(self, data: BaseTaskData, config: 'BaseScaffoldConfig'):
        """Initialize task instance.

        Args:
            data: Task input data.
            config: Scaffold configuration.
        """
        self.data = data
        self.config = config
        self.attempt_path: Optional[Path] = None
        self.workspaces_dir: Optional[Path] = None
        self.scratch_workspace: Optional[WorkspaceInfo] = None
        self.target_workspace: Optional[WorkspaceInfo] = None
        self.reference_workspaces: Optional[List[WorkspaceInfo]] = None
        self.logger: Optional['logging.LoggerAdapter'] = None
        self.termination_callback: Optional[Callable[['BaseTaskResult'], Awaitable[None]]] = None
        self.progress_callback: Optional[Callable[[str], Any]] = None
        self.session_replay = None
        #: The dict this task was built from, when it was built from one. Kept because
        #: `BaseTaskData` ignores keys it does not declare, so a reserved run-level key --
        #: `execution_limits`, `session_replay` -- exists only here after validation.
        self.payload: Optional[Dict[str, Any]] = None

        if self.data.task_type != self.task_type:
            raise ValueError(
                f"Task data type '{self.data.task_type}' does not match task class type '{self.task_type}'"
            )

    async def emit_progress(self, message: str) -> None:
        """Emit a user-facing progress message when a callback is available."""
        if not self.progress_callback:
            return

        result = self.progress_callback(message)
        if inspect.isawaitable(result):
            await result

    def job_data(self) -> Dict[str, Any]:
        """What the orchestrator hands the worker for this task.

        The validated model's dump, plus any key the model ignored. Reserved run-level keys
        travel in the payload rather than in the task's own schema -- they say how to *run* a
        task, not what it is -- and `BaseTaskData` drops what it does not declare, so a dump
        alone loses them. That is not theoretical: it silently discarded every
        `execution_limits` the lead attached to its arms (so the arms ran under the nested
        orchestrator's `sample_max_cost`, not the run's `standard_budget_cap`), and it turned
        a decision-turn replay into an ordinary run from the prompt -- which still produced
        submissions, and would have been read as replay consistency.
        """

        dumped = self.data.model_dump(mode="json")
        extra = {key: value for key, value in (self.payload or {}).items() if key not in dumped}
        return {**dumped, **extra}

    async def setup(
        self,
        termination_callback,
        orchestrator_id: str,
        attempt_path: Optional[Path] = None
    ) -> 'logging.LoggerAdapter':
        """Set up task workspaces and logging (template method).

        Args:
            termination_callback: Callback function for task termination.
            orchestrator_id: Orchestrator ID for path control ("cli" for CLI mode).
            attempt_path: Orchestrator-provided attempt path (if any).

        Returns:
            Logger instance for the scaffold to use.
        """
        try:
            self.is_cli_mode = (orchestrator_id == "cli")
            await self.emit_progress(f"Preparing task workspace for {self.task_type}...")

            # Ensure attempt_path exists (unified handling for both orchestrator and CLI modes)
            attempt_path = await self.__class__._ensure_attempt_path(
                config=self.config,
                orchestrator_id=orchestrator_id,
                attempt_path=attempt_path,
                data=self.data,
                task_type=self.task_type if hasattr(self, 'task_type') else None
            )

            # Create logger BEFORE setup_attempt so all components (RestoreManager, etc.) receive proper logger
            # This prevents workspace logs from being printed to stdout
            logs_dir = attempt_path / self.config.logs_dir_name
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            log_file = logs_dir / f"scaffold_{timestamp}.log"
            self.logger = create_logger(log_file=log_file, to_console=False)

            # Setup attempt directory and workspaces (scratch, target, reference)
            # Call class method and unpack results (attempt_path already exists, so this is idempotent)
            attempt_path, scratch_workspace, target_workspace, reference_workspaces = await self.__class__.setup_attempt(
                data=self.data,
                config=self.config,
                orchestrator_id=orchestrator_id,
                attempt_path=attempt_path,
                logger=self.logger,
                progress_callback=self.progress_callback,
            )

            # Set instance variables
            self.attempt_path = attempt_path
            self.workspaces_dir = attempt_path / self.config.workspaces_dir_name
            self.scratch_workspace = scratch_workspace
            self.target_workspace = target_workspace
            self.reference_workspaces = reference_workspaces
            self.termination_callback = termination_callback

            self.logger.info(
                f"Workspace ready for task {self.data.task_id} "
                f"(global_index: {self.data.global_index}) at {attempt_path}"
            )

            return self.logger

        except Exception as e:
            raise RuntimeError(
                f"Failed to create workspace for task {self.data.task_id}: {e}"
            ) from e
    
    @classmethod
    async def setup_attempt(
        cls,
        data: 'BaseTaskData',
        config: 'BaseScaffoldConfig',
        orchestrator_id: str,
        attempt_path: Optional[Path] = None,
        logger: Optional['logging.LoggerAdapter'] = None,
        progress_callback: Optional[Callable[[str], Any]] = None,
    ) -> tuple[Path, WorkspaceInfo, Optional[WorkspaceInfo], Optional[List[WorkspaceInfo]]]:
        """Setup attempt directory structure (class method).

        Creates the basic attempt structure:
        - logs/ directory
        - conversations/ directory
        - workspaces/scratch/ directory

        Subclasses (e.g., BaseLeanTask) override this to add additional setup.

        Args:
            data: Task data
            config: Scaffold configuration
            orchestrator_id: Orchestrator ID or 'cli' for CLI mode.
            attempt_path: Optional pre-created attempt path.
            logger: Optional logger

        Returns:
            Tuple of (attempt_path, scratch_workspace, target_workspace, reference_workspaces)
        """
        attempt_path = await cls._ensure_attempt_path(
            config,
            orchestrator_id,
            attempt_path,
            data,
            cls.task_type if hasattr(cls, 'task_type') else None
        )

        # Create workspaces directory structure
        workspaces_dir = attempt_path / config.workspaces_dir_name
        workspaces_dir.mkdir(parents=True, exist_ok=True)

        # Create scratch workspace (actual directory)
        scratch_path = workspaces_dir / "scratch"
        scratch_path.mkdir(parents=True, exist_ok=True)

        scratch_workspace = WorkspaceInfo(
            name="scratch",
            path=scratch_path,
            target_path=scratch_path,
            commit_hash=None,
            repo_url=None,
            default_target=None
        )

        return attempt_path, scratch_workspace, None, None

    @classmethod
    async def _ensure_attempt_path(
        cls,
        config: 'BaseScaffoldConfig',
        orchestrator_id: str,
        attempt_path: Optional[Path] = None,
        data: Optional['BaseTaskData'] = None,
        task_type: Optional[str] = None
    ) -> Path:
        """Ensure attempt directories exist and return their paths."""
        if attempt_path:
            attempt_path.mkdir(parents=True, exist_ok=True)
        else:
            attempt_path = await cls._create_attempt_path(config, orchestrator_id, data, task_type)

        (attempt_path / config.logs_dir_name).mkdir(parents=True, exist_ok=True)
        (attempt_path / config.conversations_dir_name).mkdir(parents=True, exist_ok=True)

        return attempt_path

    async def signal_termination(self, result: 'BaseTaskResult') -> None:
        """Invoke termination callback if available."""
        if self.termination_callback:
            await self.termination_callback(result)

    @classmethod
    async def _create_attempt_path(
        cls,
        config: 'BaseScaffoldConfig',
        orchestrator_id: str,
        data: Optional['BaseTaskData'] = None,
        task_type: Optional[str] = None
    ) -> Path:
        """Create attempt directory structure.

        Args:
            config: Scaffold configuration
            orchestrator_id: Orchestrator ID or 'cli' for CLI mode.
            data: Optional task data for metadata
            task_type: Optional task type for metadata

        Returns:
            attempt_path.
        """
        runs_base = config.runs_base_dir
        base_path = runs_base / orchestrator_id
        base_path.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        uuid_str = str(uuid.uuid4())[:8]
        instance_id = f"agent_{timestamp}_{uuid_str}"

        attempt_path = base_path / instance_id
        attempt_path.mkdir(parents=True, exist_ok=True)

        if data:
            metadata = {
                "task_id": data.task_id,
                "task_type": task_type or "unknown",
                "global_index": data.global_index,
                "orchestrator_id": orchestrator_id,
                "created_at": datetime.now().isoformat(),
                "instance_id": instance_id,
                "workspaces_dir": "workspaces",
                "task_data": data.model_dump(mode='json'),
                "task_config": config.task_config.model_dump(mode='json') if config.task_config else {}
            }

            metadata_file = attempt_path / "metadata.json"
            import aiofiles
            async with aiofiles.open(metadata_file, 'w', encoding='utf-8') as f:
                await f.write(json.dumps(metadata, ensure_ascii=False, indent=2))

        return attempt_path

    @classmethod
    def create_data_from_dict(cls, data: Dict[str, Any]) -> BaseTaskData:
        """Create task data instance from dictionary.

        Subclasses may override for custom data creation logic.

        Args:
            data: Dictionary containing task data fields.

        Returns:
            BaseTaskData instance.
        """
        if cls.data_class is None:
            raise ValueError(f"Task class {cls.__name__} must define data_class")

        return cls.data_class.model_validate(data)

    @classmethod
    def from_data(cls, data: Dict[str, Any], config: 'BaseScaffoldConfig') -> 'BaseTask':
        """Create task instance from data dictionary and configuration."""
        task_data = cls.create_data_from_dict(data)
        return cls(task_data, config)

    async def spawn_subtasks(self, specs, *, group: str = "subtasks", logger=None,
                             base=None, concurrency: Optional[int] = None,
                             execution_overrides: Optional[Dict[str, Any]] = None,
                             orchestrator_id: Optional[str] = None,
                             task_config_overrides: Optional[Dict[str, Any]] = None):
        """Run child tasks and get one `ChildRun` back per spec.

        Children inherit none of this task's own settings; `task_config_overrides` is the whole
        of what they are configured with beyond their class defaults.

        The framework primitive for nested work. `TaskOrchestrator(` was constructed directly
        in four files with three different conventions, and the divergent one cost this project
        a class of accounting failures -- paused work booked at $0.00, an enclosing group's
        totals stamped onto every child, a run scored as complete over coverage it never had.

        Directory layout, isolation, per-task limits, bounded concurrency, the execution index
        and usage aggregation live in `ape.orchestration.subtasks`, once, for every task family
        present and future.

        Returns `({spec_id: ChildRun}, results)`. A `ChildRun` carries the spec, the
        `TaskOutcome` and the child's own typed result -- including for a child that paused,
        which the orchestrator never aggregates and which every reader that iterated
        `results.task_results` therefore lost. Pass `nested_usage(runs)` to
        `create_result(nested_token_usage=...)` so the children's spend reaches the parent's
        own usage -- omitting that is how a lead's ledger and its manifest disagreed.
        """

        from ape.orchestration.subtasks import DEFAULT_NESTED_CONCURRENCY, run_subtasks

        return await run_subtasks(
            specs,
            attempt_path=self.attempt_path,
            config=base if base is not None else self.config,
            group=group, logger=logger or getattr(self, "logger", None),
            concurrency=DEFAULT_NESTED_CONCURRENCY if concurrency is None else concurrency,
            execution_overrides=execution_overrides,
            orchestrator_id=orchestrator_id,
            task_config_overrides=task_config_overrides,
            # Where this task's children ran, written down rather than inferred from a
            # directory name later. Both are task-data fields the review family sets; a family
            # that sets neither simply gets no index and no parent id.
            index_path=getattr(self.data, "execution_index_path", None),
            parent_id=getattr(self.data, "episode_id", None) or self.data.task_id,
        )

    @property
    def submit_tool_name(self) -> str:
        """`submit_tool` as the model is shown it, behind the scaffold's MCP server prefix."""
        return f"{self.config.mcp_server_name}{self.submit_tool}"

    async def register_task_tools(self, mcp) -> None:
        """Register task-specific tools. Override in subclasses."""
        pass

    async def create_user_prompt(self) -> str:
        """Create user prompt for the task. Default returns empty string."""
        return ""

    def create_result(self, **kwargs) -> BaseTaskResult:
        """Create task result using the configured task_result_class.

        **A keyword the result class does not declare is refused, not dropped.**
        `BaseTaskResult` is pydantic with the default `extra="ignore"`, so an undeclared
        keyword reached here, vanished, and left the suite green -- which is the producer end
        of this repository's most expensive bug class. It has cost a field six times:
        `abstention` on a candidate result, `model_confidence` and `rejected_alternatives`
        between candidates and findings, `execution_limits` and `session_replay` between the
        orchestrator and the worker, and `documentation` vs `docs` in the concern vocabulary.
        Every one of them looked like a working feature until something downstream read zero.

        Only *construction* is strict. Loading a persisted `task_result.json` still goes
        through `model_validate` (`persistence.py::TaskStorage._normalize_sample`), which stays
        lenient on purpose: a result written before a field existed must keep loading, or every
        historical run becomes unreadable.
        """
        if self.task_result_class is None:
            raise ValueError(f"Task class {self.__class__.__name__} must define task_result_class")
        undeclared = sorted(set(kwargs) - set(self.task_result_class.model_fields))
        if undeclared:
            raise TypeError(
                f"{type(self).__name__}.create_result() was given "
                f"{undeclared}, which {self.task_result_class.__name__} does not declare. "
                f"Pydantic would ignore them and the value would be lost with no error. "
                f"Declare the field on the result class, or stop passing it."
            )
        identity_fields = {
            "task_id": self.data.task_id,
            "task_type": self.task_type or self.data.task_type,
            "global_index": self.data.global_index,
        }
        identity_fields.update(kwargs)
        return self.task_result_class(**identity_fields)

    def should_terminate(self, evaluation_result: EvaluationResult = None) -> bool:
        """Determine if execution should terminate.

        Default implementation terminates when score reaches 1.0.
        Subclasses may override for custom termination logic.

        Args:
            evaluation_result: Evaluation result to check.

        Returns:
            True if execution should terminate.
        """
        if evaluation_result is None:
            return False
        return evaluation_result.score == 1.0
    
    @classmethod
    def product_of(cls, result: BaseTaskResult) -> Optional[Any]:
        """The domain product of a legal submission, or None when there is none.

        The output contract of design §5 (`docs/research/task-dataflow-refactor-design-2026-10-22.md`):
        execution status, a file on disk and a legal product are different facts, and readers ask for
        the product through `ape.orchestration.products.sample_products`, which calls this only on a
        result of the task's own class. The default is the result itself when it reports success. A
        task whose domain output is a part of its result overrides this to return that part; it must
        never return a default or empty product for a failure.
        """

        return result if getattr(result, "success", False) else None

    @classmethod
    def _aggregate_resources(cls, results: List[BaseTaskResult]) -> dict:
        """Aggregate resource consumption statistics from multiple results."""
        valid_usages = [r.token_usage for r in results if r.token_usage]
        aggregated_usage = valid_usages[0] if valid_usages else None

        return {
            "execution_time": sum(r.execution_time for r in results if r.execution_time),
            "started_at": min((r.started_at for r in results if r.started_at), default=None),
            "completed_at": max((r.completed_at for r in results if r.completed_at), default=None),
            "token_usage": aggregated_usage
        }

    @classmethod
    def aggregate_results(cls, results: List[BaseTaskResult]) -> BaseTaskResult:
        """Aggregate multiple task results. Default: select highest score."""
        if not results:
            raise ValueError("No results to aggregate")

        best_result = max(results, key=lambda r: r.score)
        resources = cls._aggregate_resources(results)

        return best_result.model_copy(update=resources)

    @classmethod
    def is_best_result(cls, result: BaseTaskResult) -> bool:
        """Check if result is optimal (for early termination).

        Args:
            result: Task result to check.

        Returns:
            True if result is optimal (default: score == 1.0).
        """
        return result.success and result.score == 1.0

    @classmethod
    def aggregate_custom_metrics(cls, results: List[BaseTaskResult]) -> Optional[Dict[str, float]]:
        """Aggregate custom metrics across multiple task results.

        Default implementation computes macro-average of numeric metrics.
        Subclasses may override for custom aggregation (e.g., confusion matrix).

        Args:
            results: List of task results (each already aggregated).

        Returns:
            Aggregated metrics dictionary, or None if no metrics.
        """
        from collections import defaultdict

        if not results:
            return None

        metrics_by_key = defaultdict(list)

        for result in results:
            if result.success and result.custom_metrics:
                for key, value in result.custom_metrics.items():
                    if isinstance(value, (int, float)):
                        metrics_by_key[key].append(float(value))

        aggregated = {}
        for key, values in metrics_by_key.items():
            if values:
                aggregated[key] = sum(values) / len(values)

        return aggregated if aggregated else None

# Global task registry
_tasks: Dict[str, type['BaseTask']] = {}


def register_task(task_type: str, task_class: type['BaseTask']) -> None:
    """Register a task type in the global registry."""
    _tasks[task_type] = task_class


def import_task_modules(module_paths: Iterable[str]) -> None:
    """Import task modules so their `register_task` calls have run in this process.

    The registry is per process. `ape.tasks` registers the built-in families on import; a
    package outside `ape` registers its own when its module is imported, and a process that
    only ever imported `ape` -- a `spawn`ed worker, `python -m ape.scaffolds.runner` -- has
    never imported it. `ExecutionConfig.task_modules` names those modules, travels with the
    serialized config, and is imported here before any lookup. Importing is idempotent; a
    module that cannot be imported raises rather than leaving its task types unregistered.
    """

    for module_path in module_paths:
        importlib.import_module(module_path)


def merge_task_modules(*groups: Iterable[str]) -> List[str]:
    """The task modules of several sources (config file, command line) as one ordered list."""

    return list(dict.fromkeys(module for group in groups for module in group))


def submission_tools() -> set:
    """Every registered task's submission tool (`submit_tool`), unprefixed: the calls that end a
    session rather than ask a tool something."""
    return {task_class.submit_tool for task_class in _tasks.values()}


def get_task_class(task_type: str) -> type['BaseTask']:
    """Get task class from registry.

    Args:
        task_type: Task type identifier

    Returns:
        Task class

    Raises:
        ValueError: If task type is not registered
    """
    if task_type not in _tasks:
        raise ValueError(
            f"Unknown task type: {task_type}. "
            f"Registered types: {list(_tasks.keys())}"
        )
    return _tasks[task_type]


def result_counts_as_pass(result: BaseTaskResult) -> bool:
    """Check whether a task result counts as a pass in orchestration summaries."""
    task_class = get_task_class(result.task_type)
    return task_class.is_best_result(result)


class TaskConfigError(ValueError):
    """A task setting that would not take effect: an unknown key, or another task's config."""


def resolve_task_config(
    task_class: type,
    config: Optional['BaseScaffoldConfig'],
    *,
    record_overrides: Optional[Dict[str, Any]] = None,
    invocation_overrides: Optional[Dict[str, Any]] = None,
) -> BaseTaskConfig:
    """The one place a task's effective configuration is decided.

    Planning, direct construction, worker reconstruction and nested execution all reach a task
    through `create_task_from_data`, and so through here. Precedence, lowest first:

    1. the task class's defaults;
    2. `config.task_config`, when it is a concrete config of this task's own class -- what a
       caller that builds one by hand (`create_task_config_for_type`) means;
    3. `task_config_overrides` carried in the task's own record;
    4. the invocation's `task_config_overrides` (the run config's `task_config:` block).

    **Every key must take effect, or the task is refused.** Until 2026-10-22 the overrides were
    filtered to the config class's fields before strict validation could see them, and the
    supplied `config.task_config` was never read: a misspelled override became the default,
    `finding_budget: 3` given as a concrete config ran as 20, both nested judges ran under their
    defaults whatever `judge_mode` they were built with, and a parent's settings were broadcast
    into children of another task type and silently kept where the names happened to match
    (`docs/todo/framework-defects-2026-09.md`, §1). A key that is not a field of this task's
    config is now an error naming the task type, the layer it came from and the key.

    A concrete config of another task's class is refused too: it is a parent's resolved config
    reaching a child, which is exactly the broadcast the nested primitive no longer performs
    (`ape.orchestration.subtasks.nested_config`). A child's settings are passed explicitly.
    """

    config_class = task_class.task_config_class
    task_type = getattr(task_class, "task_type", task_class.__name__)
    known = set(config_class.model_fields)
    layers = []

    supplied = getattr(config, "task_config", None) if config is not None else None
    if supplied is not None:
        if not isinstance(supplied, config_class):
            raise TaskConfigError(
                f"task {task_type!r} was given a {type(supplied).__name__} as its config, which "
                f"is not a {config_class.__name__}. A config built for one task type does not "
                f"configure another; pass the child's settings as task_config_overrides.")
        layers.append(("config.task_config", supplied.model_dump(mode="json", exclude_unset=True)))

    for name, value in (("the task record's task_config_overrides", record_overrides),
                        ("task_config_overrides", invocation_overrides)):
        if value is None:
            continue
        if not isinstance(value, dict):
            raise TaskConfigError(f"{name} for task {task_type!r} must be a mapping, "
                                  f"not {type(value).__name__}")
        layers.append((name, value))

    merged: Dict[str, Any] = {}
    for name, values in layers:
        unknown = sorted(set(values) - known)
        if unknown:
            raise TaskConfigError(
                f"{name} sets {unknown} for task {task_type!r}, but {config_class.__name__} has "
                f"no such field, so the setting would have no effect. Known fields: "
                f"{sorted(known)}.")
        merged = deep_merge(merged, values)
    return config_class.model_validate(merged)


def create_task_from_data(
    data: Dict[str, Any],
    config: 'BaseScaffoldConfig',
    task_config_overrides: Optional[Dict[str, Any]] = None
) -> 'BaseTask':
    """Create a task instance from data dictionary.

    Args:
        data: Task data dictionary (must include 'task_type' field).
        config: Base scaffold configuration.
        task_config_overrides: Optional overrides for task configuration.

    Returns:
        Task instance.

    Raises:
        ValueError: If task_type is missing or not registered.
    """
    task_type = data.get('task_type')
    if not isinstance(task_type, str) or not task_type.strip():
        raise ValueError(
            f"task_data must contain 'task_type' field. Got: {list(data.keys())}"
        )

    # Every path that rebuilds a task comes through here, so the config's external task
    # modules are registered before the lookup whichever process this is.
    import_task_modules(config.execution.task_modules)
    task_class = get_task_class(task_type)
    if task_class.task_type != task_type:
        raise ValueError(
            f"Task class {task_class.__name__} has task_type={task_class.task_type}, "
            f"but requested {task_type}"
        )

    task_config = resolve_task_config(
        task_class, config,
        record_overrides=data.get("task_config_overrides"),
        invocation_overrides=task_config_overrides,
    )

    task_specific_config = config.model_copy(update={'task_config': task_config}, deep=True)
    task_config.apply_to_scaffold_config(task_specific_config)

    task = task_class.from_data(data, task_specific_config)
    # So reserved run-level keys survive validation; see `BaseTask.job_data`.
    task.payload = dict(data)
    return task


def create_task_config_for_type(task_type: str, **overrides) -> 'BaseTaskConfig':
    """Create task configuration for a specific task type.

    Args:
        task_type: Task type identifier.
        **overrides: Configuration parameters to override.

    Returns:
        BaseTaskConfig instance for the specified task type.

    Raises:
        ValueError: If task_type is not registered.
    """
    task_class = get_task_class(task_type)
    return task_class.task_config_class.model_validate(overrides)


def list_task_types() -> List[str]:
    """Return registered task types in sorted order."""
    return sorted(_tasks.keys())
