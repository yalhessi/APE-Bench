"""A task package outside `ape` registers through `ExecutionConfig.task_modules`, in every process.

`ape-review` lives in its own package and must not be imported by `ape` (ADR 0004). Its task
types exist only once its module has run `register_task`, and the registry is per process: the
orchestrator's process may have imported it, but a `spawn`ed worker and the fresh interpreter
that `python -m ape.scaffolds.runner` starts under the sandbox and container runtimes have
imported nothing but `ape`. So the module is named in the config, the config travels, and each
process that rebuilds a task imports it first.

Each test writes a throwaway external package to `tmp_path` under a unique name, so no test
can pass because an earlier one already imported it.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from ape.scaffolds.ape_agent.config import ApeAgentConfig
from ape.tasks.base import create_task_from_data, get_task_class, merge_task_modules

SRC = Path(__file__).resolve().parents[2] / "src"


def _external_package(tmp_path: Path) -> tuple[str, str]:
    """Write a task module that registers one task type; return (module name, task type)."""

    suffix = uuid.uuid4().hex[:10]
    module, task_type = f"ext_tasks_{suffix}", f"external_probe_{suffix}"
    (tmp_path / f"{module}.py").write_text(textwrap.dedent(f'''
        from ape.tasks.base import (
            BaseTask, BaseTaskConfig, BaseTaskData, register_task,
        )


        class ExternalData(BaseTaskData):
            task_type: str = "{task_type}"
            question: str


        class ExternalConfig(BaseTaskConfig):
            depth: int = 1


        class ExternalTask(BaseTask):
            task_type = "{task_type}"
            data_class = ExternalData
            task_config_class = ExternalConfig


        register_task(ExternalTask.task_type, ExternalTask)
    '''), encoding="utf-8")
    return module, task_type


def _payload(task_type: str) -> dict:
    return {"task_type": task_type, "task_id": "x1", "question": "is it registered?"}


@pytest.fixture
def external(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    module, task_type = _external_package(tmp_path)
    yield module, task_type
    sys.modules.pop(module, None)


# --- in this process ------------------------------------------------------------------------


def test_an_external_task_type_is_unknown_until_its_module_is_named(external):
    module, task_type = external
    assert module not in sys.modules
    with pytest.raises(ValueError, match="Unknown task type"):
        create_task_from_data(_payload(task_type), ApeAgentConfig())


def test_a_named_module_registers_and_the_task_rebuilds_from_data(external):
    module, task_type = external
    config = ApeAgentConfig()
    config.execution.task_modules = [module]

    task = create_task_from_data(_payload(task_type), config, task_config_overrides={"depth": 3})

    assert type(task).__module__ == module and type(task).__name__ == "ExternalTask"
    assert task.data.question == "is it registered?"
    # The external config class is resolved like a built-in one's, override and all.
    assert type(task.config.task_config).__name__ == "ExternalConfig"
    assert task.config.task_config.depth == 3


def test_the_modules_travel_with_the_serialized_config(external):
    """What the orchestrator hands a worker is `model_dump(mode="json")`."""

    module, _ = external
    config = ApeAgentConfig()
    config.execution.task_modules = [module]
    dumped = config.model_dump(mode="json")
    assert dumped["execution"]["task_modules"] == [module]
    assert ApeAgentConfig.model_validate(dumped).execution.task_modules == [module]


def test_an_unimportable_module_is_refused_not_skipped():
    config = ApeAgentConfig()
    config.execution.task_modules = [f"no_such_task_module_{uuid.uuid4().hex[:8]}"]
    with pytest.raises(ModuleNotFoundError):
        create_task_from_data({"task_type": "packet_session", "task_id": "x"}, config)


def test_sources_merge_in_order_without_duplicates():
    assert merge_task_modules(["a", "b"], ["b", "c"], ["a"]) == ["a", "b", "c"]


# --- in a process that imported only `ape` --------------------------------------------------

_FRESH_INTERPRETER = """
import json, sys
from ape.scaffolds.ape_agent.config import ApeAgentConfig
from ape.tasks.base import create_task_from_data, list_task_types

config_dump, task_data, module = json.loads(sys.argv[1])
assert module not in sys.modules, "imported before it was named"
assert task_data["task_type"] not in list_task_types()
config = ApeAgentConfig.model_validate(config_dump)  # what scaffolds.runner does
task = create_task_from_data(task_data, config)
print(json.dumps([type(task).__module__, type(task).__name__, task.data.question]))
"""


def test_a_fresh_interpreter_rebuilds_the_task_from_the_config_alone(external, tmp_path):
    """The `python -m ape.scaffolds.runner <params_json>` path: nothing but argv."""

    module, task_type = external
    config = ApeAgentConfig()
    config.execution.task_modules = [module]
    argv = json.dumps([config.model_dump(mode="json"), _payload(task_type), module])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), str(tmp_path)])}

    done = subprocess.run([sys.executable, "-c", _FRESH_INTERPRETER, argv], env=env,
                          capture_output=True, text=True, timeout=300, check=False)

    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [
        module, "ExternalTask", "is it registered?"]


def _spawned_worker(config_dump: dict, task_data: dict, module: str, out) -> None:
    """A `spawn` child: the real worker prologue, then the lookups a worker makes."""

    try:
        from ape.orchestration.worker import worker_config

        before = module in sys.modules
        config = worker_config("ape_agent", config_dump)
        task_class = get_task_class(task_data["task_type"])  # aggregation's lookup
        task = create_task_from_data(task_data, config)
        out.put(("ok", before, task_class.__module__, type(task).__name__, task.data.question))
    except BaseException as error:  # report, do not hang the parent on an empty queue
        out.put(("error", repr(error)))


def test_a_spawned_worker_registers_the_module_before_any_job(external):
    module, task_type = external
    config = ApeAgentConfig()
    config.execution.task_modules = [module]
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    child = ctx.Process(target=_spawned_worker,
                        args=(config.model_dump(mode="json"), _payload(task_type), module, out))
    child.start()
    try:
        report = out.get(timeout=300)
    finally:
        child.join(timeout=60)
    assert report == ("ok", False, module, "ExternalTask", "is it registered?"), report
    assert child.exitcode == 0


# --- the scaffold entry points put command-line modules into the config ---------------------


@pytest.mark.parametrize("scaffold", ["ape_agent", "claude_code", "codex"])
def test_a_command_line_module_reaches_the_config_the_workers_get(scaffold, external, tmp_path,
                                                                  monkeypatch):
    """`--task_modules` used to be imported in the launching process only, so a worker under
    `spawn` -- or any runtime that starts a fresh interpreter -- could not rebuild the task."""

    import importlib

    module, _ = external
    from_yaml, _ = _external_package(tmp_path)
    entry = importlib.import_module(f"ape.scaffolds.{scaffold}.main")
    seen = {}

    async def fake_run(**kwargs):
        seen["config"] = kwargs["config"]

    monkeypatch.setattr(entry, "run_orchestrator_from_file", fake_run)
    yaml_config = tmp_path / "run.yaml"
    yaml_config.write_text(f"execution:\n  task_modules: [{from_yaml}]\n", encoding="utf-8")

    try:
        entry.main(tasks_file=tmp_path / "tasks.jsonl", config_path=yaml_config,
                   task_modules=[module, from_yaml])
        assert seen["config"].execution.task_modules == [from_yaml, module]
        assert module in sys.modules and from_yaml in sys.modules
    finally:
        sys.modules.pop(from_yaml, None)
