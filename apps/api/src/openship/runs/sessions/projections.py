"""Public session-summary contract and the shared durable projection (spec D4).

READ-SIDE ONLY: ``project_session_summary`` composes the frozen
``SessionSummaryV1`` from durable conversation-session rows - never stored,
never a storage model. It deliberately never touches the private state the
durable lane carries: the accepted-head trio (``accepted_head_id``,
``accepted_checkpoint_id``, ``accepted_checkpoint_digest``), checkpoint
receipts, the owner run/fence pair, the input frontier, or planning-envelope
internals.

Projection decisions, pinned by ``tests/test_planning_v2_public_api.py``:

* ``status`` is the durable ``ConversationSession.status`` word mapped through
  the maintained admission vocabulary (``admission.py:551``): durable
  ``active`` reads as the public ``executing``; ``idle``/``waiting``/
  ``blocked``/``archived`` read through unchanged. Nothing is inferred from
  run liveness alone, and idle != waiting != archived stay distinct (P10).
* the active ``run_id``/``task_id`` come from the public run lineage
  (``Run.session_id`` plus a run holding an ``ACTIVE_RUN_STATUSES`` slot)
  resolved through the maintained ``task_for_run`` accessor - never from the
  private ``owner_run_id``/``owner_fence`` pair.
* ``blocker`` is the active run's waiting ``ConnectorBlocker`` projected onto
  exactly the connector-blocker words RunResponse already publishes
  (``runs/schemas.py`` ``ConnectorBlockerSummary``) - no credential, identity
  row or expiry bookkeeping beyond those words.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from ...resources.models import ConnectorBlocker
from ..models import ACTIVE_RUN_STATUSES, Run
from ..tasks.v6_state import task_for_run
from .models import ConversationSession

#: The durable ``ConversationSession.status`` vocabulary admitted by the
#: maintained release door (``admission.py``) mapped onto the public
#: ``SessionSummaryV1`` words (parent: ``idle|executing|waiting|blocked|archived``).
SESSION_STATUS_WORDS = {
    "active": "executing",
    "idle": "idle",
    "waiting": "waiting",
    "blocked": "blocked",
    "archived": "archived",
}


class SessionBlockerSummary(BaseModel):
    """One connector blocker in exactly the already-public blocker words."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    request_id: UUID
    reason: str = Field(max_length=48)
    configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: datetime
    connector_kind: str = Field(max_length=32)
    connector_visibility: str = Field(max_length=16)
    connector_revision: int = Field(ge=1)
    connector_id: UUID


class SessionSummaryV1(BaseModel):
    """The public session snapshot: identity, status word, lineage, blocker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    session_id: UUID
    epoch: int = Field(ge=1)
    status: Literal["idle", "executing", "waiting", "blocked", "archived"]
    run_id: UUID | None = None
    task_id: UUID | None = None
    blocker: SessionBlockerSummary | None = None


def project_session_summary(
    db: Session, session: ConversationSession
) -> SessionSummaryV1:
    """Project one durable session row onto the frozen public contract.

    The status word is the durable session state alone; an unknown durable
    word fails closed (no public guess). The active run is the run holding the
    conversation's execution slot for this session identity - the public
    lineage, not the private owner token - and its task, when one exists,
    resolves through the maintained ``task_for_run`` accessor.
    """
    status = SESSION_STATUS_WORDS.get(str(session.status))
    if status is None:
        raise ValueError("the durable session status is outside the public vocabulary")
    active_run = (
        db.query(Run)
        .filter(
            Run.session_id == session.id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .order_by(Run.created_at)
        .first()
    )
    task = task_for_run(db, active_run.id) if active_run is not None else None
    blocker = None
    if active_run is not None:
        waiting = (
            db.query(ConnectorBlocker)
            .filter(
                ConnectorBlocker.run_id == active_run.id,
                ConnectorBlocker.state == "waiting",
            )
            .order_by(ConnectorBlocker.created_at)
            .first()
        )
        if waiting is not None:
            blocker = SessionBlockerSummary(
                id=waiting.id,
                request_id=waiting.request_id,
                reason=waiting.reason,
                configuration_digest=waiting.configuration_digest,
                expires_at=waiting.expires_at,
                connector_kind=waiting.connector_kind,
                connector_visibility=waiting.connector_visibility,
                connector_revision=int(waiting.connector_revision),
                connector_id=waiting.connector_id,
            )
    return SessionSummaryV1(
        schema_version=1,
        session_id=session.id,
        epoch=int(session.epoch),
        status=status,
        run_id=active_run.id if active_run is not None else None,
        task_id=task.id if task is not None else None,
        blocker=blocker,
    )
