"""Owner-scoped conversation lifecycle reads and commands."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from ..runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
    SessionEntry,
    SessionStageRecord,
)
from ..workspace.lifecycle import assert_active_project
from ..workspace.models import Project
from .models import Conversation


class ConversationLifecycleError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def get_owned_conversation_scope(
    db: Session,
    *,
    owner_id: uuid.UUID,
    conversation_id: uuid.UUID,
    for_update: bool = False,
) -> tuple[Conversation, Project]:
    """Load an owned conversation and project, locking them in that order."""
    conversation_query = db.query(Conversation).filter(
        Conversation.id == conversation_id,
        Conversation.user_id == owner_id,
    )
    if for_update:
        conversation_query = conversation_query.with_for_update().populate_existing()
    conversation = conversation_query.first()
    if conversation is None:
        raise ConversationLifecycleError("conversation_not_found")

    project_query = db.query(Project).filter(
        Project.id == conversation.project_id,
        Project.owner_user_id == owner_id,
    )
    if for_update:
        project_query = project_query.with_for_update().populate_existing()
    project = project_query.first()
    if project is None:
        raise ConversationLifecycleError("conversation_not_found")
    return conversation, project


def list_owned_conversations(
    db: Session,
    *,
    owner_id: uuid.UUID,
    state: Literal["active", "archived"] = "active",
) -> list[tuple[Conversation, Project]]:
    query = (
        db.query(Conversation, Project)
        .join(
            Project,
            and_(
                Project.id == Conversation.project_id,
                Project.owner_user_id == owner_id,
            ),
        )
        .filter(Conversation.user_id == owner_id)
    )
    if state == "active":
        query = query.filter(
            Conversation.archived_at.is_(None),
            Project.archived_at.is_(None),
        )
    else:
        query = query.filter(
            or_(
                Conversation.archived_at.is_not(None),
                Project.archived_at.is_not(None),
            )
        )
    return query.order_by(Conversation.updated_at.desc(), Conversation.id.desc()).all()


def archive_conversation(
    db: Session,
    *,
    owner_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> tuple[Conversation, Project]:
    conversation, project = get_owned_conversation_scope(
        db,
        owner_id=owner_id,
        conversation_id=conversation_id,
        for_update=True,
    )
    assert_active_project(project)
    if conversation.archived_at is None:
        conversation.archived_at = datetime.now(UTC)
        db.flush()
        db.refresh(conversation, attribute_names=["archived_at"])
    _suspend_sessions(db, conversation.id)
    return conversation, project


def _suspend_sessions(db: Session, conversation_id) -> None:
    """Archiving SUSPENDS the conversation's durable sessions: only the
    maintained status word flips to ``archived`` - the head trio,
    ``state_version`` and every other durable byte stays untouched.
    """
    sessions = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status != "archived",
        )
        .all()
    )
    for session in sessions:
        session.status = "archived"
    if sessions:
        db.flush()


def _resume_sessions(db: Session, conversation_id) -> None:
    """Restoring RESUMES suspended sessions: the ``archived`` word returns to
    ``idle`` with identity untouched - a session that never went through the
    archive door keeps whatever status it already had.
    """
    sessions = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status == "archived",
        )
        .all()
    )
    for session in sessions:
        session.status = "idle"
    if sessions:
        db.flush()


def restore_conversation(
    db: Session,
    *,
    owner_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> tuple[Conversation, Project]:
    conversation, project = get_owned_conversation_scope(
        db,
        owner_id=owner_id,
        conversation_id=conversation_id,
        for_update=True,
    )
    assert_active_project(project)
    if conversation.archived_at is not None:
        conversation.archived_at = None
        db.flush()
    _resume_sessions(db, conversation.id)
    return conversation, project


def delete_conversation(
    db: Session,
    *,
    owner_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> tuple[Conversation, Project]:
    """Explicit DELETE policy: remove the conversation's durable session.

    The session lineage (checkpoint receipts, entries, stage records, then
    the session rows themselves) is removed coherently - never an orphan
    receipt behind a deleted session - while the conversation scope and its
    other history stay, mirroring the archive door. Statement-order deletes
    are used because the session FK cascade is not portable (RESTRICT on
    PostgreSQL, no cascade at all on SQLite).
    """
    conversation, project = get_owned_conversation_scope(
        db,
        owner_id=owner_id,
        conversation_id=conversation_id,
        for_update=True,
    )
    assert_active_project(project)
    session_ids = [
        session.id
        for session in db.query(ConversationSession)
        .filter(ConversationSession.conversation_id == conversation.id)
        .all()
    ]
    if session_ids:
        for model in (SessionCheckpointReceipt, SessionEntry, SessionStageRecord):
            db.query(model).filter(
                model.session_id.in_(session_ids)
            ).delete(synchronize_session=False)
        db.query(ConversationSession).filter(
            ConversationSession.conversation_id == conversation.id
        ).delete(synchronize_session=False)
    db.flush()
    return conversation, project
