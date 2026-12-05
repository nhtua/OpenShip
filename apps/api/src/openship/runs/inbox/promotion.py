"""Promote durable messages without bypassing the conversation execution slot."""

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session

from ...chat.models import Conversation
from ...config import settings
from ...events.service import append_event
from ...workspace.models import Project
from ..models import ACTIVE_RUN_STATUSES, Run
from ..service import _lock_active_conversation_scope
from ..sessions.admission import RESTORE_BLOCKED_REASON, SessionAdmissionError
from ..sessions.eligibility import RUNTIME_GENERATION, native_conversation_predicate
from .assignment import assign_next_message
from .models import ConversationInboxEntry

#: Transient admission refusals: the writer is still busy, the rollout gate is
#: off, or the restore audit blocked the session. None of them is a permanent
#: verdict on the input, so the entry stays ``queued`` and a later reconcile
#: scan retries it instead of burning it to ``failed``.
_TRANSIENT_ADMISSION_REASONS = frozenset(
    {
        "planning v2 execution is disabled",
        RESTORE_BLOCKED_REASON,
        "session writer is busy; input remains queued",
    }
)


def promote_next_message(db: Session, *, conversation_id: uuid.UUID) -> Run | None:
    """Promote the oldest queued entry inside the caller's transaction."""
    if db.get_bind().dialect.name == "sqlite":
        db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(next_event_sequence=Conversation.next_event_sequence)
        )
    conv = (
        db.query(Conversation)
        .filter_by(id=conversation_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conv is None:
        return None
    if conv.agent_runtime != RUNTIME_GENERATION:
        # An older conversation stays outside this runtime: the scan neither
        # assigns nor promotes its entries, so no row and no lease moves.
        return None
    try:
        _lock_active_conversation_scope(
            db, user_id=conv.user_id, conversation_id=conversation_id
        )
    except HTTPException as exc:
        if exc.status_code in (404, 409):
            return None
        raise
    if (
        db.query(Run.id)
        .filter(
            Run.conversation_id == conversation_id, Run.status.in_(ACTIVE_RUN_STATUSES)
        )
        .first()
    ):
        return None
    entry = (
        db.query(ConversationInboxEntry)
        .filter_by(
            conversation_id=conversation_id, disposition="queued", status="queued"
        )
        .order_by(ConversationInboxEntry.sequence)
        .with_for_update()
        .first()
    )
    if entry is None:
        return None
    try:
        with db.begin_nested():
            if settings.planning_v2_enabled:
                from ..sessions.admission import admit_session_input

                run = admit_session_input(
                    db,
                    user_id=conv.user_id,
                    conversation_id=conv.id,
                    message_id=entry.message_id,
                    through_sequence=entry.sequence,
                )
            else:
                raise SessionAdmissionError("planning v2 execution is disabled")
            entry.run_id = run.id
            entry.status = "promoted"
            db.flush()
            append_event(
                db,
                conv.id,
                run.id,
                "message.status_changed",
                {
                    "schema_version": 1,
                    "message_id": str(entry.message_id),
                    "status": "promoted",
                    "run_id": str(run.id),
                    "reason": None,
                },
            )
        return run
    except (HTTPException, SessionAdmissionError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code >= 500:
            raise
        reason = exc.args[0] if exc.args else ""
        if isinstance(exc, SessionAdmissionError) and reason in _TRANSIENT_ADMISSION_REASONS:
            # A transient refusal (writer busy, rollout gate off, restore
            # blocked) is not a verdict on the input: the nested rollback
            # already left the entry queued, so retry it later instead of
            # burning it to failed.
            db.flush()
            return None
        details = (
            exc.detail
            if isinstance(exc, HTTPException) and isinstance(exc.detail, dict)
            else {}
        )
        code = (
            "session_admission_failed"
            if isinstance(exc, SessionAdmissionError)
            else details.get("error", {}).get("code", "admission_failed")
        )
        entry.status = "failed"
        entry.failure_code = code
        db.flush()
        append_event(
            db,
            conv.id,
            None,
            "message.status_changed",
            {
                "schema_version": 1,
                "message_id": str(entry.message_id),
                "status": "failed",
                "run_id": None,
                "reason": code,
            },
        )
        return None


def reconcile_queued_messages(db: Session, *, batch_size: int = 100) -> int:
    """Rescue awaiting and queued entries for conversations with no active run.

    Assigns the oldest awaiting entry first (to an open clarification or as a
    queued turn), then promotes the oldest queued entry. Idempotent across
    retries and workers.
    """
    active_run = (
        db.query(Run.id)
        .filter(
            Run.conversation_id == ConversationInboxEntry.conversation_id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .exists()
    )
    # Conversations holding awaiting or queued entries with no active run.
    conversation_ids = [
        row[0]
        for row in db.query(ConversationInboxEntry.conversation_id)
        .join(Conversation, Conversation.id == ConversationInboxEntry.conversation_id)
        .join(Project, Project.id == Conversation.project_id)
        .filter(
            ConversationInboxEntry.status.in_(("awaiting", "queued")),
            ConversationInboxEntry.disposition.in_(
                (None, "clarification", "queued")
            ),
            Conversation.archived_at.is_(None),
            Project.archived_at.is_(None),
            # Old conversations never enter a scan: nothing here assigns,
            # promotes or rewrites their entries.
            native_conversation_predicate(),
            ~active_run,
        )
        .distinct()
        .limit(batch_size)
        .all()
    ]
    count = 0
    for conversation_id in conversation_ids:
        conversation = db.get(Conversation, conversation_id)
        if conversation is None:
            continue
        assign_next_message(
            db,
            conversation_id=conversation_id,
            user_id=conversation.user_id,
            now=datetime.now(UTC),
        )
        if promote_next_message(db, conversation_id=conversation_id) is not None:
            count += 1
    return count
