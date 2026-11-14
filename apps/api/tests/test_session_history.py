import uuid

import pytest

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.database.session import SessionLocal
from src.openship.providers.contracts import ChatMessage, ToolCall
from src.openship.runs.models import Run, RunTranscriptRecord
from src.openship.runs.sessions.history import append_session_entry, read_session_delta
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.sessions.state import ConversationIntegrityError
from src.openship.workspace.models import Project


def _session(db):
    user = User(
        username=f"history_{uuid.uuid4().hex[:12]}",
        email=f"history_{uuid.uuid4().hex}@example.test",
        password_hash="test-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="History project")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="History")
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
        kind="chat",
        graph_version=6,
        fence=1,
    )
    db.add(run)
    db.flush()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
    )
    db.add(session)
    db.flush()
    return session, conversation, run


def test_frontier_excludes_later_queued_message():
    db = SessionLocal()
    try:
        session, conversation, _ = _session(db)
        rows = []
        for content in ("accepted", "later queued"):
            message = Message(conversation_id=conversation.id, role="user", content=content)
            db.add(message)
            db.flush()
            rows.append(append_session_entry(
                db,
                session_id=session.id,
                stable_id=f"message:{message.id}",
                provenance="message",
                reference_type="message",
                reference_id=message.id,
            ))
        db.commit()
        delta = read_session_delta(
            db, session_id=session.id, after_sequence=-1, through_sequence=rows[0].sequence
        )
        assert [entry.message.content for entry in delta] == ["accepted"]
    finally:
        db.close()


def test_history_has_no_legacy_window():
    db = SessionLocal()
    try:
        session, conversation, _ = _session(db)
        for index in range(225):
            message = Message(conversation_id=conversation.id, role="user", content=str(index))
            db.add(message)
            db.flush()
            append_session_entry(
                db,
                session_id=session.id,
                stable_id=f"message:{message.id}",
                provenance="message",
                reference_type="message",
                reference_id=message.id,
            )
        db.commit()
        entries = read_session_delta(
            db, session_id=session.id, after_sequence=-1, through_sequence=224
        )
        assert len(entries) == 225
        assert entries[-1].message.content == "224"
    finally:
        db.close()


def test_missing_reference_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        append_session_entry(
            db,
            session_id=session.id,
            stable_id="missing",
            provenance="message",
            reference_type="message",
            reference_id=uuid.uuid4(),
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="missing message"):
            read_session_delta(
                db, session_id=session.id, after_sequence=-1, through_sequence=0
            )
    finally:
        db.close()


def test_public_reply_dedupes_and_manual_tool_result_is_imported():
    db = SessionLocal()
    try:
        session, conversation, run = _session(db)
        public = Message(
            conversation_id=conversation.id, run_id=run.id, role="assistant", content="Done."
        )
        db.add(public)
        transcript_reply = RunTranscriptRecord(
            run_id=run.id, ordinal=0, model_turn_ordinal=0,
            message_json=ChatMessage(role="assistant", content="Done.").model_dump_json(),
            logical_call_ids_json="[]",
        )
        private_plan = RunTranscriptRecord(
            run_id=run.id, ordinal=1, model_turn_ordinal=1,
            message_json=ChatMessage(
                role="assistant", content="planning",
                tool_calls=(ToolCall(provider_call_id="p1", name="lookup", arguments={}),),
            ).model_dump_json(),
            logical_call_ids_json='["model:1:call:0"]',
        )
        tool_result = RunTranscriptRecord(
            run_id=run.id, ordinal=2, model_turn_ordinal=1,
            message_json=ChatMessage(
                role="tool", name="lookup", tool_call_id="p1",
                content='{"operation_id":"00000000-0000-0000-0000-000000000123","result":"ok"}',
            ).model_dump_json(),
            logical_call_ids_json="[]",
            logical_call_id="model:1:call:0",
        )
        db.add_all((transcript_reply, private_plan, tool_result))
        db.flush()
        for stable_id, ref_type, ref_id in (
            ("public", "message", public.id),
            ("reply-transcript", "transcript", transcript_reply.id),
            ("plan", "transcript", private_plan.id),
            ("tool", "transcript", tool_result.id),
        ):
            append_session_entry(
                db, session_id=session.id, stable_id=stable_id, provenance=ref_type,
                reference_type=ref_type, reference_id=ref_id,
            )
        db.commit()
        delta = read_session_delta(
            db, session_id=session.id, after_sequence=-1, through_sequence=3
        )
        assert [entry.message.content for entry in delta] == [
            "Done.",
            '{"operation_id":"00000000-0000-0000-0000-000000000123","result":"ok"}',
        ]
        assert delta[1].provenance.operation_id == uuid.UUID(
            "00000000-0000-0000-0000-000000000123"
        )
    finally:
        db.close()
