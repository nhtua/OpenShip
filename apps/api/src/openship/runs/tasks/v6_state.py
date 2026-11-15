"""Durable lookup and binding helpers for conversation-continuous v6 tasks."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from ...config import settings
from .models import TaskRecord, TaskRepairCycle, TaskRunBinding


class TaskCycleError(ValueError):
    """An attempt does not fit within its pinned repair cycle."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def create_initial_repair_cycle(
    db: Session, *, task: TaskRecord
) -> TaskRepairCycle:
    """Create the initial cycle from the operator's configured allowance."""
    if task.graph_version != 6:
        raise TaskCycleError("cycle_version", "repair cycles are only for v6 tasks")
    existing = (
        db.query(TaskRepairCycle)
        .filter(TaskRepairCycle.task_id == task.id)
        .one_or_none()
    )
    if existing is not None:
        return existing
    cycle = TaskRepairCycle(
        task_id=task.id,
        ordinal=1,
        total_attempts=settings.planning_v2_total_attempts_per_cycle,
        grant_id=None,
        status="active",
    )
    db.add(cycle)
    db.flush()
    return cycle


def task_for_run(db: Session, run_id: UUID) -> TaskRecord | None:
    """Resolve a v6 continuation binding or a legacy task's origin run."""
    binding = (
        db.query(TaskRunBinding)
        .filter(TaskRunBinding.run_id == run_id)
        .one_or_none()
    )
    if binding is not None:
        return db.get(TaskRecord, binding.task_id)
    return db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none()


def bind_task_run(
    db: Session, *, task_id: UUID, run_id: UUID
) -> TaskRunBinding:
    """Bind a successor run to a v6 task; the caller owns transaction commit."""
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise ValueError("only an existing v6 task can be bound to a run")

    binding = (
        db.query(TaskRunBinding)
        .filter(TaskRunBinding.run_id == run_id)
        .one_or_none()
    )
    if binding is not None:
        if binding.task_id != task_id:
            raise ValueError("run is already bound to a different task")
        return binding

    binding = TaskRunBinding(task_id=task_id, run_id=run_id)
    db.add(binding)
    db.flush()
    return binding


def validate_attempt_cycle(
    *,
    attempt_ordinal: int,
    cycle_ordinal: int,
    total_attempts: int,
    grant_id: UUID | None,
) -> None:
    """Reject attempts outside their pinned cycle and ungranted repair cycles."""
    if cycle_ordinal < 1 or total_attempts < 1 or attempt_ordinal < 1:
        raise TaskCycleError("attempt and cycle values must be positive")
    if cycle_ordinal > 1:
        raise TaskCycleError(
            "cycle_grant_unavailable",
            "repair-cycle grant authority is not implemented; non-initial cycles are refused",
        )
    if grant_id is not None:
        raise TaskCycleError(
            "cycle_grant_invalid",
            "the initial cycle cannot carry a fabricated grant reference",
        )
    first_ordinal = (cycle_ordinal - 1) * total_attempts + 1
    last_ordinal = cycle_ordinal * total_attempts
    if not first_ordinal <= attempt_ordinal <= last_ordinal:
        raise TaskCycleError(
            "cycle_attempt_limit", "attempt exceeds the cycle's pinned total"
        )
