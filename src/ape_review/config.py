"""Flat study configuration and the three semantic identities (reviewer, generation, reading).

Each config kind lives in its own directory under `configs/` (`models`, `scaffolds`, `cases`,
`studies`) and is one self-contained YAML file. There is no `extends:` inheritance: a file that
uses it is refused, so a config always reads as exactly what runs.

Identities hash *effective* settings. Callers pass fully resolved dicts (every default
materialised), never `exclude_defaults` dumps, so changing a default changes the identity.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, TypeVar

import yaml
from pydantic import Field, PositiveInt, model_validator

from ape_review.archive import RunInputs
from ape_review.schema import PRInput, StrictModel, sha256_bytes, sha256_json

DEFAULT_CONFIGS_ROOT = Path("configs")
#: Prompt files named by a reviewer config are relative to the repository root.
REPO_ROOT = Path(__file__).resolve().parents[2]


class ModelConfig(StrictModel):
    name: str
    model_name: str
    provider: str | None = None
    route: Literal["provider", "subscription"] = "provider"
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    openai_api: Literal["responses"] | None = None
    reasoning_carryover: bool = True
    reasoning_summary: bool = False


class LimitsConfig(StrictModel):
    max_turns: int = Field(default=80, gt=0)
    per_case_token_cap: int = Field(default=1_800_000, gt=0)
    per_case_cost_cap: float = Field(default=5.0, gt=0)


class RuntimeConfig(StrictModel):
    """Execution policy. Excluded from `reviewer_id`: it changes how fast, not what, is reviewed."""

    max_concurrency: int = Field(default=4, gt=0)
    retry_attempts: int = Field(default=1, ge=0)
    verifier_backend: Literal["cold", "server"] = "cold"


class ScaffoldConfig(StrictModel):
    name: str
    scaffold_type: Literal["ape_agent", "claude_code", "codex"]
    tools: list[str] = Field(default_factory=list)
    contain_to_workspace: bool = True
    permission_mode: str = "dontAsk"
    sandbox_mode: str | None = None
    #: The pinned Claude Code CLI a `claude_code` session on the subscription route runs.
    cli_version: str | None = None
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)


class CaseSetConfig(StrictModel):
    name: str
    cases_jsonl: Path
    cases_sha256: str | None = None
    pr_numbers: list[int] | None = None
    exposure: Literal["dev_exposed", "unseen_validation", "sealed_test", "post_cutoff", "live"] = (
        "unseen_validation"
    )
    gold_path: Path | None = None
    strata_path: Path | None = None
    #: JSON `{case_id: ISO cutoff}` a study plans with; `--cutoffs` on the command line overrides it.
    cutoffs_path: Path | None = None
    #: `HistoryStore` JSONL corpora the gated `history_search` / `zulip_search` tools read.
    history_path: Path | None = None
    zulip_path: Path | None = None
    #: JSON `{"prs": {pr: [convention ids]}}` (or `{case_id: [ids]}`) that `study selection` scores
    #: convention selection against. Reference-informed: the benchmark reads it, no reviewer does.
    selection_key_path: Path | None = None

    def corpora(self) -> dict[str, Path]:
        """`{tool: corpus path}` for the corpora this case set names."""
        return {tool: path for tool, path in (("history_search", self.history_path),
                                              ("zulip_search", self.zulip_path)) if path is not None}


class ArmConfig(StrictModel):
    name: str
    reviewer: str
    config: dict[str, Any] = Field(default_factory=dict)
    parent_arm: str | None = None
    role_models: dict[str, str] = Field(default_factory=dict)
    role_scaffolds: dict[str, str] = Field(default_factory=dict)


class ScorerConfig(StrictModel):
    matcher_model: str
    matcher_scaffold: str
    rubrics: list[str] = Field(default_factory=lambda: ["issue_v1", "resolution_v1"])
    reading_budgets: list[int | None] = Field(default_factory=lambda: [5, 10, None])
    #: Independent blind readings of every packet (each its own judge session and alias order);
    #: the report averages them per ask. Two, as in the November replication.
    num_readers: int = Field(default=2, gt=0)
    single_review: bool = False
    anchor_arm: str | None = None
    check_patches: bool = True


class StudyExecutionConfig(StrictModel):
    """How many sessions a study runs at once. Execution policy: it enters no identity.

    A cell takes one slot of `max_concurrency` and one of each bucket it falls in, its model's
    route (`route:subscription`, `route:provider`) and the model itself (`model:<name>`); a bucket
    with no limit here is uncapped. `judge_concurrency` bounds `study score`'s judge sessions.
    """

    max_concurrency: PositiveInt = 12
    per_model_concurrency: dict[str, PositiveInt] = Field(default_factory=dict)
    per_route_concurrency: dict[str, PositiveInt] = Field(
        default_factory=lambda: {"subscription": 4, "provider": 8})
    judge_concurrency: PositiveInt = 8


class StudyConfig(StrictModel):
    study_id: str
    cases: str
    models: list[str] = Field(min_length=1)
    scaffolds: list[str] = Field(min_length=1)
    samples: int = Field(default=1, gt=0)
    cutoff_policy: Literal["pr_opening", "commit_time", "none"] = "pr_opening"
    scorer: ScorerConfig | None = None
    #: The arm `study report` compares every other arm against unless `--baseline` says otherwise.
    baseline_arm: str | None = None
    execution: StudyExecutionConfig = Field(default_factory=StudyExecutionConfig)
    arms: list[ArmConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_arm_references(self) -> StudyConfig:
        names = [arm.name for arm in self.arms]
        if len(set(names)) != len(names):
            raise ValueError(f"arm names must be unique: {names}")
        for arm in self.arms:
            if arm.parent_arm is not None and (arm.parent_arm == arm.name or arm.parent_arm not in names):
                raise ValueError(f"arm {arm.name!r}: parent_arm {arm.parent_arm!r} is not another arm")
        if self.scorer and self.scorer.anchor_arm is not None and self.scorer.anchor_arm not in names:
            raise ValueError(f"scorer.anchor_arm {self.scorer.anchor_arm!r} is not an arm")
        if self.baseline_arm is not None and self.baseline_arm not in names:
            raise ValueError(f"baseline_arm {self.baseline_arm!r} is not an arm")
        return self


# --- Loading -----------------------------------------------------------------------------------

C = TypeVar("C", bound=StrictModel)


def _find_extends(value: Any, where: str = "") -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{where}.{key}" if where else str(key)
            if key == "extends":
                return path
            if (found := _find_extends(item, path)) is not None:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if (found := _find_extends(item, f"{where}[{index}]")) is not None:
                return found
    return None


def _resolve(path_or_name: str | Path, kind: str, configs_root: Path) -> Path:
    """A path to an existing file, or else a bare name looked up as `<root>/<kind>/<name>.yaml`."""
    path = Path(path_or_name)
    if path.is_file():
        return path
    candidate = configs_root / kind / f"{path.name}.yaml"
    if path.suffix or len(path.parts) > 1 or not candidate.is_file():
        raise FileNotFoundError(f"no {kind} config {str(path_or_name)!r} (looked in {configs_root / kind})")
    return candidate


def _load(cls: type[C], path_or_name: str | Path, kind: str, configs_root: Path) -> C:
    path = _resolve(path_or_name, kind, configs_root)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping, got {type(data).__name__}")
    if (where := _find_extends(data)) is not None:
        raise ValueError(f"{path}: `extends` ({where}) is not supported; configs must be flat and self-contained")
    return cls.model_validate(data)


def load_model(path_or_name: str | Path, configs_root: Path = DEFAULT_CONFIGS_ROOT) -> ModelConfig:
    return _load(ModelConfig, path_or_name, "models", configs_root)


def load_scaffold(path_or_name: str | Path, configs_root: Path = DEFAULT_CONFIGS_ROOT) -> ScaffoldConfig:
    return _load(ScaffoldConfig, path_or_name, "scaffolds", configs_root)


def load_case_set(path_or_name: str | Path, configs_root: Path = DEFAULT_CONFIGS_ROOT) -> CaseSetConfig:
    return _load(CaseSetConfig, path_or_name, "cases", configs_root)


def load_study(path_or_name: str | Path, configs_root: Path = DEFAULT_CONFIGS_ROOT) -> StudyConfig:
    return _load(StudyConfig, path_or_name, "studies", configs_root)


# --- Identities --------------------------------------------------------------------------------


def _identity(kind: str, payload: dict[str, Any]) -> str:
    return sha256_json({"identity": kind, **payload})


def reviewer_id(
    *,
    reviewer_name: str,
    design_version: str,
    effective_config: dict[str, Any],
    prompt_digests: dict[str, str],
    tool_schemas: dict[str, Any],
    role_models: dict[str, dict[str, Any]],
    role_scaffolds_semantic: dict[str, dict[str, Any]],
) -> str:
    """Identity of a reviewer's behaviour: design, effective settings, prompts, tools, roles.

    Each role scaffold's `runtime` block (concurrency, retries, verifier backend) is dropped,
    so execution policy never splits an otherwise identical reviewer.
    """
    scaffolds = {
        role: {key: value for key, value in scaffold.items() if key != "runtime"}
        for role, scaffold in role_scaffolds_semantic.items()
    }
    return _identity(
        "reviewer",
        {
            "reviewer_name": reviewer_name,
            "design_version": design_version,
            "effective_config": effective_config,
            "prompt_digests": prompt_digests,
            "tool_schemas": tool_schemas,
            "role_models": role_models,
            "role_scaffolds": scaffolds,
        },
    )


def generation_id(
    *,
    reviewer_id: str,
    case_id: str,
    patch_sha256: str,
    workspace_key: str,
    pr_text_sha256: str = "",
    cutoff_at: str | None,
    corpus_digests: dict[str, str],
    parent_generation_id: str | None,
    sample_index: int,
) -> str:
    """Identity of one review attempt: a reviewer applied to one case's patch, title and
    description as shown (`pr_text_sha256`), and evidence."""
    return _identity(
        "generation",
        {
            "reviewer_id": reviewer_id,
            "case_id": case_id,
            "patch_sha256": patch_sha256,
            "pr_text_sha256": pr_text_sha256,
            "workspace_key": workspace_key,
            "cutoff_at": cutoff_at,
            "corpus_digests": corpus_digests,
            "parent_generation_id": parent_generation_id,
            "sample_index": sample_index,
        },
    )


def reading_id(
    *,
    generation_id: str,
    reference_sha256: str,
    rubric_id: str,
    reading_budget: int | None,
    judge_identity: dict[str, Any],
) -> str:
    """Identity of one scored reading of an accepted review against a reference."""
    return _identity(
        "reading",
        {
            "generation_id": generation_id,
            "reference_sha256": reference_sha256,
            "rubric_id": rubric_id,
            "reading_budget": reading_budget,
            "judge_identity": judge_identity,
        },
    )


#: Each corpus-reading tool and the reviewer setting that switches it on.
CORPUS_TOOL_FLAGS = {"history_search": "enable_history", "zulip_search": "enable_zulip"}


@lru_cache(maxsize=32)
def _file_digest(path: str, mtime_ns: int, size: int) -> str:
    return sha256_bytes(Path(path).read_bytes())


def file_digest(path: str | Path) -> str:
    """sha256 of a file, computed once per (path, mtime, size) so planning a matrix reads a large
    corpus once."""
    stat = Path(path).stat()
    return _file_digest(str(Path(path).resolve()), stat.st_mtime_ns, stat.st_size)


def repo_path(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else REPO_ROOT / path


def pr_text_sha256(case: PRInput) -> str:
    """Digest of the title and description a reviewer is shown, each with its provenance status,
    so the same patch with its title withheld and with it shown are different generations."""
    return sha256_json({"title": case.title.model_dump(mode="json"),
                        "description": case.description.model_dump(mode="json")})


def run_inputs(
    *,
    reviewer: str,
    reviewer_config: Mapping[str, Any],
    model: str,
    scaffold: str,
    case: PRInput,
    configs_root: Path = DEFAULT_CONFIGS_ROOT,
    role_models: Mapping[str, str] | None = None,
    role_scaffolds: Mapping[str, str] | None = None,
    sample_index: int = 0,
    cutoff_at: str | None = None,
    parent_generation_id: str | None = None,
    corpora: Mapping[str, Path] | None = None,
) -> RunInputs:
    """Everything one generation is, as `inputs.json` records it before dispatch.

    The single source of `generation_id`: planning, the cache check, the run and the score all
    take it from here. Settings are resolved in full (reviewer defaults, model and scaffold
    configs); prompt templates are recorded verbatim and every `*_path` file the reviewer reads
    (a convention catalogue) by digest, as is each `corpora` file whose search tool the reviewer
    switches on (`CORPUS_TOOL_FLAGS`); a corpus no enabled tool reads leaves the identity alone.
    """
    from ape_review.reviewers import get_reviewer_class  # the registry imports the runtime

    cls = get_reviewer_class(reviewer)
    effective = cls.config_class.model_validate(dict(reviewer_config)).model_dump(mode="json")
    models = {role: load_model(name, configs_root).model_dump(mode="json")
              for role, name in {"default": model, **(role_models or {})}.items()}
    scaffolds = {role: load_scaffold(name, configs_root).model_dump(mode="json")
                 for role, name in {"default": scaffold, **(role_scaffolds or {})}.items()}
    prompts = {key: repo_path(value).read_text(encoding="utf-8")
               for key, value in effective.items() if key.endswith("prompt_file") and value}
    digests = {key: file_digest(value) for key, value in effective.items() if key.endswith("_path") and value}
    digests.update({f"corpus:{tool}": file_digest(path) for tool, path in (corpora or {}).items()
                    if effective.get(CORPUS_TOOL_FLAGS.get(tool, ""))})
    tool_schemas = {role: config["tools"] for role, config in scaffolds.items()}
    rid = reviewer_id(
        reviewer_name=reviewer, design_version=cls.design_version, effective_config=effective,
        prompt_digests={key: sha256_bytes(text.encode("utf-8")) for key, text in prompts.items()},
        tool_schemas=tool_schemas, role_models=models, role_scaffolds_semantic=scaffolds)
    text_digest = pr_text_sha256(case)
    gid = generation_id(
        reviewer_id=rid, case_id=case.case_id, patch_sha256=case.patch_sha256, workspace_key="",
        pr_text_sha256=text_digest, cutoff_at=cutoff_at, corpus_digests=digests, parent_generation_id=parent_generation_id,
        sample_index=sample_index)
    return RunInputs(
        generation_id=gid, reviewer=reviewer, reviewer_id=rid, case_id=case.case_id, pr_number=case.pr_number,
        base_sha=case.base_sha, reviewed_head_sha=case.reviewed_head_sha, patch_sha256=case.patch_sha256,
        pr_text_sha256=text_digest, cutoff_at=cutoff_at, prompts=prompts, tool_schemas=tool_schemas, corpus_digests=digests,
        parent_generation_id=parent_generation_id, effective_config=effective, models=models,
        scaffolds=scaffolds, sample_index=sample_index)
