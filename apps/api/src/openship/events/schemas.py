"""Pydantic schemas for event API."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ..artifacts.contracts import ArtifactSummary
from ..capabilities.contracts import SHA256_PATTERN
from ..execution.projections import OperationSummary, PythonReportSummaryV2
from ..runs.schemas import (
    AnalysisResumeSummary,
    AttemptSummary,
    ConnectorBlockerSummary,
    ErrorSummary,
    ModelSummary,
    UsageSummary,
)
from ..runs.sessions.projections import SessionSummaryV1
from ..runs.tasks.projections import (
    TaskArtifactLink,
    TaskPlanStepSummary,
    TaskRecoverySummary,
    TaskStepSummary,
    TaskSummary,
)
from ..runs.tasks.v6_contracts import TaskDecisionBindingV2
from ..runs.tasks.v6_projections import TaskSummaryV2


class TaskDecisionRequestedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    revision: int = Field(ge=0)
    request_id: UUID
    kind: Literal["plan_confirmation", "clarification", "configuration", "recovery"]
    expected_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    prompt: str = Field(min_length=1, max_length=10000)
    expires_at: str
    # A recovery names the diagnosis behind its three choices, so a
    # reconnect offers the reader the same grounds they chose from. The
    # diagnosis's own digest is what a recovery response must echo.
    diagnosis: TaskRecoverySummary | None = None


class TaskDecisionUpdatedEvent(BaseModel):
    """The same open request asks again, with a follow-up the run recorded."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    revision: int = Field(ge=0)
    request_id: UUID
    kind: Literal["clarification"]
    prompt: str = Field(min_length=1, max_length=10000)
    message_id: UUID
    expires_at: str


class TaskDecisionResolvedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    revision: int = Field(ge=0)
    request_id: UUID
    state: Literal["confirmed", "rejected", "answered", "expired", "cancelled"]


class TaskPlanProposedEvent(BaseModel):
    """A reviewed plan revision was published for this run.

    The projection is the plan the browser is owed: steps, their order and
    the review digest. A new revision never replaces an older one in the
    stream - the stream keeps every revision the person may still look at.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    revision: int = Field(ge=1)
    mode: Literal["auto", "copilot"]
    review_digest: str = Field(pattern=SHA256_PATTERN)
    steps: list[TaskPlanStepSummary] = Field(min_length=1)


class TaskProgressEvent(BaseModel):
    """What each step has durably done, as of this point in the stream."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    mode: Literal["auto", "copilot"]
    revision: int = Field(ge=0)
    status: Literal[
        "unknown",
        "planned",
        "running",
        "waiting",
        "verification_pending",
        "completed",
        "blocked",
        "failed",
        "cancelled",
    ]
    steps: list[TaskStepSummary] = Field(default_factory=list)
    skipped_steps: list[str] = Field(default_factory=list)
    verified_outputs: list[TaskArtifactLink] = Field(
        default_factory=list, max_length=64
    )
    last_disposition: Literal[
        "none",
        "known_failure",
        "material_revision",
        "uncertain",
        "denied",
        "policy_revoked",
        "budget_exhausted",
    ]


class TaskDispositionEvent(BaseModel):
    """The outcome class the last step verdict put on record."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    run_id: UUID
    revision: int = Field(ge=0)
    step_id: str | None = None
    disposition: Literal[
        "none",
        "known_failure",
        "material_revision",
        "uncertain",
        "denied",
        "policy_revoked",
        "budget_exhausted",
    ]


# --- v6 schema-2 envelopes (spec D2) -----------------------------------------
#
# These ride the same persisted ``Event(type, payload-JSON)`` rows as schema 1
# (zero storage change): the payload JSON names schema_version 2 and carries
# the SAME shared public contract the reload reads produce, so an emitted
# event and a reloaded snapshot agree field-for-field. Events are server-minted
# - no write API accepts an event payload - and like the schema-1 classes
# above they stay frozen-vocabulary and extra-forbid.


class SessionUpdatedEvent(BaseModel):
    """The durable session row re-read as the public session summary."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    session: SessionSummaryV1


class TaskContinuationRequestedEvent(BaseModel):
    """The v6 lane opened a continuation decision on this task's ledger."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    task: TaskSummaryV2


class TaskContinuedEvent(BaseModel):
    """A consumed continuation decision resumed this task's lane."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    task: TaskSummaryV2


class TaskRepairExhaustedEvent(BaseModel):
    """This task's repair cycle ran out under its pinned total."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    task: TaskSummaryV2


class PythonOperationOutcomeEvent(BaseModel):
    """One terminal Python operation outcome as the shared reload contract.

    The ``operation`` field is the same ``PythonReportSummaryV2`` the
    operation-page reload projects - including the exit word and its
    completion certainty - so an emitted event and a reloaded read agree
    field-for-field (spec P15). No owner, fence, digest chain, checkpoint
    state or raw diagnostic crosses this envelope: links only, plus the
    bounded evidence words the projection itself admits.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    operation: PythonReportSummaryV2


class MessageAdmittedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    message_id: UUID
    disposition: Literal["clarification", "queued"] | None
    status: Literal["awaiting", "attached", "queued", "promoted", "failed"]
    run_id: UUID | None = None
    request_id: UUID | None = None


class MessageAssignedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    message_id: UUID
    disposition: Literal["clarification", "queued"]
    status: Literal["attached", "queued"]
    run_id: UUID | None = None
    request_id: UUID | None = None


class MessageStatusChangedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    message_id: UUID
    status: Literal["promoted", "failed"]
    run_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=100)


TASK_EVENT_SCHEMAS = {
    "message.admitted": MessageAdmittedEvent,
    "message.assigned": MessageAssignedEvent,
    "message.status_changed": MessageStatusChangedEvent,
    "task.decision_requested": TaskDecisionRequestedEvent,
    "task.decision_updated": TaskDecisionUpdatedEvent,
    "task.decision_resolved": TaskDecisionResolvedEvent,
    "task.plan_proposed": TaskPlanProposedEvent,
    "task.progress": TaskProgressEvent,
    "task.disposition": TaskDispositionEvent,
}

#: The schema-2 v6 envelopes the emission helper owns (spec D2). Kept beside
#: the classes - not inside the schema-1 door above - because the shared
#: contracts are strict frozen models their JSON cannot re-enter, so the
#: envelope is validated once, typed, at the emission door instead.
V6_EVENT_SCHEMAS = {
    "session.updated": SessionUpdatedEvent,
    "task.continuation_requested": TaskContinuationRequestedEvent,
    "task.continued": TaskContinuedEvent,
    "task.repair_exhausted": TaskRepairExhaustedEvent,
    "python.operation_outcome": PythonOperationOutcomeEvent,
}


class EventInput(BaseModel):
    """Input for appending an event."""

    type: str = Field(..., min_length=1, max_length=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None


class EventRead(BaseModel):
    """Event as returned to client."""

    id: str
    conversation_id: str
    run_id: str | None
    sequence: int
    type: str
    payload: dict[str, Any]
    created_at: str


class MessageSummary(BaseModel):
    """Summary of a chat message."""

    id: str
    role: str
    content: str
    run_id: str | None
    created_at: str


class InboxMessageSummary(BaseModel):
    """One durable message admission, as both events and snapshots report it."""

    message_id: UUID
    disposition: Literal["clarification", "queued"] | None
    status: Literal["awaiting", "attached", "queued", "promoted", "failed"]
    run_id: UUID | None = None
    request_id: UUID | None = None
    sequence: int
    error_code: str | None = None


class RunSummary(BaseModel):
    """Summary of a run. Only the public projection: no credential, no SDK setting."""

    id: str
    status: str
    attempt: int
    started_at: str | None
    ended_at: str | None
    error_code: str | None
    kind: str = "chat"
    graph_version: int = 1
    model: ModelSummary | None = None
    usage: UsageSummary | None = None
    error: ErrorSummary | None = None
    provider_attempts: list[AttemptSummary] = Field(default_factory=list)
    operations: list[OperationSummary] = Field(default_factory=list)
    operations_next_cursor: str | None = None
    connector_blocker: ConnectorBlockerSummary | None = None
    analysis: AnalysisResumeSummary | None = None


class SnapshotResponse(BaseModel):
    """Complete state snapshot for a conversation."""

    conversation_id: str
    project_id: str
    archived_at: str | None
    project_archived_at: str | None
    sequence: int  # Max committed sequence; -1 means empty
    events: list[EventRead]
    messages: list[MessageSummary]
    runs: list[RunSummary]
    # A reload shows the same plan and progress the events already showed.
    tasks: list[TaskSummary] = Field(default_factory=list)
    # The same bounded inbox states the admission events announced, so a
    # reload reconstructs queued messages and open clarifications without a
    # local pending-request map as the source of truth.
    inbox: list[InboxMessageSummary] = Field(default_factory=list)
    artifacts: list[ArtifactSummary] = Field(default_factory=list)
    artifacts_next_cursor: str | None = None
    # Planning v2 reload surfaces (spec D3): the conversation's current
    # session projected by the shared projection, and task summaries keyed
    # by task ID - a reload shows both, not only through run IDs. Both are
    # new nullable keys; every legacy key above stays byte-unchanged.
    session: SessionSummaryV1 | None = None
    task_summaries: dict[UUID, TaskSummaryV2] = Field(default_factory=dict)
    # 19D: the conversation's own OPEN v6 decision bindings, keyed by task
    # ID and scoped by the task rows this snapshot already authorized -
    # each is the persisted request row read through its validated allowlist
    # (never raw ``request_json``). Absent tasks claim nothing; the key
    # defaults empty, so legacy snapshot reads stay byte-identical (P5).
    task_decisions: dict[UUID, TaskDecisionBindingV2] = Field(default_factory=dict)


class StreamResponse(BaseModel):
    """Stream of events after a sequence cursor."""

    conversation_id: str
    after_sequence: int
    events: list[EventRead]
    # The same shared summaries the snapshot carries, so a reconnecting
    # reader binds task and session state by ID without replaying the
    # whole stream; both are new nullable keys over the legacy shape.
    session: SessionSummaryV1 | None = None
    task_summaries: dict[UUID, TaskSummaryV2] = Field(default_factory=dict)
