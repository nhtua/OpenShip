import uuid
from datetime import UTC, datetime

import pytest

from src.openship.providers.contracts import ChatMessage, ToolCall
from src.openship.runs.sessions.state import (
    ConversationEntry,
    ConversationIntegrityError,
    ConversationState,
    EntryProvenance,
    ExecutionCursor,
    merge_entries,
)
from src.openship.runs.transcript import RunTranscriptEntry, _call_map, paired_call_map


def _entry(sequence=0, content="hello", entry_id=None):
    return ConversationEntry(
        id=entry_id or uuid.uuid4(),
        sequence=sequence,
        provenance=EntryProvenance(kind="message", record_id=uuid.uuid4()),
        message=ChatMessage(role="assistant", content=content),
    )


def test_replay_by_id_is_noop():
    entry = _entry()
    assert merge_entries((entry,), (entry,)) == (entry,)


def test_conflicting_id_is_integrity_error():
    entry = _entry()
    changed = entry.model_copy(update={"message": ChatMessage(role="assistant", content="changed")})
    with pytest.raises(ConversationIntegrityError):
        merge_entries((entry,), (changed,))


def test_conflicting_sequence_with_different_ids_is_integrity_error():
    with pytest.raises(ConversationIntegrityError):
        merge_entries((_entry(2),), (_entry(2),))


def test_state_round_trips_json_safe_refs():
    session_id = uuid.uuid4()
    entry = _entry()
    state = ConversationState(
        session_id=session_id,
        conversation_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        epoch=1,
        graph_version=6,
        state_version=1,
        entries=(entry,),
        task_ids=(),
        artifact_refs=(),
        stage_keys=(),
        input_frontier=0,
        cursor=ExecutionCursor(
            run_id=uuid.uuid4(), task_id=None, stage="planning", stage_key=None, decision_id=None
        ),
    )
    assert ConversationState.model_validate_json(state.model_dump_json()) == state


def test_reused_provider_call_id_is_origin_qualified():
    call_id = "call_same"
    one = uuid.uuid4()
    two = uuid.uuid4()
    entries = []
    for run_id in (one, two):
        entries.extend(
            (
                RunTranscriptEntry(
                    ordinal=0,
                    model_turn_ordinal=0,
                    message=ChatMessage(
                        role="assistant",
                        content="",
                        tool_calls=(ToolCall(provider_call_id=call_id, name="lookup", arguments={}),),
                    ),
                    created_at=datetime.now(UTC),
                ),
                RunTranscriptEntry(
                    ordinal=1,
                    model_turn_ordinal=0,
                    message=ChatMessage(role="tool", name="lookup", tool_call_id=call_id, content=str(run_id)),
                    created_at=datetime.now(UTC),
                ),
            )
        )
    paired = paired_call_map(((one, tuple(entries[:2])), (two, tuple(entries[2:]))))
    assert paired[(one, 0, call_id)][2] is True
    assert paired[(two, 0, call_id)][2] is True
    assert paired[(one, 0, call_id)][0] != paired[(two, 0, call_id)][0]


def test_complete_multi_call_pairing_tracks_each_result():
    run_id = uuid.uuid4()
    messages = (
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(provider_call_id="a", name="lookup", arguments={"q": "a"}),
                ToolCall(provider_call_id="b", name="lookup", arguments={"q": "b"}),
            ),
        ),
        ChatMessage(role="tool", name="lookup", tool_call_id="b", content="second"),
        ChatMessage(role="tool", name="lookup", tool_call_id="a", content="first"),
    )
    transcript = tuple(
        RunTranscriptEntry(
            ordinal=index,
            model_turn_ordinal=4,
            message=message,
            created_at=datetime.now(UTC),
        )
        for index, message in enumerate(messages)
    )
    paired = paired_call_map(((run_id, transcript),))
    assert paired[(run_id, 4, "a")][0].endswith("call:0")
    assert paired[(run_id, 4, "a")][2] is True
    assert paired[(run_id, 4, "b")][0].endswith("call:1")
    assert paired[(run_id, 4, "b")][2] is True


def test_tool_result_with_mismatched_name_does_not_resolve_call():
    transcript = (
        RunTranscriptEntry(
            ordinal=0,
            model_turn_ordinal=0,
            message=ChatMessage(
                role="assistant",
                content="",
                tool_calls=(ToolCall(provider_call_id="id", name="lookup", arguments={}),),
            ),
            created_at=datetime.now(UTC),
        ),
        RunTranscriptEntry(
            ordinal=1,
            model_turn_ordinal=0,
            message=ChatMessage(
                role="tool", name="other_tool", tool_call_id="id", content="result"
            ),
            created_at=datetime.now(UTC),
        ),
    )
    assert _call_map(transcript)[(0, "id")][2] is False


def test_state_rejects_provider_private_continuation():
    entry = _entry()
    continuation_message = ChatMessage(
        role="assistant",
        content="",
        tool_calls=(ToolCall(provider_call_id="c", name="lookup", arguments={}),),
        continuation={
            "version": 1,
            "protocol": "openai.responses",
            "profile_revision": "rev",
            "model": "model",
            "destination": "https://provider.invalid",
            "items": ({"type": "function_call", "id": "i", "call_id": "c",
                       "name": "lookup", "arguments": "{}"},),
        },
    )
    with pytest.raises(ValueError, match="provider-private continuation"):
        ConversationEntry(
            id=entry.id,
            sequence=entry.sequence,
            provenance=entry.provenance,
            message=continuation_message,
        )
