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
    TaskDecisionRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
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
from tests.test_conversation_graph import FakeClients, _runtime_factory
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
    writes the durable request) -> the lane's OWN model leg types the yes and
    ``apply_decision`` consumes it bound to that request row -> the APPROVED
    plan row is the executed row (decision-row digest/revision pinned at the
    durable level) -> a real maintained KeyError publication whose attempt cites
    its own published report row -> fresh diagnosis and an immutable corrected
    source -> the corrected leg publishes its declared outputs through the
    maintained publication door, read back from the durable rows -> the v6
    verify edge refuses HONESTLY with the stored-plan gap (the 19E ``plan_invalid``
    gate stays OPEN with owner 19E-PG; no hand-inserted plan row dresses it up)
    -> durable ledger -> a FRESH maintained worker over the durable job shows
    the refusal boundary (product rows record it; the committed-effects REPLAY
    stays OPEN with the same owner) -> zero real SDK client-factory calls on
    every path. Two model legs plus the typed-yes chat leg, one session thread,
    no authority transfer."""
    # EXPLICITLY LABELED budget scenario: this journey's repair chain needs
    # five generation reservations admitted (the typed-yes chat leg plus the
    # three tool-carrying model legs each stay admitted while one further
    # request can still be reserved), so the scenario declares that ceiling
    # itself. The repair-CYCLE row it runs under still grants three step
    # attempts - pinned read-back below - and every default-ceiling proof
    # lives in the ceiling tests, which never relabel this.
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="discuss-repair-restart",
        cycle_total_attempts=3,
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
    # (``park_task_wait`` writes the durable plan-confirmation request; the
    # lane only observes it). The typed yes travels from the lane's OWN model
    # leg into the decision command, and ``apply_decision`` - the maintained
    # plan-approval door - binds that command to the request row: revision,
    # digest and action vocabulary are the door's own checks.
    typed_reply = journey.chat_turn("Review the plan and reply with a typed decision.")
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
        parked_binding = (
            parked_row.request_id,
            parked_row.plan_revision,
            parked_row.expected_digest,
            parked_row.kind,
        )
    assert parked_binding[3] == "plan_confirmation"
    journey.confirm_plan_through_decision(typed_reply)
    assert typed_reply.strip().lower().startswith("confirm"), (
        "the typed yes really came from the lane's model leg: it is what the "
        "decision command below was built from"
    )
    with TestSessionLocal() as db:
        decision_row = (
            db.query(TaskDecisionRecord)
            .filter_by(request_id=parked_binding[0])
            .one()
        )
        assert decision_row.state == "confirmed"
        assert (
            decision_row.request_id,
            decision_row.plan_revision,
            decision_row.expected_digest,
            decision_row.kind,
        ) == parked_binding
        assert decision_row.actor_id == journey.user_id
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
    assert str(journey.input_ref.id) in read_op.input_artifact_refs, (
        "the committed read origin names the observations artifact the "
        "consuming step will select: no fixture wrote this row"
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
    assert "KeyError: 'temperature'" in _stored_bytes(report_row).decode("utf-8")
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
    assert cycle.total_attempts == 3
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
        assert run_row.status == "failed" and run_row.error_code == "execution_interrupted", (
            "the refusal is recorded durably by the maintained failure door"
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


def _companion_legs(journey, claim_tag: str, artifact_ids: tuple[str, ...] = ()):
    """Run A ends at the maintained finalization door; B is admitted and takes
    its lease through the maintained v6 acquisition door (``claim_run``) on the
    queued command the admission door wrote. No fixture writes a run status,
    lease, fence or execution snapshot: B's pinned snapshot is the admission
    door's own write for this installation (both declared tools enabled), and
    the published-artifact selection travels in B's inbox REQUEST as data the
    door pins into that snapshot.
    """
    from src.openship.runs.models import RunJob
    from src.openship.runs.queue import claim_run, finalize

    with TestSessionLocal() as db:
        owner_a = acquire_session_owner(db, claim=journey.claim)
        db.commit()
    with TestSessionLocal() as db:
        assert (
            finalize(db, journey.run_id, journey.claim.fence, {"status": "success"})
        ), "the maintained finalization door closes the finished run"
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
        assert run_b.id != journey.run_id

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


def test_two_tasks_share_context_not_authority(monkeypatch, tmp_path):
    """Tasks 2/5/12: two v6 tasks in one conversation share the context
    rows while authority transfers only through the owner door and each
    ledger stays its own - asserted at the ledger, not the narration. The
    companion's task record, plan row and initial cycle are written by the
    MAINTAINED ``save_plan`` door, not hand-seeded."""
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-two-tasks", cycle_total_attempts=3
    )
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

    run_b, claim_b = _companion_legs(journey, "companion")

    plan_b = TaskPlan(
        revision=1,
        intent="Summarize the thread so far.",
        steps=(
            TaskStep(
                id="summarize",
                intent="Summarize the thread so far.",
                capability=journey.python_ref,
                completion_checks=("The summary exists.",),
            ),
        ),
        available_capabilities=(journey.python_ref,),
        status="validated",
    )
    journey.seed_followup_lane(claim_b, plan_b)

    with TestSessionLocal() as db:
        task_b = db.query(TaskRecord).filter_by(run_id=run_b.id).one()
        # Ledgers are disjoint: A's dispatch charged only A's task.
        settled_a = _v6_ledger(db, journey.task_id, run_id=journey.run_id)
        settled_b = _v6_ledger(db, task_b.id, run_id=run_b.id)
        assert _dispatch_consumed(settled_a["consumed"]) == {
            "steps": 1,
            "model_turns": 1,
            "tool_calls": 1,
        }
        assert settled_b["rows"] == []
        assert _dispatch_consumed(settled_b["consumed"]) == {}
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=task_b.id).count() == 0
        ), "the companion did no work of its own yet"
        assert task_b.status != "completed"
        assert db.get(TaskRecord, journey.task_id).status != "completed"
        assert task_b.id != journey.task_id
        companion_rows = db.query(TaskPlanRecord).filter_by(task_id=task_b.id).all()
        assert len(companion_rows) == 1, (
            "the save door wrote the companion's single plan row"
        )
        companion_cycle = db.query(TaskRepairCycle).filter_by(task_id=task_b.id).one()
        assert companion_cycle.grant_id is None

    assert journey.transport.requests == 1
    assert journey.poison_factory_calls == []


def test_followup_consumes_exact_chart_artifact(monkeypatch, tmp_path):
    """Tasks 3/11: the follow-up consumes the EXACT published artifact - the
    maintained binding door pins its id/digest and the maintained gateway
    dispatch hands its bytes to the sandbox wire (observable upload), so
    consumption is a real effect, not a bound-and-idle assertion."""
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-two-tasks", cycle_total_attempts=3
    )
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

    run_b, claim_b = _companion_legs(
        journey, "followup", artifact_ids=(str(run_a_chart.id),)
    )

    plan_b = TaskPlan(
        revision=1,
        intent="Re-read the published chart artifact.",
        steps=(
            TaskStep(
                id="consume",
                intent="Re-read the published chart artifact.",
                capability=journey.python_ref,
                completion_checks=("The chart content is read back.",),
            ),
        ),
        available_capabilities=(journey.python_ref,),
        status="validated",
    )
    journey.seed_followup_lane(claim_b, plan_b)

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
            plan_revision=1,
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
                "plan_revision": 1,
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
    # legs need four generation reservations admitted (a tool-carrying request
    # only stays admitted while one further request can still be reserved), so
    # this scenario declares that ceiling; the repair-cycle row below still
    # grants three step attempts, which is what bounds the repair loop.
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-wrong-mean", cycle_total_attempts=3, cycle_budget=4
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
        runtime_factory=_runtime_factory(clients, context_bytes=80),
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
        outcome = Message(
            conversation_id=journey.conversation_id,
            run_id=journey.run_id,
            role="tool",
            content='{"result":"ok"}',
        )
        db.add(outcome)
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
            db, session_id=journey.session_id, claim=journey.claim, outcome_id=outcome.id
        )
        replay = import_manual_outcome(
            db, session_id=journey.session_id, claim=journey.claim, outcome_id=outcome.id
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
        assert imported[0].stable_id == f"manual-outcome:{outcome.id}"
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
                outcome_id=outcome.id,
            )
        db.rollback()

    assert journey.transport.requests == 0
    assert journey.poison_factory_calls == []


def test_no_inference_escalation_after_bounded_repair(monkeypatch, tmp_path):
    """Tasks 6/12/13/14: the initial cycle's doors admit within their pins and
    the non-initial cycle stays an OPEN door - validate refuses with grant-
    absence, proving no inference escalated beyond authorization."""
    # EXPLICITLY LABELED budget scenario: the read leg plus the two analyze
    # legs need four generation reservations admitted (a tool-carrying request
    # only stays admitted while one further request can still be reserved), so
    # this scenario declares that ceiling; the cycle row it runs under still
    # grants three step attempts, pinned read-back below.
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-no-escalation",
        cycle_total_attempts=3,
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
        cycle_total_attempts=3,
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
        assert run_b.id != run.id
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
    """Gate 1 (blocker-4 carry), observed first then pinned under the DEFAULT
    ceiling: the fixture never touches ``planning_v2_total_attempts_per_cycle``
    - the deployment runs at its OWN default 3, read back from the cycle row
    below - and never widens a loop limit (the declared rows stay at the
    admission door's writes). A tool-carrying model request is only admitted
    while one further request can still be reserved, so the third generation
    - the repair attempt - is admitted by the maintained budget WITH ITS TOOL
    LIST TAKEN OFF: the transport's recorded evidence pins the request the
    budget admitted asked ``tool_choice='none'``, so the ceiling - never the
    script - is what refuses that tool call. The prose answer leaves no new
    call, and the maintained machinery refuses the stale re-dispatch at its
    own ``invalid_request`` door with nothing new minted: one sandbox command
    ran, three model legs were asked, two attempt rows are durable. 'No
    automatic fourth attempt' is pinned at those rows AND at the cycle
    authority itself, which refuses attempt ordinal 4 of a three-grant cycle
    with ``cycle_attempt_limit`` - the refusal is reported, never papered
    over by a canned ceiling copy."""
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-loop-ceiling",
        cycle_total_attempts=3,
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
    assert journey.transport.seen[2]["tool_choice"] == "none", (
        "the maintained budget admitted the third generation with its tool "
        "list taken off: the deployment's own ceiling is what narrowed this "
        "request, and the static script answered exactly what was asked"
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
        "the cycle authority refuses an automatic attempt beyond its pinned "
        "grant: the fourth attempt never exists, at the door itself"
    )
    assert cycle.total_attempts == 3, (
        "the cycle row carries the deployment default ceiling "
        "(planning_v2_total_attempts_per_cycle = 3, untouched by this fixture)"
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
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-two-tasks", cycle_total_attempts=3
    )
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


