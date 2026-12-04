"""Mechanical guardrails: gold stays inside `ape_review.bench`, configs are flat, results hold no code.

The core tool (everything in `ape_review` outside `bench/`) must run with the references
physically unavailable, so it may not import `ape_review.bench` at all. The one exception is the
CLI, the composition root: its `study` commands import the benchmark inside function bodies, so
`ape-review pr` never loads it. Both rules are checked statically (every import, at any depth,
relative ones resolved) and the second also in a fresh interpreter.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
PACKAGE = SRC / "ape_review"
BENCH = PACKAGE / "bench"
CLI = PACKAGE / "cli.py"


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imports(path: Path) -> Iterator[tuple[int, str, bool]]:
    """`(line, absolute module, at module level)` for every import in `path`.

    `from X import a` yields both `X` and `X.a`, so `from ape_review import bench` is caught.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = _module_name(path) if path.name == "__init__.py" else _module_name(path).rpartition(".")[0]
    top_level = {id(node) for node in tree.body}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, id(node) in top_level
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join(anchor + ([node.module] if node.module else []))
            yield node.lineno, base, id(node) in top_level
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}", id(node) in top_level
        elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str)
              and getattr(node.func, "attr", getattr(node.func, "id", None)) in {"import_module", "__import__"}):
            yield node.lineno, node.args[0].value, False


def reaches_gold(module: str) -> bool:
    parts = module.split(".")
    return parts[:2] == ["ape_review", "bench"] or "gold" in parts


def test_the_scans_see_their_trees():
    assert len(list(PACKAGE.rglob("*.py"))) >= 5 and (BENCH / "gold.py").is_file()
    assert len(list((SRC / "ape").rglob("*.py"))) > 100


def test_the_import_scan_recognises_what_it_forbids(tmp_path):
    for name in ("ape_review.bench", "ape_review.bench.gold", "ape_review.bench.scorer", "x.gold"):
        assert reaches_gold(name), name
    for name in ("ape_review.schema", "ape_review.reviewers.base", "golden"):
        assert not reaches_gold(name), name

    fake = SRC / "ape_review" / "reviewers" / "_probe_for_lint.py"
    fake.write_text("from ..bench import gold\nfrom ape_review import bench\n"
                    "def f():\n    import importlib; importlib.import_module('ape_review.bench.report')\n")
    try:
        found = {name for _, name, _ in imports(fake) if reaches_gold(name)}
    finally:
        fake.unlink()
    assert {"ape_review.bench", "ape_review.bench.gold", "ape_review.bench.report"} <= found


def test_core_ape_review_never_imports_the_benchmark():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if BENCH in path.parents:
            continue
        for line, module, top_level in imports(path):
            if reaches_gold(module) and (path != CLI or top_level):
                offenders.append(f"{path.relative_to(SRC)}:{line}: {module}")
    assert offenders == [], "outside ape_review.bench, only the CLI's study commands may import it:\n  " \
        + "\n  ".join(offenders)


def test_nothing_imports_the_cli():
    """The CLI may load the benchmark, so no other module may import the CLI."""
    offenders = [f"{path.relative_to(SRC)}:{line}" for path in sorted(SRC.rglob("*.py")) if path != CLI
                 for line, module, _ in imports(path) if module == "ape_review.cli"]
    assert offenders == []


def test_framework_never_imports_ape_review():
    offenders = [f"{path.relative_to(SRC)}:{line}: {module}" for path in sorted((SRC / "ape").rglob("*.py"))
                 for line, module, _ in imports(path) if module.split(".")[0] == "ape_review"]
    assert offenders == []


_FRESH = """
import json, sys
import ape_review, ape_review.reviewers, ape_review.cli
for name in ("config", "archive", "runtime", "workspaces", "verifier", "tools", "knowledge",
             "reviewers.solo", "reviewers.conventions", "reviewers.reconcile"):
    try:
        __import__(f"ape_review.{name}")
    except ModuleNotFoundError as exc:
        if exc.name != f"ape_review.{name}":
            raise
print(json.dumps(sorted(m for m in sys.modules if m.startswith("ape_review"))))
"""


def test_the_review_tool_loads_without_the_benchmark(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-c", _FRESH], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-3000:]
    loaded = json.loads(done.stdout.strip().splitlines()[-1])
    assert "ape_review.cli" in loaded
    assert [m for m in loaded if reaches_gold(m)] == []


# --- Tree lints --------------------------------------------------------------------------------


def tracked(*pathspecs: str) -> list[Path]:
    done = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--", *pathspecs],
                          capture_output=True, check=True)
    return [ROOT / name for name in done.stdout.decode().split("\0") if name]


def extends_keys(value: object, where: str = "") -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{where}.{key}" if where else str(key)
            if key == "extends":
                yield path
            yield from extends_keys(item, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from extends_keys(item, f"{where}[{index}]")


def test_the_extends_scan_finds_nested_keys():
    assert list(extends_keys(yaml.safe_load("a: {arms: [{extends: base}]}\nextends: x\n"))) == \
        ["a.arms[0].extends", "extends"]


def test_tracked_configs_have_no_extends_chains():
    offenders = [f"{path.relative_to(ROOT)}: {key}"
                 for path in tracked("configs/*.yaml", "configs/*.yml")
                 for doc in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                 for key in extends_keys(doc)]
    assert offenders == []


def test_results_hold_no_execution_scripts():
    offenders = [str(p.relative_to(ROOT)) for p in tracked("results") if p.suffix in {".py", ".sh"}]
    assert offenders == [], "move scripts into src/ape_review and call them through the CLI"
