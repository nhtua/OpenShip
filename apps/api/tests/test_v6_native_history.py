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


def test_read_session_delta_preserves_paired_tool_exchange_and_strips_continuation():
    import hashlib
    import json

    from src.openship.execution.models import ToolOperation
    from src.openship.providers.contracts import (
        ChatMessage,
        ResponsesContinuation,
        ToolCall,
    )
    from src.openship.runs.models import Run, RunTranscriptRecord
    from src.openship.runs.sessions.history import read_session_delta

    with TestSessionLocal() as db:
        session_id, conversation_id = _session(db)
        run = Run(
            conversation_id=conversation_id,
            project_id=db.get(ConversationSession, session_id).project_id,
            session_id=session_id,
            status="completed",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(run)
        db.flush()
        op = ToolOperation(
            id=uuid.uuid4(),
            run_id=run.id,
            project_id=run.project_id,
            conversation_id=conversation_id,
            principal_id=uuid.uuid4(),
            logical_call_id="model:2:call:0",
            capability_id="workspace_list_dir",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json='{"path":"."}',
            arguments_digest="a" * 64,
            request_digest="a" * 64,
            configuration_revision="1",
            execution_bundle_digest="a" * 64,
            status="succeeded",
            result_json='{"path":".","entries":[],"truncated":false,"next_cursor":null}',
            result_digest=hashlib.sha256(
                b'{"path":".","entries":[],"truncated":false,"next_cursor":null}'
            ).hexdigest(),
        )
        # Use conversation's real user_id for principal_id
        from src.openship.chat.models import Conversation

        op.principal_id = db.get(Conversation, conversation_id).user_id
        db.add(op)
        db.flush()

        call_id = f"run:{run.id}:model:2:call:0"
        assistant_msg = ChatMessage(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(
                    provider_call_id=call_id,
                    name="workspace_list_dir",
                    arguments={"path": ".", "limit": 10},
                ),
            ),
            continuation=ResponsesContinuation(
                version=1,
                protocol="openai.responses",
                profile_revision="r" * 64,
                model="gpt-5-mini",
                destination="https://api.openai.com/v1/responses",
                items=(
                    {
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "workspace_list_dir",
                        "arguments": '{"path":".","limit":10}',
                    },
                ),
            ),
        )
        tool_msg = ChatMessage(
            role="tool",
            name="workspace_list_dir",
            tool_call_id=call_id,
            content=json.dumps({"operation_id": str(op.id), "status": "succeeded"}),
        )
        dangling_msg = ChatMessage(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(
                    provider_call_id=f"run:{run.id}:model:3:call:0",
                    name="workspace_list_dir",
                    arguments={"path": ".", "limit": 5},
                ),
            ),
        )
        t_call = RunTranscriptRecord(
            run_id=run.id,
            ordinal=0,
            model_turn_ordinal=2,
            message_json=assistant_msg.model_dump_json(),
            logical_call_ids_json='["model:2:call:0"]',
        )
        t_tool = RunTranscriptRecord(
            run_id=run.id,
            ordinal=1,
            model_turn_ordinal=2,
            message_json=tool_msg.model_dump_json(),
            logical_call_ids_json="[]",
            logical_call_id="model:2:call:0",
        )
        t_dangling = RunTranscriptRecord(
            run_id=run.id,
            ordinal=2,
            model_turn_ordinal=3,
            message_json=dangling_msg.model_dump_json(),
            logical_call_ids_json='["model:3:call:0"]',
        )
        db.add_all((t_call, t_tool, t_dangling))
        db.flush()
        e0 = append_session_entry(
            db,
            session_id=session_id,
            stable_id=f"tool-call:{run.id}:model:2:call:0",
            provenance="transcript",
            reference_type="transcript",
            reference_id=t_call.id,
        )
        e1 = append_session_entry(
            db,
            session_id=session_id,
            stable_id=f"tool-result:{run.id}:model:2:call:0",
            provenance="transcript",
            reference_type="transcript",
            reference_id=t_tool.id,
        )
        e2 = append_session_entry(
            db,
            session_id=session_id,
            stable_id=f"tool-call:{run.id}:model:3:call:0",
            provenance="transcript",
            reference_type="transcript",
            reference_id=t_dangling.id,
        )
        db.commit()

        delta = read_session_delta(
            db,
            session_id=session_id,
            after_sequence=-1,
            through_sequence=e2.sequence,
        )
        assert [(entry.id, entry.message.role) for entry in delta] == [
            (e0.id, "assistant"),
            (e1.id, "tool"),
        ]
        assert delta[0].message.continuation is None
        assert delta[0].message.tool_calls[0].provider_call_id == call_id
        assert delta[1].provenance.operation_id == op.id


def test_task_step_and_dispatch_persist_paired_tool_exchange_entries(
    client, authorized_client, monkeypatch, tmp_path
):
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Run, RunTranscriptRecord
    from src.openship.runs.sessions.history import read_session_delta
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry
    from tests.fixtures.planning_v2.native_journey import NativeJourney

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-workspace-list",
        tools=True,
    )
    conversation_id = journey.create_conversation(title="Tool exchange")
    journey.enable_workspace()
    journey.seed_workspace_file("wages.csv", "city,wage\nAlder,10\n")
    journey.upload_csv("wages.csv", "city,wage\nAlder,10\n")
    journey.set_agent_mode("auto")
    assert journey.submit("List the saved files in this conversation")["status_code"] == 202
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        conv_uuid = uuid.UUID(conversation_id)
        run = db.query(Run).filter_by(conversation_id=conv_uuid).one()
        session = db.query(ConversationSession).filter_by(conversation_id=conv_uuid).one()
        op = db.query(ToolOperation).filter_by(run_id=run.id, status="succeeded").one()
        transcripts = (
            db.query(RunTranscriptRecord)
            .filter_by(run_id=run.id)
            .order_by(RunTranscriptRecord.ordinal)
            .all()
        )
        entries = (
            db.query(SessionEntry)
            .filter_by(session_id=session.id)
            .order_by(SessionEntry.sequence)
            .all()
        )
        delta = read_session_delta(
            db,
            session_id=session.id,
            after_sequence=-1,
            through_sequence=entries[-1].sequence,
        )

    assert len(transcripts) == 2
    assert [row.stable_id for row in entries] == [
        row.stable_id
        for row in entries
        if row.stable_id.startswith(("input:", "tool-call:", "tool-result:", "message:"))
    ]
    assert any(row.stable_id.startswith(f"tool-call:{run.id}:") for row in entries)
    assert any(row.stable_id.startswith(f"tool-result:{run.id}:") for row in entries)
    assert [entry.message.role for entry in delta] == ["user", "assistant", "tool", "assistant"]
    call_entry, tool_entry = delta[1], delta[2]
    assert call_entry.message.tool_calls is not None
    expected_call_id = f"run:{run.id}:model:2:call:0"
    assert call_entry.message.tool_calls[0].provider_call_id == expected_call_id
    assert tool_entry.message.tool_call_id == expected_call_id
    assert tool_entry.provenance.operation_id == op.id

    checkpoint = journey.saver.get_tuple(
        {"configurable": {"thread_id": str(session.id), "checkpoint_ns": ""}}
    )
    graph_entries = checkpoint.checkpoint["channel_values"]["entries"]
    assert [item["message"]["role"] for item in graph_entries] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert graph_entries[2]["provenance"]["operation_id"] == str(op.id)
