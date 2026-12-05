"""Explicit bootstrap importer: one audited import of an idle legacy conversation.

Task 18A (spec 18-D1/18-D2, P1/P2). The importer moves a legacy conversation's
retained messages, compatible COMPLETE transcripts and refs into the existing
``conversation_sessions`` surface (revision ``039_conversation_sessions`` shape
- no new columns, no new Alembic revision) and records provenance plus the
input frontier explicitly.

The boundary vocabulary below is READ from the maintained status words - never
inferred from liveness or timestamps:

* ``ACTIVE_RUN_STATUSES`` from ``runs/models.py`` is the maintained execution
  slot; any legacy run holding it disqualifies (``legacy_run_active``).
* ``TaskRecord.status == "waiting"`` is the maintained task projection of a
  durable wait (approval, configuration, input) on a terminal legacy run
  (``task_waiting``).
* ``TaskStepAttempt.status == "uncertain"`` is the maintained attempt word for
  work that was neither committed nor settled (``dispatch_uncertain``).
* ``TaskDecisionRecord.state == "open"`` is the maintained decision word
  (``decision_open``).
* an ``Outbox`` row for the conversation with ``processed_at IS NULL`` is the
  pending-write shape modelled on ``events/retention.py``
  ``_event_has_unpublished_outbox`` (``pending_write``).

Disqualification is a coded refusal with ZERO partial-import rows: the
predicate runs BEFORE anything is created. An opaque provider continuation is
never forwarded into session state; legacy durable rows are never rewritten.
Idempotence is provable, not incidental: a ledger-style provenance marker
(a ``session_stage_records`` audit row whose ``result_reference`` is a valid
maintained ``StageResult`` payload listing the exact imported identities)
plus the session-existence replay path means a second call lands ZERO new
rows. The caller owns the transaction and must commit, like the maintained
``admission``/``history`` doors.
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from ...chat.models import Conversation, Message
from ...providers.contracts import ChatMessage
from ...workspace.models import Project
from ..inbox.models import ConversationInboxEntry
from ..models import (
    ACTIVE_RUN_STATUSES,
    Outbox,
    Run,
    RunTranscriptRecord,
)
from ..tasks.models import TaskDecisionRecord, TaskRecord, TaskStepAttempt
from .history import append_session_entry
from .models import ConversationSession, SessionStageRecord
from .stages import StageResult

#: The ledger-style audit marker for one completed bootstrap import.
BOOTSTRAP_MARKER_STAGE_KEY = "bootstrap:legacy-import"

#: Coded refusal identities for a conversation that is not at an idle
#: legacy boundary (18-D2: any active/waiting/uncertain legacy run, open
#: decision, or unpublished outbox/pending write disqualifies).
BOOTSTRAP_REFUSAL_REASONS = {
    "conversation_scope": "conversation scope is absent, archived or foreign",
    "legacy_run_active": "a legacy run holds the execution slot",
    "task_waiting": "a durable task wait is still open",
    "dispatch_uncertain": "a step attempt settled as uncertain",
    "decision_open": "a durable decision is still open",
    "pending_write": "an unpublished outbox write is pending",
}


class BootstrapRefusal(RuntimeError):
    """The conversation was not at a provably idle legacy boundary.

    ``code`` names the maintained word or shape that disqualified the
    boundary; the import wrote nothing when this is raised.
    """

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def _idle_boundary_refusal(db: Session, conversation_id: UUID) -> str | None:
    """First disqualifying maintained state for the conversation, or None.

    Each clause keys on a maintained status word or shape - never on
    timestamps or inference - and each has its own code so callers can
    audit which boundary failed. The disqualifier runs BEFORE any import
    work, so a refusal leaves ZERO partial-import rows.
    """
    active_run = (
        db.query(Run.id)
        .filter(
            Run.conversation_id == conversation_id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    if active_run is not None:
        return "legacy_run_active"
    waiting_task = (
        db.query(TaskRecord.id)
        .filter(
            TaskRecord.conversation_id == conversation_id,
            TaskRecord.status == "waiting",
        )
        .first()
    )
    if waiting_task is not None:
        return "task_waiting"
    uncertain_attempt = (
        db.query(TaskStepAttempt.id)
        .join(Run, TaskStepAttempt.run_id == Run.id)
        .filter(
            TaskStepAttempt.status == "uncertain",
            Run.conversation_id == conversation_id,
        )
        .first()
    )
    if uncertain_attempt is not None:
        return "dispatch_uncertain"
    open_decision = (
        db.query(TaskDecisionRecord.id)
        .join(Run, TaskDecisionRecord.run_id == Run.id)
        .filter(
            TaskDecisionRecord.state == "open",
            Run.conversation_id == conversation_id,
        )
        .first()
    )
    if open_decision is not None:
        return "decision_open"
    pending_write = (
        db.query(Outbox.id)
        .filter(
            Outbox.conversation_id == conversation_id,
            Outbox.processed_at.is_(None),
        )
        .first()
    )
    if pending_write is not None:
        return "pending_write"
    return None


def _existing_session(db: Session, conversation_id: UUID) -> ConversationSession | None:
    """The conversation's non-archived session, discovered like admission does.

    A non-archived session means this conversation lineage already owns a
    durable session; returning it makes re-running the bootstrap land ZERO
    new rows instead of starting a second lineage.
    """
    identity = (
        db.query(ConversationSession.id)
        .filter(
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status != "archived",
        )
        .order_by(ConversationSession.epoch.desc())
        .first()
    )
    if identity is None:
        return None
    return db.get(ConversationSession, identity[0])


def _transcript_import_decisions(rows: tuple[RunTranscriptRecord, ...]) -> tuple[str | None, ...]:
    """Classify transcript rows of one run for import, row-aligned.

    ``None`` - the row stays private, never forwarded: either its payload
    does not decode as a maintained ChatMessage or it carries a provider-
    private opaque continuation (the incompatible continuation leg).
    ``"historical"`` - an assistant planning row whose declared calls are
    not all answered by a later tool row: an incomplete legacy call lands
    as HISTORY, never as an open call, and no result is fabricated.
    ``"transcript"`` - a compatible, complete transcript reference.
    """
    messages: list[ChatMessage | None] = []
    for row in rows:
        try:
            messages.append(ChatMessage.model_validate_json(row.message_json))
        except (TypeError, ValueError):
            messages.append(None)
    decisions: list[str | None] = []
    for index, message in enumerate(messages):
        if message is None or message.continuation is not None:
            decisions.append(None)
            continue
        if message.role == "assistant" and message.tool_calls:
            answered = {
                later.tool_call_id
                for later in messages[index + 1:]
                if later is not None and later.role == "tool" and later.tool_call_id
            }
            if any(call.provider_call_id not in answered for call in message.tool_calls):
                decisions.append("historical")
                continue
        decisions.append("transcript")
    return tuple(decisions)


def bootstrap_session(
    db: Session, *, conversation_id: UUID, principal_id: UUID
) -> ConversationSession:
    """Import one idle legacy conversation into the durable session surface.

    Parent-bound interface (Task 18): idempotent at a legacy-idle boundary.
    The disqualification predicate is evaluated FIRST: any active run
    (``ACTIVE_RUN_STATUSES``), waiting task projection, uncertain step
    attempt, open decision, or unpublished outbox write raises a coded
    :class:`BootstrapRefusal` and writes ZERO partial-import rows.

    On an idle boundary the import is ordered (retained messages by
    creation, then each legacy run's transcript rows by ordinal), once-only
    (the provenance marker and the session-existence replay path make a
    second call land ZERO new rows), and provenance- and frontier-recorded:
    every imported :class:`SessionEntry` carries its provenance word
    (``message``/``transcript``/``historical``) and reference, the session
    ``input_frontier`` advances to the conversation's admitted inbox
    sequence, and a ``session_stage_records`` audit row carries the exact
    import manifest digest.

    Compatible COMPLETE transcripts import as ``transcript`` references; an
    incomplete legacy tool call lands as ``historical`` history - never an
    open call and with ZERO fabricated tool results; an opaque provider
    continuation is not forwarded and legacy durable bytes stay untouched.
    The caller owns the transaction and must commit.
    """
    conversation = (
        db.query(Conversation).filter(Conversation.id == conversation_id).one_or_none()
    )
    project = (
        db.query(Project).filter(Project.id == conversation.project_id).one_or_none()
        if conversation is not None
        else None
    )
    if (
        conversation is None
        or conversation.user_id != principal_id
        or conversation.archived_at is not None
        or project is None
        or project.archived_at is not None
    ):
        raise BootstrapRefusal("conversation_scope", BOOTSTRAP_REFUSAL_REASONS["conversation_scope"])

    existing = _existing_session(db, conversation_id)
    if existing is not None:
        return existing

    refusal = _idle_boundary_refusal(db, conversation_id)
    if refusal is not None:
        raise BootstrapRefusal(refusal, BOOTSTRAP_REFUSAL_REASONS[refusal])

    epoch = (
        db.query(func.max(ConversationSession.epoch))
        .filter(ConversationSession.conversation_id == conversation_id)
        .scalar()
        or 0
    ) + 1
    frontier = (
        db.query(func.max(ConversationInboxEntry.sequence))
        .filter(ConversationInboxEntry.conversation_id == conversation_id)
        .scalar()
        or 0
    )
    session = ConversationSession(
        conversation_id=conversation_id,
        project_id=project.id,
        epoch=epoch,
        graph_version=6,
        state_version=1,
        status="idle",
        input_frontier=frontier,
    )
    db.add(session)
    db.flush()

    imported_stable_ids: list[str] = []
    held_private = 0

    message_rows = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at, Message.id)
        .all()
    )
    for message in message_rows:
        entry = append_session_entry(
            db,
            session_id=session.id,
            stable_id=f"import:message:{message.id}",
            provenance="message",
            reference_type="message",
            reference_id=message.id,
        )
        imported_stable_ids.append(entry.stable_id)

    legacy_runs = (
        db.query(Run)
        .filter(Run.conversation_id == conversation_id)
        .order_by(Run.created_at, Run.id)
        .all()
    )
    for run in legacy_runs:
        transcript_rows = (
            db.query(RunTranscriptRecord)
            .filter(RunTranscriptRecord.run_id == run.id)
            .order_by(RunTranscriptRecord.ordinal)
            .all()
        )
        for row, decision in zip(
            transcript_rows, _transcript_import_decisions(transcript_rows), strict=True
        ):
            if decision is None:
                held_private += 1
                continue
            entry = append_session_entry(
                db,
                session_id=session.id,
                stable_id=f"import:transcript:{row.id}",
                provenance=decision,
                reference_type="transcript",
                reference_id=row.id,
            )
            imported_stable_ids.append(entry.stable_id)

    manifest = {
        "bootstrap_version": 1,
        "conversation_id": str(conversation_id),
        "frontier": frontier,
        "imported_stable_ids": imported_stable_ids,
        "held_private": held_private,
    }
    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    db.add(
        SessionStageRecord(
            session_id=session.id,
            stage_key=BOOTSTRAP_MARKER_STAGE_KEY,
            digest=digest,
            result_reference=StageResult(
                payload={"manifest": manifest},
                references={"import_digest": digest},
            ).model_dump_json(),
        )
    )
    db.flush()
    return session
