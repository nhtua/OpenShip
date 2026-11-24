from __future__ import annotations

import json
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.openship.providers.contracts import ChatMessage, RunLimits, ToolCall
from src.openship.providers.errors import ProviderError
from src.openship.runs.conversation_graph import (
    InvocationMode,
    build_conversation_graph,
)
from src.openship.runs.sessions.runtime import SessionRuntime
from src.openship.runs.sessions.state import ConversationEntry, EntryProvenance
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest


class FakeClients:
    def __init__(self, answers, *, classification: str = "informational"):
        self.answers = iter(answers)
        self.requests = []
        self.classification = classification

    def interpret(self, request):
        # The interpretation leg of the one graph answers with the maintained
        # assessment envelope; the stage, not this client, decides what a turn
        # means. Nothing here builds another graph or another saver.
        return json.dumps(
            {
                "assessment": {
                    "classification": self.classification,
                    "explanation": "fixture assessment",
                    "evidence_refs": [],
                    "missing_information": [],
                    "failure": "none",
                    "step_id": None,
                    "unknowns": [],
                    "risks": [],
                    "recommended_recovery_action": None,
                }
            }
        )

    def answer(self, request):
        self.requests.append(request)
        return next(self.answers)

    @staticmethod
    def validate_decision(request_id, identity):
        return identity == {"request_id": request_id}


def _runtime(
    clients,
    *,
    run_id=None,
    context_bytes=1024,
    session_id=None,
    conversation_id=None,
    project_id=None,
):
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    execution = ExecutionConfigV6.model_construct(
        runtime_generation="v6-native-1",
        session_id=session_id or uuid4(),
        session_epoch=1,
        input_frontier=0,
        allowed_capabilities=(),
        selected_artifacts=(),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        aws_read_catalog_digest="a" * 64,
        task_context=SimpleNamespace(
            conversation_id=conversation_id or uuid4(),
            project_id=project_id or uuid4(),
            original_intent="fixture intent",
            scope="conversation",
            mode="auto",
            graph_version=6,
            root_run_id=run_id or uuid4(),
            initiator_id=uuid4(),
        ),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=1,
            max_tool_calls=1,
            max_model_turns=1,
        max_generation_attempts=1,
        max_output_tokens=32,
        ),
    )
    model_config = SimpleNamespace(
        primary=SimpleNamespace(
            id="fixture",
            profile_revision="revision-1",
            model="fixture-model",
        ),
        limits=RunLimits(max_output_tokens=32, max_context_bytes=context_bytes),
    )
    return SessionRuntime(
        owner=object(),
        claim=object(),
        execution=execution,
        model_config=model_config,
        session_factory=lambda: None,
        clients=clients,
        run_id=run_id or uuid4(),
    )


def _runtime_factory(
    clients,
    *,
    run_id=None,
    context_bytes=1024,
    session_id=None,
    conversation_id=None,
    project_id=None,
):
    runtime = _runtime(
        clients,
        run_id=run_id,
        context_bytes=context_bytes,
        session_id=session_id,
        conversation_id=conversation_id,
        project_id=project_id,
    )
    return lambda: runtime


def _input(content, sequence):
    return {
        "id": str(uuid4()),
        "sequence": sequence,
        "provenance": {
            "kind": "message",
            "record_id": str(uuid4()),
            "run_id": None,
            "operation_id": None,
        },
        "message": {"role": "user", "content": content},
    }


def test_end_then_new_input_keeps_messages():
    clients = FakeClients(["first reply", "second reply"])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )
    config = {"configurable": {"thread_id": str(uuid4())}}

    first = graph.invoke({"new_input": _input("first", 0)}, config=config, durability="sync")
    second = graph.invoke({"new_input": _input("second", 2)}, config=config, durability="sync")

    assert first["assistant_response"] == "first reply"
    assert second["assistant_response"] == "second reply"
    assert [entry["message"]["content"] for entry in second["entries"]] == [
        "first",
        "first reply",
        "second",
        "second reply",
    ]
    assert len(clients.requests[1].messages) == 3
    assert clients.requests[1].messages[0].content == "first"
    assert clients.requests[1].messages[1].content == "first reply"
    assert second["entries"][1]["id"] == second["entries"][1]["provenance"]["record_id"]


def test_v6_task_turn_uses_runtime_task_lifecycle():
    clients = FakeClients(["ordinary answer must not be used"], classification="task")
    task_calls = []

    def task_turn(conversation_state):
        task_calls.append(conversation_state)
        return {
            "assistant_response": "task lifecycle completed",
            "finish_reason": "stop",
            "usage": None,
        }

    clients.task_turn = task_turn
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )
    # The bridge is gone: a task-classified turn enters the runtime's own
    # planning stage - never the bridge's task turn and never the answer
    # stage. This unit runtime carries no durable session for that stage to
    # read, so the stage refuses before any model call; the executed
    # lifecycle through the real worker is the connected G1a node's claim.
    with pytest.raises(ProviderError) as refused:
        graph.invoke(
            {"new_input": _input("prepare a report", 0)},
            config={"configurable": {"thread_id": str(uuid4())}},
            durability="sync",
        )
    assert task_calls == []
    assert clients.requests == []
    assert refused.value.code == "configuration_error"


def test_interrupt_is_not_final_answer():
    from src.openship.runs.worker import Worker

    clients = FakeClients([])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )

    config = {"configurable": {"thread_id": str(uuid4())}}
    result = graph.invoke(
        {
            "new_input": _input("needs a decision", 0),
            "committed_request": {"request_id": str(uuid4())},
        },
        config=config,
        durability="sync",
    )
    assert result["assistant_response"] == ""
    assert result["finish_reason"] is None
    assert result["__interrupt__"]
    assert clients.requests == []
    assert Worker._v6_checkpoint_disposition(graph.get_state(config)) == "interrupt"


def test_new_episode_clears_cursor_not_history():
    clients = FakeClients(["first reply", "next reply"])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )
    thread = {"configurable": {"thread_id": str(uuid4())}}
    graph.invoke(
        {
            "new_input": _input("first", 0),
            "finish_reason": "error",
            "error": "old failure",
            "draft": {"stale": True},
            "cursor": {"stage": "finished"},
        },
        config=thread,
        durability="sync",
    )

    result = graph.invoke({"new_input": _input("next", 2)}, config=thread, durability="sync")

    assert len(result["entries"]) == 4
    assert result.get("finish_reason") in (None, "stop")
    assert result.get("error") is None
    assert result.get("draft") is None
    assert result.get("cursor") is None


def test_incompatible_provider_private_state_not_forwarded():
    clients = FakeClients(["reply"])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )
    entries = [
        ConversationEntry(
            id=uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=uuid4()),
            message=ChatMessage(role="user", content="question"),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=1,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4()),
            message=ChatMessage(
                role="assistant",
                content="",
                tool_calls=(
                    ToolCall(
                        provider_call_id="provider-call-1",
                        name="lookup",
                        arguments={"key": "x"},
                    ),
                ),
            ),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=2,
            provenance=EntryProvenance(kind="operation", record_id=uuid4()),
            message=ChatMessage(
                role="tool",
                name="lookup",
                tool_call_id="provider-call-1",
                content='{"value": "y"}',
            ),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=3,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4()),
            message=ChatMessage(role="assistant", content="normalized reply"),
        ),
    ]

    graph.invoke(
        {
            "entries": [entry.model_dump(mode="json") for entry in entries],
            "new_input": _input("next", 4),
            "provider_continuation": {"opaque": "different provider state"},
        },
        config={"configurable": {"thread_id": str(uuid4())}},
        durability="sync",
    )

    sent = clients.requests[0].messages
    assert [(message.role, message.content) for message in sent] == [
        ("user", "question"),
        ("assistant", ""),
        ("tool", '{"value": "y"}'),
        ("assistant", "normalized reply"),
        ("user", "next"),
    ]
    assert all(message.continuation is None for message in sent)


def test_wait_node_only_interrupts_precommitted_request():
    clients = FakeClients([])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )

    result = graph.invoke(
        {
            "new_input": _input("waiting", 0),
            "committed_request": {"request_id": str(uuid4())},
        },
        config={"configurable": {"thread_id": str(uuid4())}},
        durability="sync",
    )
    assert result["__interrupt__"]
    assert clients.requests == []


def test_committed_decision_resumes_only_its_wait_interrupt():
    clients = FakeClients(["answer after decision"])
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=_runtime_factory(clients)
    )
    config = {"configurable": {"thread_id": str(uuid4())}}
    request_id = str(uuid4())
    parked = graph.invoke(
        {
            "new_input": _input("waiting", 0),
            "committed_request": {"request_id": request_id},
        },
        config=config,
        durability="sync",
    )
    assert parked["__interrupt__"]

    resumed = graph.invoke(
        Command(resume={"request_id": request_id}),
        config=config,
        durability="sync",
    )

    assert not resumed.get("__interrupt__")
    assert resumed["assistant_response"] == "answer after decision"
    assistant_entries = [
        entry for entry in resumed["entries"] if entry["message"]["role"] == "assistant"
    ]
    assert len(assistant_entries) == 1
    assert resumed["published_entry_id"] == assistant_entries[0]["id"]
    assert len(clients.requests) == 1


def test_provider_cannot_switch_inside_active_episode():
    initial = _runtime(FakeClients(["reply"]), run_id=uuid4())
    other = _runtime(
        FakeClients(["wrong provider"]),
        run_id=initial.run_id,
        session_id=initial.execution.session_id,
        conversation_id=initial.execution.task_context.conversation_id,
        project_id=initial.execution.task_context.project_id,
    )
    other.model_config.primary = SimpleNamespace(
        id="provider-b", profile_revision="revision-2", model="other-model"
    )
    active_runtime = initial
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=lambda: active_runtime
    )
    thread = {"configurable": {"thread_id": str(uuid4())}}
    graph.invoke({"new_input": _input("first", 0)}, config=thread, durability="sync")
    active_runtime = other
    from src.openship.providers.errors import ProviderError

    with pytest.raises(ProviderError) as refused:
        graph.invoke({"new_input": _input("continue", 2)}, config=thread, durability="sync")
    assert refused.value.code == "unsupported_capability"
    assert other.clients.requests == []


def test_context_overflow_retains_input_and_stops_before_generation():
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.worker import Worker
    clients = FakeClients(["must not be used"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_runtime_factory(clients, context_bytes=80),
    )
    config = {"configurable": {"thread_id": str(uuid4())}}

    with pytest.raises(ProviderError) as refused:
        graph.invoke(
            {"new_input": _input("large " * 100, 0)},
            config=config,
            durability="sync",
        )
    assert refused.value.code == "context_limit_exceeded"
    assert clients.requests == []
    checkpoint = graph.get_state(config)
    assert checkpoint.values["entries"][0]["message"]["content"] == "large " * 100
    assert Worker._v6_checkpoint_disposition(checkpoint) == "recover"


def test_dispatch_keeps_planning_v2_behind_disabled_gate(monkeypatch):
    from src.openship.config import settings
    from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6

    execution = ExecutionConfigV6.model_construct(graph_kind="chat", graph_version=6)
    monkeypatch.setattr(settings, "planning_v2_enabled", False)
    with pytest.raises(UnsupportedGraphVersion):
        resolve_graph("chat", 6, execution)

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    assert resolve_graph("chat", 6, execution).__name__ == "build_conversation_graph"


def test_invocation_mode_is_a_closed_literal():
    assert get_args(InvocationMode) == ("new_input", "resume_interrupt", "recover")
