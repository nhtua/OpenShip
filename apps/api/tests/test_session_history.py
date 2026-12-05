import hashlib
import json
import uuid

import pytest

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.database.session import SessionLocal
from src.openship.execution.models import ToolOperation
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


def _operation(db, session, conversation, run, operation_id=None, result_json=None):
    operation = ToolOperation(
        id=operation_id or uuid.uuid4(),
        run_id=run.id,
        project_id=conversation.project_id,
        conversation_id=conversation.id,
        principal_id=conversation.user_id,
        logical_call_id=f"call:{uuid.uuid4()}",
        capability_id="lookup",
        capability_version="1",
        manifest_digest="a" * 64,
        arguments_json="{}",
        arguments_digest="a" * 64,
        request_digest="a" * 64,
        configuration_revision="a" * 64,
        execution_bundle_digest="a" * 64,
        result_json=result_json,
        result_digest=(
            hashlib.sha256(result_json.encode("utf-8")).hexdigest()
            if result_json is not None
            else None
        ),
    )
    db.add(operation)
    db.flush()
    return operation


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


def test_foreign_message_reference_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        foreign_session, foreign_conversation, _ = _session(db)
        assert foreign_session.id != session.id
        message = Message(
            conversation_id=foreign_conversation.id, role="user", content="private"
        )
        db.add(message)
        db.flush()
        append_session_entry(
            db, session_id=session.id, stable_id="foreign-message",
            provenance="message", reference_type="message", reference_id=message.id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="another conversation"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


def test_foreign_transcript_reference_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        _, foreign_conversation, foreign_run = _session(db)
        transcript = RunTranscriptRecord(
            run_id=foreign_run.id, ordinal=0, model_turn_ordinal=0,
            message_json=ChatMessage(role="assistant", content="private").model_dump_json(),
            logical_call_ids_json="[]",
        )
        db.add(transcript)
        db.flush()
        append_session_entry(
            db, session_id=session.id, stable_id="foreign-transcript",
            provenance="transcript", reference_type="transcript", reference_id=transcript.id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="another conversation"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
        assert foreign_conversation.id != session.conversation_id
    finally:
        db.close()


@pytest.mark.parametrize("reference_id", ["not-a-uuid", str(uuid.uuid4())])
def test_missing_or_malformed_operation_reference_is_integrity_error(reference_id):
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        append_session_entry(
            db, session_id=session.id, stable_id="bad-operation",
            provenance="operation", reference_type="operation", reference_id=reference_id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="operation"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


def test_foreign_operation_reference_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        _, foreign_conversation, foreign_run = _session(db)
        operation = _operation(db, session, foreign_conversation, foreign_run)
        append_session_entry(
            db, session_id=session.id, stable_id="foreign-operation",
            provenance="operation", reference_type="operation", reference_id=operation.id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="another conversation"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


def test_operation_reference_without_committed_result_is_integrity_error():
    db = SessionLocal()
    try:
        session, conversation, run = _session(db)
        operation = _operation(db, session, conversation, run)
        append_session_entry(
            db, session_id=session.id, stable_id="operation-only",
            provenance="operation", reference_type="operation", reference_id=operation.id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="no committed result"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


def test_operation_reference_with_committed_result_reads_as_tool_message():
    """The maintained manual door's committed operation result is readable.

    An operation entry whose row carries the committed result and digest
    reads back as the tool message the manual outcome delivered - the same
    authority the import door wrote.
    """
    db = SessionLocal()
    try:
        session, conversation, run = _session(db)
        operation = _operation(
            db,
            session,
            conversation,
            run,
            result_json='{"result": "ok"}',
        )
        append_session_entry(
            db, session_id=session.id, stable_id="manual-outcome",
            provenance="operation", reference_type="operation", reference_id=operation.id,
        )
        db.commit()
        delta = read_session_delta(
            db, session_id=session.id, after_sequence=-1, through_sequence=0
        )
        assert len(delta) == 1
        assert delta[0].message.role == "tool"
        assert delta[0].message.content == '{"result": "ok"}'
    finally:
        db.close()


def test_unknown_reference_type_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        append_session_entry(
            db, session_id=session.id, stable_id="unknown",
            provenance="historical", reference_type="mystery", reference_id=uuid.uuid4(),
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="unsupported reference type"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


def test_invalid_range_raises_integrity_error():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        with pytest.raises(ConversationIntegrityError, match="sequence range"):
            read_session_delta(db, session_id=session.id, after_sequence=2, through_sequence=1)
    finally:
        db.close()


def test_duplicate_stable_id_is_integrity_error_without_poisoning_transaction():
    db = SessionLocal()
    try:
        session, _, _ = _session(db)
        append_session_entry(
            db, session_id=session.id, stable_id="duplicate",
            provenance="historical", reference_type="message", reference_id=uuid.uuid4(),
        )
        with pytest.raises(ConversationIntegrityError, match="stable ID"):
            append_session_entry(
                db, session_id=session.id, stable_id="duplicate",
                provenance="historical", reference_type="message", reference_id=uuid.uuid4(),
            )
        assert db.query(ConversationSession).filter_by(id=session.id).one()
        db.rollback()
    finally:
        db.close()


def test_malformed_operation_uuid_in_tool_result_is_integrity_error():
    db = SessionLocal()
    try:
        session, _, run = _session(db)
        transcript = RunTranscriptRecord(
            run_id=run.id, ordinal=0, model_turn_ordinal=0,
            message_json=ChatMessage(
                role="tool", name="lookup", tool_call_id="call", content='{"operation_id":"bad"}'
            ).model_dump_json(),
            logical_call_ids_json="[]",
        )
        db.add(transcript)
        db.flush()
        append_session_entry(
            db, session_id=session.id, stable_id="bad-op-payload",
            provenance="transcript", reference_type="transcript", reference_id=transcript.id,
        )
        db.commit()
        with pytest.raises(ConversationIntegrityError, match="operation_id"):
            read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=0)
    finally:
        db.close()


@pytest.mark.parametrize("case", ["missing", "foreign", "valid"])
def test_tool_result_operation_reference_must_exist_in_same_conversation(case):
    db = SessionLocal()
    try:
        session, conversation, run = _session(db)
        if case == "foreign":
            _, operation_conversation, operation_run = _session(db)
            operation_id = _operation(db, session, operation_conversation, operation_run).id
        elif case == "valid":
            operation_id = _operation(db, session, conversation, run).id
        else:
            operation_id = uuid.uuid4()
        transcript = RunTranscriptRecord(
            run_id=run.id, ordinal=0, model_turn_ordinal=0,
            message_json=ChatMessage(
                role="tool", name="lookup", tool_call_id="call",
                content=json.dumps({"operation_id": str(operation_id)}),
            ).model_dump_json(),
            logical_call_ids_json="[]",
        )
        db.add(transcript)
        db.flush()
        append_session_entry(
            db, session_id=session.id, stable_id=f"op-ref-{case}",
            provenance="transcript", reference_type="transcript", reference_id=transcript.id,
        )
        db.commit()
        if case != "valid":
            expected = "another conversation" if case == "foreign" else "missing operation"
            with pytest.raises(ConversationIntegrityError, match=expected):
                read_session_delta(
                    db, session_id=session.id, after_sequence=-1, through_sequence=0
                )
        else:
            # A present same-conversation operation is metadata only and may be
            # attached to the transcript's provenance.
            entries = read_session_delta(
                db, session_id=session.id, after_sequence=-1, through_sequence=0
            )
            assert entries[0].provenance.operation_id == operation_id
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
        operation = _operation(db, session, conversation, run)
        tool_result = RunTranscriptRecord(
            run_id=run.id, ordinal=2, model_turn_ordinal=1,
            message_json=ChatMessage(
                role="tool", name="lookup", tool_call_id="p1",
                content=json.dumps({"operation_id": str(operation.id), "result": "ok"}),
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
            "planning",
            json.dumps({"operation_id": str(operation.id), "result": "ok"}),
        ]
        assert delta[1].message.tool_calls is not None
        assert delta[2].provenance.operation_id == operation.id
    finally:
        db.close()
