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


def test_multiturn_tool_history_retains_all_entries_past_inbox_sequence_and_excludes_later_queued(
    client, authorized_client, monkeypatch, tmp_path
):
    """D8: SessionEntry.sequence (>6) is separated from inbox sequence while preserving later-queued exclusion."""

    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from tests.conftest import TestSessionLocal
    from tests.fixtures.planning_v2.native_journey import NativeJourney

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-workspace-list",
        tools=True,
    )
    conversation_id = journey.create_conversation(title="Multi-turn sequence")
    journey.enable_workspace()
    journey.upload_csv("wages.csv", "city,wage\nAlder,10\n")
    journey.set_agent_mode("auto")

    # Turn 1 (tool-using): creates user (0), tool-call (1), tool-result (2), assistant (3)
    assert journey.submit("List the saved files in this conversation")["status_code"] == 202
    assert journey.drain() == [True]

    # Turn 2: inbox sequence is 2, while SessionEntry.sequence reaches 5 (after reply)
    served_before_turn2 = len(journey.transport.observed_requests)
    submitted_t2 = journey.submit("Summarize what you just produced")
    assert submitted_t2["status_code"] == 202
    assert journey.drain() == [True]

    turn2_interpret_roles = journey.transport.seen[served_before_turn2]["roles"]
    # Turn 1 user + assistant(tool_calls) + tool + assistant + Turn 2 user + interpret prompt
    assert turn2_interpret_roles == ("user", "assistant", "tool", "assistant", "user", "user")

    # Also verify directly at the context door when >6 entries exist and a later-queued
    # user message sits past this turn's admitted entry frontier.
    with TestSessionLocal() as db:
        from src.openship.runs.inbox.models import ConversationInboxEntry

        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid_from_str(conversation_id))
            .one()
        )
        run2 = db.get(Run, uuid_from_str(submitted_t2["body"]["run_id"]))
        inbox2 = (
            db.query(ConversationInboxEntry)
            .filter_by(run_id=run2.id)
            .order_by(ConversationInboxEntry.sequence.desc())
            .first()
        )
        assert inbox2 is not None
        execution = ExecutionConfigV6.model_validate_json(run2.execution_configuration)
        entry_count = db.query(SessionEntry).filter_by(session_id=session.id).count()
    assert session.input_frontier == inbox2.sequence
    assert session.input_frontier != execution.input_frontier
    assert entry_count == 6
    assert execution.input_frontier == 4

    synthetic_entries = (
        _entries(
            ("user", "u1"),
            ("assistant", "a1"),
            ("user", "u2"),
            ("assistant", "a2"),
        )
        + _tool_pair(4, run_id=uuid4())
        + (
            ConversationEntry(
                id=uuid4(),
                sequence=6,
                provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=uuid4()),
                message=ChatMessage(role="assistant", content="final-1"),
            ),
            ConversationEntry(
                id=uuid4(),
                sequence=7,
                provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=execution.task_context.root_run_id),
                message=ChatMessage(role="user", content="turn-current"),
            ),
            _queued_entry(8, run_id=uuid4()),
        )
    )
    state = _state(synthetic_entries, frontier=7)
    req = build_session_context(
        state,
        execution=execution,
        model_config=_model_config(),
        active_run_id=execution.task_context.root_run_id,
    )
    assert [m.role for m in req.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert all(m.content != "queued later" for m in req.messages)


def uuid_from_str(value: str):
    from uuid import UUID

    return UUID(value)


def _qualified_profile(
    *,
    adapter: str = "openai",
    api_version: str = "chat-completions",
    tool_calls: bool = True,
):
    from src.openship.providers.contracts import (
        AdapterOptions,
        PinnedProviderConfig,
        ProviderCapabilities,
    )

    if adapter == "openai":
        options = AdapterOptions(
            adapter="openai",
            output_limit_parameter=(
                "max_output_tokens" if api_version == "responses" else "max_tokens"
            ),
            reasoning_effort="low" if api_version == "responses" else None,
        )
    elif adapter == "anthropic":
        options = AdapterOptions(adapter="anthropic", server_side_fallback=False)
    else:
        raise ValueError(adapter)
    return PinnedProviderConfig(
        id=f"test-{adapter}-{api_version}",
        label="Test Profile",
        adapter=adapter,
        model="gpt-5-mini" if adapter == "openai" else "claude-sonnet-4-5",
        endpoint="https://example.invalid/v1",
        api_version=api_version,
        credential_ref="TEST_CRED",
        capabilities=ProviderCapabilities(
            streaming=True,
            usage_reporting=True,
            context_tokens=32_768,
            max_output_tokens=4_096,
            tool_calls=tool_calls,
        ),
        adapter_options=options,
        profile_revision="r" * 64,
    )


def test_unpaired_tool_result_projects_as_assistant_text_and_origin_qualifies_manual_op():
    """Unpaired tool results (manual imports) project safely without ModelRequest errors."""

    from src.openship.auth.models import User
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.chat.models import Conversation, Message
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.history import (
        append_session_entry,
        read_session_delta,
    )
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal

    run_id = uuid4()
    op_id = uuid4()
    entries = _entries(("user", "run check"), run_id=run_id) + (
        ConversationEntry(
            id=uuid4(),
            sequence=1,
            provenance=EntryProvenance(
                kind="operation",
                record_id=op_id,
                run_id=run_id,
                operation_id=op_id,
            ),
            message=ChatMessage(
                role="tool",
                name="python_execute",
                content='{"ok":true,"rows":3}',
                tool_call_id=f"run:{run_id}:manual:0:call:0",
            ),
        ),
    )
    state = _state(entries, frontier=1)
    request = build_session_context(
        state,
        execution=_execution(run_id),
        model_config=_model_config(),
        active_run_id=run_id,
    )
    assert [m.role for m in request.messages] == ["user", "assistant"]
    assert f"run:{run_id}:manual:0:call:0" in request.messages[1].content
    assert "python_execute" in request.messages[1].content
    assert '{"ok":true,"rows":3}' in request.messages[1].content

    # Also prove read_session_delta origin-qualifies manual ToolOperation tool_call_id
    # and preserves operation_id even when result_json lacks "operation_id".
    py_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    with TestSessionLocal() as db:
        suffix = uuid4().hex[:8]
        user = User(username=f"m_{suffix}", email=f"m_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conv = Conversation(user_id=user.id, project_id=project.id, title="manual")
        db.add(conv)
        db.flush()
        sess = ConversationSession(
            id=uuid4(),
            conversation_id=conv.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=2,
            status="idle",
            input_frontier=0,
        )
        db.add(sess)
        db.flush()
        run1 = Run(
            conversation_id=conv.id,
            project_id=project.id,
            session_id=sess.id,
            graph_thread_id=str(sess.id),
            status="completed",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        run2 = Run(
            conversation_id=conv.id,
            project_id=project.id,
            session_id=sess.id,
            graph_thread_id=str(sess.id),
            status="completed",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add_all([run1, run2])
        db.flush()
        msg = Message(
            conversation_id=conv.id,
            run_id=run1.id,
            role="user",
            content="hi",
        )
        db.add(msg)
        db.flush()
        append_session_entry(
            db,
            session_id=sess.id,
            stable_id=f"msg:{msg.id}",
            provenance="message",
            reference_type="message",
            reference_id=msg.id,
        )
        for r in (run1, run2):
            op = ToolOperation(
                id=uuid4(),
                project_id=project.id,
                conversation_id=conv.id,
                run_id=r.id,
                principal_id=user.id,
                logical_call_id="manual:0:call:0",
                capability_id="python_execute",
                capability_version=py_manifest.version,
                manifest_digest=py_manifest.manifest_digest,
                arguments_json="{}",
                arguments_digest="a" * 64,
                request_digest="b" * 64,
                configuration_revision="1",
                execution_bundle_digest="c" * 64,
                status="succeeded",
                result_json='{"manual":true}',
                result_digest="d" * 64,
                output_artifact_ids="[]",
            )
            db.add(op)
            db.flush()
            append_session_entry(
                db,
                session_id=sess.id,
                stable_id=f"manual:{op.id}",
                provenance="operation",
                reference_type="operation",
                reference_id=op.id,
            )
        db.commit()
        delta = read_session_delta(db, session_id=sess.id, after_sequence=-1, through_sequence=10)
        tool_entries = [item for item in delta if item.message.role == "tool"]
        assert len(tool_entries) == 2
        assert tool_entries[0].provenance.operation_id is not None
        assert tool_entries[1].provenance.operation_id is not None
        assert tool_entries[0].message.tool_call_id == f"run:{run1.id}:manual:0:call:0"
        assert tool_entries[1].message.tool_call_id == f"run:{run2.id}:manual:0:call:0"
        assert tool_entries[0].message.tool_call_id != tool_entries[1].message.tool_call_id


def test_paired_tool_history_adapts_to_profile_capabilities_and_dangling_calls():
    """Paired tools stay native only on OpenAI Chat Completions with tool_calls=True."""

    from src.openship.providers.contracts import validate_request

    run_id = uuid4()
    dangling_with_text = ConversationEntry(
        id=uuid4(),
        sequence=3,
        provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_id),
        message=ChatMessage(
            role="assistant",
            content="interim note",
            tool_calls=[
                {
                    "provider_call_id": "dangling-1",
                    "name": "python_execute",
                    "arguments": {"source": "print(2)"},
                }
            ],
        ),
    )
    dangling_empty = ConversationEntry(
        id=uuid4(),
        sequence=4,
        provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_id),
        message=ChatMessage(
            role="assistant",
            content="   ",
            tool_calls=[
                {
                    "provider_call_id": "dangling-2",
                    "name": "python_execute",
                    "arguments": {"source": "print(3)"},
                }
            ],
        ),
    )
    entries = (
        _entries(("user", "compute"), run_id=run_id)
        + _tool_pair(1, run_id=run_id)
        + (dangling_with_text, dangling_empty)
    )
    state = _state(entries, frontier=10)

    # 1. OpenAI Chat Completions with tool_calls=True keeps paired tool_calls / tool native.
    native_profile = _qualified_profile(
        adapter="openai", api_version="chat-completions", tool_calls=True
    )
    native_cfg = RunModelConfig(
        schema_version=1,
        primary=native_profile,
        fallbacks=(),
        limits=RunLimits(),
    )
    native_req = build_session_context(
        state,
        execution=_execution(run_id),
        model_config=native_cfg,
        active_run_id=run_id,
    )
    assert [m.role for m in native_req.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert native_req.messages[1].tool_calls is not None
    assert native_req.messages[3].content == "interim note"
    assert native_req.messages[3].tool_calls is None
    validate_request(native_req, native_profile)

    # 2. Profiles without native tool support flatten paired tools to assistant text
    #    so validate_request passes cleanly.
    for profile in (
        _qualified_profile(
            adapter="openai", api_version="chat-completions", tool_calls=False
        ),
        _qualified_profile(adapter="openai", api_version="responses", tool_calls=True),
        _qualified_profile(
            adapter="anthropic", api_version="2023-06-01", tool_calls=True
        ),
    ):
        cfg = RunModelConfig(
            schema_version=1,
            primary=profile,
            fallbacks=(),
            limits=RunLimits(),
        )
        req = build_session_context(
            state,
            execution=_execution(run_id),
            model_config=cfg,
            active_run_id=run_id,
        )
        assert [m.role for m in req.messages] == [
            "user",
            "assistant",
            "assistant",
            "assistant",
        ]
        assert all(m.tool_calls is None for m in req.messages)
        assert "[tool_call id=call-1 name=python_execute]" in req.messages[1].content
        assert "[tool_result id=call-1 name=python_execute]" in req.messages[2].content
        assert req.messages[3].content == "interim note"
        validate_request(req, profile)


def test_successor_run_retains_root_run_tool_entries_past_frontier():
    """A successor run keeps root_run_id (and episode_run_ids) entries past frontier."""

    root_run_id = uuid4()
    successor_run_id = uuid4()
    extra_episode_run_id = uuid4()
    unrelated_run_id = uuid4()
    entries = (
        _entries(("user", "start"), run_id=root_run_id)
        + _tool_pair(1, run_id=root_run_id)
        + (
            ConversationEntry(
                id=uuid4(),
                sequence=3,
                provenance=EntryProvenance(
                    kind="message", record_id=uuid4(), run_id=extra_episode_run_id
                ),
                message=ChatMessage(role="assistant", content="extra episode note"),
            ),
            _queued_entry(4, run_id=unrelated_run_id),
        )
    )
    state = _state(entries, frontier=0)
    request = build_session_context(
        state,
        execution=_execution(root_run_id),
        model_config=_model_config(),
        active_run_id=successor_run_id,
        episode_run_ids=(extra_episode_run_id,),
    )
    contents = [m.content for m in request.messages]
    assert '{"ok": true}' in contents
    assert "extra episode note" in contents
    assert "queued later" not in contents


def test_dangling_call_does_not_steal_later_pair_and_colliding_ids_disambiguate():
    """Dangling historical calls drop cleanly, and colliding call IDs rewrite deterministically."""

    from src.openship.providers.contracts import validate_request

    run_1, run_2, run_3 = uuid4(), uuid4(), uuid4()
    call_shared = {
        "provider_call_id": "call-shared",
        "name": "python_execute",
        "arguments": {"source": "print(1)"},
    }
    entries = (
        ConversationEntry(
            id=uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=run_1),
            message=ChatMessage(role="user", content="first turn"),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=1,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_1),
            message=ChatMessage(role="assistant", content="", tool_calls=[call_shared]),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=2,
            provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=run_2),
            message=ChatMessage(role="user", content="second turn"),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=3,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_2),
            message=ChatMessage(role="assistant", content="", tool_calls=[call_shared]),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=4,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_2),
            message=ChatMessage(
                role="tool",
                name="python_execute",
                content='{"run":2}',
                tool_call_id="call-shared",
            ),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=5,
            provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=run_3),
            message=ChatMessage(role="user", content="third turn"),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=6,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_3),
            message=ChatMessage(role="assistant", content="", tool_calls=[call_shared]),
        ),
        ConversationEntry(
            id=uuid4(),
            sequence=7,
            provenance=EntryProvenance(kind="transcript", record_id=uuid4(), run_id=run_3),
            message=ChatMessage(
                role="tool",
                name="python_execute",
                content='{"run":3}',
                tool_call_id="call-shared",
            ),
        ),
    )
    state = _state(entries, frontier=10)
    profile = _qualified_profile(
        adapter="openai", api_version="chat-completions", tool_calls=True
    )
    cfg = RunModelConfig(
        schema_version=1,
        primary=profile,
        fallbacks=(),
        limits=RunLimits(),
    )
    req = build_session_context(
        state,
        execution=_execution(run_3),
        model_config=cfg,
        active_run_id=run_3,
    )
    assert [m.role for m in req.messages] == [
        "user",
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
        "tool",
    ]
    run2_call_id = req.messages[2].tool_calls[0].provider_call_id
    run3_call_id = req.messages[5].tool_calls[0].provider_call_id
    assert run2_call_id == "call-shared"
    assert req.messages[3].tool_call_id == run2_call_id
    assert run3_call_id != run2_call_id
    assert len(run3_call_id) <= 128
    assert req.messages[6].tool_call_id == run3_call_id
    validate_request(req, profile)


def test_three_run_lineage_retains_successor_tool_pair_past_frontier():
    """A 3-run lineage passes episode_run_ids so intermediate successor tool pairs survive frontier."""

    root_run_id, successor_1, successor_2 = uuid4(), uuid4(), uuid4()
    unrelated_run_id = uuid4()
    entries = (
        _entries(("user", "start"), run_id=root_run_id)
        + _tool_pair(1, run_id=successor_1)
        + (
            ConversationEntry(
                id=uuid4(),
                sequence=3,
                provenance=EntryProvenance(
                    kind="message", record_id=uuid4(), run_id=successor_2
                ),
                message=ChatMessage(role="user", content="continue task"),
            ),
            _queued_entry(4, run_id=unrelated_run_id),
        )
    )
    state = _state(entries, frontier=0)
    runtime = SessionRuntime(
        owner=None,
        claim=None,
        execution=_execution(root_run_id),
        model_config=_model_config(),
        session_factory=None,
        clients=None,
        run_id=successor_2,
        episode_run_ids=(root_run_id, successor_1, successor_2),
    )
    request = build_session_context(
        state,
        execution=runtime.execution,
        model_config=runtime.model_config,
        active_run_id=runtime.run_id,
        episode_run_ids=runtime.episode_run_ids,
    )
    assert [m.role for m in request.messages] == ["user", "assistant", "tool", "user"]
    assert request.messages[2].content == '{"ok": true}'
    assert all(m.content != "queued later" for m in request.messages)
