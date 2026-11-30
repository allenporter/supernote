"""Magic Todo cursor-driven evaluation agent and head-to-head eval harness."""

from .harness import (
    EvalArm,
    MagicTodoArmMetrics,
    MagicTodoArmReport,
    MagicTodoEvalDataset,
    MagicTodoEvalReport,
    MagicTodoExpectedTask,
    MagicTodoInitialTask,
    MagicTodoPageDeletion,
    MagicTodoPageUpdate,
    MagicTodoScheduleAction,
    MagicTodoTaskSnapshot,
    MagicTodoTurn,
    format_markdown_report,
    load_magic_todo_dataset,
    run_magic_todo_eval,
)
from .reconciler import (
    RECONCILE_RESPONSE_SCHEMA,
    DeterministicFakeTodoModel,
    LlmTaskReconciler,
)

__all__ = [
    "DeterministicFakeTodoModel",
    "EvalArm",
    "LlmTaskReconciler",
    "MagicTodoArmMetrics",
    "MagicTodoArmReport",
    "MagicTodoEvalDataset",
    "MagicTodoEvalReport",
    "MagicTodoExpectedTask",
    "MagicTodoInitialTask",
    "MagicTodoPageDeletion",
    "MagicTodoPageUpdate",
    "MagicTodoScheduleAction",
    "MagicTodoTaskSnapshot",
    "MagicTodoTurn",
    "RECONCILE_RESPONSE_SCHEMA",
    "format_markdown_report",
    "load_magic_todo_dataset",
    "run_magic_todo_eval",
]
