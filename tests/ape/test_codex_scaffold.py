"""The Codex scaffold drives `codex exec` with an attempt-local config, and audits what ran.

Each setting below is one the installed CLI (`codex-cli` 0.144.5) was shown to need against a
local recording server (2026-10-01, no model): MCP calls are cancelled in exec mode unless the
server's tools are pre-approved; the shell and the other built-ins go through `[features]`; the
model name selects Codex's own catalog entry.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _config(**overrides):
    from ape.llm_clients.config import LLMConfig
    from ape.scaffolds.codex.config import CodexConfig

    return CodexConfig(llm_config=LLMConfig(model_name="gpt_5.2"), **overrides)


def test_the_attempt_config_routes_through_the_relay_and_pre_approves_ape_tools(tmp_path):
    from ape.scaffolds.codex.scaffold import codex_config, codex_model_name

    config = _config(sandbox_mode="read-only", disabled_features=["shell_tool", "unified_exec"])
    model = codex_model_name(config)
    settings = codex_config(config, model, "http://localhost:4000", "http://localhost:5000/mcp",
                            tmp_path / "model_catalog.json")
    assert model == "gpt-5.2"
    assert settings["model_provider"] == "relay"
    assert settings["model_providers"]["relay"] == {
        "name": "relay", "base_url": "http://localhost:4000", "wire_api": "responses"}
    core = settings["mcp_servers"]["core"]
    assert core["url"] == "http://localhost:5000/mcp"
    assert "required" not in core, "relay route preserves historical codex_ro failure semantics"
    assert core["default_tools_approval_mode"] == "approve", "exec mode cancels unapproved calls"
    assert settings["features"] == {"shell_tool": False, "unified_exec": False}
    assert settings["sandbox_mode"] == "read-only" and settings["web_search"] == "disabled"
    assert settings["project_doc_max_bytes"] == 0, "no AGENTS.md from the repository above"
    assert settings["model_catalog_json"] == str((tmp_path / "model_catalog.json").resolve())
    assert _config().mcp_server_name == "mcp__core__", "the names Claude Code gives the same tools"


def test_codex_config_resolves_relative_catalog_and_workspace_write(tmp_path, monkeypatch):
    from ape.scaffolds.codex.scaffold import codex_config

    monkeypatch.chdir(tmp_path)
    rel_catalog = Path("rel_archive/.codex/model_catalog.json")
    rel_catalog.parent.mkdir(parents=True)
    rel_catalog.write_text("{}")

    cfg = _config(sandbox_mode="workspace-write", network_access=True)
    settings = codex_config(cfg, "gpt-5.2", "http://localhost:4000", "http://localhost:5000/mcp", rel_catalog)
    assert settings["sandbox_workspace_write"] == {"network_access": True}
    assert settings["model_catalog_json"] == str(rel_catalog.resolve())
    assert Path(settings["model_catalog_json"]).is_absolute()
    assert "required" not in settings["mcp_servers"]["core"]


def _manager(tmp_path):
    from ape.scaffolds.codex.conversation import CodexConversationManager

    manager = object.__new__(CodexConversationManager)
    manager._thread_id = None
    manager.task = SimpleNamespace(workspaces_dir=tmp_path / "workspaces")
    return manager


def test_the_first_turn_starts_a_thread_and_later_turns_resume_it(tmp_path):
    manager = _manager(tmp_path)
    assert manager.exec_command("Review PR 1.")[:3] == ["codex", "exec", "--json"]
    assert manager.exec_command("Review PR 1.")[-1] == "Review PR 1."
    manager._thread_id = "01a0f721"
    assert manager.exec_command("Continue.")[:4] == ["codex", "exec", "resume", "01a0f721"]


def test_the_cli_never_holds_a_model_key(tmp_path, monkeypatch):
    """The relay calls the model; a key in the CLI's environment could reach OpenAI directly."""

    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-pass")
    env = _manager(tmp_path)._environment()
    assert "OPENAI_API_KEY" not in env
    assert env["CODEX_HOME"].endswith("workspaces/.codex") and env["HOME"].endswith("workspaces")


def test_only_the_named_builtins_reach_the_model():
    from ape.llm_clients.config import LLMConfig
    from ape.scaffolds.codex.relay import CodexRelaySession

    relay = CodexRelaySession(port=41013, llm_config=LLMConfig(model_name="gpt_5.2"),
                              relayed_builtin_tools=["update_plan"])
    tools = relay._backend_tools([
        {"type": "function", "name": "update_plan", "parameters": {}},
        {"type": "function", "name": "view_image", "parameters": {}},
        {"type": "function", "name": "request_user_input", "parameters": {}},
        {"type": "namespace", "name": "mcp__core",
         "tools": [{"type": "function", "name": "file_read", "parameters": {}}]}])
    assert [t["function"]["name"] for t in tools] == ["update_plan", "mcp__core__file_read"]


def _events(path: Path, items):
    path.write_text("".join(json.dumps({"type": "item.completed", "item": i}) + "\n" for i in items))
    return path


def test_the_audit_passes_a_session_that_used_only_ape_tools(tmp_path):
    from ape.scaffolds.codex.scaffold import audit_events

    report = audit_events(_events(tmp_path / "e.jsonl", [
        {"type": "mcp_tool_call", "server": "core", "tool": "file_read", "error": None},
        {"type": "todo_list"}, {"type": "agent_message", "text": "done"}]), _config())
    assert report["clean"] and report["usable"]
    assert report["by_kind"] == {"mcp_tool_call": 1, "todo_list": 1, "agent_message": 1}


@pytest.mark.parametrize("item", [
    {"type": "command_execution", "command": "git show HEAD:inputs/gold.json"},
    {"type": "file_change", "changes": [{"path": "/repo/inputs/gold.json"}]},
    {"type": "web_search", "query": "mathlib PR 43192 review"},
    {"type": "mcp_tool_call", "server": "elsewhere", "tool": "read"},
])
def test_the_audit_flags_anything_outside_ape_tools(tmp_path, item):
    from ape.scaffolds.codex.scaffold import audit_events

    report = audit_events(_events(tmp_path / "e.jsonl", [item]), _config())
    assert report["clean"] is False and report["leaks"]


def test_a_cancelled_mcp_call_makes_the_session_unusable(tmp_path):
    """What exec mode does to a call needing approval; seen before `default_tools_approval_mode`."""

    from ape.scaffolds.codex.scaffold import audit_events

    report = audit_events(_events(tmp_path / "e.jsonl", [
        {"type": "mcp_tool_call", "server": "core", "tool": "submit_findings",
         "error": {"message": "user cancelled MCP tool call"}}]), _config())
    assert report["clean"] is True and report["usable"] is False


def test_a_missing_event_log_is_unauditable(tmp_path):
    from ape.scaffolds.codex.scaffold import audit_events

    report = audit_events(tmp_path / "absent.jsonl", _config())
    assert report["clean"] is False and "error" in report


def test_a_tool_result_longer_than_asyncios_default_line_is_read(tmp_path):
    """One event line carries a whole tool result; the default 64 KiB limit crashed a session."""

    import asyncio
    import inspect
    import sys

    from ape.scaffolds.codex import conversation

    assert "limit=EVENT_LINE_LIMIT" in inspect.getsource(conversation.CodexConversationManager._execute_turn)

    async def read_one_long_line():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('{\"pad\": \"' + 'a' * 300000 + '\"}')",
            stdout=asyncio.subprocess.PIPE, limit=conversation.EVENT_LINE_LIMIT)
        lines = [line async for line in proc.stdout]
        await proc.wait()
        return lines

    (line,) = asyncio.run(read_one_long_line())
    assert len(json.loads(line)["pad"]) == 300000


def test_uses_relative_workspace_paths_tracks_native_tools():
    from ape.scaffolds.claude_code.config import ClaudeCodeConfig
    from ape.scaffolds.config import BaseScaffoldConfig

    assert BaseScaffoldConfig(scaffold_type="ape_agent").uses_relative_workspace_paths is True
    assert _config(use_native_tools=True).uses_relative_workspace_paths is True
    assert _config(use_native_tools=False).uses_relative_workspace_paths is False
    assert ClaudeCodeConfig(use_native_tools=True).uses_relative_workspace_paths is True
    assert ClaudeCodeConfig(use_native_tools=False).uses_relative_workspace_paths is False


def test_codex_initial_prompt_matches_workspace_path_convention(tmp_path):
    import asyncio
    import logging

    from ape.scaffolds.codex.scaffold import CodexScaffold
    from ape.tasks.models import WorkspaceInfo

    scratch_dir = tmp_path / "workspaces" / "scratch"
    target_dir = tmp_path / "workspaces" / "target"
    scratch_dir.mkdir(parents=True)
    target_dir.mkdir(parents=True)

    async def _user_prompt():
        return "Do the review."

    def _build(use_native_tools: bool) -> str:
        scaffold = CodexScaffold()
        scaffold.logger = logging.getLogger("test_codex_scaffold")
        scaffold.task = SimpleNamespace(
            config=_config(use_native_tools=use_native_tools, disabled_features=["shell_tool"]),
            scratch_workspace=WorkspaceInfo(name="scratch", path=scratch_dir),
            target_workspace=WorkspaceInfo(name="target", path=target_dir),
            reference_workspaces=[],
            create_user_prompt=_user_prompt,
        )
        return asyncio.run(scaffold._initial_prompt(str(tmp_path / "workspaces")))

    rel_prompt = _build(use_native_tools=True)
    assert "Use relative paths in file operations:" in rel_prompt
    assert "`scratch/`" in rel_prompt and "`target/`" in rel_prompt
    assert "Never use relative paths" not in rel_prompt

    abs_prompt = _build(use_native_tools=False)
    assert "Use absolute paths in file operations:" in abs_prompt
    assert "Never use relative paths." in abs_prompt


def test_packet_session_folder_reference_uses_relative_paths_for_native_tools(tmp_path):
    from ape.tasks.packet_session import OutputSpec, PacketFile, PacketSessionData, PacketSessionTask

    ws_dir = tmp_path / "workspaces"
    scratch_dir = ws_dir / "scratch"
    (scratch_dir / "packet").mkdir(parents=True)
    data = PacketSessionData(
        task_id="t1",
        brief="Inspect {dir}",
        files=[PacketFile(path="in.txt", content="hi")],
        outputs=[OutputSpec(name="out.txt")],
    )

    def _folder_ref(config) -> str:
        task = object.__new__(PacketSessionTask)
        task.data = data
        task.config = config
        task.workspaces_dir = ws_dir
        task.scratch_workspace = SimpleNamespace(path=scratch_dir)
        return task.folder_reference

    assert _folder_ref(_config(use_native_tools=True)) == "scratch/packet"
    assert _folder_ref(_config(use_native_tools=False)) == str((scratch_dir / "packet").resolve())


def test_cli_overlay_environment_never_copies_codex_credentials_or_sessions(tmp_path, monkeypatch):
    import logging

    from ape.scaffolds.codex.scaffold import CodexScaffold
    from ape.scaffolds.skills import MaterializedSkill, MaterializedSkillSet

    user_codex = tmp_path / "user_codex"
    (user_codex / "sessions" / "2026").mkdir(parents=True)
    (user_codex / "auth.json").write_text('{"token": "secret"}')
    (user_codex / "auth_cache.json").write_text('{"token": "secret2"}')
    (user_codex / ".credentials.json").write_text('{"oauth": "mcp-secret"}')
    (user_codex / "state.sqlite").write_bytes(b"sqlite")
    (user_codex / "state.sqlite-wal").write_bytes(b"wal")
    (user_codex / "sessions" / "2026" / "rollout.jsonl").write_text("{}\n")
    (user_codex / "custom.toml").write_text("ok = true\n")

    attempt = tmp_path / "attempt"
    ws = attempt / "workspaces"
    (ws / ".codex").mkdir(parents=True)
    (ws / ".codex" / "config.toml").write_text('model = "gpt-5.2"\n')

    skill_dir = tmp_path / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Demo\n")
    bundle = MaterializedSkillSet(
        attempt_path=attempt,
        manifest_path=attempt / "skills_manifest.json",
        store_root=tmp_path / "skills",
        skills=(
            MaterializedSkill(
                skill_id="demo",
                name="demo",
                description="demo",
                source_kind="extra_root",
                source_path=skill_dir,
                discovery_root=tmp_path / "skills",
                materialized_path=skill_dir,
            ),
        ),
    )

    monkeypatch.setenv("CODEX_HOME", str(user_codex))
    scaffold = CodexScaffold()
    scaffold.logger = logging.getLogger("test_codex_scaffold")
    scaffold.managed_skills = bundle
    scaffold.task = SimpleNamespace(
        task_type="codex_cli",
        attempt_path=attempt,
        workspaces_dir=ws,
    )

    env = scaffold._build_cli_environment()
    assert env is not None
    overlay_codex = Path(env["CODEX_HOME"])
    assert (overlay_codex / "config.toml").is_file()
    assert (overlay_codex / "custom.toml").is_file()
    assert not (overlay_codex / "auth.json").exists()
    assert not (overlay_codex / "auth_cache.json").exists()
    assert not (overlay_codex / ".credentials.json").exists()
    assert not (overlay_codex / "state.sqlite").exists()
    assert not (overlay_codex / "state.sqlite-wal").exists()
    assert not (overlay_codex / "sessions").exists()
