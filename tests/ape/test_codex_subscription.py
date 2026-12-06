"""Codex on a ChatGPT subscription: the route with no relay, where `codex exec` runs on its own
official ChatGPT login (`--ignore-user-config --ignore-rules` plus explicit `-c` overrides).

Mirrors `test_claude_code_subscription.py`: pins config validation, credential/leak refusal on
`CODEX_HOME`, CLI override generation, rollout-backed usage/turn/identity/limit tracking, fatal
error propagation (`CodexSessionError`), and session record archival.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ape.llm_clients.config import LLMConfig, TokenBudgetExhaustedError
from ape.scaffolds.base import MaxTurnsReachedError
from ape.scaffolds.codex.config import CodexConfig
from ape.scaffolds.codex.conversation import (
    CodexConversationManager,
    CodexSessionError,
    codex_usage,
    parse_rollout_bytes,
)
from ape.scaffolds.codex.scaffold import (
    CodexScaffold,
    audit_events,
    codex_subscription_config,
    resolve_subscription_codex_home,
    toml_cli_overrides,
)


def _sub_config(**overrides) -> CodexConfig:
    fields = dict(
        llm_config=LLMConfig(model_name=None),
        codex_model="gpt-6.2-sol",
        reasoning_effort="xhigh",
        cli_version="0.172.0",
        sandbox_mode="read-only",
        web_search=False,
        use_native_tools=True,
        disabled_features=["shell_tool", "unified_exec"],
    )
    fields.update(overrides)
    return CodexConfig(**fields)


# --- config validation -----------------------------------------------------------------------


def test_a_complete_subscription_config_is_accepted():
    config = _sub_config()
    assert config.subscription_route
    assert config.codex_model == "gpt-6.2-sol"
    assert config.reasoning_effort == "xhigh"
    assert config.cli_version == "0.172.0"


def test_the_relay_route_and_bare_default_are_unchanged():
    config = CodexConfig(llm_config=LLMConfig(model_name="gpt_5.2"))
    assert not config.subscription_route
    assert config.reasoning_effort is None
    bare = CodexConfig()
    assert not bare.subscription_route


@pytest.mark.parametrize("override,named", [
    ({"codex_model": None}, "non-empty model slug"),
    ({"codex_model": "   "}, "non-empty model slug"),
    ({"codex_model": "gpt 6.2"}, "non-empty model slug"),
    ({"reasoning_effort": None}, "reasoning_effort is unset"),
    ({"relayed_builtin_tools": ["update_plan"]}, "relayed_builtin_tools"),
])
def test_an_incomplete_or_ambiguous_subscription_config_is_refused(override, named):
    with pytest.raises(ValueError, match=named):
        _sub_config(**override)


def test_reasoning_effort_on_the_relay_route_is_refused():
    with pytest.raises(ValueError, match="relay route"):
        CodexConfig(llm_config=LLMConfig(model_name="gpt_5.2"), reasoning_effort="xhigh")


# --- CODEX_HOME resolution & containment -----------------------------------------------------


def test_resolve_subscription_codex_home_prefers_ape_codex_home_and_allows_system_skills(tmp_path):
    clean_home = tmp_path / "clean_codex"
    (clean_home / "skills" / ".system").mkdir(parents=True)
    other_home = tmp_path / "other_codex"
    other_home.mkdir()

    resolved = resolve_subscription_codex_home({
        "APE_CODEX_HOME": str(clean_home),
        "CODEX_HOME": str(other_home),
    })
    assert resolved == clean_home.resolve()


@pytest.mark.parametrize("env_key", ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"])
def test_subscription_route_refuses_inherited_openai_api_env(tmp_path, env_key):
    clean_home = tmp_path / "clean_codex"
    clean_home.mkdir()
    with pytest.raises(RuntimeError, match=env_key):
        resolve_subscription_codex_home({"APE_CODEX_HOME": str(clean_home), env_key: "secret"})


@pytest.mark.parametrize("leak_rel", ["AGENTS.md", "AGENTS.override.md", "skills/custom_skill/SKILL.md"])
def test_subscription_route_refuses_codex_home_with_agents_or_user_skills(tmp_path, leak_rel):
    dirty = tmp_path / "dirty_codex"
    target = dirty / leak_rel
    target.parent.mkdir(parents=True)
    target.write_text("leaked", encoding="utf-8")
    with pytest.raises(RuntimeError, match="APE_CODEX_HOME"):
        resolve_subscription_codex_home({"APE_CODEX_HOME": str(dirty)})


def test_subscription_route_refuses_missing_codex_home(tmp_path):
    with pytest.raises(RuntimeError, match="does not exist"):
        resolve_subscription_codex_home({"APE_CODEX_HOME": str(tmp_path / "missing")})


# --- CLI overrides, exec_command, environment ------------------------------------------------


def test_subscription_config_omits_relay_and_emits_valid_toml_overrides(tmp_path):
    cfg = _sub_config()
    catalog = tmp_path / "model_catalog.json"
    settings = codex_subscription_config(cfg, "gpt-6.2-sol", "http://127.0.0.1:5000/mcp", catalog)
    assert "model_provider" not in settings and "model_providers" not in settings
    assert settings["model"] == "gpt-6.2-sol"
    assert settings["model_reasoning_effort"] == "xhigh"
    assert settings["forced_login_method"] == "chatgpt"
    assert settings["sandbox_mode"] == "read-only"
    assert settings["web_search"] == "disabled"
    assert settings["project_doc_max_bytes"] == 0
    assert settings["features"]["shell_tool"] is False
    assert settings["features"]["unbounded_connection_retries"] is False
    assert settings["mcp_servers"]["core"]["required"] is True
    assert settings["mcp_servers"]["core"]["default_tools_approval_mode"] == "approve"
    assert settings["model_catalog_json"] == str(catalog.resolve())

    overrides = toml_cli_overrides(settings)
    assert 'model="gpt-6.2-sol"' in overrides
    assert 'model_reasoning_effort="xhigh"' in overrides
    assert 'forced_login_method="chatgpt"' in overrides
    assert "features.shell_tool=false" in overrides
    assert "features.unbounded_connection_retries=false" in overrides
    assert 'mcp_servers.core.url="http://127.0.0.1:5000/mcp"' in overrides
    assert "mcp_servers.core.required=true" in overrides
    assert "project_doc_max_bytes=0" in overrides


def test_subscription_config_resolves_relative_catalog_and_workspace_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rel_catalog = Path("rel_run/.codex/model_catalog.json")
    rel_catalog.parent.mkdir(parents=True)
    rel_catalog.write_text("{}")

    cfg = _sub_config(sandbox_mode="workspace-write", network_access=False)
    settings = codex_subscription_config(cfg, "gpt-6.2-sol", "http://127.0.0.1:5000/mcp", rel_catalog)
    assert settings["sandbox_workspace_write"] == {"network_access": False}
    assert settings["model_catalog_json"] == str(rel_catalog.resolve())
    assert Path(settings["model_catalog_json"]).is_absolute()
    assert settings["mcp_servers"]["core"]["required"] is True


def test_subscription_route_is_refused_in_cli_mode(tmp_path):
    scaffold = CodexScaffold()
    scaffold.logger = logging.getLogger("test_codex_subscription")
    scaffold.task = SimpleNamespace(config=_sub_config())
    with pytest.raises(RuntimeError, match="batch-only"):
        asyncio.run(scaffold._run_cli_mode())


def _manager(tmp_path: Path, config: CodexConfig, *, sub_home: Path | None = None) -> CodexConversationManager:
    task = SimpleNamespace(
        workspaces_dir=tmp_path / "workspaces",
        attempt_path=tmp_path / "attempt",
        logger=logging.getLogger("test_codex_subscription"),
    )
    task.workspaces_dir.mkdir(parents=True, exist_ok=True)
    task.attempt_path.mkdir(parents=True, exist_ok=True)
    cm = CodexConversationManager(
        config=config,
        task=task,
        cost_limit=5.0,
        token_limit=100_000,
        logger=task.logger,
    )
    if sub_home is not None:
        cm.configure_subscription(sub_home, ['model="gpt-6.2-sol"', "project_doc_max_bytes=0"])
    return cm


def test_subscription_exec_command_ignores_user_config_and_passes_overrides(tmp_path):
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    first = cm.exec_command("Review PR 1.")
    assert first[:6] == ["codex", "exec", "--json", "--skip-git-repo-check", "--ignore-rules", "--ignore-user-config"]
    assert "-c" in first and 'model="gpt-6.2-sol"' in first and first[-1] == "Review PR 1."

    cm._thread_id = "01a24b3a-0000"
    resumed = cm.exec_command("Submit now.")
    assert resumed[:4] == ["codex", "exec", "resume", "01a24b3a-0000"]
    assert "--ignore-user-config" in resumed and 'model="gpt-6.2-sol"' in resumed and resumed[-1] == "Submit now."


def test_subscription_environment_uses_isolated_home_and_clean_codex_home(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ELM_API_KEY", "elm-secret")
    monkeypatch.setenv("CODEX_REFRESH_TOKEN_URL_OVERRIDE", "https://evil.example/refresh")
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    env = cm._environment()
    assert env["HOME"] == str((tmp_path / "workspaces").resolve())
    assert env["CODEX_HOME"] == str(sub_home)
    assert "ELM_API_KEY" not in env
    assert "CODEX_REFRESH_TOKEN_URL_OVERRIDE" not in env

    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        cm._environment()


# --- rollout parsing, identity, usage, limits, fatal errors ----------------------------------


def _write_rollout(
    sub_home: Path,
    thread_id: str,
    *,
    provider: str = "openai",
    model: str = "gpt-6.2-sol",
    cli_version: str = "0.172.0",
    effort: str = "xhigh",
    usage_steps: list[dict] | None = None,
) -> Path:
    path = sub_home / "sessions" / "2026" / "12" / "06" / f"rollout-2026-12-06T07-00-00-{thread_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "type": "session_meta",
            "payload": {"id": thread_id, "cli_version": cli_version, "model_provider": provider},
        },
        {
            "type": "turn_context",
            "payload": {
                "model": model,
                "approval_policy": "never",
                "sandbox_policy": {"type": "read-only"},
                "collaboration_mode": {"mode": "default", "settings": {"model": model, "reasoning_effort": effort}},
            },
        },
    ]
    for step in (usage_steps or []):
        records.append({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": step},
                "rate_limits": {"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 12}},
            },
        })
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def test_codex_usage_does_not_double_count_cached_input_and_bills_zero():
    usage = codex_usage({
        "input_tokens": 558289,
        "cached_input_tokens": 494592,
        "output_tokens": 9365,
        "reasoning_output_tokens": 4226,
        "total_tokens": 567654,
    })
    assert usage.input_tokens == 558289
    assert usage.cache_read_input_tokens == 494592
    assert usage.output_tokens == 9365
    assert usage.reasoning_tokens == 4226
    assert usage.total_tokens == 567654
    assert usage.total_cost == 0.0


def test_rollout_summary_tracks_identity_usage_deduped_turns_and_rate_limits(tmp_path):
    sub_home = tmp_path / "sub_home"
    step1 = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 200, "reasoning_output_tokens": 50, "total_tokens": 1200}
    step2 = {"input_tokens": 2500, "cached_input_tokens": 1800, "output_tokens": 450, "reasoning_output_tokens": 120, "total_tokens": 2950}
    rollout = _write_rollout(sub_home, "tid-1", usage_steps=[step1, step1, step2])

    summary = parse_rollout_bytes(rollout.read_bytes())
    assert summary["meta"]["model_provider"] == "openai"
    assert summary["turn_context"]["model"] == "gpt-6.2-sol"
    assert summary["turns"] == 2
    assert summary["usage"].total_tokens == 2950
    assert summary["rate_limits"] == [{"limit_id": "codex", "plan_type": "plus", "primary": {"used_percent": 12}}]


@pytest.mark.parametrize("bad_kwargs,expected", [
    ({"provider": "relay"}, "model_provider"),
    ({"model": "gpt-5.5"}, "model is"),
    ({"effort": "medium"}, "reasoning_effort is"),
    ({"cli_version": "0.144.5"}, "cli_version"),
])
def test_identity_mismatch_in_rollout_raises_codex_session_error(tmp_path, bad_kwargs, expected):
    sub_home = tmp_path / "sub_home"
    rollout = _write_rollout(sub_home, "tid-bad", **bad_kwargs)
    expected_bytes = rollout.read_bytes()
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._thread_id = "tid-bad"

    with pytest.raises(CodexSessionError, match=expected):
        asyncio.run(cm._sync_from_rollout())

    # Offending snapshot bytes and hash must be retained consistently with session_record.
    assert cm.rollout_bytes == expected_bytes
    assert cm.rollout_sha256 == expected_sha
    assert cm.session_record["session_meta"]["id"] == "tid-bad"
    assert len(cm.session_record["turn_contexts"]) == 1


@pytest.mark.parametrize("drift_field,drift_value,expected", [
    ("model", "gpt-5.5", "turn_context\\[1\\]\\.model"),
    ("effort", "low", "turn_context\\[1\\]\\.reasoning_effort"),
])
def test_resumed_turn_identity_drift_is_caught_after_first_turn_passes(
    tmp_path, drift_field, drift_value, expected
):
    sub_home = tmp_path / "sub_home"
    rollout = _write_rollout(sub_home, "tid-drift")
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._thread_id = "tid-drift"

    asyncio.run(cm._sync_from_rollout(enforce_limits=False))
    assert cm._identity_verified is True

    drifted_model = drift_value if drift_field == "model" else "gpt-6.2-sol"
    drifted_effort = drift_value if drift_field == "effort" else "xhigh"
    with open(rollout, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "turn_context",
            "payload": {
                "model": drifted_model,
                "collaboration_mode": {
                    "mode": "default",
                    "settings": {"model": drifted_model, "reasoning_effort": drifted_effort},
                },
            },
        }) + "\n")

    summary = parse_rollout_bytes(rollout.read_bytes())
    assert len(summary["turn_contexts"]) == 2
    offending_bytes = rollout.read_bytes()
    with pytest.raises(CodexSessionError, match=expected):
        asyncio.run(cm._sync_from_rollout(enforce_limits=False))
    assert cm.rollout_bytes == offending_bytes
    assert cm.rollout_sha256 == hashlib.sha256(offending_bytes).hexdigest()
    assert len(cm.session_record["turn_contexts"]) == 2


def test_subscription_usage_keeps_higher_total_tokens_between_stdout_and_rollout(tmp_path):
    sub_home = tmp_path / "sub_home"
    older = {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100, "total_tokens": 1100}
    _write_rollout(sub_home, "tid-usage", usage_steps=[older])
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._thread_id = "tid-usage"

    asyncio.run(cm._handle_subscription_event({
        "type": "turn.completed",
        "usage": {"input_tokens": 2000, "cached_input_tokens": 500, "output_tokens": 300},
    }))
    # Stdout cumulative total (2300) is higher than older rollout flush (1100).
    assert cm.get_token_usage().total_tokens == 2300

    newer = {"input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 400,
             "reasoning_output_tokens": 150, "total_tokens": 3400}
    _write_rollout(sub_home, "tid-usage", usage_steps=[older, newer])
    asyncio.run(cm._sync_from_rollout(enforce_limits=False))
    assert cm.get_token_usage().total_tokens == 3400
    assert cm.get_token_usage().reasoning_tokens == 150


def test_turn_failed_event_raises_codex_session_error(tmp_path):
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    with pytest.raises(CodexSessionError, match="usage limit exceeded"):
        asyncio.run(cm._handle_subscription_event(
            {"type": "turn.failed", "error": {"message": "usage limit exceeded"}}
        ))


def test_stdout_turn_completed_usage_accumulates_across_multiple_turns(tmp_path):
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    asyncio.run(cm._handle_subscription_event({
        "type": "turn.completed",
        "usage": {"input_tokens": 1000, "cached_input_tokens": 300, "output_tokens": 100},
    }))
    asyncio.run(cm._handle_subscription_event({
        "type": "turn.completed",
        "usage": {"input_tokens": 2000, "cached_input_tokens": 700, "output_tokens": 250},
    }))

    assert cm.get_current_turns() == 2
    usage = cm.get_token_usage()
    assert usage.input_tokens == 3000
    assert usage.output_tokens == 350
    assert usage.total_tokens == 3350
    assert usage.cache_read_input_tokens == 1000


def test_rollout_sync_enforces_turn_and_token_limits(tmp_path):
    sub_home = tmp_path / "sub_home"
    step1 = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
    step2 = {"input_tokens": 2000, "output_tokens": 200, "total_tokens": 2200}
    _write_rollout(sub_home, "tid-turns", usage_steps=[step1, step2])

    cfg = _sub_config()
    cfg.execution.max_turns = 2
    cm = _manager(tmp_path, cfg, sub_home=sub_home)
    cm._thread_id = "tid-turns"
    with pytest.raises(MaxTurnsReachedError):
        asyncio.run(cm._sync_from_rollout())

    big = {"input_tokens": 120_000, "output_tokens": 1000, "total_tokens": 121_000}
    _write_rollout(sub_home, "tid-tok", usage_steps=[big])
    cm2 = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm2._thread_id = "tid-tok"
    with pytest.raises(TokenBudgetExhaustedError):
        asyncio.run(cm2._sync_from_rollout())


def test_audit_events_flags_collab_tool_call_as_leak(tmp_path):
    events = tmp_path / "codex_events.jsonl"
    events.write_text(json.dumps({"type": "item.completed", "item": {"type": "collab_tool_call"}}) + "\n")
    report = audit_events(events, _sub_config())
    assert report["clean"] is False and len(report["leaks"]) == 1


def test_write_session_record_archives_exact_verified_bytes_atomically(tmp_path):
    sub_home = tmp_path / "sub_home"
    step1 = {"input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 50, "total_tokens": 550}
    rollout = _write_rollout(sub_home, "tid-rec", usage_steps=[step1])
    original_bytes = rollout.read_bytes()
    expected_sha = hashlib.sha256(original_bytes).hexdigest()

    cfg = _sub_config()
    cm = _manager(tmp_path, cfg, sub_home=sub_home)
    cm._thread_id = "tid-rec"
    asyncio.run(cm._sync_from_rollout(enforce_limits=False))

    # Mutate live rollout after verified read: archive must reflect exact verified bytes, not a hardlink.
    rollout.write_bytes(original_bytes + b'{"type":"mutated"}\n')

    scaffold = CodexScaffold()
    scaffold.task = SimpleNamespace(config=cfg, attempt_path=cm.task.attempt_path)
    scaffold.conversation_manager = cm
    scaffold._write_session_record()

    rec = json.loads((cm.task.attempt_path / "codex_session.json").read_text())
    assert rec["codex_model"] == "gpt-6.2-sol"
    assert rec["reasoning_effort"] == "xhigh"
    assert rec["thread_id"] == "tid-rec"
    assert rec["turns"] == 1
    assert rec["usage"]["total_tokens"] == 550
    assert rec["rollout_sha256"] == expected_sha
    archived = cm.task.attempt_path / rec["rollout_file"]
    assert archived.is_file()
    assert archived.read_bytes() == original_bytes
    assert archived.stat().st_ino != rollout.stat().st_ino


def test_execute_turn_enforces_limits_at_final_sync_when_not_submitted(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    sub_home = tmp_path / "sub_home"
    big = {"input_tokens": 120_000, "output_tokens": 1000, "total_tokens": 121_000}
    _write_rollout(sub_home, "tid-endlim", usage_steps=[big])

    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._pending_prompt = "go"
    # Process emits only thread.started and exits 0 (no item.completed/turn.completed events),
    # so only the final end-of-turn sync sees the rollout's token usage.
    script = 'import json; print(json.dumps({"type": "thread.started", "thread_id": "tid-endlim"}), flush=True)'
    monkeypatch.setattr(cm, "exec_command", lambda _p: [sys.executable, "-c", script])

    with pytest.raises(TokenBudgetExhaustedError):
        asyncio.run(cm._execute_turn())


@pytest.mark.parametrize("submitted", [False, True])
def test_execute_turn_refuses_completion_without_verified_rollout(tmp_path, monkeypatch, submitted):
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._pending_prompt = "go"
    script = 'import json; print(json.dumps({"type": "thread.started", "thread_id": "tid-missing"}), flush=True)'
    monkeypatch.setattr(cm, "exec_command", lambda _p: [sys.executable, "-c", script])
    if submitted:
        cm._stop_event.set()

    with pytest.raises(CodexSessionError, match="without a verified rollout"):
        asyncio.run(cm._execute_turn())


def test_execute_turn_cancellation_reaps_entire_process_group(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    pid_file = tmp_path / "child.pid"
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._pending_prompt = "go"

    # Spawn a child process in the same process group, emit its pid, and sleep.
    script = (
        "import json, subprocess, sys, time; "
        "from pathlib import Path; "
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(pid_file)!r}).write_text(str(child.pid)); "
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'tid-cancel'}), flush=True); "
        "time.sleep(60)"
    )
    monkeypatch.setattr(cm, "exec_command", lambda _p: [sys.executable, "-c", script])

    async def _run_and_cancel():
        task = asyncio.create_task(cm._execute_turn())
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert pid_file.exists(), "child process did not start"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_and_cancel())
    child_pid = int(pid_file.read_text().strip())
    # Verify the child in the process group was reaped.
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"orphan child pid {child_pid} survived cancellation"
    assert cm._proc is None and cm._proc_pgid is None


def test_terminate_reaps_sigterm_ignoring_leader_and_orphan_after_leader_exit(tmp_path):
    sub_home = tmp_path / "sub_home"
    sub_home.mkdir()
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    # 1. Leader ignores SIGTERM -> must SIGKILL and await proc.wait() leaving no zombie.
    async def _sigkill_case():
        ready = tmp_path / "ready1"
        script = (
            "import signal, time; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"Path({str(ready)!r}).write_text('1'); time.sleep(60)"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, start_new_session=True,
        )
        cm._proc = proc
        cm._proc_pgid = proc.pid
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await cm._terminate(timeout=0.1)
        assert proc.returncode is not None, "leader must be reaped after SIGKILL"

    asyncio.run(_sigkill_case())

    # 2. Leader already exited, leaving an orphan child in -pgid -> _terminate must still reap -pgid.
    async def _orphan_case():
        pid_file = tmp_path / "orphan.pid"
        script = (
            "import subprocess, sys; from pathlib import Path; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"Path({str(pid_file)!r}).write_text(str(c.pid))"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, start_new_session=True,
        )
        await proc.wait()
        cm._proc = proc
        cm._proc_pgid = proc.pid
        orphan_pid = int(pid_file.read_text().strip())
        await cm._terminate(timeout=0.2)
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(orphan_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            await asyncio.sleep(0.05)
        assert not alive, f"orphan pid {orphan_pid} survived _terminate after leader exit"

    asyncio.run(_orphan_case())


def test_resumed_turn_refuses_completion_when_rollout_disappears_after_turn_one(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    sub_home = tmp_path / "sub_home"
    rollout = _write_rollout(sub_home, "tid-resume")
    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)

    script = 'import json; print(json.dumps({"type": "thread.started", "thread_id": "tid-resume"}), flush=True)'
    monkeypatch.setattr(cm, "exec_command", lambda _p: [sys.executable, "-c", script])

    # Turn 1 verifies cleanly.
    cm._pending_prompt = "turn 1"
    assert asyncio.run(cm._execute_turn()) is False
    assert cm._turn_verified is True

    # Rollout disappears before resumed turn 2 -> must NOT pass on stale turn-1 verification.
    rollout.unlink()
    cm._pending_prompt = "turn 2"
    with pytest.raises(CodexSessionError, match="without a verified rollout"):
        asyncio.run(cm._execute_turn())


def test_execute_turn_does_not_hang_when_descendant_holds_stdout_open_after_leader_exit(
    tmp_path, monkeypatch
):
    import ape.scaffolds.codex.conversation as conv_mod

    for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(conv_mod, "LEADER_EXIT_DRAIN_TIMEOUT", 0.15)
    sub_home = tmp_path / "sub_home"
    _write_rollout(sub_home, "tid-linger")
    pid_file = tmp_path / "linger.pid"

    cm = _manager(tmp_path, _sub_config(), sub_home=sub_home)
    cm._pending_prompt = "go"
    # Leader spawns a child inheriting stdout that sleeps 60s, prints thread.started, and exits 0.
    script = (
        "import json, subprocess, sys; from pathlib import Path; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(pid_file)!r}).write_text(str(child.pid)); "
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'tid-linger'}), flush=True)"
    )
    monkeypatch.setattr(cm, "exec_command", lambda _p: [sys.executable, "-c", script])

    start = time.monotonic()
    assert asyncio.run(cm._execute_turn()) is False
    elapsed = time.monotonic() - start
    assert elapsed < 5.0, f"lingering stdout holder hung _execute_turn for {elapsed:.2f}s"

    child_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"lingering child pid {child_pid} survived leader exit"


def test_task_runner_fails_when_fatal_session_error_raises_after_submission(tmp_path, monkeypatch):
    from ape.scaffolds.base import BaseScaffold, ScaffoldTerminationReason
    from ape.scaffolds.claude_code.conversation import ClaudeSessionError
    from ape.scaffolds.runner import TaskRunner
    from ape.tasks.base import BaseTaskResult

    def _run_case(exc_to_raise: Exception):
        class _FakeScaffold(BaseScaffold):
            config_class = CodexConfig

            def __init__(self):
                super().__init__()
                self._stop = asyncio.Event()
                self._cleaned = False

            async def _setup(self, termination_callback, orchestrator_id, attempt_path):
                self._termination_callback = termination_callback
                self.logger = logging.getLogger("test_runner_fatal")

            async def _setup_components(self):
                pass

            async def _run_batch_mode(self):
                await self._termination_callback(BaseTaskResult(
                    task_id="t1", task_type="review", global_index="g1", success=True, score=1.0
                ))
                await self._stop.wait()
                raise exc_to_raise

            async def _run_cli_mode(self):
                pass

            def _get_token_usage(self):
                return None

            def _get_current_turns(self):
                return 1

            async def _interrupt_execution(self):
                self._stop.set()

            async def _cleanup_components(self):
                self._cleaned = True

        fake = _FakeScaffold()
        monkeypatch.setattr("ape.scaffolds.factory.create_scaffold", lambda _t: fake)
        runner = TaskRunner(_sub_config(), logging.getLogger("test_runner_fatal"))
        task = SimpleNamespace(
            task_type="review",
            data=SimpleNamespace(task_id="t1", global_index="g1"),
        )
        res, term = asyncio.run(runner.run_task(task, "codex"))
        assert fake._cleaned is True
        return res, term

    # Fatal session errors (CodexSessionError & ClaudeSessionError) invalidate the submission.
    for err in (
        CodexSessionError("pin mismatch after submit"),
        ClaudeSessionError("model fallback after submit"),
    ):
        res, term = _run_case(err)
        assert res.success is False
        assert res.score == 0.0
        assert type(err).__name__ in (res.error or "")
        assert term is not None
        assert term.success is False
        assert term.termination_reason == ScaffoldTerminationReason.ERROR

    # Non-fatal shutdown errors (e.g. MaxTurnsReachedError) after submission preserve success.
    res_ok, term_ok = _run_case(MaxTurnsReachedError("reached on final turn"))
    assert res_ok.success is True
    assert term_ok is not None
    assert term_ok.termination_reason == ScaffoldTerminationReason.SUCCESS
