from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.database.session import SessionLocal
from src.openship.events.service import append_event
from src.openship.providers.attempts import DatabaseAttemptRecorder
from src.openship.providers.contracts import ChatMessage, RunLimits, pin_profile
from src.openship.providers.errors import ProviderError
from src.openship.runs.conversation_graph import (
    _generation_stage_key,
    build_conversation_graph,
)
from src.openship.runs.models import Event, Outbox, ProviderAttempt, Run
from src.openship.runs.sessions.history import append_session_entry
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionEntry,
    SessionStageRecord,
)
from src.openship.runs.sessions.runtime import SessionRuntime
from src.openship.runs.sessions.stages import (
    StageKey,
    StageResult,
    commit_stage_result,
    load_committed_stage,
    mark_uncommitted_generation_dispositions,
)
from src.openship.runs.sessions.state import ConversationEntry, EntryProvenance
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.workspace.models import Project


class _Clients:
    def __init__(self, answer="saved answer\nBasis: conversational", publish=None):
        self.calls = 0
        self.answer_text = answer
        self.publish_call = publish

    def interpret(self, request):
        # The interpretation leg answers with the maintained assessment
        # envelope; the stage decides what the turn means.
        return json.dumps(
            {
                "assessment": {
                    "classification": "informational",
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
        self.calls += 1
        return self.answer_text

    def publish(self, response):
        if self.publish_call:
            return self.publish_call(response)
        return None


class _FailAfterStageSaver(InMemorySaver):
    def __init__(self, session_id):
        super().__init__()
        self.session_id = session_id
        self.failed = False

    def put(self, config, checkpoint, metadata, new_versions):
        db = SessionLocal()
        try:
            has_stage = db.query(SessionStageRecord).filter(
                SessionStageRecord.session_id == self.session_id
            ).count() > 0
        finally:
            db.close()
        if has_stage and not self.failed:
            self.failed = True
            raise RuntimeError("checkpoint write injected")
        return super().put(config, checkpoint, metadata, new_versions)


class _FailPublication:
    def __call__(self, response):
        raise RuntimeError("publication injected")


def _runtime(clients, session_id, run_id, *, context_bytes=10000, session_factory=SessionLocal):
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
        limits=RunLimits(max_output_tokens=32, max_context_bytes=context_bytes))
    return SessionRuntime(owner=object(), claim=object(), execution=execution,
        model_config=model_config, session_factory=session_factory, clients=clients, run_id=run_id)


def _input(content="hello"):
    return {"id": str(uuid4()), "sequence": 0, "provenance": {"kind": "message",
        "record_id": str(uuid4()), "run_id": None, "operation_id": None},
        "message": {"role": "user", "content": content}}


def _generation_stage_rows(db, session_id):
    """The committed generation-stage rows for one session.

    The one graph commits two stage identities per turn now: the interpretation
    and the generation answer. The generation leg is named by what its result
    carries - the answer text - never by a row count that would answer for the
    interpretation stage too.
    """
    rows = []
    for row in db.query(SessionStageRecord).filter(
        SessionStageRecord.session_id == session_id
    ).all():
        payload = StageResult.model_validate_json(row.result_reference).payload
        if "text" in payload:
            rows.append(row)
    return rows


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
    run = Run(conversation_id=conversation.id, project_id=project.id, status="running",
        kind="chat", graph_version=6, fence=1)
    db.add(run)
    db.flush()
    session = ConversationSession(conversation_id=conversation.id, project_id=project.id,
        epoch=1, graph_version=6, state_version=1, owner_run_id=run.id, owner_fence=1)
    db.add(session)
    db.commit()
    return db, session, run, conversation


def _key(session, run, **changes):
    values = {
        "session_id": session.id,
        "epoch": session.epoch,
        "run_id": run.id,
        "purpose": "generation",
        "plan_revision": 0,
        "step_id": "ordinary-answer",
        "attempt": 1,
        "input_digest": "a" * 64,
        "evidence_digest": "b" * 64,
        "model_binding": "profile@r1/m1",
    }
    values.update(changes)
    return StageKey(**values)


def test_committed_generation_survives_checkpoint_lag():
    clients = _Clients()
    db, session, run, conversation = _database_session()
    _seed_admitted(db, run, conversation)
    session_id, run_id = session.id, run.id
    db.close()
    runtime = _runtime(clients, session_id, run_id)
    saver = _FailAfterStageSaver(session_id)
    graph = build_conversation_graph(saver, runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session_id)}}
    new_input = _input()
    with pytest.raises(RuntimeError, match="checkpoint write injected"):
        graph.invoke({"new_input": new_input}, config=config, durability="sync")
    checkpoint = graph.get_state(config).values
    graph.invoke(
        {
            "invocation_mode": "recover",
            "cursor": checkpoint.get("cursor") or {"stage": "answer"},
            "active_run_id": str(run_id),
            "entries": checkpoint.get("entries", ()),
        },
        config=config,
        durability="sync",
    )
    assert clients.calls == 1


def test_operation_commit_before_checkpoint_does_not_redispatch():
    # Production operation dispatch wiring is deferred to Task 11.
    from src.openship.runs.sessions.reconcile import (
        DispatchRecord,
        reconcile_pending_dispatch,
    )

    committed, pending, terminal, orphan = uuid4(), uuid4(), uuid4(), uuid4()
    dispatches = tuple(DispatchRecord(operation_id=identity, status=status) for identity, status in (
        (committed, "pending"), (pending, "dispatched"), (terminal, "failed")))
    outcome = reconcile_pending_dispatch(
        dispatches, committed_operation_ids={committed, orphan}
    )
    assert outcome.committed == (committed,)
    assert outcome.uncertain == (pending,)
    assert outcome.preserved == (terminal,)
    assert outcome.automatic_executions == 0
    assert outcome.dispatches == dispatches


def test_final_publication_reconciles_both_commit_orders():
    from src.openship.runs.sessions.reconcile import reconcile_publication
    from src.openship.runs.transcript import commit_public_response

    db, session, run, conversation = _database_session()
    try:
        committed_message = commit_public_response(db, session_id=session.id,
            conversation_id=session.conversation_id, run_id=run.id, response="answer")
        db.commit()
        message_first = reconcile_publication(content="answer", checkpoint_identity=None,
            existing_identity=committed_message.id)
        checkpoint_first = reconcile_publication(content="answer",
            checkpoint_identity=committed_message.id, existing_identity=None)
        reconciled = commit_public_response(db, session_id=session.id,
            conversation_id=session.conversation_id, run_id=run.id, response=message_first.content)
        append_event(db, conversation.id, run.id, "test.response.published",
            {"message_id": str(reconciled.id)})
        db.commit()
        assert message_first.identity == checkpoint_first.identity == reconciled.id
        assert message_first.created is False and checkpoint_first.created is True
        assert db.query(Message).filter(Message.id == reconciled.id).count() == 1
        assert db.query(SessionEntry).filter(SessionEntry.id == reconciled.id).count() == 1
        assert db.query(Event).filter_by(run_id=run.id, type="test.response.published").count() == 1
        assert db.query(Outbox).filter_by(run_id=run.id, type="test.response.published").count() == 1
    finally:
        db.close()


def _seed_admitted(db, run, conversation):
    """Land the admitted turn the shared stage catalog reads, as admission does.

    The interpretation stage plans over the durable receipt, so a lane that
    drives it seeds the run's user message the way inbox admission landed it.
    """
    db.add(Message(conversation_id=conversation.id, run_id=run.id,
        role="user", content="hello"))
    db.commit()


def test_committed_stage_survives_injected_failure(monkeypatch):
    db, session, run, conversation = _database_session()
    _seed_admitted(db, run, conversation)
    clients = _Clients(publish=_FailPublication())
    runtime = _runtime(clients, session.id, run.id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session.id)}}
    with pytest.raises(RuntimeError, match="publication injected"):
        graph.invoke({"new_input": _input()}, config=config, durability="sync")
    assert len(_generation_stage_rows(db, session.id)) == 1, (
        "the committed generation stage survived the injected publication failure"
    )
    assert (
        db.query(SessionStageRecord)
        .filter(SessionStageRecord.session_id == session.id)
        .count()
        == 4
    ), "the turn's four stage identities (interpretation receipt, interpretation, answer receipt, generation) all stayed"
    assert clients.calls == 1
    db.close()


def test_final_outbox_preparation_failure_reconciles_committed_message(monkeypatch):
    from src.openship.runs.sessions.reconcile import reconcile_publication
    from src.openship.runs.transcript import commit_public_response

    db, session, run, conversation = _database_session()
    session_id, run_id = session.id, run.id
    conversation_id = conversation.id
    user_message = Message(
        id=uuid4(), conversation_id=conversation_id, run_id=run_id,
        role="user", content="hello",
    )
    db.add(user_message)
    db.flush()
    user_message_id = user_message.id
    append_session_entry(
        db, session_id=session_id, stable_id=f"message:{user_message.id}",
        provenance="message", reference_type="message", reference_id=user_message.id,
        entry_id=user_message.id,
    )
    db.commit()
    db.close()

    def publish(response):
        with SessionLocal() as publication_db:
            entry = commit_public_response(
                publication_db,
                session_id=session_id,
                conversation_id=conversation_id,
                run_id=run_id,
                response=response,
            )
            publication_db.commit()
            return entry

    runtime = _runtime(_Clients(publish=publish), session_id, run_id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session_id)}}
    result = graph.invoke(
        {"new_input": {
        "id": str(user_message_id),
        "sequence": 0,
        "provenance": {"kind": "message", "record_id": str(user_message_id),
                "run_id": None, "operation_id": None},
            "message": {"role": "user", "content": "hello"},
        }},
        config=config,
        durability="sync",
    )
    identity = result["published_entry_id"]
    identity_uuid = UUID(identity)

    from src.openship.messaging import outbox

    def fail_enqueue(*args, **kwargs):
        raise RuntimeError("outbox preparation injected")

    with monkeypatch.context() as injected:
        injected.setattr(outbox, "enqueue_event", fail_enqueue)
        with SessionLocal() as event_db:
            with pytest.raises(RuntimeError, match="outbox preparation injected"):
                append_event(event_db, conversation_id, run_id, "test.response.published",
                    {"message_id": identity})
            event_db.rollback()

    with SessionLocal() as reconcile_db:
        event_db_message = reconcile_db.get(Message, identity_uuid)
        reconciled = reconcile_publication(
            content=result["assistant_response"],
            checkpoint_identity=identity_uuid,
            existing_identity=event_db_message.id,
        )
        assert reconciled.created is False
        assert reconcile_db.query(Event).filter_by(run_id=run_id).count() == 0
        assert reconcile_db.query(Outbox).filter_by(run_id=run_id).count() == 0
        append_event(reconcile_db, conversation_id, run_id, "test.response.published",
            {"message_id": identity})
        reconcile_db.commit()
        assert reconcile_db.query(Message).filter_by(id=identity_uuid).count() == 1
        assert reconcile_db.query(SessionEntry).filter_by(id=identity_uuid).count() == 1
        assert reconcile_db.query(Event).filter_by(run_id=run_id).count() == 1
        assert reconcile_db.query(Outbox).filter_by(run_id=run_id).count() == 1


def test_decision_commit_failure_does_not_dispatch_generation():
    db, session, run, _ = _database_session()

    class RejectDecision(_Clients):
        @staticmethod
        def validate_decision(request_id, decision):
            raise RuntimeError("decision commit injected")

    clients = RejectDecision()
    runtime = _runtime(clients, session.id, run.id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session.id)}}
    parked = graph.invoke(
        {"new_input": _input(), "committed_request": {"request_id": str(uuid4())}},
        config=config,
        durability="sync",
    )
    assert parked["__interrupt__"]
    with pytest.raises(RuntimeError, match="decision commit injected"):
        graph.invoke(Command(resume={"request_id": parked["cursor"]["request_id"]}),
            config=config, durability="sync")
    assert clients.calls == 0
    assert db.query(SessionStageRecord).filter_by(session_id=session.id).count() == 0
    assert db.query(ProviderAttempt).filter_by(run_id=run.id).count() == 0
    db.close()


def test_provider_response_commit_failure_disposes_charged_attempt(monkeypatch):
    from src.openship.runs.sessions import stages
    from tests.conftest import profile_spec

    db, session, run, conversation = _database_session()
    _seed_admitted(db, run, conversation)
    session_id, run_id = session.id, run.id
    db.close()
    recorder = DatabaseAttemptRecorder(SessionLocal, run_id, 1, commit_each=True)

    class RecorderClient:
        last_attempt_id = None

        def interpret(self, request):
            # The interpretation leg answers the stage's own question; it pays
            # no attempt, so the attempt accounting below stays the generation's.
            return json.dumps(
                {
                    "assessment": {
                        "classification": "informational",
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
            self.last_attempt_id = recorder.start(
                pin_profile(profile_spec("primary-fixture")), reason="initial"
            )
            recorder.finish(self.last_attempt_id, "succeeded")
            return "answer\nBasis: conversational"

    original_commit = stages.commit_stage_result
    fail_once = True

    def fail_provider_response_commit(*args, **kwargs):
        nonlocal fail_once
        if fail_once and kwargs["key"].purpose == "generation":
            fail_once = False
            raise RuntimeError("provider response commit injected")
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(stages, "commit_stage_result", fail_provider_response_commit)
    clients = RecorderClient()
    runtime = _runtime(clients, session_id, run_id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session_id)}}
    new_input = _input()
    with pytest.raises(RuntimeError, match="provider response commit injected"):
        graph.invoke({"new_input": new_input}, config=config, durability="sync")
    checkpoint = graph.get_state(config).values
    graph.invoke(
        {
            "invocation_mode": "recover",
            "cursor": checkpoint.get("cursor") or {"stage": "answer"},
            "active_run_id": str(run_id),
            "entries": checkpoint.get("entries", ()),
        },
        config=config,
        durability="sync",
    )
    with SessionLocal() as verify:
        attempts = verify.query(ProviderAttempt).filter_by(run_id=run_id).order_by(
            ProviderAttempt.ordinal
        ).all()
        assert len(attempts) == 2
        assert attempts[0].outcome == "failed"
        assert attempts[0].error_code == "response_not_committed"
        assert attempts[0].usage is None
        assert attempts[1].outcome == "succeeded"
        [stage] = _generation_stage_rows(verify, session_id)
        assert StageResult.model_validate_json(stage.result_reference).references[
            "attempt_id"
        ] == str(attempts[1].id)


def test_stage_bindings_are_exact_and_result_is_reused():
    db, session, run, _ = _database_session()
    key = _key(session, run)
    result = StageResult(payload={"assessment": "ok"}, references={"attempt_id": str(uuid4())})
    try:
        commit_stage_result(db, key=key, result=result)
        db.commit()
        assert load_committed_stage(db, key) == result
        assert load_committed_stage(db, _key(session, run, evidence_digest="c" * 64)) is None
        assert load_committed_stage(db, _key(session, run, plan_revision=2)) is None
        assert load_committed_stage(db, _key(session, run, model_binding="profile@r2/m2")) is None
        assert load_committed_stage(db, _key(session, run, step_id="step-2")) is None
        assert load_committed_stage(db, _key(session, run, attempt=2)) is None
        assert load_committed_stage(db, _key(session, run, input_digest="d" * 64)) is None
    finally:
        db.close()


def test_prior_committed_generation_attempt_is_not_relabelled():
    db, session, run, _ = _database_session()
    first, second, unsettled = uuid4(), uuid4(), uuid4()
    try:
        for attempt_id, ordinal in ((first, 1), (second, 2), (unsettled, 3)):
            db.add(ProviderAttempt(id=attempt_id, run_id=run.id, ordinal=ordinal, fence=1,
                profile_id="p", profile_revision="r", adapter="openai", requested_model="m",
                outcome="succeeded", reserved_total_tokens=40, usage='{"total_tokens":12}'))
        for attempt_id, ordinal in ((first, 1), (second, 2)):
            stage_key = _key(session, run, attempt=ordinal, step_id=f"step-{ordinal}")
            commit_stage_result(db, key=stage_key, result=StageResult(
                payload={"text": f"answer-{ordinal}"},
                references={"attempt_id": str(attempt_id)}))
        db.commit()
        assert mark_uncommitted_generation_dispositions(db, session_id=session.id, run_id=run.id) == 1
        db.commit()
        assert db.get(ProviderAttempt, first).outcome == "succeeded"
        assert db.get(ProviderAttempt, first).error_code is None
        assert db.get(ProviderAttempt, second).outcome == "succeeded"
        assert db.get(ProviderAttempt, second).error_code is None
        assert db.get(ProviderAttempt, unsettled).outcome == "failed"
        assert db.get(ProviderAttempt, unsettled).error_code == "response_not_committed"
        assert db.get(ProviderAttempt, unsettled).usage == '{"total_tokens":12}'
        assert db.get(ProviderAttempt, unsettled).reserved_total_tokens == 40
    finally:
        db.close()


def test_overflow_is_refused_without_publication():
    db, session, run, conversation = _database_session()
    # The admitted turn is durable before the stage runs; the overflow refusal
    # is what lands nothing beyond it.
    _seed_admitted(db, run, conversation)
    clients = _Clients()
    runtime = _runtime(clients, session.id, run.id, context_bytes=20)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    with pytest.raises(ProviderError) as raised:
        graph.invoke({"new_input": _input("too large" * 100)},
            config={"configurable": {"thread_id": str(session.id)}}, durability="sync")
    assert raised.value.code == "context_limit_exceeded"
    assert clients.calls == 0
    assert (
        db.query(Message).filter(Message.conversation_id == conversation.id).count() == 1
    ), "only the admitted turn is on the ledger: the overflow published nothing"
    assert db.query(SessionEntry).filter(SessionEntry.session_id == session.id).count() == 0
    assert (
        db.query(SessionStageRecord).filter(SessionStageRecord.session_id == session.id).count()
        == 0
    ), (
        "the overflow refuses while building the stage context, so not even the "
        "stage-input receipt is committed: the refusal lands no stage row at all"
    )
    assert _generation_stage_rows(db, session.id) == []
    db.close()


def test_stage_capture_requires_session_factory():
    db, session, run, _ = _database_session()
    runtime = _runtime(_Clients(), session.id, run.id, session_factory=None)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    with pytest.raises(ProviderError) as raised:
        graph.invoke({"new_input": _input()},
            config={"configurable": {"thread_id": str(session.id)}}, durability="sync")
    assert raised.value.code == "configuration_error"
    db.close()


def test_generation_digest_stable_across_resume_and_recover():
    db, session, run, _conversation = _database_session()
    runtime = _runtime(_Clients(), session.id, run.id)
    user = ConversationEntry(
        id=uuid4(),
        sequence=0,
        provenance=EntryProvenance(kind="message", record_id=uuid4()),
        message=ChatMessage(role="user", content="input"),
    )
    public_assistant = ConversationEntry(
        id=uuid4(),
        sequence=1,
        provenance=EntryProvenance(kind="message", record_id=uuid4(), run_id=run.id),
        message=ChatMessage(role="assistant", content="answer"),
    )
    transcript_assistant = public_assistant.model_copy(
        update={
            "id": uuid4(),
            "provenance": public_assistant.provenance.model_copy(
                update={"kind": "transcript", "record_id": uuid4()}
            ),
        }
    )
    try:
        original = _generation_stage_key((user,), runtime)
        resumed = _generation_stage_key((user, public_assistant), runtime)
        recovered = _generation_stage_key((user, transcript_assistant), runtime)
        assert original.identity == resumed.identity == recovered.identity
    finally:
        db.close()


def test_database_attempt_reference_is_persisted_in_generation_stage():
    from tests.conftest import profile_spec

    db, session, run, conversation = _database_session()
    _seed_admitted(db, run, conversation)
    session_id, run_id = session.id, run.id
    db.close()
    recorder = DatabaseAttemptRecorder(SessionLocal, run_id, 1, commit_each=True)

    class RecorderClient:
        last_attempt_id = None

        def interpret(self, request):
            # The interpretation leg pays no attempt: the attempt this case pins
            # is the generation's, and it stays the only one charged.
            return json.dumps(
                {
                    "assessment": {
                        "classification": "informational",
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
            self.last_attempt_id = recorder.start(
                pin_profile(profile_spec("primary-fixture")), reason="initial"
            )
            recorder.finish(self.last_attempt_id, "succeeded")
            return "answer\nBasis: conversational"

    runtime = _runtime(RecorderClient(), session_id, run_id)
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=lambda: runtime)
    graph.invoke(
        {"new_input": _input()},
        config={"configurable": {"thread_id": str(session_id)}},
        durability="sync",
    )
    with SessionLocal() as verify:
        [stage] = _generation_stage_rows(verify, session_id)
        attempt = verify.query(ProviderAttempt).filter_by(run_id=run_id).one()
        assert StageResult.model_validate_json(stage.result_reference).references[
            "attempt_id"
        ] == str(attempt.id)


def test_malformed_committed_stage_fails_closed():
    db, session, run, _ = _database_session()
    key = _key(session, run)
    db.add(SessionStageRecord(session_id=session.id, stage_key=key.identity,
        digest=key.identity, result_reference=""))
    db.commit()
    try:
        with pytest.raises(ValueError, match="committed session stage is malformed"):
            load_committed_stage(db, key)
    finally:
        db.close()


def test_unsettled_dispatch_becomes_uncertain(monkeypatch):
    """A dispatch the ledger never settled is uncertainty, never a re-dispatch.

    Task 1 removes the bridge whose crashed sandbox leg used to commit this
    operation; the unsettled ledger situation is seeded directly - one
    admitted operation with no live claim. Every claim below is carried by
    the maintained reconcile doors, which read only what this seeding wrote:
    the reconciliation keeps the charged attempt accounted without paying
    for it again, and nothing new joins the ledger.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.sessions.reconcile import (
        DispatchRecord,
        operation_dispatch_status,
        reconcile_pending_dispatch,
    )
    from src.openship.runs.tasks.allowances import TaskWorkReservation
    from src.openship.runs.tasks.models import TaskRepairCycle, TaskStepAttempt
    from tests.conftest import TestSessionLocal
    from tests.test_v6_checkpoint_b_qualification import (
        _ledger_reading,
        _v6_worker_lane,
    )

    lane, _gateway, _seen, worker = _v6_worker_lane(monkeypatch, crash=True)
    # Task 1 removes the bridge whose crashed sandbox leg used to commit this
    # operation; the unsettled ledger situation is seeded directly - one
    # admitted operation with no live claim. Every claim below is carried by
    # the maintained reconcile doors, which read only what this seeding wrote.
    dispatch = uuid4()
    with TestSessionLocal() as db:
        db.add(
            ToolOperation(
                id=dispatch,
                run_id=lane["run_id"],
                project_id=lane["project_id"],
                conversation_id=lane["conversation_id"],
                principal_id=lane["user_id"],
                logical_call_id="analyze-1",
                capability_id="python_execute",
                capability_version="1",
                manifest_digest="0" * 64,
                arguments_json="{}",
                arguments_digest="0" * 64,
                request_digest="0" * 64,
                configuration_revision="0" * 64,
                execution_bundle_digest="0" * 64,
                status="admitted",
            )
        )
        db.commit()
    try:
        worker.process_job(lane["claim"])
    finally:
        worker.engine.dispose()

    with TestSessionLocal() as before:
        rows = before.query(ToolOperation).filter_by(run_id=lane["run_id"]).all()
        ledger_before = _ledger_reading(before, lane["task_id"])
    assert len(rows) == 1 and rows[0].id == dispatch
    assert rows[0].status == "admitted"

    mapped = tuple(
        DispatchRecord(operation_id=row.id, status=operation_dispatch_status(row.status))
        for row in rows
    )
    outcome = reconcile_pending_dispatch(mapped, committed_operation_ids=set())
    assert outcome.automatic_executions == 0
    assert outcome.uncertain == (dispatch,)
    assert outcome.committed == () and outcome.preserved == ()
    assert outcome.dispatches == mapped

    # Reconciling writes nothing: no second operation, no re-charge, and the
    # one charged attempt stays settled exactly once with nothing left open.
    with TestSessionLocal() as after:
        rows_after = after.query(ToolOperation).filter_by(run_id=lane["run_id"]).all()
        open_after = after.query(TaskWorkReservation).filter_by(task_id=lane["task_id"]).all()
        ledger_after = _ledger_reading(after, lane["task_id"])
        attempt_rows = after.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        cycle_rows = after.query(TaskRepairCycle).filter_by(task_id=lane["task_id"]).all()
    assert len(rows_after) == 1, "the unsettled dispatch was never repeated"
    assert rows_after[0].status == "admitted"
    assert open_after == [] and ledger_after["rows"] == [], "no charge stayed open"
    assert ledger_after["consumed"] == ledger_before["consumed"], "nothing re-charged"
    assert attempt_rows == [], "nothing repaired an unsettled dispatch"
    assert len(cycle_rows) == 1, "no repair cycle joined the ledger"


def test_checkpoint_lag_between_operation_and_publication_publishes_once(monkeypatch):
    """Operation committed, checkpoint lost, publication replayed: one each.

    The lane's task dispatch goes through the maintained graph's own node
    bodies and real admission; the conversation episode then goes through the
    maintained graph with a saver that fails its write AFTER the committed
    stage, the crash order Checkpoint B names. Replaying reuses the committed
    answer and publishes exactly one public response identity.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.sessions.reconcile import (
        DispatchRecord,
        operation_dispatch_status,
        reconcile_pending_dispatch,
    )
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.transcript import commit_public_response
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import _lane_invocation, _lane_state
    from tests.test_v6_checkpoint_b_qualification import _v6_worker_lane

    lane, _gateway, _seen, _worker = _v6_worker_lane(monkeypatch, crash=False)
    from src.openship.runs.task_graph import build_task_graph
    from tests.test_task_allowances_v6 import _LaneGateway

    graph = build_task_graph(
        None,
        gateway_factory=lambda: _LaneGateway(lane=lane, probe=[]),
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    graph.builder.nodes["dispatch"].runnable.invoke({**state, "cursor": step_out["cursor"]})
    with TestSessionLocal() as db:
        dispatched = db.query(ToolOperation).filter_by(run_id=lane["run_id"]).all()
    assert len(dispatched) == 1, "the maintained dispatch committed one operation"
    committed_operation_ids = {row.id for row in dispatched}

    session_id, run_id = lane["session_id"], lane["run_id"]
    published = []

    def publish(response):
        with TestSessionLocal() as publication_db:
            entry = commit_public_response(
                publication_db,
                session_id=session_id,
                conversation_id=lane["conversation_id"],
                run_id=run_id,
                response=response,
            )
            publication_db.commit()
            published.append(entry.id)
            return entry

    clients = _Clients(answer="saved answer\nBasis: conversational", publish=publish)
    runtime = _runtime(clients, session_id, run_id)
    saver = _FailAfterStageSaver(session_id)
    episode = build_conversation_graph(saver, runtime_factory=lambda: runtime)
    config = {"configurable": {"thread_id": str(session_id)}}
    with pytest.raises(RuntimeError, match="checkpoint write injected"):
        episode.invoke({"new_input": _input()}, config=config, durability="sync")
    checkpoint = episode.get_state(config).values
    episode.invoke(
        {
            "invocation_mode": "recover",
            "cursor": checkpoint.get("cursor") or {"stage": "answer"},
            "active_run_id": str(run_id),
            "entries": checkpoint.get("entries", ()),
        },
        config=config,
        durability="sync",
    )

    assert clients.calls == 1, "the replay reused the committed answer"
    assert len(published) == 1, "the crash order published one response"
    identity = published[0]
    with TestSessionLocal() as db:
        assistant = db.query(Message).filter_by(run_id=run_id, role="assistant").all()
        entries = db.query(SessionEntry).filter_by(session_id=session_id).filter(
            SessionEntry.reference_id == str(identity)
        ).all()
        operations = db.query(ToolOperation).filter_by(run_id=run_id).all()
        attempts = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert len(assistant) == 1 and assistant[0].id == identity
    assert len(entries) == 1
    assert len(operations) == 1, "the replayed episode dispatched nothing again"
    assert attempts and len(attempts) == 1, "one committed attempt, never two"

    settled = reconcile_pending_dispatch(
        tuple(
            DispatchRecord(
                operation_id=row.id, status=operation_dispatch_status(row.status)
            )
            for row in operations
        ),
        committed_operation_ids=committed_operation_ids,
    )
    assert settled.uncertain == (), "a committed dispatch is never uncertain"
    assert settled.committed == tuple(row.id for row in operations)
    assert settled.automatic_executions == 0

