"""Live, invocation-scoped dependencies for the conversation graph."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from ...providers.contracts import RunModelConfig
from ..tasks.contracts import TaskAssessment, TaskRecoveryReport
from ..tasks.recovery import RecoveryEvidence, prepare_task_recovery
from ..tasks.task_context import TaskExecutionContext
from ..tasks.v6_contracts import ExecutionConfigV6


@dataclass(frozen=True, slots=True)
class SessionRuntime:
    """Authority and clients injected for one currently-owned execution.

    Instances are never included in graph state or checkpoint serialization.
    """

    owner: Any
    claim: Any
    execution: ExecutionConfigV6
    model_config: RunModelConfig
    session_factory: Any
    clients: Any
    run_id: UUID

    @property
    def model_binding(self) -> tuple[str, str, str]:
        profile = self.model_config.primary
        return profile.id, profile.profile_revision, profile.model

    def invoke_task_lifecycle(self, conversation_state):
        """Invoke the reused task graph for this admitted v6 task conversation."""
        task_turn = getattr(self.clients, "task_turn", None)
        if task_turn is None:
            raise RuntimeError("the v6 runtime has no task lifecycle executor")
        return task_turn(conversation_state)


def successor_recovery_eligibility(
    db: Session,
    *,
    run_id: UUID,
    now: datetime,
    assessment: TaskAssessment | None = None,
    snapshot: RecoveryEvidence | None = None,
    context: TaskExecutionContext | None = None,
) -> TaskRecoveryReport:
    """What a RESUMED (post-handoff) lane may offer, through the maintained
    diagnosis door - it writes nothing and infers nothing.

    The successor keeps its recovery eligibility exactly as the diagnosis
    decides it: ``abort`` is always offered, ``repeat_step`` only while the
    lane is quiesced - the earlier command admitted, its dispatch settled
    and the sandbox not still possibly running it - and ``continue_next``
    skips, which stays a skip: the diagnosis never promotes a skipped step
    to a verified success, and verification recomputes it independently.
    """
    return prepare_task_recovery(
        db,
        run_id=run_id,
        assessment=assessment,
        now=now,
        snapshot=snapshot,
        context=context,
    )
