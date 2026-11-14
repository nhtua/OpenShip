"""Transactional admission and fenced ownership for conversation sessions."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...chat.models import Conversation, Message
from ...messaging.models import MessageTransportState
from ...messaging.outbox import enqueue_run
from ...workspace.lifecycle import ArchiveStateError, assert_active_conversation
from ...workspace.models import Project
from ..inbox.models import ConversationInboxEntry
from ..models import ACTIVE_RUN_STATUSES, Run, RunJob
from ..queue import Claim
from .models import ConversationSession, SessionEntry
from .ownership import SessionOwner


class SessionAdmissionError(RuntimeError):
    """Admission or ownership changed before its transaction could commit."""


def _locked_scope(
    db: Session, *, user_id: UUID, conversation_id: UUID
) -> tuple[Conversation, Project]:
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    project = (
        db.query(Project)
        .filter(Project.id == conversation.project_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        assert_active_conversation(conversation, project)
    except ArchiveStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return conversation, project


def _session_for_update(
    db: Session, *, conversation_id: UUID
) -> ConversationSession | None:
    # Discover the ID without a row lock. Mutation follows conversation/project
    # locks and revalidates the row under FOR UPDATE.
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
    return (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == identity[0],
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status != "archived",
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )


def _claim_rows(
    db: Session, *, claim: Claim, require_owner: bool
) -> tuple[ConversationSession, Run, RunJob]:
    identity = (
        db.query(Run.conversation_id, Run.project_id, Run.session_id)
        .filter(Run.id == claim.run_id)
        .one_or_none()
    )
    if identity is None or identity.session_id is None:
        raise SessionAdmissionError("claim is not bound to a conversation session")
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == identity.conversation_id,
            Conversation.project_id == identity.project_id,
            Conversation.archived_at.is_(None),
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
        raise SessionAdmissionError("conversation is archived or unavailable")
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id, Project.archived_at.is_(None))
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise SessionAdmissionError("project is archived or unavailable")
    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == identity.session_id,
            ConversationSession.conversation_id == conversation.id,
            ConversationSession.project_id == project.id,
            ConversationSession.graph_version == 6,
            ConversationSession.status == "active",
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if session is None:
        raise SessionAdmissionError("session is unavailable")
    run = (
        db.query(Run)
        .filter(
            Run.id == claim.run_id,
            Run.session_id == session.id,
            Run.conversation_id == conversation.id,
            Run.project_id == project.id,
            Run.graph_version == 6,
            Run.status == "running",
            Run.fence == claim.fence,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if run is None:
        raise SessionAdmissionError("claim is stale or run is not executable")
    lease_clock = (
        func.clock_timestamp()
        if db.get_bind().dialect.name == "postgresql"
        else datetime.now(UTC)
    )
    job = (
        db.query(RunJob)
        .filter(
            RunJob.run_id == run.id,
            RunJob.fence == claim.fence,
            RunJob.owner_id == claim.worker_id,
            RunJob.lease_until > lease_clock,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if job is None:
        raise SessionAdmissionError("claim lease is expired or ownership changed")
    if require_owner and (
        session.owner_run_id != run.id or session.owner_fence != claim.fence
    ):
        raise SessionAdmissionError("claim no longer owns the session")
    return session, run, job


def admit_session_input(
    db: Session,
    *,
    user_id: UUID,
    conversation_id: UUID,
    message_id: UUID,
    through_sequence: int,
) -> Run:
    """Create a queued v6 run and bind its input frontier in the caller transaction."""
    if through_sequence < 1:
        raise SessionAdmissionError("input frontier must be positive")
    conversation, project = _locked_scope(
        db, user_id=user_id, conversation_id=conversation_id
    )
    message = (
        db.query(Message)
        .filter(
            Message.id == message_id,
            Message.conversation_id == conversation.id,
        )
        .with_for_update()
        .one_or_none()
    )
    if message is None or message.role != "user":
        raise SessionAdmissionError("input message is outside the conversation")
    session = _session_for_update(db, conversation_id=conversation.id)
    existing_entry = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session.id,
            SessionEntry.stable_id == f"input:{message_id}",
        )
        .first()
        if session is not None
        else None
    )
    if session is not None and existing_entry is not None and message.run_id is not None:
        existing_run = db.get(Run, message.run_id)
        if existing_run is not None and existing_run.session_id == session.id:
            return existing_run
    if message.run_id is not None:
        raise SessionAdmissionError("input message is already bound to a run")

    active_legacy = (
        db.query(Run.id)
        .filter(
            Run.conversation_id == conversation.id,
            Run.graph_version != 6,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    if active_legacy is not None:
        raise SessionAdmissionError("legacy execution boundary is active")
    if session is None:
        active_v6 = (
            db.query(Run.id)
            .filter(
                Run.conversation_id == conversation.id,
                Run.graph_version == 6,
                Run.status.in_(ACTIVE_RUN_STATUSES),
            )
            .first()
        )
        if active_v6 is not None:
            raise SessionAdmissionError("an active v6 run has no eligible session")
        epoch = (
            db.query(func.max(ConversationSession.epoch))
            .filter(ConversationSession.conversation_id == conversation.id)
            .scalar()
            or 0
        ) + 1
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=epoch,
            graph_version=6,
            state_version=1,
            status="active",
            input_frontier=0,
        )
        db.add(session)
        db.flush()
    if session.project_id != project.id or session.status not in {"active", "idle"}:
        raise SessionAdmissionError("session scope is foreign or archived")
    active_session_run = (
        db.query(Run.id)
        .filter(
            Run.session_id == session.id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    if active_session_run is not None:
        raise SessionAdmissionError("session already has an admitted execution")
    if session.owner_run_id is not None:
        owner_run = db.get(Run, session.owner_run_id)
        if owner_run is not None and owner_run.status in ACTIVE_RUN_STATUSES:
            raise SessionAdmissionError("session writer is busy; input remains queued")
    if through_sequence <= session.input_frontier:
        raise SessionAdmissionError("input frontier is stale")

    inbox_entry = (
        db.query(ConversationInboxEntry)
        .filter(
            ConversationInboxEntry.conversation_id == conversation.id,
            ConversationInboxEntry.message_id == message.id,
        )
        .with_for_update()
        .one_or_none()
    )
    if inbox_entry is not None:
        older = (
            db.query(ConversationInboxEntry.id)
            .filter(
                ConversationInboxEntry.conversation_id == conversation.id,
                ConversationInboxEntry.sequence < inbox_entry.sequence,
                ConversationInboxEntry.status.in_(("awaiting", "queued")),
            )
            .first()
        )
        if older is not None:
            raise SessionAdmissionError("an earlier inbox input is still pending")
        if inbox_entry.sequence != through_sequence:
            raise SessionAdmissionError("input frontier does not match inbox sequence")

    run = Run(
        id=uuid.uuid4(),
        conversation_id=conversation.id,
        project_id=project.id,
        session_id=session.id,
        graph_thread_id=str(session.id),
        client_request_id=inbox_entry.client_request_id if inbox_entry else None,
        status="queued",
        attempt=0,
        fence=0,
        kind="chat",
        graph_version=6,
        model_selection="{}",
        model_configuration="{}",
        execution_configuration="{}",
    )
    db.add(run)
    db.flush()
    message.run_id = run.id
    session.input_frontier = through_sequence
    session.status = "active"
    session.updated_at = datetime.now(UTC)
    entry = SessionEntry(
        session_id=session.id,
        stable_id=f"input:{message.id}",
        sequence=through_sequence,
        provenance="message",
        reference_type="message",
        reference_id=str(message.id),
    )
    db.add(entry)
    if inbox_entry is not None:
        inbox_entry.run_id = run.id
        inbox_entry.disposition = "queued"
        inbox_entry.status = "promoted"
    job = RunJob(run_id=run.id, fence=0)
    db.add(job)
    db.flush()
    transport = db.query(MessageTransportState).filter_by(id=1).one()
    enqueue_run(db, run.id, job.dispatch_generation, epoch=transport.transport_epoch)
    return run


def acquire_session_owner(db: Session, *, claim: Claim) -> SessionOwner:
    """Transfer the session writer to this live, current-fence queue claim."""
    session, run, _ = _claim_rows(db, claim=claim, require_owner=False)
    if session.owner_run_id is not None:
        if session.owner_run_id == run.id and session.owner_fence == claim.fence:
            return SessionOwner(session.id, session.epoch, run.id, claim.fence)
        previous = (
            db.get(Run, session.owner_run_id)
            if session.owner_run_id != run.id
            else None
        )
        if previous is not None and previous.status in ACTIVE_RUN_STATUSES:
            raise SessionAdmissionError("session already has a live execution owner")
    session.owner_run_id = run.id
    session.owner_fence = claim.fence
    session.status = "active"
    session.updated_at = datetime.now(UTC)
    db.flush()
    return SessionOwner(session.id, session.epoch, run.id, claim.fence)


def release_session_owner(
    db: Session, *, owner: SessionOwner, disposition: str
) -> None:
    """Release a live owner and persist the session's durable disposition."""
    if disposition not in {"active", "idle", "waiting", "blocked", "archived"}:
        raise ValueError("unsupported session disposition")
    claim = SimpleNamespace(
        run_id=owner.run_id, fence=owner.fence, worker_id=None
    )
    # Read the persisted worker identity before validating the complete claim.
    job_owner = (
        db.query(RunJob.owner_id)
        .filter(RunJob.run_id == owner.run_id, RunJob.fence == owner.fence)
        .scalar()
    )
    claim.worker_id = job_owner
    session, _, _ = _claim_rows(db, claim=claim, require_owner=True)
    if session.id != owner.session_id or session.epoch != owner.epoch:
        raise SessionAdmissionError("session owner token is stale")
    session.owner_run_id = None
    session.owner_fence = None
    session.status = disposition
    session.updated_at = datetime.now(UTC)
    db.flush()


def import_manual_outcome(
    db: Session, *, session_id: UUID, claim: Claim, outcome_id: UUID
) -> SessionEntry:
    """Import one committed tool message into the owned session by stable identity."""
    session, run, _ = _claim_rows(db, claim=claim, require_owner=True)
    if session.id != session_id:
        raise SessionAdmissionError("manual outcome belongs to another session")
    message = (
        db.query(Message)
        .filter(
            Message.id == outcome_id,
            Message.conversation_id == session.conversation_id,
            Message.run_id == run.id,
            Message.role == "tool",
        )
        .one_or_none()
    )
    if message is None:
        raise SessionAdmissionError("manual outcome is not committed under this run")
    stable_id = f"manual-outcome:{outcome_id}"
    existing = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session.id,
            SessionEntry.stable_id == stable_id,
        )
        .one_or_none()
    )
    if existing is not None:
        return existing
    last = (
        db.query(func.max(SessionEntry.sequence))
        .filter(SessionEntry.session_id == session.id)
        .scalar()
    )
    entry = SessionEntry(
        session_id=session.id,
        stable_id=stable_id,
        sequence=(last if last is not None else session.input_frontier) + 1,
        provenance="operation",
        reference_type="message",
        reference_id=str(message.id),
    )
    db.add(entry)
    db.flush()
    return entry
