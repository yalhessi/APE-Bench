"""The framework's YAML loader and override parser: strict where a typo would spend money.

Moved from `tests/datasets/test_config_strictness.py` when `ape-framework` was cut from
`develop` (ADR 0004); the dataset-model halves of that file stayed with the review code.

The override parser had a silent-drop defect: any token without `=` was discarded. The command
checked into a runbook on `develop` spelled overrides as `--dataset.dry_run false`, so every one
of its overrides was dropped and the run executed with the YAML's `dry_run: true` and the
previous run's output path.

`extends:` inheritance is the loader's; whether a given config tree uses it is that tree's choice.
"""

from __future__ import annotations

import pytest

from ape.utils.config_loader import load_yaml, parse_cli_args


def test_overrides_that_do_not_parse_are_refused():
    with pytest.raises(ValueError) as excinfo:
        parse_cli_args(["--dataset.dry_run", "false"])
    assert "--dataset.dry_run" in str(excinfo.value)
    assert "key.path=value" in str(excinfo.value)


def test_the_working_override_spelling_still_parses():
    assert parse_cli_args(["dataset.dry_run=False"]) == {"dataset": {"dry_run": False}}


def test_the_runbook_command_form_is_the_one_that_was_being_dropped():
    """Pins the exact shape from `develop`'s `docs/research/medium-end-to-end-runbook.md`."""

    argv = ["--dataset.dry_run", "false",
            "--dataset.run_name", "pr_review_v4_medium_010_rep1"]
    with pytest.raises(ValueError):
        parse_cli_args(argv)


# --- config inheritance -------------------------------------------------------------------


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_child_inherits_and_overrides_its_parent(tmp_path):
    _write(tmp_path, "base.yaml",
           "llm_config:\n  model_name: gpt_5.2\n  max_tokens: 32000\n"
           "dataset:\n  release: r\n  per_pr_cost_cap: 1.5\n")
    child = _write(tmp_path, "run.yaml",
                   "extends: base.yaml\ndataset:\n  run_name: mine\n  per_pr_cost_cap: 3.0\n")

    merged = load_yaml(child)
    assert merged["llm_config"]["model_name"] == "gpt_5.2"   # inherited
    assert merged["dataset"]["release"] == "r"               # inherited
    assert merged["dataset"]["run_name"] == "mine"           # added
    assert merged["dataset"]["per_pr_cost_cap"] == 3.0       # overridden
    assert "extends" not in merged


def test_lists_are_replaced_not_concatenated(tmp_path):
    """Every list in these configs is a complete statement, not an accumulation: a child that
    says `pr_numbers: [33117]` means those and not those plus the parent's."""

    _write(tmp_path, "base.yaml", "dataset:\n  pr_numbers: [1, 2, 3]\n")
    child = _write(tmp_path, "run.yaml",
                   "extends: base.yaml\ndataset:\n  pr_numbers: [33117]\n")
    assert load_yaml(child)["dataset"]["pr_numbers"] == [33117]


def test_an_explicit_null_overrides_the_parent(tmp_path):
    _write(tmp_path, "base.yaml", "dataset:\n  execution_release: some/path\n")
    child = _write(tmp_path, "run.yaml",
                   "extends: base.yaml\ndataset:\n  execution_release: null\n")
    assert load_yaml(child)["dataset"]["execution_release"] is None


def test_a_cycle_is_refused_rather_than_recursing_forever(tmp_path):
    _write(tmp_path, "a.yaml", "extends: b.yaml\ndataset: {}\n")
    b = _write(tmp_path, "b.yaml", "extends: a.yaml\ndataset: {}\n")
    with pytest.raises(ValueError) as excinfo:
        load_yaml(b)
    assert "circular" in str(excinfo.value)


def test_a_missing_parent_is_reported_by_path(tmp_path):
    child = _write(tmp_path, "run.yaml", "extends: nope.yaml\ndataset: {}\n")
    with pytest.raises(FileNotFoundError) as excinfo:
        load_yaml(child)
    assert "nope.yaml" in str(excinfo.value)


def test_inheritance_is_relative_to_the_child_not_the_cwd(tmp_path):
    _write(tmp_path, "bases/gen.yaml", "dataset:\n  release: r\n")
    child = _write(tmp_path, "runs/one.yaml",
                   "extends: ../bases/gen.yaml\ndataset:\n  run_name: one\n")
    assert load_yaml(child)["dataset"]["release"] == "r"


def test_a_config_without_extends_is_unchanged(tmp_path):
    child = _write(tmp_path, "plain.yaml", "dataset:\n  release: r\n")
    assert load_yaml(child) == {"dataset": {"release": "r"}}
