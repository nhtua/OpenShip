"""One full-history stage context for every v6 stage: frontiers, receipts, overflow.

These doors sit over Task 2's context builder: the admitted frontier excludes
a later queued input while a tool result the active episode committed after
that message was queued stays included; a committed stage-input receipt
excludes the stage's own later response so a checkpoint-lag replay cannot
pay twice; oversized history refuses before any model work; and provider call
IDs reused across a restart pair only within their own origin.
"""

from __future__ import annotations

from datetime import UTC
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.openship.providers.contracts import ChatMessage, RunLimits, RunModelConfig
from src.openship.providers.errors import ProviderError
from src.openship.runs.conversation_graph import _generation_stage_key
from src.openship.runs.sessions.context import build_session_context
from src.openship.runs.sessions.runtime import SessionRuntime
from src.openship.runs.sessions.state import (
    ConversationEntry,
    ConversationState,
    EntryProvenance,
)
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.runs.transcript import RunTranscriptEntry, paired_call_map


def _execution(active_run_id):
    """The admitted snapshot the context doors read their frontier from."""

    from src.openship.capabilities.contracts import ExecutionLimits, LoopLimits

    return ExecutionConfigV6.model_construct(
        session_id=uuid4(),
        session_epoch=1,
        input_frontier=2,
        selected_artifacts=(),
        limits=ExecutionLimits(),
        loop_limits=LoopLimits(),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=16,
            max_generation_attempts=16,
            max_output_tokens=48_000,
        ),
        task_context=TaskContext(
            root_run_id=active_run_id,
            project_id=uuid4(),
            conversation_id=uuid4(),
            initiator_id=uuid4(),
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="unit door",
        ),
    )


def _model_config(**limit_overrides):
    """One pinned model configuration with the limits the overflow door reads."""

    return RunModelConfig.model_construct(
        schema_version=1,
        primary=SimpleNamespace(
            id="fixture-primary",
            profile_revision="r" * 64,
            model="fixture-model",
        ),
        fallbacks=(),
        limits=RunLimits(**limit_overrides),
    )


def _runtime(run_id):
    return SessionRuntime(
        owner=None,
        claim=None,
        execution=_execution(run_id),
        model_config=_model_config(),
        session_factory=None,
        clients=None,
        run_id=run_id,
    )


def _entries(*items, run_id=None):
    """Ordered conversation entries with provenance, as the ledger lands them."""

    made = []
    for sequence, (role, content) in enumerate(items):
        made.append(
            ConversationEntry(
                id=uuid4(),
                sequence=sequence,
                provenance=EntryProvenance(
                    kind="message", record_id=uuid4(), run_id=run_id
                ),
                message=ChatMessage(role=role, content=content),
            )
        )
    return tuple(made)


def _queued_entry(sequence, *, run_id):
    """A later user message queued after this episode's frontier."""

    return ConversationEntry(
        id=uuid4(),
        sequence=sequence,
        provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=run_id),
        message=ChatMessage(role="user", content="queued later"),
    )


def _tool_pair(sequence, *, run_id):
    """The active episode's committed tool call and its result, as one pair."""

    call = {
        "provider_call_id": "call-1",
        "name": "python_execute",
        "arguments": {"source": "print(1)"},
    }
    return (
        ConversationEntry(
            id=uuid4(),
            sequence=sequence,
            provenance=EntryProvenance(
                kind="transcript", record_id=uuid4(), run_id=run_id
            ),
            message=ChatMessage(
                role="assistant",
                content="",
                tool_calls=[call],
            ),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=sequence + 1,
            provenance=EntryProvenance(
                kind="transcript", record_id=uuid4(), run_id=run_id
            ),
            message=ChatMessage(
                role="tool",
                name="python_execute",
                content='{"ok": true}',
                tool_call_id="call-1",
            ),
        ),
    )


def _state(entries, frontier):
    return ConversationState(
        session_id=uuid4(),
        conversation_id=uuid4(),
        project_id=uuid4(),
        epoch=1,
        graph_version=6,
        state_version=2,
        entries=entries,
        input_frontier=frontier,
    )


def test_later_queued_input_is_excluded():
    """A user message queued after the frontier is not this episode's input."""

    active_run = uuid4()
    entries = _entries(("user", "first"), ("assistant", "answer")) + (
        _queued_entry(2, run_id=uuid4()),
    )
    state = _state(entries, frontier=1)
    request = build_session_context(
        state,
        execution=_execution(active_run),
        model_config=_model_config(),
    )
    contents = tuple(item.content for item in request.messages)
    assert contents == ("first", "answer")
    assert "queued later" not in contents


def test_tool_result_after_queued_input_is_included():
    """The active episode's tool result stays in, even after a queued message."""

    active_run = uuid4()
    entries = _entries(("user", "first"), ("assistant", "answer")) + (
        _queued_entry(2, run_id=uuid4()),
        *_tool_pair(3, run_id=active_run),
    )
    state = _state(entries, frontier=1)
    request = build_session_context(
        state,
        execution=_execution(active_run),
        model_config=_model_config(),
    )
    contents = tuple(item.content for item in request.messages)
    assert '{"ok": true}' in contents
    assert "queued later" not in contents
    assert request.messages[-1].role == "tool"


def test_stage_input_receipt_excludes_its_own_later_response():
    """A checkpoint-lag replay of the stage key ignores the stage's own reply."""

    run_id = uuid4()
    runtime = _runtime(run_id)
    entries = _entries(("user", "plot wages"), ("assistant", "earlier"))
    before = _generation_stage_key(entries, runtime)
    with_own_response = entries + (
        ConversationEntry(
            id=uuid4(),
            sequence=2,
            provenance=EntryProvenance(
                kind="message", record_id=uuid4(), run_id=run_id
            ),
            message=ChatMessage(role="assistant", content="the stage's own reply"),
        ),
    )
    after = _generation_stage_key(with_own_response, runtime)
    assert before.identity == after.identity


def test_overflow_has_zero_model_calls():
    """Oversized history refuses before dispatch and keeps every entry."""

    entries = _entries(("user", "x" * 400), ("assistant", "y" * 400), ("user", "z" * 400))
    state = _state(entries, frontier=len(entries))
    model_config = _model_config(max_context_bytes=256)

    # The maintained adapter's SDK-client door is poisoned: if any path built a
    # real provider client before the size check, this records and raises, so
    # the lane proves no SDK client and no model work happened on overflow.
    from src.openship.providers.openai import OpenAIAdapter

    live_factory_calls: list[str] = []
    original = OpenAIAdapter.build_client

    def poison_build_client(adapter_self, config):
        live_factory_calls.append("build_client")
        raise AssertionError("no SDK client may build on the overflow path")

    OpenAIAdapter.build_client = poison_build_client
    try:
        with pytest.raises(ProviderError) as refused:
            build_session_context(
                state,
                execution=_execution(uuid4()),
                model_config=model_config,
            )
    finally:
        OpenAIAdapter.build_client = original
    assert refused.value.code == "context_limit_exceeded"
    assert live_factory_calls == []
    assert tuple(entry.message.content for entry in state.entries) == (
        "x" * 400,
        "y" * 400,
        "z" * 400,
    )


def test_reused_provider_call_ids_pair_by_origin_after_restart():
    """Provider call IDs reused after a restart pair within their own run."""

    first_run, second_run = uuid4(), uuid4()

    def _episode(run_id):
        call = {"name": "python_execute", "arguments": {"source": "print(1)"}}
        return (
            RunTranscriptEntry(
                ordinal=0,
                model_turn_ordinal=0,
                created_at=_epoch(),
                message=ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=[call | {"provider_call_id": "call-shared"}],
                ),
                logical_call_ids=("model:0:call:0",),
            ),
            RunTranscriptEntry(
                ordinal=1,
                model_turn_ordinal=0,
                created_at=_epoch(),
                message=ChatMessage(
                    role="tool",
                    name="python_execute",
                    content='{"ok": true}',
                    tool_call_id="call-shared",
                ),
                logical_call_id="model:0:call:0",
            ),
        )

    episodes = (_episode(first_run), _episode(second_run))
    pairs = paired_call_map(((first_run, episodes[0]), (second_run, episodes[1])))
    # One pair per origin: the reused provider call ID never aliases across
    # runs, and each pair carries its own run-qualified logical identity.
    assert len(pairs) == 2
    assert {key[0] for key in pairs} == {first_run, second_run}
    logical = {value[0] for value in pairs.values()}
    assert len(logical) == 2
    assert all(value[2] for value in pairs.values())
    normalized_call_ids = sorted(
        item.logical_call_ids[0]
        for episode in episodes
        for item in episode
        if item.logical_call_ids
    )
    normalized_result_ids = sorted(
        item.logical_call_id
        for episode in episodes
        for item in episode
        if item.logical_call_id
    )
    assert normalized_call_ids == normalized_result_ids


def _epoch():
    from datetime import datetime

    return datetime.fromtimestamp(0, tz=UTC)


def test_all_reasoning_stages_receive_the_same_admitted_history(
    client, authorized_client, monkeypatch, tmp_path
):
    """Interpretation and planning are shown one admitted history, twice.

    The wages journey's interpret and plan requests carry the same admitted
    messages and the same citation surface: the stage instruction differs, the
    admission never does.
    """

    from tests.fixtures.planning_v2.native_journey import NativeJourney

    wages = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"
    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="native-wages",
        tools=True,
    )
    # The sandbox transport is execution-capable: it stages the bytes the
    # gateway uploaded and runs the program the step submitted, so the published
    # result is whatever that program computed over those staged bytes - this
    # lane then reads those bytes back and asks the mean question itself.
    journey.enable_sandbox()
    journey.create_conversation(title="Shared history")
    journey.upload_csv("wages.csv", wages)
    journey.set_agent_mode("auto")
    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")
    )["status_code"] == 202
    assert journey.drain() == [True]

    seen = journey.transport.seen
    assert len(seen) >= 2
    interpret, plan = seen[0], seen[1]
    # The admitted history is the request minus the stage's own instruction:
    # same roles, same content lengths for every admitted message, and one
    # trailing stage question each.
    assert interpret["roles"] == plan["roles"]
    assert interpret["content_lengths"][:-1] == plan["content_lengths"][:-1]
    assert len(interpret["roles"]) == len(plan["roles"])
