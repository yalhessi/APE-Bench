"""
Ape Agent Scaffold - Main Entry Point.

Usage:
    python -m ape.scaffolds.ape_agent.main <tasks_file> [options] [key=value ...]

Options:
    --config <yaml>              Path to YAML configuration file
    --orchestrator_id <id>       Orchestrator identifier
    --max_tasks <n>              Maximum number of tasks to run
    --task_modules <modules>     Comma-separated list of task modules to import (e.g., "examples.arithmetic.task")

Configuration examples (use Python literal syntax):
    llm_config.temperature=0.7
    llm_config.streaming=False
    llm_config.max_tokens=8000
    task_config.enabled_tools='["Read","Write"]'

Configuration priority: CLI overrides > YAML > Pydantic defaults
"""

import argparse
import asyncio
from pathlib import Path
from typing import Optional, Dict, Any, TYPE_CHECKING

from .config import ApeAgentConfig
from ape.scaffolds.skills import normalize_skills_config_paths
from ape.utils import load_yaml, parse_cli_args, deep_merge, create_logger
from ape.orchestration.orchestrator import run_orchestrator_from_file
from ape.tasks.base import import_task_modules, merge_task_modules

if TYPE_CHECKING:
    import logging


def create_argument_parser() -> argparse.ArgumentParser:
    """Create command-line argument parser with minimal arguments."""
    parser = argparse.ArgumentParser(
        description="Ape Agent Scaffold",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument('tasks_file', type=Path, help='Path to tasks JSONL file')
    parser.add_argument('--config', type=Path, default=None, help='Path to YAML configuration file')
    parser.add_argument('--orchestrator_id', type=str, default=None, help='Orchestrator ID')
    parser.add_argument('--max_tasks', type=int, default=None, help='Maximum number of tasks')
    parser.add_argument(
        '--task_modules',
        nargs='+',
        default=None,
        help='Task modules to import (e.g., examples.arithmetic.task my.tasks.foo)'
    )

    return parser


def main(
    tasks_file: Path,
    config_path: Optional[Path] = None,
    orchestrator_id: Optional[str] = None,
    max_tasks: Optional[int] = None,
    task_modules: Optional[list[str]] = None,
    cli_overrides: Optional[Dict[str, Any]] = None,
    logger: Optional['logging.LoggerAdapter'] = None
) -> None:
    """Ape Agent Scaffold entry point.

    Args:
        tasks_file: Path to tasks JSONL file.
        config_path: Optional path to YAML configuration file.
        orchestrator_id: Optional orchestrator identifier.
        max_tasks: Optional maximum number of tasks to run.
        task_modules: Optional list of task modules to import.
        cli_overrides: Optional CLI configuration overrides.
        logger: Optional logger instance.
    """
    if logger is None:
        logger = create_logger()

    # Build configuration: YAML + CLI overrides
    config_dict = load_yaml(config_path) if config_path else {}
    if config_path:
        normalize_skills_config_paths(
            config_dict,
            base_dir=config_path.expanduser().resolve().parent,
        )
    if cli_overrides:
        normalize_skills_config_paths(cli_overrides, base_dir=Path.cwd())
        config_dict = deep_merge(config_dict, cli_overrides)
    if task_modules:
        # Into the config, so the workers that rebuild these tasks import them too.
        execution = config_dict.setdefault("execution", {})
        execution["task_modules"] = merge_task_modules(
            execution.get("task_modules") or [], task_modules)

    # Extract task_config overrides
    task_config_overrides = config_dict.pop('task_config', {})
    # Persist task_config_overrides for runtime task rebuild
    config_dict["task_config_overrides"] = task_config_overrides

    # Create scaffold configuration
    scaffold_config = ApeAgentConfig.model_validate(config_dict)
    import_task_modules(scaffold_config.execution.task_modules)

    logger.info(f"Starting Ape Agent scaffold | tasks: {tasks_file}")

    asyncio.run(run_orchestrator_from_file(
        tasks_file=tasks_file,
        config=scaffold_config,
        orchestrator_id=orchestrator_id,
        max_tasks=max_tasks,
        task_config_overrides=task_config_overrides,
        logger=logger
    ))


if __name__ == '__main__':
    console_logger = create_logger()
    parser = create_argument_parser()
    args, remaining_args = parser.parse_known_args()

    main(
        tasks_file=args.tasks_file,
        config_path=args.config,
        orchestrator_id=args.orchestrator_id,
        max_tasks=args.max_tasks,
        task_modules=args.task_modules,
        cli_overrides=parse_cli_args(remaining_args),
        logger=console_logger
    )
