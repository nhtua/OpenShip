from __future__ import annotations

from uuid import uuid4

import pytest

from src.openship.providers.contracts import ChatMessage, RunLimits
from src.openship.providers.errors import ProviderError
from src.openship.runs.sessions.context import build_session_context
from src.openship.runs.sessions.state import (
    ConversationEntry,
    ConversationState,
    EntryProvenance,
)


def _state(*messages):
    return ConversationState(
        session_id=uuid4(),
        conversation_id=uuid4(),
        project_id=uuid4(),
        epoch=1,
        graph_version=6,
        state_version=1,
        entries=tuple(
            ConversationEntry(
                id=uuid4(),
                sequence=i,
                provenance=EntryProvenance(kind="message", record_id=uuid4()),
                message=ChatMessage(role=role, content=content),
            )
            for i, (role, content) in enumerate(messages)
        ),
        input_frontier=len(messages),
    )


def _configs(max_context_bytes=1024):
    from src.openship.capabilities.contracts import ExecutionLimits
    from src.openship.providers.contracts import RunModelConfig
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )

    execution = ExecutionConfigV6.model_construct(
        limits=ExecutionLimits(),
        selected_artifacts=(),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=1,
            max_tool_calls=1,
            max_model_turns=1,
            max_generation_attempts=1,
            max_output_tokens=32,
        ),
    )
    model_config = RunModelConfig.model_construct(
        limits=RunLimits(max_context_bytes=max_context_bytes, max_output_tokens=32)
    )
    return execution, model_config


def test_context_overflow_is_refused_without_trimming_history():
    state = _state(("user", "older " * 20), ("assistant", "earlier reply"), ("user", "new input"))
    execution, model_config = _configs(80)

    with pytest.raises(ProviderError) as refused:
        build_session_context(state, execution=execution, model_config=model_config)

    assert refused.value.code == "context_limit_exceeded"
    assert [entry.message.content for entry in state.entries] == [
        "older " * 20,
        "earlier reply",
        "new input",
    ]


def test_context_preserves_all_messages_without_title_or_system_instruction():
    state = _state(("user", "first request"), ("assistant", "prior answer"), ("user", "new input"))
    execution, model_config = _configs()

    request = build_session_context(state, execution=execution, model_config=model_config)

    assert [(message.role, message.content) for message in request.messages] == [
        ("user", "first request"),
        ("assistant", "prior answer"),
        ("user", "new input"),
    ]
    assert all("## Title:" not in message.content for message in request.messages)
    assert all(message.role != "system" for message in request.messages)


def test_overflow_does_not_clip_or_reset_entries():
    content = "🧭" * 300
    state = _state(("user", "earlier"), ("assistant", "reply"), ("user", content))
    before = state.entries
    execution, model_config = _configs(120)

    with pytest.raises(ProviderError):
        build_session_context(state, execution=execution, model_config=model_config)

    assert state.entries == before
    assert len(state.entries) == 3
    assert state.entries[-1].message.content == content
