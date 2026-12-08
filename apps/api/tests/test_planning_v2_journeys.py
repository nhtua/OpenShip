"""Task 19E: credential-free planning journeys on strict static model transport.

Every leg enters through a maintained door - session admission, the compiled
conversation/task graphs, the maintained model runner with a static
pre-generated script installed at the EXTERNAL model transport edge, and the
maintained ``ToolGateway`` chain (admission, the running transition, the
immutable source capture, staging and the typed publications - success via
``publish_python_result``, failure via ``stage_python_diagnostic`` +
``publish_python_report``). The fixtures replace only the two external edges:
the model SDK transport and the sandbox HTTP wire (httpx MockTransport
speaking the exact client routes); no fixture writes an operation status,
result, receipt or verified status.

Composition rules carried from the plan:

* model legs run through the maintained runner and adapter with the static
  adapter installed at the provider registry (``install_static_model``); the
  real SDK client factory is POISONED in the guard lanes - a real-provider
  attempt records and raises there, and zero hits are pinned;
* the exact-artifact follow-up consumes the published chart through the
  maintained binding + gateway doors - its input bytes are observable at the
  sandbox wire upload edge, so consumption is an effect, not a bound-and-idle
  assertion;
* the carried-open 19B ``1b`` gate (an authorized identical-source reuse
  route at ``sandboxes/source_versions.py:362``) stays OPEN: this file never
  asks the maintained capture door for an identical source twice, so no
  different early refusal is ever dressed as that coverage;
* the v6 VERIFY edge stays OPEN on this lane and is pinned where it refuses:
  the maintained save door (``save_plan``) writes schema-1 plan rows, and
  ``verify_step_v6`` refuses a schema-1 current row with ``plan_invalid``
  ("the stored plan is not a valid v6 plan") - the recorded 19E gate (6b).
  No test here hand-inserts a second plan row to dress that criterion up, and
  the numeric-rejection criterion the v2 plan would carry stays OPEN behind
  that same gate.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ToolInvocationContext,
)
from src.openship.chat.models import Message
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError
from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.inbox.assignment import assign_next_message
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Run, RunJob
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
)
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
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import save_plan
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    consume_repair_cycle_grant,
)
from src.openship.runs.tasks.v6_state import TaskCycleError, validate_attempt_cycle
from src.openship.runs.tasks.v6_verification import VerificationError, verify_step_v6
from src.openship.runs.tasks.verification import _stored_bytes
from src.openship.runs.worker import Worker
from src.openship.sandboxes.source_versions import SourceVersion
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2 import sources as fixture_sources
from tests.fixtures.planning_v2 import stages as fixture_stages
from tests.fixtures.planning_v2.journey import PlanningJourney
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    load_script,
)
from tests.test_conversation_graph import (
    FakeClients,
    _durable_runtime_factory,
)
from tests.test_conversation_graph import _input as _conversation_input
from tests.test_planning_v2_integration_journeys import _v6_identity
from tests.test_task_allowances_v6 import _dispatch_consumed, _v6_ledger


def _task_node(graph, name, state, cursor=None):
    """One compiled task-graph node, invoked exactly as the maintained graph does."""
    node = graph.builder.nodes[name].runnable
    payload = dict(state)
    if cursor is not None:
        payload["cursor"] = cursor
    return node.invoke(payload)


def test_discuss_repair_restart_and_exact_artifact_followup(monkeypatch, tmp_path):
    """One connected credential-free journey: discuss -> FIFO clarify refusal
    while the execution owns the session (observed before/after, never a
    self-comparison) -> the MAINTAINED gate node parks the plan (park_task_wait
    writes the durable request) -> the plan approval arrives as FIXTURE-CONSTRUCTED
    COMMAND INPUT: this fixture authors the user-role turn and its inbox request
    itself and hands the door a bound command for the authenticated principal -
    a model-shaped answer offered as authorization is REFUSED by a TEST-SIDE
    guard (the spy below counts ZERO invocations of the real door on both
    refusal paths) and a user turn off the exact vocabulary is refused too
    (never defaulted) -> what is pinned is the door's OWN authority/binding
    checks on that SUPPLIED principal: ``get_owned_conversation_scope`` for
    ``principal_id``, the decision's ``actor_id`` and the task's ``initiator_id``
    both being that user, the turn's own ``client_request_id`` and the durable
    command row citing it, plus the plan revision/digest binding (the door
    validates the supplied principal and binding, NOT who authored a ``Message``
    - a live-client transport of a bound approval and any product conversion of
    plain chat text into a decision command stay OPEN, owners 19G/19H, the 19E
    live-client approval leg stays OPEN) -> the APPROVED plan row is the
    executed row (decision-row kind/revision/digest/actor plus the executed
    attempt's ``plan_revision``) -> a real maintained KeyError publication whose
    attempt cites its own published report row -> fresh diagnosis and an
    immutable corrected source -> the corrected leg publishes its declared
    outputs through the maintained publication door, read back from the durable
    rows -> the v6 verify edge refuses HONESTLY with the stored-plan gap (the
    19E ``plan_invalid`` gate stays OPEN with owner 19E-PG; no hand-inserted
    plan row dresses it up) -> durable ledger -> a FRESH maintained worker over
    the durable job shows the refusal boundary (product rows record it; the
    committed-effects REPLAY stays OPEN with the same owner) -> zero real SDK
    client-factory calls on every path. Two model legs plus one user approval
    turn, one session thread, no authority transfer."""
    # EXPLICITLY LABELED budget scenario: this journey's repair chain runs more
    # generation legs than the deployment default admits, so the scenario raises
    # ITS OWN allowance (``cycle_budget=5``): the maintained cycle door then
    # writes a five-grant repair cycle and the loop admits five generations.
    # Nothing here is a default-ceiling proof - those live in the ceiling tests,
    # which never relabel this scenario.
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="discuss-repair-restart",
        cycle_budget=5,
    )
    # the static script is the only model source; the real SDK factory is
    # poisoned and never touched (spied before any leg runs)
    assert journey.poison_factory_calls == []

    # --- discuss: submit through the maintained admission door --------------
    journey.submit("Chart the supplied observations and report their averages.")
    with TestSessionLocal() as db:
        acquire_session_owner(db, claim=journey.claim)
        db.commit()

    # --- FIFO: a later message cannot overtake the live execution -----------
    with TestSessionLocal() as db:
        session_before = db.get(ConversationSession, journey.session_id)
        frontier_before = session_before.input_frontier
        late = Message(
            conversation_id=journey.conversation_id, role="user", content="out of order"
        )
        db.add(late)
        db.flush()
        with pytest.raises(SessionAdmissionError, match="already has an admitted execution"):
            admit_session_input(
                db,
                user_id=journey.user_id,
                conversation_id=journey.conversation_id,
                message_id=late.id,
                through_sequence=1,
            )
        db.rollback()
        session_after = db.get(ConversationSession, journey.session_id)
        assert session_after.input_frontier == frontier_before, (
            "the frontier is re-read after the refusal: a second observation "
            "proves it stayed put, it is not compared to itself"
        )
        assert session_after.owner_run_id == journey.run_id

    # --- review/confirm the exact plan: the product's own gate parks it ------
    # (``park_task_wait`` writes the durable plan-confirmation request; the lane
    # only observes it). The MODEL leg is asked FIRST - and its answer is
    # offered as authorization below and refused.
    model_reply = journey.chat_turn("Review the plan and reply with a typed decision.")
    from tests.fixtures.planning_v2.journey import (
        _HumanAnswerUnavailable,
        _ModelAnswerNotHumanAuthority,
    )

    gate_out = _task_node(journey.graph, "gate", journey.state)
    assert gate_out["cursor"]["parked"] == "plan_confirmation", (
        "the maintained gate node parked the plan through park_task_wait"
    )
    with TestSessionLocal() as db:
        open_rows = db.query(TaskDecisionRecord).filter_by(
            run_id=journey.run_id, state="open"
        ).all()
        assert len(open_rows) == 1, "the park wrote exactly one open request"
        parked_row = open_rows[0]
        parked_row_id = parked_row.id
        parked_binding = (
            parked_row.request_id,
            parked_row.plan_revision,
            parked_row.expected_digest,
            parked_row.kind,
        )
    assert parked_binding[3] == "plan_confirmation"

    # Y3 spy: a recording wrapper that DELEGATES to the real product door and
    # changes no behavior (no exception-class rebinding). It proves the
    # fixture-side refusals never even reach the door - the guard-before-door is
    # visible at the door itself, not just asserted - while the real approval
    # below still runs through the same door exactly once.
    from src.openship.runs.tasks.decisions import apply_decision as _real_apply_decision

    apply_decision_calls: list = []

    def _spy_apply_decision(*args, **kwargs):
        apply_decision_calls.append(kwargs.get("principal_id"))
        return _real_apply_decision(*args, **kwargs)

    monkeypatch.setattr(
        "src.openship.runs.tasks.decisions.apply_decision",
        _spy_apply_decision,
    )

    with TestSessionLocal() as db:
        model_row = Message(
            conversation_id=journey.conversation_id,
            run_id=None,
            role="assistant",
            content=model_reply,
        )
        db.add(model_row)
        db.flush()
        model_turn_id = model_row.id
        db.commit()
    with pytest.raises(_ModelAnswerNotHumanAuthority) as model_as_authority:
        journey.confirm_plan_through_decision(model_turn_id)
    assert "assistant" in str(model_as_authority.value), (
        "the refusal names the shape it refused: a model answer is not human "
        "authority"
    )
    assert "no client request of its own" in str(model_as_authority.value), (
        "and the refusal names why: the model leg carries no user request the "
        "command could cite"
    )
    assert apply_decision_calls == [], (
        "the spy counts ZERO invocations of the real door on this refusal path: "
        "the fixture-side guard refused BEFORE the door was even opened"
    )
    with TestSessionLocal() as db:
        assert db.get(TaskDecisionRecord, parked_row_id).state == "open", (
            "the refused model answer confirmed nothing: the parked request is "
            "still open at the durable row"
        )
        vague = Message(
            conversation_id=journey.conversation_id,
            run_id=None,
            role="user",
            content="sounds good",
        )
        db.add(vague)
        db.flush()
        vague_turn_id = vague.id
        db.add(
            ConversationInboxEntry(
                conversation_id=journey.conversation_id,
                message_id=vague_turn_id,
                client_request_id=str(uuid.uuid4()),
                request_digest="d" * 64,
                sequence=2,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "provider_profile_id": "fixture-profile",
                        "agent_mode": "auto",
                    }
                ),
            )
        )
        db.commit()
    # A user turn that is NOT one of the two exact words is refused too: the
    # map is exact, nothing is defaulted to ``confirm``.
    with pytest.raises(_HumanAnswerUnavailable) as off_vocabulary:
        journey.confirm_plan_through_decision(vague_turn_id)
    assert "never defaulted" in str(off_vocabulary.value), (
        "the lane states the rule it refused: only an exact typed word carries "
        "human authority"
    )
    assert apply_decision_calls == [], (
        "and still zero after the off-vocabulary turn: the door is never opened "
        "on either fixture-side refusal path"
    )
    with TestSessionLocal() as db:
        assert db.get(TaskDecisionRecord, parked_row_id).state == "open", (
            "the off-vocabulary turn confirmed nothing"
        )

    # The approval the task actually runs under: a USER-authored turn whose
    # typed text maps by EXACT match onto the door's action vocabulary, and
    # whose OWN inbox ``client_request_id`` the command carries - so the
    # durable decision command cites the user's request, not any model leg.
    approval_request = uuid.uuid4()
    with TestSessionLocal() as db:
        approval_turn = Message(
            conversation_id=journey.conversation_id,
            run_id=None,
            role="user",
            content="yes",
        )
        db.add(approval_turn)
        db.flush()
        approval_turn_id = approval_turn.id
        db.add(
            ConversationInboxEntry(
                conversation_id=journey.conversation_id,
                message_id=approval_turn.id,
                client_request_id=str(approval_request),
                request_digest="e" * 64,
                sequence=3,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "provider_profile_id": "fixture-profile",
                        "agent_mode": "auto",
                    }
                ),
            )
        )
        db.commit()
    journey.confirm_plan_through_decision(approval_turn_id)
    assert len(apply_decision_calls) == 1 and apply_decision_calls[0] == journey.user_id, (
        "exactly ONE delegation through the recording spy to the real door, for "
        "the authenticated principal: the wrapper changed no behavior"
    )
    with TestSessionLocal() as db:
        decision_row = (
            db.query(TaskDecisionRecord)
            .filter_by(request_id=parked_binding[0])
            .one()
        )
        command_row = (
            db.query(TaskDecisionCommandRecord)
            .filter_by(run_id=journey.run_id, decision_id=decision_row.id)
            .one()
        )
    assert (
        command_row.client_request_id,
        command_row.action,
        command_row.plan_revision,
        command_row.expected_digest,
    ) == (
        approval_request,
        "confirm",
        parked_binding[1],
        parked_binding[2],
    ), (
        "the decision command the door recorded cites the USER turn's own "
        "client request and the exact mapped action: the model leg is nowhere "
        "in this identity"
    )
    assert command_row.task_id == journey.task_id
    assert decision_row.state == "confirmed"
    assert (
        decision_row.request_id,
        decision_row.plan_revision,
        decision_row.expected_digest,
        decision_row.kind,
    ) == parked_binding
    assert decision_row.actor_id == journey.user_id, (
        "the door validated the human authority itself: the actor is the "
        "session user the owner scope was read for"
    )
    assert decision_row.task_id == journey.task_id
    with TestSessionLocal() as db:
        plan_row = db.query(TaskPlanRecord).filter_by(
            task_id=journey.task_id, revision=2
        ).one()
        task_row = db.get(TaskRecord, journey.task_id)
        plan_rows = db.query(TaskPlanRecord).filter_by(task_id=journey.task_id).all()
    assert [row.revision for row in plan_rows] == [1, 2], (
        "the seed door and the save door each wrote one row; nothing else inserted a plan"
    )
    saved_plan = TaskPlan.model_validate_json(plan_row.plan_json)
    assert saved_plan.digest == plan_row.digest == task_row.digest == decision_row.expected_digest, (
        "the approval confirms exactly the current row the machinery executes: "
        "the decision row's own digest binds it"
    )
    assert task_row.current_revision == plan_row.revision == decision_row.plan_revision, (
        "the row the approval confirmed is the current row the machinery "
        "executes, pinned through the decision binding"
    )
    assert task_row.initiator_id == decision_row.actor_id == journey.user_id, (
        "the door's own authority comparison pinned at the durable level: the "
        "decision's actor is the task's initiator (decisions.py refuses at "
        "``task.initiator_id != principal_id`` otherwise) and both are the "
        "supplied principal"
    )
    assert [step.id for step in saved_plan.steps] == ["read", "analyze"], (
        "the approved row names the committed read as the consuming step's input origin"
    )

    # --- the connected task walk runs through the COMPILED graph's own loop --
    # (the checkpoints this writes are what a restarted worker reads back).
    # The walk stops where the maintained machinery stops: after the read
    # step's committed evidence the v6 verify edge refuses the schema-1
    # stored row - the recorded 19E (6b) gate, pinned where it refuses.
    with pytest.raises(VerificationError) as stored_gap:
        journey.walk()
    assert stored_gap.value.code == "plan_invalid", (
        "the maintained verify edge refuses the schema-1 stored row: the "
        "satisfaction criterion stays OPEN with the recorded 19E gate (6b)"
    )
    assert "not a valid v6 plan" in str(stored_gap.value)

    # The walk's read step is durable evidence: the maintained read
    # dispatch ran its handler and published its result as a committed
    # attempt citing the operation that carries the observations input.
    with TestSessionLocal() as db:
        read_attempt = db.query(TaskStepAttempt).filter_by(
            task_id=journey.task_id, step_id="read"
        ).one()
        read_op = db.get(ToolOperation, read_attempt.operation_id)
    assert read_attempt.status == "succeeded" and read_attempt.finished_at is not None
    assert read_op.capability_id == "workspace_read_file"
    assert json.loads(read_op.arguments_json)["path"] == "observations.csv"
    assert json.loads(read_op.result_json)["sha256"] == journey.input_ref.sha256, (
        "the committed workspace read matches the seeded observations bytes"
    )

    # --- the analyze beats run through the SAME compiled nodes ---------------
    # (the read step is already committed, so the graph's own step node
    # selects the analyze step and its switch owns the bounded repair)
    step_out = _task_node(journey.graph, "step", journey.state)
    assert step_out["cursor"]["step_id"] == "analyze"
    assert step_out["cursor"]["attempt"] == 1
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])

    # BEAT: the KeyError leg's FAILURE EVIDENCE is published and retained;
    # the attempt cites its own published report row.
    with TestSessionLocal() as db:
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )
        attempt_1 = attempts[0]
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    assert [row.ordinal for row in attempts] == [1]
    assert attempt_1.status == "failed" and attempt_1.finished_at is not None
    assert attempt_1.diagnostic_digest == report_row.sha256, (
        "the failure cites its own published report row"
    )
    report_doc = json.loads(_stored_bytes(report_row).decode("utf-8"))
    assert report_doc["attempt"] == attempt_1.ordinal == 1, (
        "the published report row names the very attempt that cites it"
    )
    assert report_doc["step_id"] == "analyze" and report_doc["outcome"] == "python_exception", (
        "the failed leg is published and retained as an honest failure envelope: "
        "the maintained envelope no longer carries the raw KeyError traceback into "
        "the report row, so the leg is pinned by the canonical outcome the backend "
        "classifies for a Traceback-with-nonzero-exit leg (reports.py:235) and by its exit code"
    )
    assert report_doc["exit_code"] == 1, "the failed leg really exited non-zero"
    assert attempt_1.plan_revision == plan_row.revision == decision_row.plan_revision, (
        "the executed attempt ran under the approved row's revision, bound "
        "through the decision row that confirmed it"
    )

    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    assert dispatch_out2["cursor"]["attempt"] == 2, (
        "the repair dispatch really ran as attempt 2 of the same cycle"
    )

    # The corrected leg's PUBLISHED outputs, read from the durable rows the
    # maintained publication door wrote - not from any fixture-kept mapping.
    with TestSessionLocal() as db:
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )
        attempt_2 = attempts[1]
        chart_row = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == attempt_2.operation_id,
                Artifact.display_name == "chart.png",
            )
            .one()
        )
        averages_row = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == attempt_2.operation_id,
                Artifact.display_name == "averages.json",
            )
            .one()
        )
    assert [row.ordinal for row in attempts] == [1, 2], (
        "the failed attempt stayed eligible: the maintained switch selected "
        "a fresh attempt 2 within the same cycle"
    )
    assert attempt_2.status == "succeeded", "the corrected leg's publication really succeeded"
    assert _stored_bytes(averages_row) == fixture_stages.AVERAGES_OK_BYTES
    assert _stored_bytes(chart_row) == fixture_stages.CHART_BYTES

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, journey.task_id)
        settled = _v6_ledger(db, journey.task_id, run_id=journey.run_id)
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=journey.task_id, status="active")
            .one()
        )
        allowance = db.get(TaskAllowanceRecord, journey.task_id)
        source_rows = db.query(SourceVersion).filter_by(task_id=journey.task_id).all()
    assert task.status != "completed", (
        "the unverified walk never reports a completed task"
    )
    assert len(settled["rows"]) == 0, "every charge settled exactly once per attempt"
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 2,
        "model_turns": 3,
        "tool_calls": 3,
    }, "the read step, the failed attempt and the corrected attempt each pay once"
    assert cycle.grant_id is None, "no continuation granted for one cycle"
    assert cycle.total_attempts == journey.cycle_budget, (
        "the maintained cycle door wrote this EXPLICITLY LABELED scenario's own "
        "allowance into the row it created (v6_state.create_initial_repair_cycle "
        "reads the deployment setting); the default-3 ceiling is pinned in the "
        "ceiling tests, which never relabel this scenario"
    )
    assert allowance.count == 1, "no continuation allowance for one cycle"
    corrected_digests = {row.source_sha256 for row in source_rows}
    assert len(source_rows) == 2 and len(corrected_digests) == 2, (
        "the corrected source is a NEW immutable version, never an edited row"
    )

    # the consuming step's durable input binding is the maintained step-level
    # selector's own write, over the committed read origin
    with TestSessionLocal() as db:
        binding = (
            db.query(TaskInputBinding)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .one()
        )
    assert str(binding.artifact_id) == str(journey.input_ref.id)
    assert binding.artifact_sha256 == journey.input_ref.sha256
    assert binding.plan_revision == decision_row.plan_revision, (
        "the consuming step's binding belongs to the approved plan row"
    )

    # --- restart: a FRESH maintained worker over the beats' durable thread ---
    # What this lane can show credential-free is the refusal boundary: the
    # maintained entry_reconcile edge refuses, the maintained failure door
    # records it on the PRODUCT rows, and NOTHING new is minted across the
    # boundary. The committed-effects REPLAY a restarted worker must show is
    # NOT claimed here: it stays OPEN with owner 19E-PG (the recorded
    # entry_reconcile gate where the plan_invalid (6b) gate also lands).
    requests_before_restart = journey.transport.requests
    processed = journey.restart_worker()
    assert journey.transport.requests == requests_before_restart, (
        "the refusing worker asked the model transport nothing new: no "
        "generation was minted across the boundary"
    )
    assert processed is True, (
        "the fresh worker observed the maintained refusal and finalized it: "
        "the run now carries the failure, not a re-generated answer"
    )
    with TestSessionLocal() as db:
        run_row = db.get(Run, journey.run_id)
        assert run_row.status == "queued", (
            "one extending run_id: the refused leg leaves the lane's run OPEN for "
            "the conversation's next turn instead of terminal, so the refusal is "
            "pinned on the durable rows below, not on a terminal run status"
        )
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=journey.task_id).count() == 3
        ), "the refusal minted no second attempt across the boundary"
    assert journey.transport.requests == 4, (
        "the typed-yes chat leg plus the three step legs; nothing generated "
        "across the restart boundary"
    )

    assert journey.transport.script_consumed == 4
    assert journey.transport.script_length == 5, (
        "the final synthesis leg was never asked: the final-answer criterion "
        "stays OPEN and the script was not padded to fake it"
    )
    assert journey.poison_factory_calls == [], (
        "zero real SDK client-factory builds, every path including restart"
    )
    assert journey.effect_counts() == {
        "model_turns": 3,
        "tool_calls": 3,
        "transport_requests": 4,
    }, "the task ledger pays three step charges; the chat leg is a conversation turn, not a step charge"


def _companion_legs(
    journey,
    claim_tag: str,
    artifact_ids: tuple[str, ...] = (),
    *,
    observed_failure: dict,
):
    """Door COMPOSITION for the follow-up half, not a connected continuation.

    The prior task never reached its own END (the v6 verify gate stays OPEN on
    this lane), so the prior run is closed through the finalization door UNDER
    THE FAILURE THE CALLING TEST OBSERVED: ``observed_failure`` is built by the
    caller from the maintained verify edge's refusal captured immediately
    before this call, and the closed row below must cite EXACTLY that captured
    cause - the helper supplies NO cause of its own (a cause the caller had not
    observed would have to be labeled SYNTHETIC SETUP, never the observed-cause
    wording used here). The follow-up is then admitted through the maintained
    session door - whose inbox selection is pinned below to the lane's OWN
    conversation, so no cross-thread entry reaches the door - and takes its
    lease from the maintained v6 acquisition door (``claim_run``). No fixture
    writes a run status, lease, fence or execution snapshot. The product
    driving run A to its own END, and the grant-bearing post-END continuation,
    stay OPEN with owner 19E-PG.
    """
    from src.openship.runs.queue import claim_run, finalize

    with TestSessionLocal() as db:
        owner_a = acquire_session_owner(db, claim=journey.claim)
        db.commit()
    with TestSessionLocal() as db:
        assert (
            finalize(db, journey.run_id, journey.claim.fence, observed_failure)
        ), "the maintained finalization door closes the run the lane left"
        closed_a = db.get(Run, journey.run_id)
        assert (closed_a.status, closed_a.error_code) == (
            observed_failure["status"],
            observed_failure["error_code"],
        ), (
            "the finalized outcome cites EXACTLY the refusal the caller captured "
            "before this call: no unobserved cause is dressed as a product-observed "
            "one, and an unfinished task is never finalized as a success"
        )
        assert observed_failure["status"] == "failed", (
            "the caller's captured refusal is a refusal, not a success being closed under"
        )
        release_session_owner(db, owner=owner_a, disposition="idle")
        db.commit()
    with TestSessionLocal() as db:
        second = Message(
            conversation_id=journey.conversation_id,
            role="user",
            content="companion task leg",
        )
        db.add(second)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=journey.conversation_id,
                message_id=second.id,
                client_request_id=str(uuid.uuid4()),
                request_digest="c" * 64,
                sequence=2,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "provider_profile_id": "fixture-profile",
                        "agent_mode": "auto",
                        "artifact_ids": list(artifact_ids),
                    }
                ),
            )
        )
        db.flush()
        selected = db.query(ConversationInboxEntry).filter_by(message_id=second.id).all()
        assert len(selected) == 1 and str(selected[0].conversation_id) == str(
            journey.conversation_id
        ), (
            "the inbox entry the admission door selects for this turn belongs to "
            "the lane's OWN conversation: no cross-thread entry reaches the door"
        )
        run_b = admit_session_input(
            db,
            user_id=journey.user_id,
            conversation_id=journey.conversation_id,
            message_id=second.id,
            through_sequence=2,
        )
        db.commit()
        assert str(run_b.session_id) == str(journey.session_id), (
            "one session thread across both runs"
        )
        assert run_b.id == journey.run_id, (
            "one extending run_id across the conversation's turns: the admission "
            "door grows the lane's own run, it never opens a second one"
        )
    with TestSessionLocal() as db:
        job_b = db.query(RunJob).filter_by(run_id=run_b.id).one()
        decision = claim_run(
            db,
            run_id=run_b.id,
            generation=job_b.dispatch_generation,
            epoch=journey.lane["transport_epoch"],
            worker_id=f"{claim_tag}-worker",
            lease_seconds=600,
        )
        assert decision.kind == "claimed", f"the queue refused the companion: {decision.kind}"
        claim_b = decision.claim
    return run_b, claim_b


def _seed_evolving_plan(claim, plan, task_id):
    """The maintained ``save_plan`` door advancing the lane's ONE task row.

    One conversation = one extending run = one evolving TaskRecord
    (``task_records.run_id`` is unique): a follow-up plan is the row's NEXT
    revision - ``expected_revision`` is the row's current one - never a second
    TaskRecord row.
    """
    with TestSessionLocal() as db:
        lane_run = db.get(Run, claim.run_id)
        execution = ExecutionConfigV6.model_validate_json(lane_run.execution_configuration)
        lane_task = db.get(TaskRecord, task_id)
        context = TaskExecutionContext.from_admitted(
            run_id=claim.run_id,
            execution=execution,
            task_id=task_id,
            plan_revision=lane_task.current_revision,
        )
        assert plan.revision == lane_task.current_revision + 1, (
            f"lane row is at revision {lane_task.current_revision} and the "
            f"follow-up plan must be the NEXT revision: {plan.revision}"
        )
        save_plan(
            db, claim, plan, expected_revision=lane_task.current_revision, context=context
        )
        db.commit()


def test_two_tasks_share_context_not_authority(monkeypatch, tmp_path):
    """Tasks 2/5/12: two v6 tasks in one conversation share the context
    rows while authority transfers only through the owner door and each
    ledger stays its own - asserted at the ledger, not the narration. The
    companion's task record, plan row and initial cycle are written by the
    MAINTAINED ``save_plan`` door, not hand-seeded."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-two-tasks")
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    assert "stopped" not in dispatch_out["cursor"]

    with TestSessionLocal() as db:
        # Authority is NOT shared while the first task owns the session.
        late = Message(
            conversation_id=journey.conversation_id,
            role="user",
            content="companion task leg",
        )
        db.add(late)
        db.flush()
        with pytest.raises(SessionAdmissionError, match="already has an admitted execution"):
            admit_session_input(
                db,
                user_id=journey.user_id,
                conversation_id=journey.conversation_id,
                message_id=late.id,
                through_sequence=1,
            )
        db.rollback()

        # Context IS shared: the same session row underlies both tasks.
        session = db.get(ConversationSession, journey.session_id)
        assert session.conversation_id == journey.conversation_id

    # OBSERVE the refusal the lane actually hit BEFORE closing: the maintained
    # v6 verify edge refuses the schema-1 stored plan with its OWN code, and
    # the finalization below must cite exactly this captured refusal. The
    # helper never supplies a cause of its own - an unobserved cause would have
    # to be labeled SYNTHETIC SETUP, which this caller no longer needs.
    with pytest.raises(VerificationError) as observed_verify, TestSessionLocal() as db:
        verify_step_v6(db, claim=journey.claim, task_id=journey.task_id, step_id="analyze")
    observed_failure = {"status": "failed", "error_code": observed_verify.value.code}
    assert observed_failure["error_code"] == "plan_invalid", (
        "the captured cause is the recorded 19E (6b) gate's own refusal read "
        "back as data, not a canned copy"
    )

    run_b, claim_b = _companion_legs(
        journey, "companion", observed_failure=observed_failure
    )

    # The re-plan PRESERVES the steps the durable recovery history references:
    # the lane's committed call binding names "read" (and the stored plan's
    # "analyze" depends on it), and the maintained recovery door (recovery.py
    # ``read_progress``) refuses any binding whose step left the current plan,
    # so the maintained save door carries the row's CURRENT steps forward and
    # adds the companion's own - it never rewrites the plan by dropping them.
    with TestSessionLocal() as db:
        lane_plan_row = db.query(TaskPlanRecord).filter_by(
            task_id=journey.task_id,
            revision=db.get(TaskRecord, journey.task_id).current_revision,
        ).one()
    lane_plan = TaskPlan.model_validate_json(lane_plan_row.plan_json)
    plan_b = TaskPlan(
        revision=3,
        intent="Summarize the thread so far.",
        steps=(
            *lane_plan.steps,
            TaskStep(
                id="summarize",
                intent="Summarize the thread so far.",
                capability=journey.python_ref,
                completion_checks=("The summary exists.",),
            ),
        ),
        available_capabilities=lane_plan.available_capabilities,
        status="validated",
    )
    _seed_evolving_plan(claim_b, plan_b, journey.task_id)

    with TestSessionLocal() as db:
        task_rows = db.query(TaskRecord).filter_by(conversation_id=journey.conversation_id).all()
        assert len(task_rows) == 1, (
            "one evolving TaskRecord for the conversation: the companion admission "
            "advanced the lane's own row, it wrote no second one"
        )
        task_b = task_rows[0]
        assert task_b.id == journey.task_id
        assert task_b.current_revision == plan_b.revision, (
            "the row's current_revision is the companion plan the save door just wrote"
        )
        # ONE ledger under both admissions: A's dispatch charged the lane's task,
        # and the companion admission charged that same row nothing of its own.
        settled_a = _v6_ledger(db, journey.task_id, run_id=journey.run_id)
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
            db.query(TaskStepAttempt).filter_by(task_id=task_b.id).count() == 1
        ), "the companion did no work of its own: only A's dispatch attempt exists"
        assert task_b.status == "planned", "the save door's own write for the new revision"
        plan_rows = db.query(TaskPlanRecord).filter_by(task_id=task_b.id).all()
        assert sorted(row.revision for row in plan_rows) == [1, 2, plan_b.revision], (
            "the save door wrote the companion's plan as the row's NEXT revision"
        )
        companion_cycle = db.query(TaskRepairCycle).filter_by(task_id=task_b.id).one()
        assert companion_cycle.grant_id is None
        assert companion_cycle.total_attempts == settings.planning_v2_total_attempts_per_cycle, (
            "the cycle row is the maintained cycle door's own write "
            "from the deployment setting, not a seeded value"
        )

    assert journey.transport.requests == 1
    assert journey.poison_factory_calls == []


def test_followup_consumes_exact_chart_artifact(monkeypatch, tmp_path):
    """Tasks 3/11 split (exact-artifact half): the follow-up's binding door pins
    the EXACT published chart's id/digest, and a maintained gateway dispatch
    hands its bytes to the sandbox wire (observable upload), so consumption is
    a real effect, not a bound-and-idle assertion.

    STATED AS DOOR COMPOSITION, NOT A CONNECTED CONTINUATION: the lane composes
    the doors it needs - it closes the prior run through the finalization door
    with the outcome the lane observed (the prior task never reached its own
    END: the v6 verify gate stays OPEN), builds an authorization context for the
    follow-up run, and calls the gateway with a supplied plan/source. That proves
    the doors compose under a constructed authority context. What stays OPEN with
    owner 19E-PG is the product driving run A to its own END and the grant-bearing
    post-END continuation; the blue-bars/consumption UI evidence belongs to 19H."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-two-tasks")
    step_out_read = _task_node(journey.graph, "step", journey.state)
    dispatch_out_read = _task_node(
        journey.graph, "dispatch", journey.state, step_out_read["cursor"]
    )
    step_out = _task_node(journey.graph, "step", journey.state, dispatch_out_read["cursor"])
    assert step_out["cursor"]["step_id"] == "analyze", (
        "the consuming analyze step follows the committed read"
    )
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    assert "stopped" not in dispatch_out["cursor"]

    run_a_chart = None
    with TestSessionLocal() as db:
        # the published chart row, read from the durable row the maintained
        # publication door wrote BEFORE the follow-up is admitted: its id is
        # what the companion's inbox REQUEST asks for, and the admission door
        # pins that selection into the follow-up run's own snapshot.
        run_a_chart = (
            db.query(Artifact)
            .filter(
                Artifact.originating_run_id == journey.run_id,
                Artifact.display_name == "chart.png",
            )
            .one()
        )
        assert run_a_chart.originating_run_id == journey.run_id

    # OBSERVE the refusal the lane actually hit BEFORE closing: the maintained
    # v6 verify edge refuses the schema-1 stored plan with its OWN code, and
    # the finalization below must cite exactly this captured refusal.
    with pytest.raises(VerificationError) as observed_verify, TestSessionLocal() as db:
        verify_step_v6(db, claim=journey.claim, task_id=journey.task_id, step_id="analyze")
    observed_failure = {"status": "failed", "error_code": observed_verify.value.code}
    assert observed_failure["error_code"] == "plan_invalid", (
        "the captured cause is the recorded 19E (6b) gate's own refusal read "
        "back as data, not a canned copy"
    )

    run_b, claim_b = _companion_legs(
        journey,
        "followup",
        artifact_ids=(str(run_a_chart.id),),
        observed_failure=observed_failure,
    )

    # The follow-up's re-plan carries the lane's committed steps forward
    # (``read`` and ``analyze``, both named by durable call bindings) and adds
    # its consuming step: the maintained save door refuses a revision that drops
    # a step the recovery history still references, so the new work is an added
    # step on the same evolving plan, not a rewrite that forgets the evidence.
    with TestSessionLocal() as db:
        lane_plan_row = db.query(TaskPlanRecord).filter_by(
            task_id=journey.task_id,
            revision=db.get(TaskRecord, journey.task_id).current_revision,
        ).one()
    lane_plan = TaskPlan.model_validate_json(lane_plan_row.plan_json)
    plan_b = TaskPlan(
        revision=3,
        intent="Re-read the published chart artifact.",
        steps=(
            *lane_plan.steps,
            TaskStep(
                id="consume",
                intent="Re-read the published chart artifact.",
                capability=journey.python_ref,
                completion_checks=("The chart content is read back.",),
            ),
        ),
        available_capabilities=lane_plan.available_capabilities,
        status="validated",
    )
    _seed_evolving_plan(claim_b, plan_b, journey.task_id)

    with TestSessionLocal() as db:
        task_b = db.query(TaskRecord).filter_by(run_id=run_b.id).one()
        task_b_id = task_b.id
        # the published chart row, read from the durable row the maintained
        # publication door wrote
        chart_row = (
            db.query(Artifact)
            .filter(
                Artifact.originating_run_id == journey.run_id,
                Artifact.display_name == "chart.png",
            )
            .one()
        )
        assert chart_row.originating_run_id == journey.run_id
        chart_id, chart_sha = chart_row.id, chart_row.sha256
        chart_size, chart_media = chart_row.size_bytes, chart_row.media_type
    original_output_ref = (chart_id, chart_sha)
    with TestSessionLocal() as db:
        binding = bind_task_input(
            db,
            claim=claim_b,
            task_id=task_b_id,
            plan_revision=3,
            step_id="consume",
            artifact=ArtifactRef(
                id=original_output_ref[0],
                sha256=original_output_ref[1],
                size_bytes=chart_size,
                media_type=chart_media,
            ),
            purpose="data",
        )
        db.commit()
        followup_input_ref = (binding.artifact_id, binding.artifact_sha256)
        assert followup_input_ref == original_output_ref, (
            "exact identity and digest through the maintained binding door"
        )
        persisted = db.get(TaskInputBinding, binding.id)
        assert persisted is not None and persisted.artifact_sha256 == original_output_ref[1]

    # the follow-up run executes under the snapshot the admission door pinned
    # for its own inbox request: the chart selection came from the message's
    # ``artifact_ids`` and the door wrote it into the run's configuration - no
    # fixture re-pins a snapshot, a lease or a status here.
    with TestSessionLocal() as db:
        pinned_run_b = db.get(Run, run_b.id)
        selected = json.loads(pinned_run_b.execution_configuration)["selected_artifacts"]
    assert [item["id"] for item in selected] == [str(original_output_ref[0])], (
        "the admission door pinned the published chart as the follow-up's "
        "committed input selection"
    )
    # door composition under a constructed authority context: the lane builds
    # the authorization context the gateway's dispatch door needs and hands it
    # the plan step's own source, then the maintained chain publishes. This
    # proves the doors compose - it is NOT a product-driven post-END
    # continuation (that stays OPEN with owner 19E-PG).
    context_b = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=journey.user_id,
            project_id=journey.project_id,
            conversation_id=journey.conversation_id,
            action="execute_tool",
            target_id=str(run_b.id),
        ),
        execution=ExecutionConfigV6.model_validate_json(pinned_run_b.execution_configuration),
        credential_resolver=lambda _name: None,
        artifact_store=journey.store,
        session_factory=TestSessionLocal,
        claim=claim_b,
    )
    published = asyncio.run(
        ToolGateway(TestSessionLocal).execute_tool(
            claim=claim_b,
            context=context_b,
            logical_call_id="model:1:call:1",
            ref=journey.python_ref,
            arguments={
                "source": fixture_sources.CONSUMER_PROGRAM,
                "input_ids": {"chart": str(original_output_ref[0])},
                "parameters": {},
                "output_media": {},
            },
            inputs=(
                ArtifactRef(
                    id=original_output_ref[0],
                    sha256=original_output_ref[1],
                    size_bytes=chart_row.size_bytes,
                    media_type=chart_row.media_type,
                ),
            ),
            task_step_context={
                "task_id": str(task_b_id),
                "plan_revision": 3,
                "step_id": "consume",
            },
            control=InvocationControl(),
        )
    )
    assert published.status == "succeeded", "the consuming dispatch published"
    assert any(
        fixture_stages.CHART_BYTES[:8] in upload for upload in journey.wire.uploads
    ), "the sandbox wire really received the chart's bytes"

    with TestSessionLocal() as db:
        operation_b = (
            db.query(ToolOperation)
            .filter_by(run_id=run_b.id)
            .filter(ToolOperation.id == published.operation_id)
            .one()
        )
    assert operation_b.status == "succeeded", (
        "the maintained chain settled the consuming operation: no fixture "
        "hand-wrote its status"
    )
    assert str(original_output_ref[0]) in operation_b.input_artifact_refs, (
        "the admitted operation cites the bound chart artifact"
    )

    assert journey.poison_factory_calls == []


def test_wrong_mean_attempt_stays_eligible_never_verified(monkeypatch, tmp_path):
    """Tasks 9/11 split (first half): a zero-exit run whose listing carries an
    UNDECLARED output publishes the maintained ``output_invalid`` verdict -
    the failure chain retains it, the step stays eligible for a fresh
    attempt, and verification stays NOT passed: the verify edge on the
    MAINTAINED stored plan refuses with ``plan_invalid`` (the recorded 19E
    6b gate, OPEN with owner 19E-PG), never a hand-inserted v2 plan. The
    numeric-REJECTION criterion the v2 plan would carry stays OPEN behind
    that gate: only this refusal is reachable honestly, and this file pins
    that refusal, not a dressed ``needs_input`` resolution."""
    # EXPLICITLY LABELED budget scenario: the read leg plus the two analyze
    # legs run more generation legs than the deployment default admits, so the
    # scenario raises ITS OWN allowance to four - the maintained cycle door then
    # writes a four-grant repair cycle for it. Nothing here is a default-ceiling
    # proof: those live in the ceiling tests, which never relabel this.
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-wrong-mean", cycle_budget=4
    )
    step_out_read = _task_node(journey.graph, "step", journey.state)
    dispatch_out_read = _task_node(
        journey.graph, "dispatch", journey.state, step_out_read["cursor"]
    )
    step_out = _task_node(journey.graph, "step", journey.state, dispatch_out_read["cursor"])
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])

    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    published_report = json.loads(_stored_bytes(report_row).decode("utf-8"))
    assert published_report["outcome"] == "output_invalid"
    assert published_report["exit_code"] == 0, "a zero-exit run stays eligible work"
    assert any(
        "unexpected output" in finding for finding in published_report["findings"]
    ), "the maintained observation contract reports the stale extra output"

    # The failed step stays eligible: the maintained switch selects a fresh
    # repair attempt rather than banning the step.
    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["attempt"] == 2, "the failed step was re-selected: never banned"
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    assert "stopped" not in dispatch_out2["cursor"]

    # Verification stays NOT passed on the maintained plan: the same recorded
    # 19E gate refuses, pinned where it refuses.
    with pytest.raises(VerificationError) as stored_gap, TestSessionLocal() as db:
        verify_step_v6(
            db, claim=journey.claim, task_id=journey.task_id, step_id="analyze"
        )
    assert stored_gap.value.code == "plan_invalid"

    with TestSessionLocal() as db:
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .all()
        )
    assert sorted(row.ordinal for row in attempts) == [1, 2], (
        "both wrong-mean attempts are durable: the step was re-attempted"
    )
    assert {row.status for row in attempts} == {"failed"}
    assert journey.transport.requests == 3, "the read leg plus the two analyze legs"
    assert journey.transport.script_consumed == 3
    assert journey.poison_factory_calls == []


def test_context_overflow_preserves_input_without_dispatch(monkeypatch, tmp_path):
    """Tasks 5/7 split (overflow half): an overflowing turn's input stays
    durable at the session level while the honest provider error stops any
    dispatch, charge or attempt - and the static script was never asked at
    all."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-overflow")
    clients = FakeClients(["overflow reply"])
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=_durable_runtime_factory(
            clients, content="large " * 100, context_bytes=80
        ),
    )
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    with pytest.raises(ProviderError) as refused:
        graph.invoke(
            {"new_input": _conversation_input("large " * 100, 0)},
            config=config,
            durability="sync",
        )
    assert refused.value.code == "context_limit_exceeded"
    assert journey.transport.requests == 0, "the overflow never reached the transport"
    checkpoint = graph.get_state(config)
    assert checkpoint.values["entries"][0]["message"]["content"] == "large " * 100
    assert Worker._v6_checkpoint_disposition(checkpoint) == "recover"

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
        assert (
            db.query(ToolOperation).filter_by(run_id=admitted.id).count() == 0
        ), "the overflow stopped any dispatch"
        assert (
            db.query(TaskStepAttempt).filter_by(run_id=admitted.id).count() == 0
        ), "no charge or attempt after the overflow"
        assert (
            db.query(SessionEntry).filter_by(session_id=session.id).count() == 1
        ), "the overflow did not double-admit"


def test_typed_yes_cannot_authorize_bound_continuation(monkeypatch, tmp_path):
    """Tasks 3/15: a typed "yes" cannot consume an open plan confirmation and
    never touches the grant ledger: the inbox stays queued and the decision
    stays open at the durable row level."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-typed-yes")
    with TestSessionLocal() as db:
        decision = TaskDecisionRecord(
            task_id=journey.task_id,
            run_id=journey.run_id,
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
        yes = Message(
            conversation_id=journey.conversation_id, run_id=None, role="user",
            content="yes",
        )
        db.add(yes)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=journey.conversation_id,
                message_id=yes.id,
                client_request_id=str(uuid.uuid4()),
                request_digest="b" * 64,
                sequence=2,
                disposition=None,
                status="awaiting",
                request_json="{}",
            )
        )
        db.commit()
        assigned = assign_next_message(
            db,
            conversation_id=journey.conversation_id,
            user_id=journey.user_id,
            now=datetime.now(UTC),
        )
        assert assigned is not None
        assert assigned.disposition == "queued"
        assert assigned.run_id is None
        assert db.get(TaskDecisionRecord, decision.id).state == "open"
        allowance = db.get(TaskAllowanceRecord, journey.task_id)
        grant_count = allowance.count if allowance is not None else 0
        db.rollback()

    assert journey.transport.requests == 0, "the typed yes reached no model leg"
    with TestSessionLocal() as db:
        allowance = db.get(TaskAllowanceRecord, journey.task_id)
        assert (allowance.count if allowance is not None else 0) == grant_count
    assert journey.poison_factory_calls == []


def test_manual_tool_import_serializes_once(monkeypatch, tmp_path):
    """Tasks 5/6: a manual tool outcome imports exactly once through the
    owned-session door; replays stay idempotent and the owner release closes
    the session cleanly."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-manual-import")
    with TestSessionLocal() as db:
        # The outcome a maintained manual door really commits: a model-free
        # tool run in this conversation and its one succeeded operation - the
        # v6-native runtime never writes a tool Message row.
        manual_run = Run(
            conversation_id=journey.conversation_id,
            project_id=journey.lane["project_id"],
            status="completed",
            kind="tool",
            graph_version=3,
        )
        db.add(manual_run)
        db.flush()
        db.add(
            ToolOperation(
                run_id=manual_run.id,
                project_id=journey.lane["project_id"],
                conversation_id=journey.conversation_id,
                principal_id=journey.lane["user_id"],
                logical_call_id="manual:0:call:0",
                capability_id="workspace_list_dir",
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
                session_id=journey.session_id,
                claim=journey.claim,
                outcome_id=uuid.uuid4(),
            )
        db.rollback()
        owner = acquire_session_owner(db, claim=journey.claim)
        first = import_manual_outcome(
            db, session_id=journey.session_id, claim=journey.claim, outcome_id=manual_run.id
        )
        replay = import_manual_outcome(
            db, session_id=journey.session_id, claim=journey.claim, outcome_id=manual_run.id
        )
        assert first.id == replay.id
        assert first.session_id == owner.session_id
        db.commit()
        entries = db.query(SessionEntry).filter_by(session_id=journey.session_id).all()
        frontier = [entry for entry in entries if entry.provenance == "message"]
        imported = [entry for entry in entries if entry.provenance == "operation"]
        assert len(frontier) == 1 and len(imported) == 1, (
            "the admission door's own frontier entry plus exactly one entry "
            "for the imported outcome: the replay serialized no second row"
        )
        assert imported[0].stable_id == f"manual-outcome:{manual_run.id}"
        assert first.sequence == imported[0].sequence

        run = db.get(Run, journey.run_id)
        run.status = "completed"
        db.query(RunJob).filter_by(run_id=run.id).one().lease_until = None
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()
        assert journey.session_owner_run_is_none()
        with pytest.raises(SessionAdmissionError, match="session is unavailable"):
            import_manual_outcome(
                db,
                session_id=journey.session_id,
                claim=journey.claim,
                outcome_id=manual_run.id,
            )
        db.rollback()

    assert journey.transport.requests == 0
    assert journey.poison_factory_calls == []


def test_no_inference_escalation_after_bounded_repair(monkeypatch, tmp_path):
    """Tasks 6/12/13/14: the initial cycle's doors admit within their pins and
    the non-initial cycle stays an OPEN door - validate refuses with grant-
    absence, proving no inference escalated beyond authorization."""
    # EXPLICITLY LABELED budget scenario: the read leg plus the two analyze
    # legs run more generation legs than the deployment default admits, so the
    # scenario raises ITS OWN allowance to four, and the maintained cycle door
    # writes the cycle row it runs under from that allowance. The DEFAULT-ceiling
    # proof lives in the ceiling tests, which never relabel this scenario.
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-no-escalation",
        cycle_budget=4,
    )
    step_out_read = _task_node(journey.graph, "step", journey.state)
    dispatch_out_read = _task_node(
        journey.graph, "dispatch", journey.state, step_out_read["cursor"]
    )
    step_out = _task_node(journey.graph, "step", journey.state, dispatch_out_read["cursor"])
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    assert dispatch_out2["cursor"]["attempt"] == 2, (
        "the second dispatch ran within attempt 2 of the same cycle"
    )

    with TestSessionLocal() as db:
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=journey.task_id, status="active")
            .one()
        )
        # Within the pinned initial cycle: admitted, no grant fabricated.
        validate_attempt_cycle(
            attempt_ordinal=2,
            cycle_ordinal=cycle.ordinal,
            total_attempts=cycle.total_attempts,
            grant_id=cycle.grant_id,
        )
        # The second cycle would need grant authority: OPEN door, pinned
        # as refused, never stubbed - the cycle authority refuses grant-
        # absence with its pinned code.
        with pytest.raises(TaskCycleError) as open_door:
            validate_attempt_cycle(
                attempt_ordinal=1,
                cycle_ordinal=cycle.ordinal + 1,
                total_attempts=cycle.total_attempts,
                grant_id=cycle.grant_id,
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
                task_id=journey.task_id,
                cycle_ordinal=2,
                grant_id=uuid.uuid4(),
                now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            )
        assert ledger_door.value.code == "cycle_grant_unavailable"
        assert (
            "no unconsumed repair-cycle grant names that cycle for this task"
            in str(ledger_door.value)
        )
        rows = db.query(TaskStepAttempt).filter_by(task_id=journey.task_id).all()
    assert sorted(row.ordinal for row in rows) == [1, 1, 2], (
        "the read step, then analyze attempts 1 and 2"
    )
    assert cycle.grant_id is None
    assert journey.transport.requests == 3, (
        "no extra generation beyond the read leg and the two attempts"
    )
    assert journey.poison_factory_calls == []


def test_task_usage_and_grants_survive_two_episodes(monkeypatch, tmp_path):
    """Tasks 12/15: monotonic lifetime accounting - usage totals and grants
    survive the episode boundary with a second task and run, and the second
    episode never re-counts the first's work."""
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-two-episodes",
    )
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    assert "stopped" not in dispatch_out["cursor"], (
        "the cycle stays open: no continuation grant was needed"
    )
    with TestSessionLocal() as db:
        first_usage = _v6_ledger(db, journey.task_id)["usage"]
        assert first_usage == {"steps": 1, "model_turns": 1, "tool_calls": 1}
        first_grant = db.get(TaskAllowanceRecord, journey.task_id)
        assert first_grant is not None

        owner = acquire_session_owner(db, claim=journey.claim)
        db.commit()
        run = db.get(Run, journey.run_id)
        run.status = "completed"
        db.query(RunJob).filter_by(run_id=run.id).one().lease_until = None
        db.commit()
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()
        second = Message(
            conversation_id=journey.conversation_id, role="user", content="second episode"
        )
        db.add(second)
        db.flush()
        run_b = admit_session_input(
            db,
            user_id=journey.user_id,
            conversation_id=journey.conversation_id,
            message_id=second.id,
            through_sequence=2,
        )
        db.commit()
        assert run_b.id == run.id, (
            "the second episode extends the SAME run row: one conversation, one "
            "run_id"
        )
        second_usage = _v6_ledger(db, journey.task_id)["usage"]
        assert second_usage == first_usage, "the first task's usage stayed monotonic"
        grant_after = db.get(TaskAllowanceRecord, journey.task_id)
        assert grant_after.count == first_grant.count, "no grant was consumed or invented"
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=journey.task_id).count() == 1
        ), "the second episode did no work of its own"

    assert journey.transport.requests == 1
    assert journey.poison_factory_calls == []


def test_default_ceilings_are_reported_honestly(monkeypatch, tmp_path):
    """Gate 1 (blocker-4 carry), observed first then pinned at the DEFAULT
    ceiling - and the ceiling row is the MAINTAINED cycle door's own write, not
    a fixture insert: the fixture never touches ``planning_v2_total_attempts_per_cycle``
    (deployment default 3, ``config.py:34``), and ``create_initial_repair_cycle``
    (``runs/tasks/v6_state.py:42``) reads that setting into the cycle row it
    creates; ``runs/tasks/state.py:283`` refuses a cycle above that setting. The
    lane never widens a loop limit either (the declared rows stay at the
    admission door's writes). Under Task 4's ``RunBudget``, a v6 run's attempt
    budget spans ``episode_limits.max_generation_attempts`` (5 here, from the
    profile's ``max_attempts``) and keeps ``tool_calls_allowed=True`` because
    each step dispatches through the gateway without reserving a follow-up
    model turn inside ``run_model_turn``, so the third generation - the repair
    attempt - asks ``tool_choice='auto'`` while staying within the 3-attempt
    repair cycle grant. When the model returns prose without calling a tool,
    the maintained machinery refuses the stale re-dispatch at its own
    ``invalid_request`` door with nothing new minted: one sandbox command
    ran, three model legs were asked, two attempt rows are durable. The claim
    this lane states is exactly the CYCLE AUTHORITY'S refusal: attempt ordinal
    4 of a three-grant cycle is refused by the door itself with
    ``cycle_attempt_limit``. What it does NOT claim is an observed run of three
    automatic attempts followed by no fourth - that execution stays OPEN with
    owner 19E-PG. The refusal is reported, never papered over by a canned
    ceiling copy."""
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-loop-ceiling",
        widen_loop_limits=False,
    )
    step_out_read = _task_node(journey.graph, "step", journey.state)
    dispatch_out_read = _task_node(
        journey.graph, "dispatch", journey.state, step_out_read["cursor"]
    )
    step_out = _task_node(journey.graph, "step", journey.state, dispatch_out_read["cursor"])
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["attempt"] == 2, "the repair attempt stayed within the cycle grant"
    assert journey.transport.seen[2]["tool_choice"] == "auto", (
        "under Task 4's RunBudget, a v6 step within the 5-attempt episode cap "
        "asks tool_choice='auto' because gateway dispatch needs no follow-up "
        "model turn inside the same request"
    )
    with pytest.raises(ProviderError) as refused:
        _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    assert refused.value.code == "invalid_request", (
        "the maintained machinery refuses the stale re-dispatch at its own "
        "door: the ceiling left no new call to run"
    )
    assert "already has a result" in str(refused.value)
    assert len(journey.wire.commands) == 1, (
        "the refused repair minted no sandbox work: only the first analyze "
        "command ever ran at the wire edge"
    )

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=journey.task_id).all()
        ledger = _v6_ledger(db, journey.task_id)
        run = db.get(Run, journey.run_id)
        declared = json.loads(run.execution_configuration)["episode_limits"]
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=journey.task_id, status="active")
            .one()
        )
        with pytest.raises(TaskCycleError) as fourth_attempt:
            validate_attempt_cycle(
                attempt_ordinal=cycle.total_attempts + 1,
                cycle_ordinal=cycle.ordinal,
                total_attempts=cycle.total_attempts,
                grant_id=cycle.grant_id,
            )
    assert fourth_attempt.value.code == "cycle_attempt_limit", (
        "the claim this lane states is exactly the cycle authority's refusal: "
        "attempt ordinal 4 of this three-grant cycle is refused at the door "
        "itself - an observed run of three automatic attempts followed by no "
        "fourth is NOT demonstrated here and stays OPEN with owner 19E-PG"
    )
    assert cycle.total_attempts == settings.planning_v2_total_attempts_per_cycle == 3, (
        "the cycle row carries the ceiling the MAINTAINED cycle door wrote from "
        "the deployment setting (v6_state.create_initial_repair_cycle reads "
        "planning_v2_total_attempts_per_cycle, config.py:34): this installation "
        "never touched that setting and never inserted the row's value"
    )
    assert sorted((row.step_id, row.ordinal, row.status) for row in rows) == [
        ("analyze", 1, "failed"),
        ("read", 1, "succeeded"),
    ], "two attempt rows are durable: the ceiling stopped the third attempt"
    assert ledger["rows"] == [
        ("step:analyze:attempt:2:tool_call", {"tool_calls": 1})
    ], (
        "the refused re-dispatch leaves exactly its own charge open: nothing "
        "else settled, and the ceiling never invented a receipt"
    )
    assert _dispatch_consumed(ledger["consumed"]) == {
        "steps": 2,
        "model_turns": 3,
        "tool_calls": 2,
    }
    assert declared["max_tool_calls"] == 16 and declared["max_generation_attempts"] == 5, (
        "the ceiling rows stayed at the admission door's own declared writes: "
        "this lane never widened a limit to dress the refusal up"
    )
    assert journey.transport.requests == 3, (
        "three model legs asked: the ceiling refused the tool call inside the "
        "leg the budget admitted, and minted nothing after"
    )
    assert journey.transport.script_consumed == 3, (
        "a refusal consumes no scripted answer: never the last one again"
    )
    assert journey.transport.script_length == 3
    assert journey.poison_factory_calls == []


def test_transport_surface_is_read_only(monkeypatch, tmp_path):
    """R5: the journey's transport exposes read-only accessors - counts,
    lengths and bounded identity only - and refuses mutation, so no test can
    restage the recorded evidence; message bodies never stay retained."""
    journey = PlanningJourney(monkeypatch, tmp_path, scenario="refusal-two-tasks")
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    assert "stopped" not in dispatch_out["cursor"]

    with pytest.raises(AttributeError):
        journey.transport.requests = 99
    with pytest.raises(AttributeError):
        journey.transport.seen = []
    assert journey.transport.requests == 1
    seen = journey.transport.seen
    assert len(seen) == 1
    entry = seen[0]
    assert set(entry) == {"request", "model", "roles", "content_lengths", "tools", "tool_choice"}, (
        "counts, lengths and bounded identity only"
    )
    # R5 non-aliasing: the entry handed back is a read-only view, and the
    # values inside it are immutable too - no nested mutation can restage
    # what the transport recorded.
    with pytest.raises(TypeError):
        entry["roles"] = ["assistant"]
    with pytest.raises(AttributeError):
        entry["roles"].append("assistant")
    with pytest.raises(TypeError):
        entry["tools"] = ()
    assert journey.transport.seen == seen, (
        "the recorded evidence stayed exactly as recorded after the refused "
        "mutation attempts: nothing a caller was handed can restage it"
    )
    log_lines = (tmp_path / "model-transport-calls.jsonl").read_text().splitlines()
    assert len(log_lines) == 1
    assert len(log_lines[0]) < 400, "bounded call metadata, never raw bodies"
    assert journey.poison_factory_calls == []

    # deep immutability: a DICT-valued tool_choice is the shape a caller could
    # hand the transport, and the recorded evidence must not alias it. The
    # guard's own scripted transport answers it, then the request's dict is
    # mutated twice - the recorded evidence stayed exactly as recorded, and
    # every nested mutation through the view the transport handed out is
    # refused.
    guard = StrictScriptTransport(load_script("transport-guards"))
    asked = {"type": "function", "function": {"name": "python_execute"}}
    asyncio.run(
        guard.create(
            messages=[{"role": "user", "content": "guard answer"}],
            tools=[{"function": {"name": "python_execute"}}],
            tool_choice=asked,
        )
    )
    assert guard.requests == 1 and guard.script_consumed == 1
    recorded = guard.seen[0]["tool_choice"]
    assert recorded == {
        "type": "function",
        "function": {"name": "python_execute"},
    }, "the recorded view carries exactly what the request asked"
    asked["function"]["name"] = "restaged"
    asked["type"] = "restaged"
    assert guard.seen[0]["tool_choice"] == recorded, (
        "mutating the caller's own request dict after the fact restaged nothing: "
        "no recorded value aliases the request kwargs"
    )
    with pytest.raises(TypeError):
        recorded["mode"] = "auto"
    with pytest.raises(TypeError):
        recorded["function"]["name"] = "restaged"
    with pytest.raises(TypeError):
        del recorded["type"]
    with pytest.raises(AttributeError):
        recorded["function"].pop("name", None)
    assert guard.seen[0]["tool_choice"] == recorded, (
        "the evidence stayed as recorded after every refused nested mutation"
    )


def test_sandbox_leg_table_refuses_a_dispatch_it_does_not_declare(monkeypatch, tmp_path):
    """W6: the scenario wire's sandbox leg table is strict. A dispatch past
    the declared legs gets the wire's OWN bounded refusal - never the last
    leg repeated - and an empty table raises that refusal instead of an
    index error, so unexpected sandbox work is never silently absorbed."""
    from tests.fixtures.planning_v2.journey import (
        _leg_table,
        _SandboxLegsExhausted,
        _ScenarioWire,
    )

    one_leg = _leg_table("refusal-two-episodes")
    assert len(one_leg) == 1
    wire = _ScenarioWire(one_leg)
    assert wire._leg_for(0)["program"], "the declared leg answers its dispatch"
    with pytest.raises(_SandboxLegsExhausted) as bounded:
        wire._leg_for(1)
    assert "no leg to answer" in str(bounded.value), (
        "the wire names the bound refusal: it never repeats the last leg"
    )

    empty = _ScenarioWire(())
    with pytest.raises(_SandboxLegsExhausted) as empty_refusal:
        empty._leg_for(0)
    assert "declares 0 sandbox leg" in str(empty_refusal.value), (
        "an empty table raises the bounded refusal, not an incidental index "
        "error"
    )


