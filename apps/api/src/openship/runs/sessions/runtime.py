"""Live, invocation-scoped dependencies for the conversation graph."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from ...providers.contracts import RunModelConfig
from ...providers.errors import ProviderError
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
    episode_run_ids: tuple[UUID, ...] = ()

    @property
    def model_binding(self) -> tuple[str, str, str]:
        profile = self.model_config.primary
        return profile.id, profile.profile_revision, profile.model

    def run_stage(self, stage: str, build_request, *, key=None, parse=None, before=None):
        """The one door every v6 model stage generates through.

        Replays a committed ``key`` first, then admits the FINAL request (output
        cap, post-prompt context size) before any client call. ``before`` runs
        after admission and before the call; ``parse`` turns the generation into
        the payload committed under ``key``. No DB session spans the call.
        """
        from .context import require_request_within_limits
        from .stages import (
            StageResult,
            commit_stage_result,
            load_committed_stage,
            mark_uncommitted_generation_dispositions,
        )

        if key is not None:
            with self.session_factory() as db:
                committed = load_committed_stage(db, key)
            if committed is not None:
                return committed.payload
        request = build_request()
        cap = min(
            self.model_config.limits.max_output_tokens,
            self.execution.episode_limits.max_output_tokens,
            self.execution.loop_limits.max_output_tokens_per_request,
        )
        if request.max_output_tokens > cap:
            request = request.model_copy(update={"max_output_tokens": cap})
        require_request_within_limits(request, model_config=self.model_config)
        call = getattr(self.clients, stage, None)
        if call is None:
            raise ProviderError("configuration_error")
        if before is not None:
            before(request)
        if key is not None:
            with self.session_factory() as db:
                mark_uncommitted_generation_dispositions(
                    db, session_id=self.execution.session_id, run_id=self.run_id
                )
                db.commit()
        if hasattr(self.clients, "last_attempt_id"):
            self.clients.last_attempt_id = None
        generated = call(request)
        if parse is None:
            return generated
        payload = parse(generated)
        if key is not None:
            attempt_id = getattr(self.clients, "last_attempt_id", None)
            with self.session_factory() as db:
                commit_stage_result(
                    db,
                    key=key,
                    result=StageResult(
                        payload=payload,
                        references={} if attempt_id is None else {"attempt_id": str(attempt_id)},
                    ),
                )
                db.commit()
        return payload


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
