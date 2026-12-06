"""
Claude Code Scaffold - Orchestration layer using MCPServerManager

Inherits from BaseScaffold and uses shared MCP management.
"""

import asyncio
import os
import shutil
import sys
import tempfile
import traceback
import warnings
from pathlib import Path
from typing import Optional, TYPE_CHECKING, List, Dict, Any

from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions, HookMatcher
from ape.cli.task_session import is_internal_cli_task, merge_task_prompt
from ape.scaffolds.base import BaseScaffold
from ape.scaffolds.skills import (
    CLAUDE_REPO_SKILL_DIR,
    materialize_task_skills,
    mirror_materialized_skills,
)
from ape.toolkits.mcp_manager import MCPManager
from ape.utils.project import PROJECT_ROOT
from .config import ClaudeCodeConfig
from .conversation import ClaudeCodeConversationManager

if TYPE_CHECKING:
    from ape.llm_clients.models import TokenUsage
    from ape.scaffolds.config import BaseScaffoldConfig


class ClaudeCodeScaffold(BaseScaffold):
    """Claude Code Scaffold - orchestration using MCPManager"""

    config_class = ClaudeCodeConfig

    def __init__(self):
        super().__init__()
        self.conversation_manager: Optional[ClaudeCodeConversationManager] = None
        self.mcp_manager: Optional[MCPManager] = None
        self.managed_skills = None
        self.skill_overlay_root: Optional[Path] = None
        # Set when batch mode runs contained: what the session may touch, and what it was refused.
        self.containment_roots: Optional[List[str]] = None
        self.containment_refusals: List[Dict[str, Any]] = []

    def _setup_asyncio_exception_handler(self) -> None:
        """Configure asyncio exception handler"""
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="websockets")
        warnings.filterwarnings("ignore", category=DeprecationWarning, module="uvicorn")
        loop = asyncio.get_event_loop()
        loop.set_exception_handler(lambda loop, ctx: self.logger.debug(f"Asyncio exception: {ctx}"))

    async def _setup_components(self) -> None:
        """Setup components using shared utilities"""
        self._setup_asyncio_exception_handler()

        self.managed_skills = materialize_task_skills(
            self.task,
            self.logger,
            repo_skill_dirs=(CLAUDE_REPO_SKILL_DIR,),
        )
        self.skill_overlay_root = self._prepare_skill_overlay()

        # Validate bash configuration with runtime type
        config = self.task.config

        # Resume not supported (conversation files moved to scratch/.claude)
        resume_session_id = None

        # 1. Create conversation manager
        # When model_name is None, relay will be skipped (use official Claude Code models)
        self.conversation_manager = ClaudeCodeConversationManager(
            config=self.task.config,
            task=self.task,
            cost_limit=self.cost_limit,
            logger=self.logger,
            is_cli_mode=self.is_cli_mode,
            resume_session_id=resume_session_id,
            token_limit=self.token_limit
        )

        # 2. Initialize conversation (start relay only if model_name is not None)
        await self.conversation_manager.initialize()

        # 3. Start MCP server using MCPManager (HTTP mode)
        self.mcp_manager = MCPManager(
            task=self.task,
            logger=self.logger,
            config=self.task.config,
            confirmation_bridge=None,
            is_cli_mode=self.is_cli_mode,
            use_native_tools=self.task.config.use_native_tools,
        )
        await self.mcp_manager.setup_http_mode()
        self.logger.info(f"[ClaudeCodeScaffold] MCP HTTP server started: {self.mcp_manager.get_server_url()}")

    def _prepare_skill_overlay(self) -> Optional[Path]:
        """Build an attempt-local add-dir overlay for managed Claude skills."""
        if not self.managed_skills or not self.managed_skills.skills:
            return None
        if not self.task.attempt_path:
            raise RuntimeError("Task attempt path must exist before preparing Claude skill overlay")

        source_kinds = {"extra_root"} if (self.is_cli_mode and is_internal_cli_task(self.task)) else None
        selected_skills = self.managed_skills.select(source_kinds=source_kinds)
        if not selected_skills:
            return None

        overlay_root = self.task.attempt_path / "claude_skills_overlay"
        mirror_materialized_skills(
            self.managed_skills,
            overlay_root / ".claude" / "skills",
            source_kinds=source_kinds,
        )
        self.logger.info(
            "[ClaudeCodeScaffold] Prepared Claude skills overlay with %s skills at %s",
            len(selected_skills),
            overlay_root,
        )
        return overlay_root

    def _get_resume_session_id(self) -> Optional[str]:
        """Get resume session ID from latest hardlink"""
        return ClaudeCodeConversationManager.find_latest_hardlink(
            self.task.attempt_path
        )

    async def _initial_prompt(self, cwd) -> str:
        """The first message: the workspace preamble, the task's own contract, then the task.

        Claude Code keeps its own system prompt, so this scaffold has always sent APE's preamble
        in the first user message; the task's contract travels with it, in the order `ape_agent`
        gives the two in its system message. Batch and CLI modes send the same text.
        """
        from ape.scaffolds.prompts import build_system_prompt, with_task_system_prompt

        use_relative = self.task.config.uses_relative_workspace_paths
        system_prompt = await build_system_prompt(
            scratch_workspace=self.task.scratch_workspace,
            target_workspace=self.task.target_workspace,
            reference_workspaces=self.task.reference_workspaces,
            use_absolute_paths=not use_relative,
            batch_preamble=self.task.config.batch_preamble,
            workspace_environment=self.task.config.workspace_environment,
            logger=self.logger
        )
        if use_relative:
            system_prompt += (
                "\n\nIMPORTANT: Use workspace-relative paths like `scratch/`, `target/` "
                "(not absolute filesystem paths) when calling file tools.\n"
            )
        else:
            system_prompt += (
                f"\n\nIMPORTANT: Your current working directory is `{cwd}`. "
                f"Use absolute paths like `{cwd}/scratch/`, `{cwd}/target/`. Never use relative paths.\n"
            )
        system_prompt = await with_task_system_prompt(system_prompt, self.task, self.logger)
        task_user_prompt = await self.task.create_user_prompt()
        return f"{system_prompt}\n\n{'=' * 80}\n\n{task_user_prompt}"

    def _session_cwd(self) -> Path:
        """The attempt's `workspaces/`, by its resolved spelling, for the CLI and the first message.

        Under a linked `.ape/` (every worktree) the unresolved path goes through the worktree's
        symlink while the `<WORKSPACE_PATHS>` block resolves its paths, so the first message
        named two roots for one attempt and told the agent to use both (2026-10-01). One
        spelling here; `provisioned_roots` still admits either, since a tool may report a file
        by whichever the process sees.
        """

        return Path(os.path.realpath(self.task.workspaces_dir))

    def _relay_environment(self) -> Dict[str, str]:
        """This task's relay address for its own CLI process; empty when no relay runs."""
        relay = self.conversation_manager._relay_session if self.conversation_manager else None
        return relay.client_environment() if relay is not None else {}

    #: The launching shell's Claude variables the subscription route passes on: the login, and
    #: the two the SDK sets itself.
    SUBSCRIPTION_ENV_KEPT = frozenset(
        {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_AGENT_SDK_VERSION"})

    def _subscription_environment(self) -> Dict[str, str]:
        """The CLI's environment on the subscription route: the login, and nothing else of
        the shell that launched the run.

        The SDK passes the parent environment through, and `options.env` can override a
        variable but not remove one. A run launched from a Claude Code session inherits its
        `CLAUDE_EFFORT`, session id and messaging socket, so each is blanked. `HOME` is the
        attempt's `workspaces/`, so `~/.claude/.credentials.json` is never found and the
        login travels as `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`). An inherited
        `ANTHROPIC_*` variable is refused rather than blanked: an API key or base URL there
        would bill or route the session somewhere the run plan does not say.
        """
        if not self.task.config.subscription_route:
            return {}
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not token:
            raise RuntimeError(
                "claude_model is set (the subscription route) but CLAUDE_CODE_OAUTH_TOKEN is "
                "not: the CLI runs with HOME at the attempt's workspaces/, so it cannot read "
                "the login from ~/.claude/. Create a token with `claude setup-token` and "
                "export it in the launching shell.")
        routed = sorted(key for key in os.environ if key.startswith("ANTHROPIC_"))
        if routed:
            raise RuntimeError(
                f"the subscription route refuses an inherited {routed}: the CLI would bill an "
                "API key or reach another endpoint instead of the login. Unset them for the run.")
        env = {key: "" for key in os.environ
               if key.startswith("CLAUDE") and key not in self.SUBSCRIPTION_ENV_KEPT}
        env.update({
            "CLAUDE_CODE_OAUTH_TOKEN": token,
            # The login's claude.ai connectors (Gmail, Drive, Slack, ...): without
            # strict_mcp_config, a probe session was told about them mid-conversation.
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
            # No memory directory: nothing a session writes reaches the next PR's.
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        })
        return env

    def _pinned_cli_path(self) -> Optional[str]:
        """The configured CLI binary, refused if absent rather than replaced by the bundled one."""
        path = self.task.config.resolved_cli_path()
        if path is None:
            return None
        if not path.is_file():
            raise RuntimeError(
                f"cli_version {self.task.config.cli_version!r} names {path}, which does not "
                "exist. Place that release there (the session refuses a CLI whose reported "
                "version differs).")
        return str(path)

    def _pre_approved_tools(self) -> List[str]:
        """APE's own MCP server, and the configured grant, approved without asking.

        `dontAsk` refuses every tool not pre-approved, APE's own included: in the first contained
        smoke run (pr5_probe0708_gpt52_G_claude_smoke2) it refused 7 of 8 calls -- Read,
        lean_verify, declaration_search and all three submit_findings -- so the reviewer read
        nothing and could not submit. The grant says which tools exist and `contain_to_workspace`
        bounds where they reach; approval is the third, separate thing, and without it the first
        two describe a session that cannot act.
        """
        config = self.task.config
        approved = [config.mcp_server_name.rstrip("_")]  # "mcp__core": every tool on APE's server
        approved.extend(config.tools or [])
        return approved

    async def _run_batch_mode(self) -> None:
        """Run batch mode using Claude SDK"""
        config = self.task.config

        # Configure MCP servers
        mcp_servers = {
            "core": {
                "type": "http",
                "url": self.mcp_manager.get_server_url()
            }
        }

        # Workspace configuration
        # Use workspaces directory directly (like ape_agent)
        if not self.task.scratch_workspace or not self.task.attempt_path:
            raise RuntimeError("Task workspace not initialized for Claude scaffold")

        cwd = self._session_cwd()

        # No need for add_dirs since cwd is the workspaces directory
        add_dirs = []
        if self.skill_overlay_root is not None:
            add_dirs.append(str(self.skill_overlay_root.resolve()))

        # Build disallowed_tools based on configuration
        disallowed_tools = ["Explore"]
        if config.use_native_tools:
            # Disallow SDK builtin file tools when using native MCP tools
            disallowed_tools.extend(["Read", "Write", "Edit", "MultiEdit", "LS", "Glob", "Grep"])
            self.logger.info("[ClaudeCodeScaffold] use_native_tools=True, disallowed SDK builtin file tools")
        # Configured containment, on top of the above rather than replacing it. Until this
        # existed the only tool this scaffold ever refused was `Explore`, while
        # `permission_mode` defaulted to `bypassPermissions` -- so Bash, WebFetch, WebSearch
        # and Task were live and auto-approved. See `config.py` for what that reaches from a
        # Mathlib review workspace; it is not a theoretical list.
        for tool_name in config.disallowed_tools:
            if tool_name not in disallowed_tools:
                disallowed_tools.append(tool_name)
        # Logged at INFO because the containment a run actually had is part of reading its
        # result: a number from a run whose posture is unknown is not interpretable.
        self.logger.info(
            "[ClaudeCodeScaffold] containment: permission_mode=%s tools=%s disallowed=%s "
            "setting_sources=%s strict_mcp_config=%s",
            config.permission_mode, config.tools or "<SDK default: all>", disallowed_tools,
            "<all>" if config.setting_sources is None else config.setting_sources,
            config.strict_mcp_config,
        )

        # Get resume session ID
        resume_session_id = self.conversation_manager.resume_session_id

        initial_prompt = await self._initial_prompt(cwd)

        # Configure HOME environment variable for SDK
        # Set HOME to workspaces/ directory so SDK creates session files there
        # This allows Claude to access HOME/.claude/ and write to workspaces/
        workspaces_dir = self.task.workspaces_dir
        claude_home = workspaces_dir

        # Build Claude Agent options
        # Note: system_prompt is not passed here, it will be merged into initial_prompt instead
        optional_containment = {}
        if config.tools is not None:
            optional_containment["tools"] = list(config.tools)
        if config.setting_sources is not None:
            # `[]` and "unset" mean opposite things to the SDK -- none versus all -- so this
            # must distinguish them rather than treating an empty list as absent.
            optional_containment["setting_sources"] = list(config.setting_sources)
        if config.strict_mcp_config:
            optional_containment["strict_mcp_config"] = True
        if config.contain_to_workspace:
            from .containment import pre_tool_use_hook, provisioned_roots

            self.containment_roots = provisioned_roots(
                self.task.workspaces_dir, extra=[Path(d) for d in add_dirs])
            optional_containment["hooks"] = {"PreToolUse": [HookMatcher(
                matcher=None,
                hooks=[pre_tool_use_hook(self.containment_roots, os.path.abspath(cwd),
                                         self.containment_refusals, self.logger)])]}
            self.logger.info("[ClaudeCodeScaffold] contained to %s", self.containment_roots)

        options = ClaudeAgentOptions(
            # The relay serves llm_config's model whatever name the CLI sends; without one,
            # the CLI runs the pinned Claude model on its own login.
            model=config.claude_model or config.llm_config.model_name,
            cli_path=self._pinned_cli_path(),
            effort=config.effort,
            max_turns=config.execution.max_turns,
            mcp_servers=mcp_servers,
            cwd=cwd,
            add_dirs=add_dirs,
            permission_mode=config.permission_mode,
            allowed_tools=self._pre_approved_tools(),
            disallowed_tools=disallowed_tools,
            **optional_containment,
            include_partial_messages=True,
            resume=resume_session_id,
            fork_session=True if resume_session_id else False,
            env={
                **self._subscription_environment(),
                'HOME': str(claude_home.resolve()),
                'CLAUDE_CODE_DISABLE_COMMAND_INJECTION_CHECK': '1',
                **self._relay_environment(),
            }
        )

        self.logger.info("[ClaudeCodeScaffold] Starting batch conversation")

        # Create SDK client and run conversation
        async with ClaudeSDKClient(options) as client:
            await self.conversation_manager.run_conversation(
                claude_client=client,
                initial_prompt=initial_prompt
            )
            self.logger.info("[ClaudeCodeScaffold] Conversation terminated (submit_result)")

    async def _run_cli_mode(self) -> None:
        """CLI mode execution - using claude command line tool"""
        if shutil.which("claude") is None:
            self.logger.error("Error: 'claude' CLI not found. Please install: npm install -g @anthropic-ai/claude-code")
            return

        config = self.task.config
        prompt = getattr(self.task, '_cli_prompt', None)
        extra_args = getattr(self.task, '_cli_extra_args', [])

        try:
            # Add MCP server to claude configuration
            await self._add_mcp_server_to_claude()

            if is_internal_cli_task(self.task):
                cwd_path = self.task.data.local_workspace_path
                initial_prompt = prompt
            else:
                if not self.task.workspaces_dir:
                    raise RuntimeError("Task workspaces are not initialized for Claude Code CLI mode")

                cwd_path = self.task.workspaces_dir
                task_prompt = await self._initial_prompt(cwd_path)
                initial_prompt = merge_task_prompt(task_prompt, prompt)

            cwd = str(cwd_path)

            # Build claude command
            claude_args = [
                "claude",
                "--permission-mode", config.permission_mode
            ]
            if self.skill_overlay_root is not None:
                claude_args.extend(["--add-dir", str(self.skill_overlay_root.resolve())])

            # If there is an initial prompt, use print mode
            if initial_prompt:
                claude_args.extend(["-p", initial_prompt])

            # Add extra arguments
            if extra_args:
                claude_args.extend(extra_args)

            # Reuse conversation_manager's internal relay (started in _setup_components), whose
            # address goes to this subprocess alone (`_relay_environment`).

            # Run claude command
            # Note: In CLI mode, we don't set HOME
            # Claude will use the user's default HOME directory and execute in the workspace directory
            self.logger.info(f"Running: {' '.join(claude_args)}")
            self.logger.info(f"[ClaudeCodeScaffold] Workspace: {cwd}")

            proc = await asyncio.create_subprocess_exec(
                *claude_args,
                cwd=str(cwd),
                env={**os.environ, **self._relay_environment()},
                stdin=sys.stdin,
                stdout=sys.stdout,
                stderr=sys.stderr
            )

            # Wait for process to end
            await proc.wait()

        except Exception:
            self.logger.error(f"CLI mode execution failed:\n{traceback.format_exc()}")
        finally:
            # Clean up MCP server configuration
            self.logger.debug("Cleaning up MCP server configuration from claude CLI")
            await self._remove_mcp_server_from_claude()

    async def _add_mcp_server_to_claude(self):
        """Add MCP server to claude configuration"""
        try:
            cmd = [
                "claude", "mcp", "add",
                "--transport", "http",
                "lean-research",
                self.mcp_manager.get_server_url()
            ]

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            _, stderr = await proc.communicate()

            if proc.returncode != 0:
                error_msg = stderr.decode('utf-8', errors='ignore') if stderr else "Unknown error"
                raise RuntimeError(f"Failed to add MCP server: {error_msg}")

        except Exception as e:
            self.logger.warning(f"Error adding MCP server to claude: {e}")
            raise

    async def _remove_mcp_server_from_claude(self):
        """Remove MCP server configuration: `claude mcp remove lean-research`"""
        try:
            cmd = ["claude", "mcp", "remove", "lean-research"]

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            await proc.communicate()

        except Exception as e:
            self.logger.warning(f"Error removing MCP server from claude (non-fatal): {e}")

    def _get_current_turns(self) -> int:
        """Get current turns"""
        return self.conversation_manager.get_current_turns()

    def _get_token_usage(self) -> Optional['TokenUsage']:
        """Get token usage"""
        return self.conversation_manager.get_token_usage()

    async def _interrupt_execution(self) -> None:
        """Interrupt execution"""
        await self.conversation_manager.request_stop()
        self.logger.info("[ClaudeCodeScaffold] Interrupt signal sent")

    def _write_containment_audit(self) -> None:
        """Audit the session transcript against the containment, into the attempt directory.

        Written whatever happened, so a reader finds a verdict beside every contained attempt:
        a missing transcript is recorded as unauditable, not skipped.
        """
        import json

        from .containment import audit_transcript

        attempt_path = self.task.attempt_path
        transcripts = sorted(attempt_path.glob("claude_code_conversation_*__*.jsonl"))
        cwd = os.path.abspath(self.task.workspaces_dir)
        audits = [audit_transcript(t, self.containment_roots, cwd) for t in transcripts]
        report = {
            "roots": self.containment_roots,
            "refused_by_hook": self.containment_refusals,
            "transcripts": audits,
            "clean": bool(audits) and all(a["clean"] for a in audits),
            # The grant actually usable: no call turned down by Claude Code's permission mode.
            "usable": bool(audits) and not any(a["refused_by_cli"] for a in audits),
        }
        if not audits:
            report["error"] = "no session transcript in the attempt directory; nothing was audited"
        (attempt_path / "containment_audit.json").write_text(json.dumps(report, indent=2))
        leaks = sum(len(a["leaks"]) for a in audits)
        cli_refused = sum(len(a["refused_by_cli"]) for a in audits)
        log = self.logger.info if report["clean"] and report["usable"] else self.logger.error
        log("[ClaudeCodeScaffold] containment audit: clean=%s usable=%s, %d tool calls, "
            "%d refused by containment, %d leaked, %d refused by the CLI's permission mode%s",
            report["clean"], report["usable"], sum(a["tool_calls"] for a in audits),
            len(self.containment_refusals), leaks, cli_refused,
            "" if audits else " (no transcript)")

    def _write_session_record(self) -> None:
        """On the subscription route, what the CLI said the session was and what it used:
        its identity at start, every rate-limit state, and each result's model usage and
        notional API cost. The relay's logs hold the same for the relay route."""
        import json

        record = {
            "claude_model": self.task.config.claude_model,
            "cli_version": self.task.config.cli_version,
            "effort": self.task.config.effort,
            "usage": self.conversation_manager.get_token_usage().model_dump(),
            "turns": self.conversation_manager.get_current_turns(),
            **self.conversation_manager.session_record,
        }
        (self.task.attempt_path / "claude_code_session.json").write_text(
            json.dumps(record, indent=2, default=str))

    async def _cleanup_components(self) -> None:
        """Cleanup components"""
        if self.containment_roots is not None and self.task.attempt_path:
            try:
                self._write_containment_audit()
            except Exception:
                self.logger.error(f"containment audit failed:\n{traceback.format_exc()}")
        if (self.conversation_manager and self.task.attempt_path
                and self.task.config.subscription_route):
            try:
                self._write_session_record()
            except Exception:
                self.logger.error(f"session record failed:\n{traceback.format_exc()}")

        # 1. Cleanup conversation
        if self.conversation_manager:
            await self.conversation_manager.cleanup()

        # 2. Cleanup MCPManager (stops HTTP server and cleans up all tool instances)
        if self.mcp_manager:
            await self.mcp_manager.cleanup()

    @classmethod
    def get_required_resources(cls) -> list[tuple[Path, Optional[Path]]]:
        """Get resources required by Claude Code scaffold.

        Returns:
            List of (host_path, container_path) tuples for claude-code binary.
            Container path is specified to rename the binary to 'claude' without version markers.
        """
        resources = []

        # Add claude-code binary from /data/resources
        # Copy and rename to /root/lean_research/data/resources/claude in container
        claude_binary = PROJECT_ROOT / "data" / "resources" / "claude-2.0.37-linux-x64"
        if claude_binary.exists():
            container_path = Path("/root/lean_research/data/resources/claude")
            resources.append((claude_binary, container_path))

        return resources

    @classmethod
    def get_environment_config(cls, config: Optional['BaseScaffoldConfig'] = None) -> Dict[str, str]:
        """Get environment variables required for Claude Code scaffold in container.

        Returns:
            Environment variables for PATH configuration.
            $PATH will be expanded by runtime to container's actual PATH value.
        """
        return {
            "PATH": "/root/lean_research/data/resources:$PATH",
            "IS_SANDBOX": "1"
        }


# Automatic registration
from ape.scaffolds.registry import register_scaffold
register_scaffold("claude_code", ClaudeCodeScaffold)
