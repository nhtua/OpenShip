"""Inbox assignment preserves FIFO while a conversation has an active run."""

from datetime import UTC, datetime
from uuid import uuid4

from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.assignment import assign_next_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.inbox.models import ConversationInboxEntry
from tests.conftest import TestSessionLocal
from tests.test_task_state import _identity


def test_busy_run_assigns_oldest_message_to_the_queue():
    with TestSessionLocal() as db:
        user, _, conversation, _, _ = _identity(db)
        db.commit()
        admitted = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="next", client_request_id=str(uuid4())
            ),
        )
        entry = (
            db.query(ConversationInboxEntry)
            .filter_by(message_id=admitted.message_id)
            .one()
        )
        entry.status, entry.disposition = "awaiting", None
        db.flush()
        assigned = assign_next_message(
            db,
            conversation_id=conversation.id,
            user_id=user.id,
            now=datetime.now(UTC),
        )
        assert assigned is not None
        assert assigned.message_id == admitted.message_id
        assert assigned.status == assigned.disposition == "queued"
