"""Replay-safe session entries: replay is a no-op, conflict is an integrity error.

The maintained append door used to refuse any repeat of a stable ID. The v6
path replays committed entries - a resumed worker re-appends what it already
landed - so an identical replay must be a no-op while a DIFFERENT record
under an existing ID poisons the session and refuses.
"""

from __future__ import annotations

import uuid

import pytest

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.runs.sessions.history import append_session_entry
from src.openship.runs.sessions.models import ConversationSession, SessionEntry
from src.openship.runs.sessions.state import ConversationIntegrityError
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal


def _session(db):
    """One durable session the append door can lock, through real rows."""

    user = User(
        username=f"replay_{uuid.uuid4().hex[:12]}",
        email=f"replay_{uuid.uuid4().hex}@example.test",
        password_hash="test-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Replay project")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="Replay")
    db.add(conversation)
    db.flush()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=2,
    )
    db.add(session)
    db.flush()
    return session.id, conversation.id


def test_replayed_entry_is_noop_conflict_is_integrity_error():
    with TestSessionLocal() as db:
        session_id, conversation_id = _session(db)
        message = Message(conversation_id=conversation_id, role="user", content="one turn")
        db.add(message)
        db.flush()
        landed = append_session_entry(
            db,
            session_id=session_id,
            stable_id=f"message:{message.id}",
            provenance="message",
            reference_type="message",
            reference_id=message.id,
        )
        db.commit()
        assert landed.sequence == 0

        # The replay: the same stable ID naming the same record is a no-op.
        replayed = append_session_entry(
            db,
            session_id=session_id,
            stable_id=f"message:{message.id}",
            provenance="message",
            reference_type="message",
            reference_id=message.id,
            entry_id=landed.id,
        )
        assert replayed.sequence == 0
        assert (
            db.query(SessionEntry.id)
            .filter(SessionEntry.session_id == session_id)
            .count()
            == 1
        ), "the replay added no second entry"
        db.commit()

        # The conflict: an existing stable ID naming a different record.
        with pytest.raises(ConversationIntegrityError):
            append_session_entry(
                db,
                session_id=session_id,
                stable_id=f"message:{message.id}",
                provenance="message",
                reference_type="message",
                reference_id=uuid.uuid4(),
            )
        db.rollback()
        assert (
            db.query(SessionEntry.id)
            .filter(SessionEntry.session_id == session_id)
            .count()
            == 1
        ), "the refused conflict left the committed entry intact"
