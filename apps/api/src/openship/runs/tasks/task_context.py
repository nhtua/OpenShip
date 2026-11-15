"""Immutable authority carried by one admitted task execution."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from .v6_contracts import ExecutionConfigV6


@dataclass(frozen=True, slots=True)
class TaskExecutionContext:
    """The current run's membership in a task and its pinned session snapshot."""

    graph_version: int
    run_id: UUID
    task_id: UUID | None
    session_id: UUID | None
    session_epoch: int | None
    pinned_configuration: ExecutionConfigV6
    plan_revision: int
    plan_digest: str | None = None
    cycle_id: UUID | None = None
    cycle_ordinal: int | None = None
    cycle_total_attempts: int | None = None
    cycle_grant_id: UUID | None = None

    @classmethod
    def from_admitted(
        cls,
        *,
        run_id: UUID,
        execution: ExecutionConfigV6,
        task_id: UUID | None,
        plan_revision: int = 0,
        plan_digest: str | None = None,
        cycle_id: UUID | None = None,
        cycle_ordinal: int | None = None,
        cycle_total_attempts: int | None = None,
        cycle_grant_id: UUID | None = None,
    ) -> TaskExecutionContext:
        if not isinstance(execution, ExecutionConfigV6):
            raise TypeError("current task execution requires the admitted v6 snapshot")
        return cls(
            graph_version=6,
            run_id=run_id,
            task_id=task_id,
            session_id=execution.session_id,
            session_epoch=execution.session_epoch,
            pinned_configuration=execution,
            plan_revision=plan_revision,
            plan_digest=plan_digest,
            cycle_id=cycle_id,
            cycle_ordinal=cycle_ordinal,
            cycle_total_attempts=cycle_total_attempts,
            cycle_grant_id=cycle_grant_id,
        )

    @property
    def max_plan_steps(self) -> int:
        return self.pinned_configuration.episode_limits.max_plan_steps
