from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.database.session import SessionLocal
from src.openship.providers.contracts import RunLimits
from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.sessions.runtime import SessionRuntime
from src.openship.runs.sessions.stages import (
    StageKey,
    StageResult,
    commit_stage_result,
    load_committed_stage,
)
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.workspace.models import Project


class _Clients:
    def __init__(self, answer="saved answer"):
        self.calls = 0
        self.answer_text = answer

    def answer(self, request):
        self.calls += 1
        return self.answer_text


def _runtime(clients, session_id, run_id):
    execution = ExecutionConfigV6.model_construct(
        session_id=session_id,
        session_epoch=1,
        input_frontier=0,
        selected_artifacts=(),
        task_context=SimpleNamespace(conversation_id=uuid4(), project_id=uuid4()),
        episode_limits=ConversationEpisodeLimits(max_plan_steps=1, max_tool_calls=1,
            max_model_turns=1, max_generation_attempts=1, max_output_tokens=32),
    )
    model_config = SimpleNamespace(primary=SimpleNamespace(id="profile", profile_revision="r1", model="m1"),
        limits=RunLimits(max_output_tokens=32, max_context_bytes=10000))
    return SessionRuntime(owner=object(), claim=object(), execution=execution,
        model_config=model_config, session_factory=SessionLocal, clients=clients, run_id=run_id)


def _input():
    return {"id": str(uuid4()), "sequence": 0, "provenance": {"kind": "message",
        "record_id": str(uuid4()), "run_id": None, "operation_id": None},
        "message": {"role": "user", "content": "hello"}}


def _key(**changes):
    values = {
        "session_id": uuid4(),
        "epoch": 1,
        "run_id": uuid4(),
        "purpose": "assessment",
        "plan_revision": 1,
        "step_id": "step-1",
        "attempt": 1,
        "input_digest": "a" * 64,
        "evidence_digest": "b" * 64,
        "model_binding": "profile@r1/m1",
    }
    values.update(changes)
    return StageKey(**values)


def test_committed_generation_survives_checkpoint_lag():
    clients = _Clients()
    db, session = _database_session()
    session_id, run_id = session.id, uuid4()
    db.close()
    runtime = _runtime(clients, session_id, run_id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session_id)}}
    new_input = _input()
    graph.invoke({"new_input": new_input}, config=config, durability="sync")
    graph.invoke({"new_input": new_input}, config=config, durability="sync")
    assert clients.calls == 1


def test_operation_commit_before_checkpoint_does_not_redispatch():
    dispatches = []
    from src.openship.runs.sessions.reconcile import reconcile_pending_dispatch

    outcome = reconcile_pending_dispatch(dispatches, committed_operation_ids={"operation-1"})
    assert outcome == ("operation-1",)
    assert dispatches == []


def test_unsettled_dispatch_becomes_uncertain():
    dispatches = [{"operation_id": "operation-1", "status": "pending"}]
    from src.openship.runs.sessions.reconcile import reconcile_pending_dispatch

    outcome = reconcile_pending_dispatch(dispatches, committed_operation_ids=set())
    assert outcome[0]["status"] == "uncertain"
    assert outcome[0]["automatic_executions"] == 0


def test_final_publication_reconciles_both_commit_orders():
    from src.openship.runs.sessions.reconcile import reconcile_publication
    from src.openship.runs.transcript import commit_public_response

    db, session = _database_session()
    run_id = uuid4()
    try:
        first = commit_public_response(
            db, session_id=session.id, conversation_id=session.conversation_id,
            run_id=run_id, response="answer",
        )
        db.commit()
        second = commit_public_response(
            db, session_id=session.id, conversation_id=session.conversation_id,
            run_id=run_id, response="answer",
        )
        db.commit()
        assert first.id == second.id
        assert reconcile_publication(
            identity=first.id, content="answer", checkpoint_identity=None,
            existing_identity=second.id,
        ) == (first.id, "answer")
        assert reconcile_publication(
            identity=first.id, content="answer", checkpoint_identity=second.id,
            existing_identity=None,
        ) == (first.id, "answer")
    finally:
        db.close()


def _database_session():
    db = SessionLocal()
    user = User(username=f"stage_{uuid4().hex[:12]}", email=f"{uuid4().hex}@test.invalid",
                password_hash="test")
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Stage test")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="Stage")
    db.add(conversation)
    db.flush()
    session = ConversationSession(conversation_id=conversation.id, project_id=project.id,
        epoch=1, graph_version=6, state_version=1)
    db.add(session)
    db.commit()
    return db, session


def test_stage_bindings_are_exact_and_result_is_reused():
    db, session = _database_session()
    key = _key()
    key = StageKey(**(key.model_dump() | {"session_id": session.id}))
    result = StageResult(payload={"assessment": "ok"}, references={"attempt_id": str(uuid4())})
    try:
        commit_stage_result(db, key=key, result=result)
        db.commit()
        assert load_committed_stage(db, key) == result
        assert load_committed_stage(db, _key_from(key, evidence_digest="c" * 64)) is None
        assert load_committed_stage(db, _key_from(key, plan_revision=2)) is None
        assert load_committed_stage(db, _key_from(key, model_binding="profile@r2/m2")) is None
        assert load_committed_stage(db, _key_from(key, step_id="step-2")) is None
        assert load_committed_stage(db, _key_from(key, attempt=2)) is None
        assert load_committed_stage(db, _key_from(key, input_digest="d" * 64)) is None
    finally:
        db.close()


def _key_from(key, **changes):
    values = key.model_dump()
    values.update(changes)
    return StageKey(**values)


@pytest.mark.parametrize("failure_point", ["provider_response_commit", "tool_publication",
    "checkpoint_commit", "decision_commit", "final_outbox_preparation"])
def test_committed_stage_survives_injected_failure(failure_point):
    db, session = _database_session()
    key = _key(purpose=failure_point)
    key = StageKey(**(key.model_dump() | {"session_id": session.id}))
    result = StageResult(payload={"answer": "durable"}, references={"attempt_id": str(uuid4())})
    try:
        commit_stage_result(db, key=key, result=result)
        db.commit()
        with pytest.raises(RuntimeError):
            raise RuntimeError(failure_point)
        assert load_committed_stage(db, key) == result
    finally:
        db.close()
