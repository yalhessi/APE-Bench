"""
Tasks Module.

Provides core task types for theorem proving, proof engineering, and judgment.

Architecture:
- BaseTask: Universal base class for all tasks (in base.py)
- BaseLeanTask: Base class for Lean-specific tasks (in lean_tasks/base.py)
- packet_session.py: A task built from a prepared prompt packet
- lean_tasks/: All Lean task implementations
  - formal_math/: Formal mathematical reasoning tasks
    - theorem_proving/: Theorem proving tasks
    - proof_engineering/: Proof engineering tasks
    - judgment/: Code judgment tasks
  - utils.py: Utility functions for Lean tasks

External task packages register with `register_task` and are named in
`ExecutionConfig.task_modules`, which every process that rebuilds a task imports first.
"""

from .base import BaseTask, register_task, create_task_from_data, list_task_types
from . import packet_session  # noqa: F401 - registers `packet_session`
from .lean_tasks import (
    BaseLeanTask,
    BaseLeanTaskData,
    LeanTheoremProvingTask,
    LeanTheoremProvingData,
    LeanTheoremProvingConfig,
    LeanTheoremProvingResult,
    LeanProofEngineeringTask,
    LeanProofEngineeringData,
    LeanProofEngineeringConfig,
    LeanProofEngineeringResult,
    LeanJudgmentTask,
    LeanJudgmentData,
    LeanJudgmentConfig,
    LeanJudgmentResult,
)

__all__ = [
    'BaseTask',
    'register_task',
    'create_task_from_data',
    'list_task_types',
    'BaseLeanTask',
    'BaseLeanTaskData',
    'LeanTheoremProvingTask',
    'LeanTheoremProvingData',
    'LeanTheoremProvingConfig',
    'LeanTheoremProvingResult',
    'LeanProofEngineeringTask',
    'LeanProofEngineeringData',
    'LeanProofEngineeringConfig',
    'LeanProofEngineeringResult',
    'LeanJudgmentTask',
    'LeanJudgmentData',
    'LeanJudgmentConfig',
    'LeanJudgmentResult',
]
