"""V6 session admission shares one fenced writer and preserves inbox boundaries."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.chat.models import Message
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import ConversationSession
from tests.conftest import TestSessionLocal
from tests.test_task_state import _identity


def _v6_identity(db):
    user, project, conversation, run, claim = _identity(db)
    run.graph_version = 6
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        status="active",
        owner_run_id=None,
        owner_fence=None,
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    db.commit()
    return user, project, conversation, run, claim, session


def test_two_chat_modes_share_one_owner():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        release_session_owner,
    )

    with TestSessionLocal() as db:
        _, _, _, run, claim, session = _v6_identity(db)
        owner = acquire_session_owner(db, claim=claim)
        db.commit()
        assert owner.session_id == session.id
        assert owner.run_id == run.id
        assert session.owner_run_id == run.id
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()
        assert session.owner_run_id is None
        assert session.status == "idle"

        stale_claim = Claim(
            run_id=run.id,
            fence=claim.fence + 1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="second-mode",
        )
        with pytest.raises(SessionAdmissionError):
            acquire_session_owner(db, claim=stale_claim)
        db.rollback()


def test_busy_followup_stays_fifo():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        admit_session_input,
    )

    with TestSessionLocal() as db:
        user, _, conversation, run, claim, session = _v6_identity(db)
        acquire_session_owner(db, claim=claim)
        db.commit()
        message = Message(
            conversation_id=conversation.id,
            run_id=None,
            role="user",
            content="follow-up",
        )
        db.add(message)
        db.flush()
        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=2,
            )
        db.rollback()
        db.refresh(session)
        assert session.input_frontier == 0
        assert run.status == "running"


def test_typed_yes_cannot_consume_confirmation():
    from src.openship.runs.inbox.assignment import assign_next_message
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.tasks.models import TaskDecisionRecord

    with TestSessionLocal() as db:
        user, _, conversation, run, _, _ = _v6_identity(db)
        decision = TaskDecisionRecord(
            task_id=uuid.uuid4(),
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            request_json="{}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state="open",
        )
        # Decision rows require a real task; a plan confirmation is represented
        # by the existing task decision machinery rather than generic text.
        db.add(decision)
        db.flush()
        message = Message(
            conversation_id=conversation.id, run_id=None, role="user", content="yes"
        )
        db.add(message)
        db.flush()
        entry = ConversationInboxEntry(
            conversation_id=conversation.id,
            message_id=message.id,
            client_request_id=str(uuid.uuid4()),
            request_digest="b" * 64,
            sequence=1,
            disposition=None,
            status="awaiting",
            request_json="{}",
        )
        db.add(entry)
        db.commit()
        assigned = assign_next_message(
            db, conversation_id=conversation.id, user_id=user.id, now=datetime.now(UTC)
        )
        assert assigned is not None
        assert assigned.disposition == "queued"
        assert assigned.run_id is None
        assert db.get(TaskDecisionRecord, decision.id).state == "open"
        db.rollback()


def test_manual_outcome_is_imported_once_under_owner():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        import_manual_outcome,
    )

    with TestSessionLocal() as db:
        _, _, conversation, run, claim, session = _v6_identity(db)
        outcome = Message(
            conversation_id=conversation.id,
            run_id=run.id,
            role="tool",
            content='{"result":"ok"}',
        )
        db.add(outcome)
        db.commit()
        with pytest.raises(SessionAdmissionError):
            import_manual_outcome(
                db,
                session_id=session.id,
                claim=claim,
                outcome_id=uuid.uuid4(),
            )
        db.rollback()
        owner = acquire_session_owner(db, claim=claim)
        first = import_manual_outcome(
            db,
            session_id=session.id,
            claim=claim,
            outcome_id=outcome.id,
        )
        replay = import_manual_outcome(
            db,
            session_id=session.id,
            claim=claim,
            outcome_id=outcome.id,
        )
        assert first.id == replay.id
        assert first.session_id == owner.session_id
        db.commit()
