"""
Codex Scaffold Configuration Models

Codex Scaffold configuration models, inherit from BaseScaffoldConfig and add Codex-specific configurations.
"""

from typing import List, Literal, Optional
from pydantic import Field, model_validator

from ape.scaffolds.config import BaseScaffoldConfig


class CodexConfig(BaseScaffoldConfig):
    """Codex Scaffold configuration, inherit from BaseScaffoldConfig and add specific configurations"""

    # Scaffold type identifier
    scaffold_type: str = "codex"

    # MCP server name prefix (includes trailing __). The server is registered as `core`, which
    # Codex presents as the namespace `mcp__core`, and the relay flattens its tools to
    # `mcp__core__<tool>`: the names Claude Code gives the same tools, so the task's prompt text
    # is the same under both.
    mcp_server_name: str = "mcp__core__"

    # Codex specific configurations
    mcp_server_startup_timeout: float = 2.0
    # NOTE: Model selection is driven by llm_config (canonical model name) to match Claude Code behavior.
    use_native_tools: bool = False  # Whether to use our native MCP tools (file_system, bash_execute); if False, use Codex builtin tools instead

    #: The model name Codex is told, which selects its own per-model prompt and tool behaviour
    #: from its catalog. On the relay route, unset defaults to `llm_config.model_name` in OpenAI's
    #: spelling (`gpt_5.2` -> `gpt-5.2`) while the relay calls `llm_config`'s model. On the
    #: subscription route (`llm_config.model_name is None`), this names the model Codex runs on its
    #: own ChatGPT login and is required.
    codex_model: Optional[str] = None

    # --- the subscription route ------------------------------------------------------------
    #
    # With `llm_config.model_name: null` no relay starts, and `codex exec` reaches OpenAI on its
    # own ChatGPT subscription login (`--ignore-user-config --ignore-rules` plus explicit `-c`
    # overrides). These fields pin what that session is; on the relay route `reasoning_effort`
    # stays unset because `llm_config.reasoning_effort` owns reasoning there.

    #: Codex's `model_reasoning_effort` on the subscription route. Refused on the relay route.
    reasoning_effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = None

    #: Optional pinned `codex-cli` version (e.g. `"0.172.0"`). When set on the subscription route,
    #: checked against `session_meta.cli_version` so an upgraded CLI cannot slip into a study.
    cli_version: Optional[str] = None

    @property
    def subscription_route(self) -> bool:
        """Whether this session runs a Codex model on the CLI's own ChatGPT login, with no relay."""
        return self.llm_config.model_name is None and self.codex_model is not None

    @model_validator(mode="after")
    def _validate_codex_route(self) -> "CodexConfig":
        """Refuse ambiguous route configurations on either the relay or subscription route."""
        if self.llm_config.model_name is not None:
            if self.reasoning_effort is not None:
                raise ValueError(
                    "reasoning_effort is Codex's on the subscription route; on the relay route "
                    "the backend's reasoning is set in llm_config")
            return self
        if self.codex_model is None and self.reasoning_effort is None:
            # Bare default CodexConfig() before a model is configured (e.g. CLI/config tests);
            # batch execution still refuses running with neither llm_config.model_name nor codex_model.
            return self
        problems = []
        if not self.codex_model or not self.codex_model.strip() or any(ch.isspace() for ch in self.codex_model):
            problems.append("codex_model must be a non-empty model slug (e.g. 'gpt-6.2-sol')")
        if self.reasoning_effort is None:
            problems.append("reasoning_effort is unset, so user config or the CLI default would decide it")
        if self.relayed_builtin_tools is not None:
            problems.append("relayed_builtin_tools only applies to the relay route; disable unwanted "
                            "capabilities via disabled_features instead")
        if problems:
            raise ValueError("Codex subscription route (llm_config.model_name is None), but: "
                             + "; ".join(problems))
        return self

    #: Codex features switched off (`[features]` in the attempt's config.toml). A review sets
    #: `shell_tool` and `unified_exec`, which leaves Codex no shell, plus the browser, computer-use,
    #: image, apps, plugin, multi-agent, memories and goals features.
    disabled_features: List[str] = Field(default_factory=list)

    #: Codex's own tools the relay passes to the model, by name. `None` passes all of them. The MCP
    #: server's tools always pass. A review keeps `update_plan` (Claude Code's TodoWrite): Codex
    #: offers `view_image`, `request_user_input` and MCP-resource tools with no way to disable them.
    relayed_builtin_tools: Optional[List[str]] = None

    #: List the MCP server's tools in every request, as Claude Code does, instead of behind
    #: Codex's `tool_search`, which its catalog turns on for gpt-5.2. Done with a per-attempt copy
    #: of the catalog entry with `supports_search_tool` off; everything else in it is Codex's.
    list_mcp_tools_upfront: bool = True

    # Sandbox and permission configurations, written to the attempt's config.toml
    sandbox_mode: str = "danger-full-access"  # Sandbox mode: "read-only" / "workspace-write" / "danger-full-access"
    network_access: bool = False  # Allow networked commands (curl, git clone, API calls)
    web_search: bool = False  # Allow built-in web search tool
    approval_policy: str = "never"  # Approval policy: "never" / "on-request" / "on-failure" / "untrusted"

    # LLM streaming configuration
    # Default disable streaming to ensure token usage statistics correct
    # In streaming mode, some provider's token usage may not return correctly, resulting in cost statistics of 0
    enable_streaming: bool = False

    # Intelligent stop detection configuration (similar to ClaudeCode)
    consecutive_retries_threshold: Optional[int] = 3  # Consecutive prompt supplement threshold, None means not to check
    total_retries_threshold: Optional[int] = None  # Total retries threshold, None means not to check

    def model_post_init(self, __context) -> None:
        """Post-initialization processing: ensure relay mode and streaming configuration correct"""
        # Codex uses internal relay, all LLMConfig should enable relay_mode
        # relay_mode allows empty return (e.g. edge case of max_tokens=1), avoid MalformedResponseError
        self.llm_config.relay_mode = True

        # Apply scaffold-level streaming configuration to llm_config
        self.llm_config.streaming = self.enable_streaming
