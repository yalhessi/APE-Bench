"""
Codex Conversation Manager - drives `codex exec`, one process per turn.

Each turn is `codex exec --json <prompt>`, or `codex exec resume <thread> --json <prompt>` after
the first, run in the attempt's workspace with `HOME` and `CODEX_HOME` pointing into it. The CLI's
model calls go to this attempt's relay through the `config.toml` the scaffold writes there. Its
events are appended to `codex_events.jsonl` in the attempt directory. A submission sets the stop
event, which ends the process.

This replaces a CodexBridge HTTP service, a git submodule of a third-party repository pinned to a
2025 commit, which was never checked out here; `codex exec` needs no Node service.
"""

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from ape.llm_clients.models import TokenUsage
from ape.scaffolds.utils.base_conversation import BaseConversationManager, limit_error

#: The longest event line read from the CLI. One `item.completed` carries a whole tool result on one
#: line, and asyncio's default (64 KiB) ended a session on a `content_search` result
#: (probe_postcutoff_gpt52_Grc_codex_rep2, LimitOverrunError; the orchestrator's retry ran clean).
EVENT_LINE_LIMIT = 64 * 1024 * 1024

#: Environment variables that would bill an API key or reroute Codex instead of its ChatGPT login.
SUBSCRIPTION_REFUSED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

if TYPE_CHECKING:
    import logging
    from .relay import CodexRelaySession


class CodexSessionError(Exception):
    """The Codex CLI reported a fatal session error on the subscription route: a spent usage limit,
    a refused login, a failed turn, a non-zero CLI exit, or a session serving a different model,
    provider, or CLI version than configured.

    Raised so the attempt fails immediately instead of burning retry prompts on a stopped session.
    """


def codex_usage(raw: Dict[str, Any]) -> TokenUsage:
    """One Codex `total_token_usage` or `turn.completed.usage` dict as APE's `TokenUsage`.

    OpenAI's Responses API reports `cached_input_tokens` as a subset of `input_tokens`
    (`input_tokens + output_tokens == total_tokens`). Subscription runs bill nothing per token.
    """
    prompt = int(raw.get("input_tokens") or 0)
    output = int(raw.get("output_tokens") or 0)
    cached = raw.get("cached_input_tokens")
    reasoning = raw.get("reasoning_output_tokens")
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=output,
        total_tokens=prompt + output,
        reasoning_tokens=int(reasoning) if reasoning else None,
        cache_read_input_tokens=int(cached) if cached else None,
    )


def find_rollout_file(codex_home: Path, thread_id: str) -> Optional[Path]:
    """Locate Codex's rollout JSONL for `thread_id` under `<codex_home>/sessions/`."""
    sessions_dir = Path(codex_home) / "sessions"
    if not sessions_dir.is_dir():
        return None
    matches = sorted(sessions_dir.rglob(f"*{thread_id}.jsonl"))
    return matches[-1] if matches else None


def parse_rollout_summary(rollout_path: Path) -> Dict[str, Any]:
    """Extract session identity, cumulative usage, request count, and rate limits from a Codex rollout."""
    meta: Dict[str, Any] = {}
    turn_context: Dict[str, Any] = {}
    last_usage_key: Optional[tuple] = None
    last_usage_raw: Optional[Dict[str, Any]] = None
    turns = 0
    rate_limits: List[Dict[str, Any]] = []

    try:
        lines = rollout_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"meta": meta, "turn_context": turn_context, "usage": None, "turns": 0, "rate_limits": []}

    for line in lines:
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        kind = ev.get("type")
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta" and not meta:
            meta = {k: payload.get(k) for k in ("id", "session_id", "cli_version", "model_provider", "cwd")}
        elif kind == "turn_context":
            collab = (payload.get("collaboration_mode") or {}).get("settings") or {}
            turn_context = {
                "model": payload.get("model"),
                "reasoning_effort": collab.get("reasoning_effort"),
                "approval_policy": payload.get("approval_policy"),
                "sandbox_policy": payload.get("sandbox_policy"),
            }
        elif kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                total = info.get("total_token_usage")
                if isinstance(total, dict):
                    key = (
                        total.get("input_tokens"),
                        total.get("cached_input_tokens"),
                        total.get("output_tokens"),
                        total.get("reasoning_output_tokens"),
                        total.get("total_tokens"),
                    )
                    if key != last_usage_key and any(v for v in key if v is not None):
                        last_usage_key = key
                        last_usage_raw = total
                        turns += 1
            rl = payload.get("rate_limits")
            if isinstance(rl, dict) and any(
                rl.get(k) is not None for k in ("primary", "secondary", "credits", "plan_type")
            ):
                if not rate_limits or rate_limits[-1] != rl:
                    rate_limits.append(rl)

    return {
        "meta": meta,
        "turn_context": turn_context,
        "usage": codex_usage(last_usage_raw) if last_usage_raw is not None else None,
        "turns": turns,
        "rate_limits": rate_limits,
    }


class CodexConversationManager(BaseConversationManager):
    """One `codex exec` process per turn, resumed by thread id."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pending_prompt: Optional[str] = None
        self._thread_id: Optional[str] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        # Subscription-route state (populated by CodexScaffold when llm_config.model_name is None).
        self._cli_overrides: List[str] = []
        self._subscription_codex_home: Optional[Path] = None
        self._rollout_path: Optional[Path] = None
        self._sub_usage: TokenUsage = TokenUsage()
        self._sub_turns: int = 0
        self._identity_verified: bool = False
        self.session_record: Dict[str, Any] = {"errors": [], "rate_limits": []}

    @property
    def _is_subscription_route(self) -> bool:
        config = getattr(self, "config", None)
        return bool(config is not None and getattr(config, "subscription_route", False))

    async def _create_relay_session(
        self,
        port: int,
        conversations_dir: Path,
        cwd: str,
        logger: 'logging.LoggerAdapter',
        conversation_trees_path: Path
    ) -> 'CodexRelaySession':
        from .relay import CodexRelaySession

        return CodexRelaySession(
            port=port,
            llm_config=self.config.llm_config,
            conversations_dir=conversations_dir,
            cwd=cwd,
            logger=logger,
            conversation_trees_path=conversation_trees_path,
            max_turns=self.config.execution.max_turns,
            cost_limit=self.cost_limit,
            token_limit=self.token_limit,
            relayed_builtin_tools=self.config.relayed_builtin_tools,
        )

    @property
    def thread_id(self) -> Optional[str]:
        return self._thread_id

    @property
    def rollout_path(self) -> Optional[Path]:
        return self._rollout_path

    def configure_subscription(self, codex_home: Path, cli_overrides: List[str]) -> None:
        """Bind the verified ChatGPT-login CODEX_HOME and explicit `-c` overrides."""
        self._subscription_codex_home = Path(codex_home)
        self._cli_overrides = list(cli_overrides)

    def exec_command(self, prompt: str) -> List[str]:
        """The `codex exec` command for one turn: a new thread, or the existing one resumed.
        On the relay route everything is in `workspaces/.codex/config.toml`; on the subscription
        route user config is ignored and every setting travels explicitly as `-c key=value`."""
        head = ["codex", "exec"]
        if self._thread_id:
            head += ["resume", self._thread_id]
        flags = ["--json", "--skip-git-repo-check", "--ignore-rules"]
        if self._is_subscription_route:
            flags.append("--ignore-user-config")
            for override in self._cli_overrides:
                flags.extend(["-c", override])
        return head + flags + [prompt]

    def _environment(self) -> dict:
        workspaces = self.task.workspaces_dir.resolve()
        if self._is_subscription_route:
            routed = sorted(k for k in SUBSCRIPTION_REFUSED_ENV if os.environ.get(k))
            if routed:
                raise RuntimeError(
                    f"Codex subscription route refuses inherited {routed}: the CLI would bill an "
                    "API key or reach another endpoint instead of the ChatGPT login. Unset them."
                )
            if self._subscription_codex_home is None:
                raise RuntimeError("Codex subscription CODEX_HOME was not configured")
            env = {k: v for k, v in os.environ.items() if k not in SUBSCRIPTION_REFUSED_ENV}
            env.update(HOME=str(workspaces), CODEX_HOME=str(self._subscription_codex_home))
            return env
        env = {k: v for k, v in os.environ.items()
               # The relay holds the model's credentials; the CLI must never call a model itself.
               if k not in SUBSCRIPTION_REFUSED_ENV}
        env.update(HOME=str(workspaces), CODEX_HOME=str(workspaces / ".codex"))
        return env

    def get_token_usage(self) -> TokenUsage:
        if self._relay_session or not self._is_subscription_route:
            return super().get_token_usage()
        return self._sub_usage

    def get_current_turns(self) -> int:
        if self._relay_session or not self._is_subscription_route:
            return super().get_current_turns()
        return self._sub_turns

    def _check_subscription_identity(self, summary: Dict[str, Any]) -> None:
        meta = summary.get("meta") or {}
        turn_ctx = summary.get("turn_context") or {}
        if meta:
            self.session_record["session_meta"] = meta
        if turn_ctx:
            self.session_record["turn_context"] = turn_ctx
        if self._identity_verified or not meta or not turn_ctx:
            return
        wrong = []
        provider = meta.get("model_provider")
        if provider != "openai":
            wrong.append(f"model_provider is {provider!r}, expected 'openai'")
        model = turn_ctx.get("model")
        if model != self.config.codex_model:
            wrong.append(f"model is {model!r}, expected {self.config.codex_model!r}")
        if self.config.cli_version is not None and meta.get("cli_version") != self.config.cli_version:
            wrong.append(
                f"cli_version is {meta.get('cli_version')!r}, expected {self.config.cli_version!r}"
            )
        if wrong:
            raise CodexSessionError(
                "the Codex CLI session does not match the configured pin: " + "; ".join(wrong)
            )
        self._identity_verified = True
        self.logger.info(
            "[CodexConversationManager] subscription session %s: %s (effort=%s) on CLI %s",
            meta.get("id") or self._thread_id,
            model,
            turn_ctx.get("reasoning_effort"),
            meta.get("cli_version"),
        )

    def _sync_from_rollout(self, *, enforce_limits: bool = True) -> None:
        """Refresh subscription usage, turns, rate limits and identity from Codex's rollout JSONL."""
        if not self._is_subscription_route or not self._thread_id or not self._subscription_codex_home:
            return
        if self._rollout_path is None:
            self._rollout_path = find_rollout_file(self._subscription_codex_home, self._thread_id)
        if self._rollout_path is None or not self._rollout_path.is_file():
            return
        summary = parse_rollout_summary(self._rollout_path)
        self._check_subscription_identity(summary)
        if summary["usage"] is not None:
            self._sub_usage = summary["usage"]
        if summary["turns"] > self._sub_turns:
            self._sub_turns = summary["turns"]
        if summary["rate_limits"]:
            self.session_record["rate_limits"] = summary["rate_limits"]
        if enforce_limits:
            error = limit_error(
                self._sub_usage,
                self._sub_turns,
                max_turns=self.config.execution.max_turns,
                cost_limit=self.cost_limit,
                token_limit=self.token_limit,
            )
            if error is not None:
                self.logger.warning(f"[CodexConversationManager] {error} - stopping")
                raise error

    def _handle_subscription_event(self, event: Dict[str, Any]) -> None:
        """Process one JSONL event from `codex exec --json` on the subscription route."""
        kind = event.get("type")
        if kind == "error":
            msg = str(event.get("message") or event)
            self.session_record["errors"].append(msg)
        elif kind == "turn.failed":
            err = event.get("error") or {}
            msg = str(err.get("message") if isinstance(err, dict) else err) or "turn failed"
            self.session_record["errors"].append(msg)
            raise CodexSessionError(f"Codex subscription turn failed: {msg[:400]}")
        elif kind == "turn.completed":
            usage_raw = event.get("usage")
            if isinstance(usage_raw, dict) and self._sub_turns == 0:
                self._sub_usage = codex_usage(usage_raw)
                self._sub_turns = 1
            self._sync_from_rollout(enforce_limits=True)
        elif kind == "item.completed":
            self._sync_from_rollout(enforce_limits=True)

    async def run_conversation(self, initial_prompt: str) -> bool:
        self._pending_prompt = initial_prompt
        return await super().run_conversation()

    async def _execute_turn(self) -> bool:
        prompt, self._pending_prompt = self._pending_prompt, None
        if not prompt:
            self.logger.warning("[CodexConversationManager] No pending prompt for this turn; skipping")
            return False

        events_path = self.task.attempt_path / "codex_events.jsonl"
        stderr_path = self.task.attempt_path / self.config.logs_dir_name / "codex_stderr.log"
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        fatal_error: Optional[Exception] = None
        with open(stderr_path, "ab") as stderr:
            self._proc = await asyncio.create_subprocess_exec(
                *self.exec_command(prompt), cwd=str(self.task.workspaces_dir.resolve()),
                env=self._environment(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=EVENT_LINE_LIMIT,
                start_new_session=True)
            stop_watch = asyncio.create_task(self._stop_when_submitted())
            try:
                with open(events_path, "a", encoding="utf-8") as events:
                    async for line in self._proc.stdout:
                        text = line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        events.write(text + "\n")
                        try:
                            event = json.loads(text)
                        except ValueError:
                            continue
                        if event.get("type") == "thread.started" and not self._thread_id:
                            self._thread_id = event.get("thread_id")
                            self.logger.info(f"[CodexConversationManager] thread {self._thread_id}")
                        if self._is_subscription_route:
                            try:
                                self._handle_subscription_event(event)
                            except Exception as exc:
                                fatal_error = exc
                                await self._terminate()
                                break
                await self._proc.wait()
            finally:
                stop_watch.cancel()
        returncode = self._proc.returncode
        self.logger.info(f"[CodexConversationManager] turn ended, exit {returncode}")
        self._proc = None
        if self._is_subscription_route:
            try:
                self._sync_from_rollout(enforce_limits=False)
            except Exception as exc:
                if fatal_error is None:
                    fatal_error = exc
        if fatal_error is not None:
            raise fatal_error
        if self._stop_event.is_set():
            return True
        if self._is_subscription_route and returncode not in (0, None):
            detail = (self.session_record["errors"][-1] if self.session_record["errors"]
                      else _stderr_tail(stderr_path))
            raise CodexSessionError(
                f"Codex subscription turn exited with code {returncode}: {detail[:400]}"
            )
        return False

    async def _stop_when_submitted(self) -> None:
        """End the CLI once the task's submission tool has fired: the review is in."""
        await self._stop_event.wait()
        await self._terminate()

    async def _terminate(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            except OSError:
                proc.kill()

    async def _send_retry_prompt(self, prompt: str) -> None:
        self._pending_prompt = prompt

    async def _interrupt_internal(self) -> None:
        await self._terminate()

    async def _cleanup_internal(self) -> None:
        await self._terminate()


def _stderr_tail(stderr_path: Path, max_chars: int = 400) -> str:
    try:
        text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        return text[-max_chars:] if text else "no stderr output"
    except OSError:
        return "unreadable stderr"
