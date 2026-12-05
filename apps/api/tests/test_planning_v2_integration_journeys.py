"""Planning-v2 integrated journeys: Tasks 1-14 qualified in one module.

Every leg enters through a maintained door (session admission, charge/settle,
verification, stage replay); the only synthesized parts are external transport
(model turns through the maintained turn contract, sandbox wire payloads,
injected checkpoint deaths). Legs that would need the absent Tasks 15-18/19/20
doors are recorded OPEN (see the unit report), never stubbed.
"""
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.contracts import ExecutionConfig
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.execution.python_publication import decode_python_report
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError
from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.inbox.assignment import assign_next_message
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.admission import (
    SessionAdmissionError,
    acquire_session_owner,
    admit_session_input,
    import_manual_outcome,
    release_session_owner,
)
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionEntry,
    SessionStageRecord,
)
from src.openship.runs.sessions.stages import StageResult
from src.openship.runs.task_graph import build_task_graph
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import read_progress, save_plan
from src.openship.runs.tasks.task_context import (
    TaskExecutionContext,
    current_task_context,
)
from src.openship.runs.tasks.v6_contracts import (
    EvidenceBinding,
    ExecutionConfigV6,
    NumericValueCriterion,
    TaskPlanV2,
    TaskStepV2,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    consume_repair_cycle_grant,
)
from src.openship.runs.tasks.v6_state import TaskCycleError, validate_attempt_cycle
from src.openship.runs.tasks.v6_verification import verify_step_v6
from src.openship.runs.tasks.verification import _stored_bytes
from src.openship.runs.worker import Worker
from src.openship.sandboxes import tool as sandbox_tool
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2 import sources, stages
from tests.sandboxes.test_python_tool import PythonLane
from tests.sandboxes.test_tool import REQUIREMENTS, Provider, enable_sandbox
from tests.test_conversation_graph import FakeClients, _durable_runtime_factory
from tests.test_conversation_graph import _input as _graph_input
from tests.test_python_failed_publication import _V6_FAILURE_SOURCE, _v6_failure_stream
from tests.test_python_repair_loop_v6 import (
    CORRECTED_LISTING,
    CORRECTED_PROGRAM,
    WRONG_MEAN_PROGRAM,
    ZERO_EXIT_LISTING,
    _journey_model_turn,
    _PublishingRepairGateway,
    _repair_model_turn,
    _widen_v6_loop_limits,
    _ZeroExitCriterionGateway,
)
from tests.test_session_admission import _v6_identity
from tests.test_session_stage_replay import (
    _Clients,
    _database_session,
    _FailAfterStageSaver,
    _runtime,
)
from tests.test_session_stage_replay import (
    _input as _stage_input,
)
from tests.test_task_allowances_v6 import (
    _dispatch_consumed,
    _lane_invocation,
    _lane_state,
    _v6_dispatch_lane,
    _v6_ledger,
)
from tests.test_task_input_bindings import _prior_run, _v6_task
from tests.test_task_verification_v6 import _store


def test_one_thread_spans_two_runs_with_one_session_identity():
    """Tasks 1/2/5/6: one session thread carries two admitted runs under
    one session identity, each run with its own rows and durable entries."""
    with TestSessionLocal() as db:
        user, _project, conversation, prior_run, _claim, session = _v6_identity(db)
        prior_run.status = "completed"
        db.commit()

        first_message = Message(
            conversation_id=conversation.id, role="user", content="first thread leg"
        )
        db.add(first_message)
        db.flush()
        run_1 = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=first_message.id,
            through_sequence=1,
        )
        db.commit()
        assert run_1.session_id == session.id

        run_1.status = "completed"
        db.query(RunJob).filter_by(run_id=run_1.id).one().lease_until = None
        db.commit()
        second_message = Message(
            conversation_id=conversation.id, role="user", content="second thread leg"
        )
        db.add(second_message)
        db.flush()
        run_2 = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=second_message.id,
            through_sequence=2,
        )
        db.commit()
        assert run_2.session_id == session.id
        assert run_2.id == run_1.id, (
            "one extending run_id for the thread: the second leg grows the same "
            "run row"
        )
        entries = (
            db.query(SessionEntry)
            .filter_by(session_id=session.id)
            .order_by(SessionEntry.sequence)
            .all()
        )
        assert [entry.sequence for entry in entries] == [0, 1]
        assert len({entry.reference_id for entry in entries}) == 2
        assert session.input_frontier == 2


def test_discuss_clarify_in_fifo_order_then_confirm_exact_plan():
    """Tasks 3/5/6: a live run's session refuses out-of-order admission
    (FIFO), a typed "yes" cannot consume an open plan confirmation, and
    the parked wait resumes only with its exact request id. The credential-free
    graph parks the wait and a settled resume pays nothing; the plan-execution
    leg is owned by the task-era gates."""
    with TestSessionLocal() as db:
        user, _project, conversation, run, claim, session = _v6_identity(db)
        acquire_session_owner(db, claim=claim)
        db.commit()

        late = Message(
            conversation_id=conversation.id, role="user", content="clarify first"
        )
        db.add(late)
        db.flush()
        with pytest.raises(
            SessionAdmissionError, match="already has an admitted execution"
        ):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=late.id,
                through_sequence=1,
            )
        db.rollback()
        assert session.input_frontier == 0

        decision = TaskDecisionRecord(
            task_id=uuid.uuid4(),
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            request_json="{}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state="open",
        )
        db.add(decision)
        db.flush()
        yes = Message(conversation_id=conversation.id, run_id=None, role="user",
                      content="yes")
        db.add(yes)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=yes.id,
                client_request_id=str(uuid.uuid4()),
                request_digest="b" * 64,
                sequence=1,
                disposition=None,
                status="awaiting",
                request_json="{}",
            )
        )
        db.commit()
        assigned = assign_next_message(
            db,
            conversation_id=conversation.id,
            user_id=user.id,
            now=datetime.now(UTC),
        )
        assert assigned is not None
        assert assigned.disposition == "queued"
        assert assigned.run_id is None
        assert db.get(TaskDecisionRecord, decision.id).state == "open"
        db.rollback()

    clients = FakeClients([])
    runtime_factory = _durable_runtime_factory(clients, content="confirm the plan?")
    graph = build_conversation_graph(InMemorySaver(), runtime_factory=runtime_factory)
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    request_id = str(uuid.uuid4())
    parked = graph.invoke(
        {
            "new_input": _graph_input("confirm the plan?", 0),
            "committed_request": {"request_id": request_id},
        },
        config=config,
        durability="sync",
    )
    assert parked["__interrupt__"]
    assert clients.requests == []

    # The wait is durable only through the ledger, so the graph run's own lane
    # carries the task shell, its binding and the one committed command.
    lane_run_id = runtime_factory().run_id
    with TestSessionLocal() as db:
        lane_run = db.get(Run, lane_run_id)
        lane_conversation = db.get(Conversation, lane_run.conversation_id)
        task = TaskRecord(
            run_id=lane_run_id,
            project_id=lane_run.project_id,
            conversation_id=lane_run.conversation_id,
            initiator_id=lane_conversation.user_id,
            graph_version=6,
        )
        db.add(task)
        db.flush()
        db.add(TaskRunBinding(task_id=task.id, run_id=lane_run_id))
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=lane_run_id,
            request_id=uuid.UUID(request_id),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            request_json="{}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state="open",
            schema_version=2,
        )
        db.add(decision)
        db.flush()
        db.add(
            TaskDecisionCommandRecord(
                task_id=task.id,
                run_id=lane_run_id,
                decision_id=decision.id,
                client_request_id=uuid.uuid4(),
                request_id=uuid.UUID(request_id),
                action="stop_task",
                plan_revision=int(task.current_revision),
                expected_digest="a" * 64,
                result_json="{}",
                schema_version=2,
            )
        )
        db.commit()

    resumed = graph.invoke(
        Command(resume={"request_id": request_id}),
        config=config,
        durability="sync",
    )
    assert not resumed.get("__interrupt__")
    assert resumed["cursor"] is None
    assert resumed["assistant_response"] == (
        "The task was stopped: no further step ran and nothing was changed."
    )
    assert clients.requests == []


@pytest.mark.asyncio
async def test_admitted_prior_artifact_drives_a_task_step(monkeypatch, tmp_path):
    """Tasks 8/10/12: a prior run's published artifact is pinned as the
    step's input; the tool stages exactly those bytes under the owner,
    while a listing-name-only call reaches nothing."""
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    lane = PythonLane(tmp_path)
    staged: list = []
    original_prepare = sandbox_tool.prepare_execution

    def observe_prepare(*args, **kwargs):
        prepared = original_prepare(*args, **kwargs)
        staged.append(prepared.inputs)
        return prepared

    monkeypatch.setattr(sandbox_tool, "prepare_execution", observe_prepare)
    task = _v6_task(lane, monkeypatch)
    producer = _prior_run(lane)
    artifact_bytes = stages.OBSERVATION_CSV_BYTES
    artifact = lane.store_artifact(artifact_bytes)
    artifact.originating_run_id = producer.id
    lane.db.commit()
    reference = ArtifactRef(
        id=artifact.id,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        media_type=artifact.media_type,
    )
    binding = bind_task_input(
        lane.db,
        claim=lane.claim,
        task_id=task.id,
        plan_revision=1,
        step_id="analyze",
        artifact=reference,
        purpose="data",
    )
    lane.db.commit()
    assert lane.db.get(TaskInputBinding, binding.id) is not None

    execution = ExecutionConfig(
        graph_kind="chat",
        graph_version=6,
        allowed_capabilities=(lane.ref,),
        selected_artifacts=(reference,),
    )
    lane.execution = execution
    lane.run.kind = "chat"
    lane.run.graph_version = 6
    lane.run.execution_configuration = execution.model_dump_json()
    lane.db.commit()

    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    provider.install(monkeypatch)

    pinned = await ToolGateway(lane.context().session_factory).execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="consumer:pinned-input",
        ref=lane.ref,
        arguments={
            "source": sources.CONSUMER_PROGRAM,
            "input_ids": {"observations.csv": str(artifact.id)},
            "parameters": {},
            "output_media": {},
        },
        inputs=(),
        task_step_context={
            "task_id": str(task.id),
            "step_id": "analyze",
            "plan_revision": 1,
        },
        control=InvocationControl(),
    )
    assert pinned.status == "succeeded", pinned.error
    assert staged == [{"observations.csv": artifact_bytes}]
    assert hashlib.sha256(
        staged[0]["observations.csv"]
    ).hexdigest() == artifact.sha256
    with lane.session_factory() as after:
        operation = after.get(ToolOperation, pinned.operation_id)
        refs = json.loads(operation.input_artifact_refs)
        assert operation.run_id == lane.run.id
        assert len(refs) == 1, (
            "the admitted call pins exactly the one input its step binds: the "
            "conversation-wide ready artifacts are visible to the extending run, "
            "but the call's own pins stay the step's own binding"
        )
        assert {ref["artifact"]["id"] for ref in refs} == {str(artifact.id)}, (
            "the pinned artifact IS the prior run's admitted artifact"
        )
        assert refs[0]["pin"]["binding_id"] == str(binding.id)

    name_only = await ToolGateway(lane.context().session_factory).execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="consumer:name-only",
        ref=lane.ref,
        arguments={
            "source": sources.LISTING_NAME_ONLY_PROGRAM,
            "parameters": {},
            "output_media": {},
        },
        inputs=(),
        task_step_context={
            "task_id": str(task.id),
            "step_id": "analyze",
            "plan_revision": 1,
        },
        control=InvocationControl(),
    )
    assert name_only.status == "failed", name_only.error
    assert (
        name_only.error.code == "task_input_authority_unavailable"
    ), "a name-only call reaches no pinned content"
    assert len(staged) == 1, "the refused call staged nothing"


def test_keyerror_then_v2_correction_then_independent_verification_then_end(
    monkeypatch, tmp_path
):
    """Tasks 9/10/11/13/14: retained KeyError evidence -> fresh assessment
    -> corrected v2 rows -> independent verification -> durable END."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _journey_model_turn(probe, lane, (_V6_FAILURE_SOURCE, CORRECTED_PROGRAM)),
    )
    published: dict = {}
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published=published,
        programs=(_V6_FAILURE_SOURCE, CORRECTED_PROGRAM),
        streams=(_v6_failure_stream(), CORRECTED_LISTING),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    # BEAT: the KeyError leg's FAILURE EVIDENCE is published and retained;
    # the attempt cites its own published report row.
    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    assert attempt_1.status == "failed" and attempt_1.finished_at is not None
    assert attempt_1.diagnostic_digest == report_row.sha256, (
        "the failure cites its own published report row"
    )
    assert "KeyError: 'temperature'" in _stored_bytes(report_row).decode("utf-8")

    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"
    assert "attempt ordinal is 2" in switch_out["cursor"]["awaiting"]

    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out2["cursor"]}
    )

    # The v2 plan revision the verify edge gates against, with its numeric
    # criterion bound to the artifact identities the corrected leg REALLY
    # published.
    numeric_criterion = NumericValueCriterion(
        criterion_id="mean-check",
        kind="numeric_value",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=published["averages"][0],
                expected_sha256=published["averages"][1],
            ),
            EvidenceBinding(
                kind="artifact",
                ref=published["inputs"][0],
                expected_sha256=published["inputs"][1],
            ),
        ),
        json_path=("mean",),
        csv_artifact_ref=published["inputs"][0],
        csv_column="value",
        csv_operation="mean",
        equality_filters=(("kind", "obs"),),
        absolute_tolerance=0.25,
    )
    plan_v2 = TaskPlanV2(
        revision=2,
        goal="Chart the supplied observations and report their averages.",
        summary="One analyze step charts the observations and reports their averages.",
        steps=(
            TaskStepV2(
                id="analyze",
                title="Chart the observations and report their averages",
                completion_criteria=(numeric_criterion,),
            ),
        ),
    )
    plan_json = plan_v2.model_dump_json()
    plan_digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
    with TestSessionLocal() as db:
        db.add(
            TaskPlanRecord(
                task_id=lane["task_id"],
                run_id=lane["run_id"],
                revision=2,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        task_row = db.get(TaskRecord, lane["task_id"])
        task_row.current_revision = 2
        task_row.digest = plan_digest
        db.commit()

    with TestSessionLocal() as db:
        passed_report = verify_step_v6(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
        )
    assert passed_report.plan_revision == 2
    assert passed_report.status == "passed"
    assert [(item.criterion_id, item.status) for item in passed_report.outcomes] == [
        ("mean-check", "passed")
    ], "the numeric criterion passes against the corrected published rows"

    switch_out2 = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out2["cursor"]}
    )
    assert switch_out2["cursor"]["next_action"] == "verify"
    assert switch_out2["cursor"]["action_step_id"] == "analyze"

    verify_out = graph.builder.nodes["verify"].runnable.invoke(
        {**state, "cursor": switch_out2["cursor"]}
    )
    final = verify_out["cursor"]
    assert "stopped" not in final
    assert final["verification_recorded"] == ["analyze"]
    assert final["verification_inspected"] == ["analyze"]

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        settled = _v6_ledger(db, lane["task_id"], run_id=lane["run_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
        allowance = db.get(TaskAllowanceRecord, lane["task_id"])
    assert task.status == "completed", "durable completion on the v6 write path"
    assert task.verified_steps_json == '["analyze"]'
    assert len(rows) == 2
    assert sorted(row.ordinal for row in rows) == [1, 2]
    assert {row.status for row in rows} == {"failed", "succeeded"}
    assert settled["rows"] == [], "every charge settled exactly once per attempt"
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    assert cycle.grant_id is None
    assert cycle.total_attempts == 3
    assert allowance.count == 1, "no continuation granted for one cycle"
    assert len(probe) == 4
    assert gateway.legs == 2


def test_restart_replays_committed_effects_without_generation():
    """Tasks 4/7: a checkpoint death after the committed stage survives
    restart by reusing the committed stage/ledger rows - never a second
    generation (asserted at the ledger and session row level)."""
    clients = _Clients()
    db, session, run, conversation = _database_session()
    # The admitted turn the shared stage catalog reads, landed as admission does.
    db.add(Message(conversation_id=conversation.id, run_id=run.id,
        role="user", content="summarize the workspace"))
    db.commit()
    try:
        runtime = _runtime(clients, session.id, run.id)
        graph = build_conversation_graph(
            _FailAfterStageSaver(session.id), runtime_factory=lambda: runtime
        )
        config = {"configurable": {"thread_id": str(session.id)}}
        with pytest.raises(RuntimeError, match="checkpoint write injected"):
            graph.invoke({"new_input": _stage_input("summarize the workspace")},
                         config=config, durability="sync")
        checkpoint = graph.get_state(config).values
        graph.invoke(
            {
                "invocation_mode": "recover",
                "cursor": checkpoint.get("cursor") or {"stage": "answer"},
                "active_run_id": str(run.id),
                "entries": checkpoint.get("entries", ()),
            },
            config=config,
            durability="sync",
        )
        # The one graph commits two stage identities per turn: the interpretation
        # and the generation answer. "Committed exactly once" is a claim about the
        # generation stage, so the rows are named by what their result carries.
        stage_rows = (
            db.query(SessionStageRecord).filter_by(session_id=session.id).all()
        )
        committed = [
            row
            for row in stage_rows
            if "text" in StageResult.model_validate_json(row.result_reference).payload
        ]
        assert len(committed) == 1, "the stage was committed exactly once"
        assert len(stage_rows) == 4, "the admitted receipts and both stage identities stayed committed"
        assert committed[0].stage_key == committed[0].digest
        assert clients.calls == 1, (
            "the restart reused the committed stage: no second generation"
        )
        recovered = graph.get_state(config).values
        assert len(recovered["entries"]) >= 2, "input stays durable across the death"
    finally:
        db.close()


def test_two_v6_tasks_share_context_not_authority(monkeypatch, tmp_path):
    """Tasks 2/5/12: two v6 tasks in one conversation share the context
    rows, while session authority transfers only through the owner door
    and each task's ledger stays its own."""
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _journey_model_turn(probe, lane, (CORRECTED_PROGRAM,)),
    )
    published: dict = {}
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=_store(monkeypatch, tmp_path),
        published=published,
        programs=(CORRECTED_PROGRAM,),
        streams=(CORRECTED_LISTING,),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    assert "stopped" not in dispatch_out["cursor"]

    lease = datetime.now(UTC) + timedelta(minutes=5)
    with TestSessionLocal() as db:
        # Authority is NOT shared while the first task owns the session.
        late = Message(
            conversation_id=lane["conversation_id"],
            role="user",
            content="companion task leg",
        )
        db.add(late)
        db.flush()
        with pytest.raises(
            SessionAdmissionError, match="already has an admitted execution"
        ):
            admit_session_input(
                db,
                user_id=lane["user_id"],
                conversation_id=lane["conversation_id"],
                message_id=late.id,
                through_sequence=1,
            )
        db.rollback()

        # Context IS shared: the same session row underlies both tasks.
        session = db.get(ConversationSession, lane["session_id"])
        assert session.conversation_id == lane["conversation_id"]

        # Transfer through the door only: finish A, release, then admit B.
        owner_a = acquire_session_owner(db, claim=lane["claim"])
        db.commit()
        run_a = db.get(Run, lane["run_id"])
        run_a.status = "completed"
        db.query(RunJob).filter_by(run_id=run_a.id).one().lease_until = None
        db.commit()
        release_session_owner(db, owner=owner_a, disposition="idle")
        db.commit()
        late2 = Message(
            conversation_id=lane["conversation_id"],
            role="user",
            content="companion task leg",
        )
        db.add(late2)
        db.flush()
        run_b = admit_session_input(
            db,
            user_id=lane["user_id"],
            conversation_id=lane["conversation_id"],
            message_id=late2.id,
            through_sequence=1,
        )
        db.commit()
        assert str(run_b.session_id) == str(lane["session_id"])
        assert run_b.id == run_a.id, (
            "one extending run_id for the lane: the companion admission grows the "
            "same run row"
        )
        job_b = db.query(RunJob).filter_by(run_id=run_b.id).one()
        job_b.fence = 1
        job_b.owner_id = "companion-worker"
        job_b.lease_until = lease
        run_b.fence = 1
        run_b.status = "running"
        db.commit()
        claim_b = Claim(
            run_id=run_b.id,
            fence=1,
            lease_until=lease,
            worker_id="companion-worker",
            user_id=lane["user_id"],
        )
        owner_b = acquire_session_owner(db, claim=claim_b)
        db.commit()
        assert owner_b.run_id == run_b.id

        # The re-plan PRESERVES the steps the durable recovery history names:
        # the lane's committed call binding references "analyze", and the
        # maintained recovery door refuses any binding whose step left the
        # current plan, so the companion carries the row's current steps
        # forward and adds its own next to them.
        lane_plan = TaskPlan.model_validate_json(
            db.query(TaskPlanRecord)
            .filter_by(
                task_id=lane["task_id"],
                revision=db.get(TaskRecord, lane["task_id"]).current_revision,
            )
            .one().plan_json
        )
        plan_b = TaskPlan(
            revision=2,
            intent="Summarize the thread so far.",
            steps=(
                *lane_plan.steps,
                TaskStep(
                    id="summarize",
                    intent="Summarize the thread so far.",
                    capability=lane["python_ref"],
                    completion_checks=("The summary exists.",),
                ),
            ),
            available_capabilities=lane_plan.available_capabilities,
            status="validated",
        )
        # The companion's plan is the lane's ONE task row advancing: the
        # maintained save door writes the next revision (expected_revision is the
        # row's current one), it never writes a second TaskRecord row.
        save_plan(
            db,
            claim_b,
            plan_b,
            expected_revision=1,
            context=TaskExecutionContext.from_admitted(
                run_id=run_b.id,
                execution=ExecutionConfigV6.model_validate_json(
                    run_b.execution_configuration
                ),
                task_id=lane["task_id"],
                plan_revision=1,
            ),
        )
        db.commit()

        # ONE ledger under both admissions: A's dispatch charged the lane's task,
        # and the companion admission charged that same row nothing of its own.
        task_rows = db.query(TaskRecord).filter_by(
            conversation_id=lane["conversation_id"]
        ).all()
        assert len(task_rows) == 1, (
            "one evolving TaskRecord for the lane: the companion admission advanced "
            "the lane's own row, it wrote no second one"
        )
        task_b = task_rows[0]
        assert task_b.id == lane["task_id"]
        assert task_b.current_revision == plan_b.revision
        settled_a = _v6_ledger(db, lane["task_id"], run_id=lane["run_id"])
        settled_b = _v6_ledger(db, task_b.id, run_id=run_b.id)
        assert _dispatch_consumed(settled_a["consumed"]) == {
            "steps": 1,
            "model_turns": 1,
            "tool_calls": 1,
        }
        assert settled_b["rows"] == settled_a["rows"], (
            "the companion admission added no reservation to the shared ledger"
        )
        assert _dispatch_consumed(settled_b["consumed"]) == _dispatch_consumed(
            settled_a["consumed"]
        ), "the same ledger, charged only by A's dispatch"
        assert (
            db.query(TaskStepAttempt).filter_by(run_id=run_b.id).count()
            == db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).count()
        ), "the companion did no work of its own: only A's dispatch attempts exist"
        assert task_b.status != "completed"
        assert task_b.id == db.get(TaskRecord, lane["task_id"]).id


def test_wrong_mean_never_marks_step_ineligible(monkeypatch, tmp_path):
    """Tasks 9/11 (PIN: behavior already at BASE): a zero-exit run whose
    output is not the reviewed set publishes an output_invalid verdict -
    the step stays selectable for a fresh attempt, never banned."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, (WRONG_MEAN_PROGRAM, CORRECTED_PROGRAM)),
    )
    gateway = _ZeroExitCriterionGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=(WRONG_MEAN_PROGRAM, CORRECTED_PROGRAM),
        streams=(ZERO_EXIT_LISTING, CORRECTED_LISTING),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    published_report = decode_python_report(
        _stored_bytes(report_row).decode("utf-8")
    )
    assert published_report.outcome == "output_invalid"
    assert published_report.exit_code == 0, "a zero-exit run stays eligible work"

    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2, (
        "the failed step was re-selected: never banned"
    )

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(
            task_id=lane["task_id"], step_id="analyze"
        ).all()
        context = current_task_context(db, run_id=lane["run_id"])
        progress = read_progress(db, run_id=lane["run_id"], context=context)
    assert len(rows) == 1 and rows[0].status == "failed"
    assert "analyze" in progress.step_ids
    assert "analyze" not in progress.verified_steps
    assert "analyze" not in progress.skipped_steps


def test_exhausted_repairs_stop_honestly_within_one_cycle(monkeypatch, tmp_path):
    """Tasks 9/11/14: three DISTINCT settled failures consume exactly the
    configured cycle cap (config :34 = 3); the stop names the binding
    dimension, the ledger stays settled, and no grant is invented."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    cycle_sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# attempt two\n",
        _V6_FAILURE_SOURCE + b"# attempt three\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, cycle_sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=cycle_sources,
        streams=(_v6_failure_stream(),) * 3,
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    for attempt in range(3):
        dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
            {**state, "cursor": step_out["cursor"]}
        )
        switch_out = graph.builder.nodes["switch"].runnable.invoke(
            {**state, "cursor": dispatch_out["cursor"]}
        )
        if attempt < 2:
            assert switch_out["cursor"]["next_action"] == "repair"
            step_out = graph.builder.nodes["step"].runnable.invoke(
                {**state, "cursor": switch_out["cursor"]}
            )

    refusal = switch_out["cursor"]
    assert refusal["stopped"] == "allowance_exhausted"
    assert refusal["next_action"] == "stop"
    assert "total_attempts" in refusal["awaiting"]
    assert "no fresh model diagnosis ran" in refusal["awaiting"]

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        settled = _v6_ledger(db, lane["task_id"])
        task = db.get(TaskRecord, lane["task_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert len(rows) == 3, "exactly three dispatches - never a fourth"
    assert sorted(row.ordinal for row in rows) == [1, 2, 3]
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 3,
        "tool_calls": 3,
    }
    assert task.status != "completed"
    assert cycle.grant_id is None
    assert cycle.total_attempts == 3
    assert gateway.legs == 3
    assert len(probe) == 6


def test_context_overflow_persists_input_and_blocks_dispatch():
    """Tasks 5/7: an overflowing turn's input stays durable at the
    session level while the honest provider error stops any dispatch,
    charge, or attempt from happening."""
    with TestSessionLocal() as db:
        user, _project, conversation, prior_run, _claim, session = _v6_identity(db)
        prior_run.status = "completed"
        db.commit()
        big_message = Message(
            conversation_id=conversation.id, role="user", content="large " * 99 + "large"
        )
        db.add(big_message)
        db.flush()
        admitted = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=big_message.id,
            through_sequence=1,
        )
        db.commit()
        assert (
            db.query(SessionEntry).filter_by(session_id=session.id).count() == 1
        ), "the admitted input is durable"
        assert session.input_frontier == 1

        clients = FakeClients(["must not be used"])
        graph = build_conversation_graph(
            InMemorySaver(),
            runtime_factory=lambda: _runtime(
                clients, session.id, admitted.id, context_bytes=80
            ),
        )
        config = {"configurable": {"thread_id": str(uuid.uuid4())}}
        with pytest.raises(ProviderError) as refused:
            graph.invoke(
                {"new_input": _graph_input("large " * 100, 0)},
                config=config,
                durability="sync",
            )
        assert refused.value.code == "context_limit_exceeded"
        assert clients.requests == []
        checkpoint = graph.get_state(config)
        assert checkpoint.values["entries"][0]["message"]["content"] == "large " * 100
        assert Worker._v6_checkpoint_disposition(checkpoint) == "recover"

        assert db.query(ToolOperation).filter_by(run_id=admitted.id).count() == 0
        assert db.query(TaskStepAttempt).filter_by(run_id=admitted.id).count() == 0
        assert (
            db.query(SessionEntry).filter_by(session_id=session.id).count() == 1
        ), "the overflow did not double-admit"


def test_manual_tool_outcome_imported_once_under_owner():
    """Tasks 5/6 (PIN: door exists at BASE): a manual tool outcome imports
    exactly once through the owned-session door; replays stay idempotent
    and the owner release closes the session cleanly."""
    with TestSessionLocal() as db:
        _user, _project, conversation, run, claim, session = _v6_identity(db)
        # The outcome a maintained manual door really commits: a model-free
        # tool run in this conversation and its one succeeded operation - the
        # v6-native runtime never writes a tool Message row.
        manual_run = Run(
            conversation_id=conversation.id,
            project_id=conversation.project_id,
            status="completed",
            kind="tool",
            graph_version=3,
        )
        db.add(manual_run)
        db.flush()
        db.add(
            ToolOperation(
                run_id=manual_run.id,
                project_id=conversation.project_id,
                conversation_id=conversation.id,
                principal_id=_user.id,
                logical_call_id="manual:0:call:0",
                capability_id="workspace_list_files",
                capability_version="1.0.0",
                manifest_digest="b" * 64,
                arguments_json="{}",
                arguments_digest="a" * 64,
                request_digest="c" * 64,
                configuration_revision="1",
                execution_bundle_digest="d" * 64,
                status="succeeded",
                result_json='{"result": "ok"}',
                result_digest=hashlib.sha256(b'{"result": "ok"}').hexdigest(),
            )
        )
        db.commit()
        with pytest.raises(SessionAdmissionError):
            import_manual_outcome(
                db,
                session_id=session.id,
                claim=claim,
                outcome_id=uuid.uuid4(),
            )
        db.rollback()
        owner = acquire_session_owner(db, claim=claim)
        first = import_manual_outcome(
            db, session_id=session.id, claim=claim, outcome_id=manual_run.id
        )
        replay = import_manual_outcome(
            db, session_id=session.id, claim=claim, outcome_id=manual_run.id
        )
        assert first.id == replay.id
        assert first.session_id == owner.session_id
        db.commit()
        entries = db.query(SessionEntry).filter_by(session_id=session.id).all()
        assert len(entries) == 1, "one durable entry for the imported outcome"
        assert first.sequence == entries[0].sequence

        run.status = "completed"
        db.query(RunJob).filter_by(run_id=run.id).one().lease_until = None
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()
        assert session.owner_run_id is None
        assert session.owner_fence is None
        with pytest.raises(SessionAdmissionError, match="session is unavailable"):
            import_manual_outcome(
                db, session_id=session.id, claim=claim, outcome_id=manual_run.id
            )
        db.rollback()


def test_no_inference_escalation_without_authorization(monkeypatch, tmp_path):
    """Tasks 6/8/12/13/14 gating: the initial cycle's doors admit within
    their pins, and the non-initial cycle stays an OPEN door - validate
    refuses with grant-absence, proving no inference escalated beyond
    authorization (Task 15's door is NOT stubbed)."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    cycle_sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# attempt two\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, cycle_sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=cycle_sources,
        streams=(_v6_failure_stream(),) * 2,
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    dispatch_out2 = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out2["cursor"]}
    )
    assert dispatch_out2["cursor"]["attempt"] == 2, (
        "the second dispatch ran within attempt 2 of the same cycle"
    )

    with TestSessionLocal() as db:
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
        # Within the pinned initial cycle: admitted, no grant fabricated.
        validate_attempt_cycle(
            attempt_ordinal=2,
            cycle_ordinal=1,
            total_attempts=3,
            grant_id=None,
        )
        # The second cycle would need grant authority: OPEN door, pinned
        # as refused, never stubbed - the cycle authority refuses grant-
        # absence with its pinned code.
        with pytest.raises(TaskCycleError) as open_door:
            validate_attempt_cycle(
                attempt_ordinal=1,
                cycle_ordinal=2,
                total_attempts=3,
                grant_id=None,
            )
        assert open_door.value.code == "cycle_grant_unavailable"
        # D2b Option A (Task 16B): the dispatch door's legacy "grant authority
        # is not implemented" prose is not a truth this lane can pin any more,
        # so its prose-match moves to the truthful grant-family reason at the
        # durable ledger door the state.py cycle leg now delegates to - the
        # 15C relocated-BASE-pin precedent. The refusal CODE stays pinned.
        with pytest.raises(TaskDecisionError) as ledger_door:
            consume_repair_cycle_grant(
                db,
                task_id=lane["task_id"],
                cycle_ordinal=2,
                grant_id=uuid.uuid4(),
                now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            )
        assert ledger_door.value.code == "cycle_grant_unavailable"
        assert (
            "no unconsumed repair-cycle grant names that cycle for this task"
            in str(ledger_door.value)
        )
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert sorted(row.ordinal for row in rows) == [1, 2]
    assert cycle.grant_id is None
    assert gateway.legs == 2
    assert len(probe) == 4, "no extra generation beyond the two attempts"


def test_binding_ceiling_reported_for_default_cycle(monkeypatch, tmp_path):
    """Gate 1 (blocker-4 carry): with config :34 = 3 and UNTOUCHED LoopLimits
    defaults, pin which ceiling the maintained machinery reports as binding
    first on a real v6 cycle - observed first, then pinned."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    # DEFAULTS UNTOUCHED: no _widen_v6_loop_limits here.
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    cycle_sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# attempt two\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, cycle_sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=cycle_sources,
        streams=(_v6_failure_stream(),) * 2,
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out2["cursor"]}
    )
    switch_out2 = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out2["cursor"]}
    )
    assert switch_out2["cursor"]["next_action"] == "repair"
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["step"].runnable.invoke(
            {**state, "cursor": switch_out2["cursor"]}
        )
    assert refused.value.code == "tool_limit_exceeded"
    assert refused.value.safe_message == (
        "The model requested another tool after this run's tool allowance "
        "ended. Start another turn to continue the search."
    ), (
        "OBSERVED at BASE: with LoopLimits defaults (max_tool_calls=2) and the "
        "config cycle cap at 3, the LOOP tool allowance binds first and the "
        "report names the tool allowance, not total_attempts"
    )
    assert "total_attempts" not in refused.value.safe_message

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert len(rows) == 2, "two dispatches: the loop ceiling stopped the third"
    assert gateway.legs == 2


def test_graph_level_two_matching_fingerprints_end_to_end_attempt(monkeypatch, tmp_path):
    """Gate 2 (blocker-4 carry, OPEN unless closed): one graph dispatch,
    then a second with the IDENTICAL source. The reviewed capture door
    refuses it ("identical source requires explicit authorized reuse"),
    so the graph never yields the two matching fingerprints the pair rule
    needs. No parse widened, no refusal weakened; the gate stays OPEN."""
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(
            probe, lane, (_V6_FAILURE_SOURCE, _V6_FAILURE_SOURCE)
        ),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=(_V6_FAILURE_SOURCE, _V6_FAILURE_SOURCE),
        streams=(_v6_failure_stream(),) * 2,
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["dispatch"].runnable.invoke(
            {**state, "cursor": step_out2["cursor"]}
        )
    assert refused.value.code == "execution_interrupted"
    assert "identical source requires explicit authorized reuse" in str(
        refused.value.cause
    )

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert len(rows) == 1, (
        "the graph never produced the second attempt the pair rule would need"
    )
