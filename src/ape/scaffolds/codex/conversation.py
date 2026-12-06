"""
Codex Conversation Manager - drives `codex exec`, one process per turn.

Each turn is `codex exec --json <prompt>`, or `codex exec resume <thread> --json <prompt>` after
the first, run in the attempt's workspace with `HOME` and `CODEX_HOME` pointing into it. The CLI's
model calls go to this attempt's relay through the `config.toml` the scaffold writes there (or to
OpenAI on its own ChatGPT login on the subscription route). Its events are appended to
`codex_events.jsonl` in the attempt directory. A submission sets the stop event, which ends the
process.
"""

import asyncio
import hashlib
import json
import os
import signal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, TYPE_CHECKING

from ape.llm_clients.models import TokenUsage
from ape.scaffolds.base import FatalSessionError
from ape.scaffolds.utils.base_conversation import BaseConversationManager, limit_error

#: The longest event line read from the CLI. One `item.completed` carries a whole tool result on one
#: line, and asyncio's default (64 KiB) ended a session on a `content_search` result
#: (probe_postcutoff_gpt52_Grc_codex_rep2, LimitOverrunError; the orchestrator's retry ran clean).
EVENT_LINE_LIMIT = 64 * 1024 * 1024

#: Grace window for draining already-buffered stdout lines after the `codex exec` leader exits,
#: before breaking out to reap any lingering descendant holding the stdout pipe open.
LEADER_EXIT_DRAIN_TIMEOUT = 0.5

#: Environment variables that would bill an API key or reroute Codex instead of its ChatGPT login.
SUBSCRIPTION_REFUSED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

#: Host credentials / refresh overrides stripped from the subscription CLI child process.
SUBSCRIPTION_STRIPPED_ENV = frozenset({"ELM_API_KEY", "CODEX_REFRESH_TOKEN_URL_OVERRIDE"})

if TYPE_CHECKING:
    import logging
    from .relay import CodexRelaySession


class CodexSessionError(FatalSessionError):
    """The Codex CLI reported a fatal session error on the subscription route: a spent usage limit,
    a refused login, a failed turn, a non-zero CLI exit, or a session serving a different model,
    provider, reasoning effort, or CLI version than configured.

    Raised so the attempt fails immediately instead of burning retry prompts on a stopped session.
    """


def refuse_subscription_api_env(env: Optional[Mapping[str, str]] = None) -> None:
    """Refuse inherited OpenAI API env vars so the subscription route never bills an API key."""
    env_map = os.environ if env is None else env
    routed = sorted(key for key in SUBSCRIPTION_REFUSED_ENV if env_map.get(key))
    if routed:
        raise RuntimeError(
            f"Codex subscription route refuses inherited {routed}: the CLI would bill an "
            "API key or reach another endpoint instead of the ChatGPT login. Unset them for the run."
        )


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


def _add_token_usage(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    """Accumulate two per-turn `TokenUsage` values into a running total."""
    def _sum_opt(x: Optional[int], y: Optional[int]) -> Optional[int]:
        if x is None and y is None:
            return None
        return (x or 0) + (y or 0)

    return TokenUsage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        total_tokens=a.total_tokens + b.total_tokens,
        reasoning_tokens=_sum_opt(a.reasoning_tokens, b.reasoning_tokens),
        cache_read_input_tokens=_sum_opt(a.cache_read_input_tokens, b.cache_read_input_tokens),
    )


def find_rollout_file(codex_home: Path, thread_id: str) -> Optional[Path]:
    """Locate Codex's rollout JSONL for `thread_id` under `<codex_home>/sessions/`."""
    sessions_dir = Path(codex_home) / "sessions"
    if not sessions_dir.is_dir():
        return None
    matches = sorted(sessions_dir.rglob(f"*{thread_id}.jsonl"))
    return matches[-1] if matches else None


def _read_rollout_bytes(rollout_path: Path) -> Optional[bytes]:
    try:
        return rollout_path.read_bytes()
    except OSError:
        return None


def parse_rollout_bytes(data: bytes) -> Dict[str, Any]:
    """Extract session identity, all turn contexts, cumulative usage, request count, and rate limits
    from a single rollout byte snapshot."""
    meta: Dict[str, Any] = {}
    turn_contexts: List[Dict[str, Any]] = []
    last_usage_key: Optional[tuple] = None
    last_usage_raw: Optional[Dict[str, Any]] = None
    turns = 0
    rate_limits: List[Dict[str, Any]] = []

    for line in data.decode("utf-8", errors="replace").splitlines():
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
            effort = collab.get("reasoning_effort")
            if effort is None:
                effort = payload.get("effort")
            turn_contexts.append({
                "model": payload.get("model"),
                "reasoning_effort": effort,
                "approval_policy": payload.get("approval_policy"),
                "sandbox_policy": payload.get("sandbox_policy"),
            })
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
        "turn_context": turn_contexts[-1] if turn_contexts else {},
        "turn_contexts": turn_contexts,
        "usage": codex_usage(last_usage_raw) if last_usage_raw is not None else None,
        "turns": turns,
        "rate_limits": rate_limits,
    }


def _read_and_parse_rollout(
    rollout_path: Path,
) -> Optional[tuple[bytes, str, Dict[str, Any]]]:
    """Read, hash, and parse one rollout byte snapshot in a single worker-thread call."""
    data = _read_rollout_bytes(rollout_path)
    if data is None:
        return None
    digest = hashlib.sha256(data).hexdigest()
    summary = parse_rollout_bytes(data)
    return data, digest, summary


def _signal_pgid(pgid: Optional[int], sig: int) -> bool:
    """Send `sig` to process group `pgid`; return True if the signal was delivered."""
    if pgid is None:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, OSError):
        return False


async def _cancel_task(task: Optional[asyncio.Task]) -> None:
    """Cancel an optional helper task and swallow cancellation/error during teardown."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def _wait_for_leader_exit(proc: asyncio.subprocess.Process) -> int:
    """Wait until the subprocess leader itself has exited (`proc.returncode is not None`).

    Unlike `proc.wait()`, which in CPython's asyncio subprocess transport does not resolve
    until all connected stdout/stderr pipes reach EOF, `proc.returncode` is set as soon as
    the leader exits — even when a lingering descendant still holds the stdout pipe open.
    """
    while proc.returncode is None:
        await asyncio.sleep(0.05)
    return proc.returncode


class CodexConversationManager(BaseConversationManager):
    """One `codex exec` process per turn, resumed by thread id."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pending_prompt: Optional[str] = None
        self._thread_id: Optional[str] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._proc_pgid: Optional[int] = None
        # Subscription-route state (populated by CodexScaffold when llm_config.model_name is None).
        self._cli_overrides: List[str] = []
        self._subscription_codex_home: Optional[Path] = None
        self._rollout_path: Optional[Path] = None
        self._last_rollout_bytes: Optional[bytes] = None
        self._last_rollout_sha256: Optional[str] = None
        self._rollout_usage: Optional[TokenUsage] = None
        self._rollout_turns: int = 0
        self._stdout_usage: TokenUsage = TokenUsage()
        self._stdout_turns: int = 0
        self._identity_verified: bool = False
        self._turn_verified: bool = False
        self._identity_logged: bool = False
        self.session_record: Dict[str, Any] = {"errors": [], "rate_limits": []}

    @property
    def _is_subscription_route(self) -> bool:
        config = getattr(self, "config", None)
        return bool(config is not None and getattr(config, "subscription_route", False))

    @property
    def _subscription_accounting_active(self) -> bool:
        return self._is_subscription_route and self._relay_session is None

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

    @property
    def rollout_bytes(self) -> Optional[bytes]:
        return self._last_rollout_bytes

    @property
    def rollout_sha256(self) -> Optional[str]:
        return self._last_rollout_sha256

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
            refuse_subscription_api_env(os.environ)
            if self._subscription_codex_home is None:
                raise RuntimeError("Codex subscription CODEX_HOME was not configured")
            blocked = set(SUBSCRIPTION_REFUSED_ENV) | set(SUBSCRIPTION_STRIPPED_ENV)
            env = {k: v for k, v in os.environ.items() if k not in blocked}
            env.update(HOME=str(workspaces), CODEX_HOME=str(self._subscription_codex_home))
            return env
        env = {k: v for k, v in os.environ.items()
               # The relay holds the model's credentials; the CLI must never call a model itself.
               if k not in SUBSCRIPTION_REFUSED_ENV}
        env.update(HOME=str(workspaces), CODEX_HOME=str(workspaces / ".codex"))
        return env

    def _subscription_usage(self) -> TokenUsage:
        if self._rollout_usage is None:
            return self._stdout_usage
        if self._stdout_usage.total_tokens > self._rollout_usage.total_tokens:
            return self._stdout_usage
        return self._rollout_usage

    def _subscription_turns(self) -> int:
        return max(self._rollout_turns, self._stdout_turns)

    def get_token_usage(self) -> TokenUsage:
        if not self._subscription_accounting_active:
            return super().get_token_usage()
        return self._subscription_usage()

    def get_current_turns(self) -> int:
        if not self._subscription_accounting_active:
            return super().get_current_turns()
        return self._subscription_turns()

    def _check_subscription_identity(self, summary: Dict[str, Any]) -> None:
        meta = summary.get("meta") or {}
        turn_contexts = summary.get("turn_contexts") or (
            [summary["turn_context"]] if summary.get("turn_context") else []
        )
        if meta:
            self.session_record["session_meta"] = meta
        else:
            self.session_record.pop("session_meta", None)
        if turn_contexts:
            self.session_record["turn_context"] = turn_contexts[-1]
            self.session_record["turn_contexts"] = turn_contexts
        else:
            self.session_record.pop("turn_context", None)
            self.session_record.pop("turn_contexts", None)

        wrong: List[str] = []
        if meta:
            provider = meta.get("model_provider")
            if provider != "openai":
                wrong.append(f"model_provider is {provider!r}, expected 'openai'")
            if self.config.cli_version is not None and meta.get("cli_version") != self.config.cli_version:
                wrong.append(
                    f"cli_version is {meta.get('cli_version')!r}, expected {self.config.cli_version!r}"
                )
        for idx, ctx in enumerate(turn_contexts):
            model = ctx.get("model")
            if model != self.config.codex_model:
                wrong.append(
                    f"turn_context[{idx}].model is {model!r}, expected {self.config.codex_model!r}"
                )
            effort = ctx.get("reasoning_effort")
            if effort != self.config.reasoning_effort:
                wrong.append(
                    f"turn_context[{idx}].reasoning_effort is {effort!r}, "
                    f"expected {self.config.reasoning_effort!r}"
                )
        if wrong:
            self._identity_verified = False
            raise CodexSessionError(
                "the Codex CLI session does not match the configured pin: " + "; ".join(wrong)
            )

        self._identity_verified = bool(meta and turn_contexts)
        if self._identity_verified and not self._identity_logged:
            self._identity_logged = True
            self.logger.info(
                "[CodexConversationManager] subscription session %s: %s (effort=%s) on CLI %s",
                meta.get("id") or self._thread_id,
                turn_contexts[-1].get("model"),
                turn_contexts[-1].get("reasoning_effort"),
                meta.get("cli_version"),
            )

    def _enforce_subscription_limits(self) -> None:
        error = limit_error(
            self._subscription_usage(),
            self._subscription_turns(),
            max_turns=self.config.execution.max_turns,
            cost_limit=self.cost_limit,
            token_limit=self.token_limit,
        )
        if error is not None:
            self.logger.warning(f"[CodexConversationManager] {error} - stopping")
            raise error

    async def _sync_from_rollout(self, *, enforce_limits: bool = True) -> None:
        """Refresh subscription usage, turns, rate limits and identity from one rollout byte snapshot."""
        if not self._is_subscription_route:
            return
        read_verified = False
        if self._thread_id and self._subscription_codex_home:
            if self._rollout_path is None:
                self._rollout_path = await asyncio.to_thread(
                    find_rollout_file, self._subscription_codex_home, self._thread_id
                )
            if self._rollout_path is not None:
                parsed = await asyncio.to_thread(_read_and_parse_rollout, self._rollout_path)
                if parsed is not None:
                    data, digest, summary = parsed
                    # Retain the exact snapshot before identity verification so a pin-mismatch
                    # error still archives the offending rollout bytes and matching metadata.
                    self._last_rollout_bytes = data
                    self._last_rollout_sha256 = digest
                    if summary["usage"] is not None:
                        self._rollout_usage = summary["usage"]
                    if summary["turns"] > self._rollout_turns:
                        self._rollout_turns = summary["turns"]
                    if summary["rate_limits"]:
                        self.session_record["rate_limits"] = summary["rate_limits"]
                    try:
                        self._check_subscription_identity(summary)
                    except Exception:
                        self._turn_verified = False
                        raise
                    read_verified = self._identity_verified
        self._turn_verified = read_verified
        if enforce_limits:
            self._enforce_subscription_limits()

    async def _handle_subscription_event(self, event: Dict[str, Any]) -> None:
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
            if isinstance(usage_raw, dict):
                self._stdout_usage = _add_token_usage(self._stdout_usage, codex_usage(usage_raw))
                self._stdout_turns += 1
            await self._sync_from_rollout(enforce_limits=True)
        elif kind == "item.completed":
            await self._sync_from_rollout(enforce_limits=True)

    async def run_conversation(self, initial_prompt: str) -> bool:
        self._pending_prompt = initial_prompt
        return await super().run_conversation()

    async def _execute_turn(self) -> bool:
        prompt, self._pending_prompt = self._pending_prompt, None
        if not prompt:
            self.logger.warning("[CodexConversationManager] No pending prompt for this turn; skipping")
            return False

        self._turn_verified = False
        events_path = self.task.attempt_path / "codex_events.jsonl"
        stderr_path = self.task.attempt_path / self.config.logs_dir_name / "codex_stderr.log"
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        fatal_error: Optional[Exception] = None
        returncode: Optional[int] = None
        with open(stderr_path, "ab") as stderr:
            self._proc = await asyncio.create_subprocess_exec(
                *self.exec_command(prompt), cwd=str(self.task.workspaces_dir.resolve()),
                env=self._environment(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=EVENT_LINE_LIMIT,
                start_new_session=True)
            self._proc_pgid = self._proc.pid
            stop_watch = asyncio.create_task(self._stop_when_submitted())
            leader_exit = asyncio.create_task(_wait_for_leader_exit(self._proc))
            readline_task: Optional[asyncio.Task] = None
            try:
                with open(events_path, "a", encoding="utf-8") as events:
                    while True:
                        readline_task = asyncio.create_task(self._proc.stdout.readline())
                        if leader_exit.done():
                            try:
                                line = await asyncio.wait_for(
                                    readline_task, timeout=LEADER_EXIT_DRAIN_TIMEOUT
                                )
                            except asyncio.TimeoutError:
                                readline_task = None
                                break
                            readline_task = None
                        else:
                            done, _pending = await asyncio.wait(
                                {readline_task, leader_exit},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if readline_task in done:
                                line = readline_task.result()
                                readline_task = None
                            else:
                                # Leader exited while stdout remained open; briefly drain any
                                # buffered lines, then break so `finally` reaps lingering children.
                                try:
                                    line = await asyncio.wait_for(
                                        readline_task, timeout=LEADER_EXIT_DRAIN_TIMEOUT
                                    )
                                except asyncio.TimeoutError:
                                    readline_task = None
                                    break
                                readline_task = None
                        if not line:
                            break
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
                                await self._handle_subscription_event(event)
                            except Exception as exc:
                                fatal_error = exc
                                await self._terminate()
                                break
                if not leader_exit.done():
                    await leader_exit
            finally:
                for helper in (readline_task, stop_watch, leader_exit):
                    await _cancel_task(helper)
                await self._terminate()
                returncode = self._proc.returncode if self._proc is not None else None
                self._proc = None
                self._proc_pgid = None

        self.logger.info(f"[CodexConversationManager] turn ended, exit {returncode}")
        if self._is_subscription_route:
            try:
                await self._sync_from_rollout(enforce_limits=not self._stop_event.is_set())
            except Exception as exc:
                if fatal_error is None:
                    fatal_error = exc
        if fatal_error is not None:
            raise fatal_error
        if self._is_subscription_route and not self._stop_event.is_set() and returncode not in (0, None):
            detail = (
                self.session_record["errors"][-1]
                if self.session_record["errors"]
                else await asyncio.to_thread(_stderr_tail, stderr_path)
            )
            raise CodexSessionError(
                f"Codex subscription turn exited with code {returncode}: {detail[:400]}"
            )
        if self._is_subscription_route and (
            self._last_rollout_bytes is None
            or not self._identity_verified
            or not self._turn_verified
        ):
            raise CodexSessionError(
                "Codex subscription turn finished without a verified rollout "
                f"(thread_id={self._thread_id!r}, rollout={self._rollout_path}, "
                f"identity_verified={self._identity_verified}, turn_verified={self._turn_verified})"
            )
        if self._stop_event.is_set():
            return True
        return False

    async def _stop_when_submitted(self) -> None:
        """End the CLI once the task's submission tool has fired: the review is in."""
        await self._stop_event.wait()
        await self._terminate()

    async def _terminate(self, *, timeout: float = 10.0) -> None:
        proc = self._proc
        pgid = self._proc_pgid
        if proc is None and pgid is None:
            return

        group_alive = _signal_pgid(pgid, signal.SIGTERM)
        if not group_alive and proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                group_alive = True
            except ProcessLookupError:
                group_alive = False

        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                if not _signal_pgid(pgid, signal.SIGKILL):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await proc.wait()
        elif group_alive and pgid is not None:
            deadline = asyncio.get_running_loop().time() + min(timeout, 2.0)
            while _signal_pgid(pgid, 0):
                if asyncio.get_running_loop().time() >= deadline:
                    _signal_pgid(pgid, signal.SIGKILL)
                    break
                await asyncio.sleep(0.05)

        if group_alive and _signal_pgid(pgid, 0):
            _signal_pgid(pgid, signal.SIGKILL)
        if proc is not None and proc.returncode is None:
            await proc.wait()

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
