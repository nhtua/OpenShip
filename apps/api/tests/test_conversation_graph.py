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


# The lanes that drive a full stage turn need room for the stage instruction on
# top of their tiny history: an instruction that documents the contract the
# door enforces is long, so those lanes pass this budget instead of the
# 1024-byte default. The limit door's own test passes a deliberately tiny one
# (context_bytes=80) to pin the refusal.
_UNIT_LANE_CONTEXT_BYTES = 2_048


def _runtime(
    clients,
    *,
    run_id=None,
    context_bytes=1024,
    session_id=None,
    conversation_id=None,
    project_id=None,
    session_factory=None,
    input_frontier=0,
):
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    execution = ExecutionConfigV6.model_construct(
        runtime_generation="v6-native-1",
        session_id=session_id or uuid4(),
        session_epoch=1,
        input_frontier=input_frontier,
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
        session_factory=session_factory or (lambda: None),
        clients=clients,
        run_id=run_id or uuid4(),
    )


def _durable_lane_rows(content: str):
    """Seed the durable rows the shared stage catalog reads, as admission does.

    The interpretation stage plans over the admitted receipt, so a unit lane
    that drives it carries a real session: the run's user message is a durable
    row landed the way inbox admission landed it - one admitted turn per run.
    """
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation, Message
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal

    suffix = uuid4().hex[:8]
    with TestSessionLocal() as db:
        user = User(username=f"graph_{suffix}", email=f"graph_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Graph unit")
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="Graph")
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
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
            state_version=2,
            owner_run_id=run.id,
            owner_fence=1,
        )
        db.add(session)
        db.flush()
        db.add(
            Message(
                conversation_id=conversation.id,
                run_id=run.id,
                role="user",
                content=content,
            )
        )
        db.commit()
        return session.id, run.id


def _durable_runtime_factory(
    clients,
    *,
    content: str = "hello",
    context_bytes=1024,
    input_frontier=0,
):
    """A unit runtime over a real durable session, seeded through its own door."""
    from tests.conftest import TestSessionLocal

    session_id, run_id = _durable_lane_rows(content)
    runtime = _runtime(
        clients,
        run_id=run_id,
        context_bytes=context_bytes,
        session_id=session_id,
        session_factory=TestSessionLocal,
        input_frontier=input_frontier,
    )
    return lambda: runtime


def _runtime_factory(
    clients,
    *,
    run_id=None,
    context_bytes=1024,
    session_id=None,
    conversation_id=None,
    project_id=None,
    input_frontier=0,
):
    runtime = _runtime(
        clients,
        run_id=run_id,
        context_bytes=context_bytes,
        session_id=session_id,
        conversation_id=conversation_id,
        project_id=project_id,
        input_frontier=input_frontier,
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
    clients = FakeClients(["first reply\nBasis: conversational", "second reply\nBasis: conversational"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="first", context_bytes=_UNIT_LANE_CONTEXT_BYTES
        ),
    )
    config = {"configurable": {"thread_id": str(uuid4())}}

    first = graph.invoke({"new_input": _input("first", 0)}, config=config, durability="sync")
    second = graph.invoke({"new_input": _input("second", 2)}, config=config, durability="sync")

    assert first["assistant_response"] == "first reply\nBasis: conversational"
    assert second["assistant_response"] == "second reply\nBasis: conversational"
    assert [entry["message"]["content"] for entry in second["entries"]] == [
        "first",
        "first reply\nBasis: conversational",
        "second",
        "second reply\nBasis: conversational",
    ]
    assert len(clients.requests[1].messages) == 3
    assert clients.requests[1].messages[0].content == "first"
    assert clients.requests[1].messages[1].content == "first reply\nBasis: conversational"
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
    clients = FakeClients(["first reply\nBasis: conversational", "next reply\nBasis: conversational"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="first", context_bytes=_UNIT_LANE_CONTEXT_BYTES
        ),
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
    clients = FakeClients(["reply\nBasis: conversational"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="question", input_frontier=4, context_bytes=2_048
        ),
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
    # The durable answer stage is shown its admitted citation surface after
    # the full history: the stage instruction names the admitted tokens, and
    # no provider-private continuation ever rides in a forwarded message.
    sent_pairs = [(message.role, message.content) for message in sent]
    assert sent_pairs[:5] == [
        ("user", "question"),
        ("assistant", ""),
        ("tool", '{"value": "y"}'),
        ("assistant", "normalized reply"),
        ("user", "next"),
    ]
    assert len(sent_pairs) == 6
    assert sent_pairs[5][0] == "user"
    assert sent_pairs[5][1].startswith("Answer only from the admitted conversation")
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
    from src.openship.runs.worker import Worker

    clients = FakeClients(["answer after decision\nBasis: conversational"])
    # The unit lane's client door is the worker's own: the resume value names
    # only the request identity it resumes - a bare request_id, never an action
    # or a payload. The choice itself is never read from that value.
    clients.validate_decision = lambda request_id, identity: str(identity) == str(request_id)
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(clients, content="waiting"),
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
    # The wait parks on the request identity alone: it names only the request
    # it resumes, never an action or a payload.
    assert parked["cursor"] == {"stage": "wait", "request_id": request_id}
    assert Worker._v6_checkpoint_disposition(graph.get_state(config)) == "interrupt"
    assert clients.requests == []

    # The wait releases only into ``resume_decision``, which reads the choice
    # back from the ledger: this unit lane carries no committed schema-2
    # command record for the wait, so the resume is refused, the answer stage
    # is never paid and no assistant entry is published.
    with pytest.raises(ProviderError) as refused:
        graph.invoke(Command(resume=request_id), config=config, durability="sync")
    assert refused.value.code == "invalid_request"
    assert clients.requests == []
    assert graph.get_state(config).values.get("assistant_response", "") == ""


def test_provider_cannot_switch_inside_active_episode():
    from tests.conftest import TestSessionLocal

    session_id, run_id = _durable_lane_rows("first")
    initial = _runtime(
        FakeClients(["reply\nBasis: conversational"]),
        run_id=run_id,
        session_id=session_id,
        context_bytes=_UNIT_LANE_CONTEXT_BYTES,
        session_factory=TestSessionLocal,
    )
    other = _runtime(
        FakeClients(["wrong provider\nBasis: conversational"]),
        run_id=initial.run_id,
        session_id=initial.execution.session_id,
        conversation_id=initial.execution.task_context.conversation_id,
        project_id=initial.execution.task_context.project_id,
        context_bytes=_UNIT_LANE_CONTEXT_BYTES,
        session_factory=TestSessionLocal,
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
    # Fresh new_input on the same extending run may switch provider, while
    # resuming or recovering mid-episode refuses any model config switch.
    active_runtime = other
    graph.invoke({"new_input": _input("continue", 2)}, config=thread, durability="sync")
    assert len(other.clients.requests) == 1
    graph.invoke(
        {
            "new_input": _input("waiting", 4),
            "committed_request": {"request_id": str(uuid4())},
        },
        config=thread,
        durability="sync",
    )
    active_runtime = initial
    from src.openship.providers.errors import ProviderError

    with pytest.raises(ProviderError) as refused:
        graph.invoke({"invocation_mode": "recover"}, config=thread, durability="sync")
    assert refused.value.code == "unsupported_capability"
    assert len(initial.clients.requests) == 1


def test_context_overflow_retains_input_and_stops_before_generation():
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.worker import Worker
    clients = FakeClients(["must not be used"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="large " * 100, context_bytes=80
        ),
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


def test_answer_omits_message_ids_from_prompt_and_strips_attached_message_citations():
    clients = FakeClients(["Hello! 【message:0bcf3fad-c1dc-42c3-b8f6-2aa223300d8b】"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="hello", context_bytes=_UNIT_LANE_CONTEXT_BYTES
        ),
    )

    result = graph.invoke(
        {"new_input": _input("hello", 0)},
        config={"configurable": {"thread_id": str(uuid4())}},
        durability="sync",
    )

    assert result["assistant_response"] == "Hello!"
    answer_prompt = clients.requests[0].messages[-1].content
    assert "message:" not in answer_prompt
    assert "Cite only these admitted records" not in answer_prompt
    assert "Do not include internal message IDs" in answer_prompt


def test_first_turn_interpret_title_avoids_answer_title_prompt():
    class TitledClients(FakeClients):
        def __init__(self):
            super().__init__(["Hello there!"])
            self.interpret_requests = []

        def interpret(self, request):
            self.interpret_requests.append(request)
            return json.dumps(
                {
                    "assessment": {
                        "classification": "informational",
                        "explanation": "reasoning: single-hop — simple greeting",
                        "evidence_refs": [],
                        "missing_information": [],
                        "failure": "none",
                        "title": "Friendly greeting",
                    }
                }
            )

    clients = TitledClients()
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="hello", context_bytes=_UNIT_LANE_CONTEXT_BYTES
        ),
    )

    result = graph.invoke(
        {"new_input": _input("hello", 0)},
        config={"configurable": {"thread_id": str(uuid4())}},
        durability="sync",
    )

    assert "optional title" in clients.interpret_requests[0].messages[-1].content
    assert "## Title:" not in clients.requests[0].messages[-1].content
    assert result["generated_title"] == "Friendly greeting"
    assert result["assistant_response"] == "Hello there!"


def test_first_turn_answer_extracts_and_strips_title_when_interpret_omits_it():
    clients = FakeClients(["Hello there!\n\n## Title: Casual greeting"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="hello", context_bytes=_UNIT_LANE_CONTEXT_BYTES
        ),
    )

    result = graph.invoke(
        {"new_input": _input("hello", 0)},
        config={"configurable": {"thread_id": str(uuid4())}},
        durability="sync",
    )

    assert "## Title:" in clients.requests[0].messages[-1].content
    assert result["generated_title"] == "Casual greeting"
    assert result["assistant_response"] == "Hello there!"
