"""`ape` imports no task package, dataset builder or review code, and stands up on its own.

ADR 0004: on `develop`, `src/ape`, `src/datasets` and `src/mathlib_review` imported each other
in a cycle, so no layer could change without the others. On `ape-framework` the dependency
runs one way -- review code and dataset builders import `ape`, never the reverse -- and an
external task package reaches the framework only through `register_task` and
`ExecutionConfig.task_modules`.

Checked statically (every import statement, at any depth, plus every string handed to
`importlib.import_module` or `__import__`), and dynamically in a fresh interpreter.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
APE = SRC / "ape"

#: Top-level packages `ape` must never import, with or without the `src.` prefix. `datasets`
#: is the whole tree -- including `pr_review*`, `pull_requests` and `zulip` on `develop` --
#: because dataset builders depend on the framework, not the other way round.
FORBIDDEN = ("mathlib_review", "ape_review", "datasets")


def _forbidden(module: str) -> bool:
    parts = module.split(".")
    if parts[0] == "src":
        parts = parts[1:]
    return bool(parts) and parts[0] in FORBIDDEN


def _imported_names(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module
        elif (isinstance(node, ast.Call) and node.args
              and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
              and ((isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
                   or (isinstance(node.func, ast.Name)
                       and node.func.id in {"import_module", "__import__"}))):
            yield node.lineno, node.args[0].value


def test_the_scan_sees_the_framework():
    """Guards the scan: a path that matched nothing would pass vacuously."""

    assert len(list(APE.rglob("*.py"))) > 100


def test_the_check_recognises_what_it_forbids():
    for name in ("mathlib_review.review.runner", "src.mathlib_review", "ape_review.bench",
                 "datasets.pr_review_v2", "src.datasets.pull_requests", "datasets.zulip"):
        assert _forbidden(name), name
    for name in ("ape.tasks", "src.ape.utils", "dataclasses", "datasets_extra"):
        assert not _forbidden(name), name


def test_ape_imports_no_task_package_or_dataset_builder():
    offenders = []
    for path in sorted(APE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.relative_to(SRC)}:{line}: {name}"
                      for line, name in _imported_names(tree) if _forbidden(name)]
    assert offenders == [], "src/ape must not import:\n  " + "\n  ".join(offenders)


_FRESH = """
import json, sys
import ape
import ape.tasks
import ape.orchestration.worker
import ape.scaffolds.runner
from ape.tasks.base import list_task_types
roots = sorted({name.split(".")[0] for name in sys.modules})
print(json.dumps({"roots": roots, "tasks": list_task_types()}))
"""


def test_ape_and_its_tasks_import_cleanly_in_a_fresh_interpreter(tmp_path):
    """Run from an empty directory with only `src/` on the path, so nothing beside the
    checkout (the repository root, a stray `datasets/`) can satisfy an import by accident."""

    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-c", _FRESH], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-3000:]
    report = json.loads(done.stdout.strip().splitlines()[-1])

    loaded = set(report["roots"]) | {f"src.{root}" for root in report["roots"]}
    assert not [root for root in loaded if _forbidden(root)], sorted(loaded)
    assert "src" not in report["roots"], "something imported ape through the `src.` prefix"
    # The upstream families are still registered by `import ape.tasks` alone.
    for task_type in ("lean_theorem_proving", "lean_proof_engineering", "lean_judgment",
                      "packet_session"):
        assert task_type in report["tasks"], report["tasks"]
