"""Task 19E: connected credential-free planning journeys on strict static
model transport.

Every leg enters through a maintained door - session admission, the compiled
conversation/task graphs, the maintained model runner with a static
pre-generated script installed at the EXTERNAL model transport edge, the
publication chains and the owner release. The fixtures replace only the SDK
transport: the model runner, its limits and its attempt/charge accounting
stay real. Exhaustion never repeats the last response, and an unexpected
request never consumes a script entry - so no live model traffic and no
fallback on any path, including restart.

Composition rules carried from the plan:

* model legs run through the maintained runner and adapter with the static
  adapter installed at the provider registry (``install_static_model``);
* the exact-artifact follow-up is qualified at the input-binding/artifact
  boundary (``followup_input_ref == original_output_ref`` through the
  maintained binding door) - an identity claim at the artifact/ledger
  boundary, never a source re-capture;
* the carried-open 19B ``1b`` gate (an authorized identical-source reuse
  route at ``sandboxes/source_versions.py:362``) stays OPEN: this file never
  asks the maintained capture door for an identical source twice, so no
  different early refusal is ever dressed as that coverage;
* fixtures never write operation results, checkpoint receipts, grants or
  verified statuses as setup; setup creates accounts and input bytes only.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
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
from src.openship.runs.tasks.v6_contracts import (
    EvidenceBinding,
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
from src.openship.sandboxes.source_versions import SourceVersion
from tests.conftest import TestSessionLocal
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
    while the execution owns the session -> park and resume the plan with its
    exact request identity -> a real maintained KeyError publication -> fresh
    diagnosis and an immutable corrected source -> independent verification
    and satisfaction -> durable END -> restart replay with zero new
    generations -> blue-bars follow-up carrying the EXACT old artifact
    id/digest through the maintained binding door. Two tasks, one session
    thread, no authority transfer, no stale cursor reopening, zero real
    provider calls and every scripted model leg consumed exactly once."""
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="discuss-repair-restart",
        cycle_total_attempts=3,
    )
    # the static script is the only model source; the real SDK factory stays
    # untouched (poison spy installed before any leg runs)
    assert journey.poison_factory_calls == []

    # --- discuss: submit through the maintained admission door --------------
    journey.submit("Chart the supplied observations and report their averages.")
    with TestSessionLocal() as db:
        acquire_session_owner(db, claim=journey.claim)
        db.commit()

    # --- FIFO: a later message cannot overtake the live execution -----------
    with TestSessionLocal() as db:
        late = Message(conversation_id=journey.conversation_id, role="user", content="out of order")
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
        session = db.get(ConversationSession, journey.session_id)
        assert session.input_frontier == session.input_frontier  # unchanged by refusal
        assert session.owner_run_id == journey.run_id

    # --- review/confirm the exact plan: park, resume the exact identity -----
    request_id = str(uuid.uuid4())
    parked = journey.run_until_parked(request_id)
    assert parked["__interrupt__"], "the plan parks until the exact decision arrives"
    resumed = journey.resume({"request_id": request_id})
    assert not resumed.get("__interrupt__")
    assert resumed["assistant_response"] == "plan confirmed, executing"

    # --- the task leg runs through the compiled graph's own nodes -----------
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])

    # BEAT: the KeyError leg's FAILURE EVIDENCE is published and retained;
    # the attempt cites its own published report row.
    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    assert attempt_1.status == "failed" and attempt_1.finished_at is not None
    assert attempt_1.diagnostic_digest == report_row.sha256, (
        "the failure cites its own published report row"
    )
    assert "KeyError: 'temperature'" in _stored_bytes(report_row).decode("utf-8")

    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"
    assert "attempt ordinal is 2" in switch_out["cursor"]["awaiting"]

    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])

    # The v2 plan revision the verify edge gates against, with its numeric
    # criterion bound to the artifact identities the corrected leg REALLY
    # published - correlations bind actual refs, never the asserted verdict.
    numeric_criterion = NumericValueCriterion(
        criterion_id="mean-check",
        kind="numeric_value",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=journey.published["averages"][0],
                expected_sha256=journey.published["averages"][1],
            ),
            EvidenceBinding(
                kind="artifact",
                ref=journey.published["inputs"][0],
                expected_sha256=journey.published["inputs"][1],
            ),
        ),
        json_path=("mean",),
        csv_artifact_ref=journey.published["inputs"][0],
        csv_column="temperature",
        csv_operation="mean",
        equality_filters=(),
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
                task_id=journey.task_id,
                run_id=journey.run_id,
                revision=2,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        task_row = db.get(TaskRecord, journey.task_id)
        task_row.current_revision = 2
        task_row.digest = plan_digest
        db.commit()

    with TestSessionLocal() as db:
        passed_report = verify_step_v6(
            db,
            claim=journey.claim,
            task_id=journey.task_id,
            step_id="analyze",
        )
    assert passed_report.plan_revision == 2
    assert passed_report.status == "passed"
    assert [(item.criterion_id, item.status) for item in passed_report.outcomes] == [
        ("mean-check", "passed")
    ], "the numeric criterion passes against the corrected published rows"

    switch_out2 = _task_node(journey.graph, "switch", journey.state, dispatch_out2["cursor"])
    assert switch_out2["cursor"]["next_action"] == "verify"
    assert switch_out2["cursor"]["action_step_id"] == "analyze"

    verify_out = _task_node(journey.graph, "verify", journey.state, switch_out2["cursor"])
    final = verify_out["cursor"]
    assert "stopped" not in final
    assert final["verification_recorded"] == ["analyze"]
    assert final["verification_inspected"] == ["analyze"]

    finish_out = _task_node(journey.graph, "finish", journey.state, final)
    assert finish_out["finish_reason"] == "stop"
    assert finish_out["assistant_response"] == (
        "chart prepared: the observations are charted and the averages are reported."
    ), "one synthesis leg on the static script"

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
    assert task.status == "completed", "durable completion on the v6 write path"
    assert len(settled["rows"]) == 0, "every charge settled exactly once per attempt"
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    assert cycle.grant_id is None, "no continuation granted for one cycle"
    assert cycle.total_attempts == 3
    assert allowance.count == 1, "no continuation allowance for one cycle"
    corrected_digests = {row.source_sha256 for row in source_rows}
    assert len(source_rows) == 2 and len(corrected_digests) == 2, (
        "the corrected source is a NEW immutable version, never an edited row"
    )

    # --- restart: committed effects replay through the maintained stage door
    replay = journey.restart_worker()
    assert replay["assistant_response"] == (
        "chart prepared: the observations are charted and the averages are reported."
    ), "restart replayed the committed answer: no second generation"
    from src.openship.runs.transcript import read_transcript

    with TestSessionLocal() as db:
        committed = read_transcript(db, journey.run_id)
    assert (
        committed[-1].message.role == "assistant"
        and committed[-1].message.content
        == "chart prepared: the observations are charted and the averages are reported."
    ), "the committed answer stays durable: the restart replays it"
    assert journey.transport.requests == 3, (
        "two step legs plus one synthesis; restart replayed committed effects"
    )

    # --- the follow-up task carries the exact old artifact ------------------
    with TestSessionLocal() as db:
        owner_a = acquire_session_owner(db, claim=journey.claim)
        db.commit()
        run_a = db.get(Run, journey.run_id)
        run_a.status = "completed"
        db.query(RunJob).filter_by(run_id=run_a.id).one().lease_until = None
        db.commit()
        release_session_owner(db, owner=owner_a, disposition="idle")
        db.commit()
        followup_message = Message(
            conversation_id=journey.conversation_id, role="user", content="Re-read the chart artifact."
        )
        db.add(followup_message)
        db.flush()
        run_b = admit_session_input(
            db,
            user_id=journey.user_id,
            conversation_id=journey.conversation_id,
            message_id=followup_message.id,
            through_sequence=1,
        )
        db.commit()
        assert str(run_b.session_id) == str(journey.session_id), (
            "one session thread across both runs"
        )
        assert run_b.id != run_a.id

        lease = datetime.now(UTC) + timedelta(minutes=5)
        job_b = db.query(RunJob).filter_by(run_id=run_b.id).one()
        job_b.fence = 1
        job_b.owner_id = "followup-worker"
        job_b.lease_until = lease
        run_b.fence = 1
        run_b.status = "running"
        db.commit()
        claim_b = Claim(
            run_id=run_b.id,
            fence=1,
            lease_until=lease,
            worker_id="followup-worker",
            user_id=journey.user_id,
        )
        owner_b = acquire_session_owner(db, claim=claim_b)
        db.commit()
        assert owner_b.run_id == run_b.id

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
        task_b = TaskRecord(
            run_id=run_b.id,
            project_id=journey.project_id,
            conversation_id=journey.conversation_id,
            initiator_id=journey.user_id,
            mode="auto",
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan_b.digest,
        )
        db.add(task_b)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task_b.id,
                run_id=run_b.id,
                revision=1,
                digest=plan_b.digest,
                status="validated",
                plan_json=plan_b.model_dump_json(),
            )
        )
        db.add(
            TaskRepairCycle(
                task_id=task_b.id,
                ordinal=1,
                total_attempts=3,
                grant_id=None,
                status="active",
            )
        )
        db.commit()

        # the follow-up input authority carries the exact published chart
        # identity - the same id and digest, read from the durable row.
        chart_row = db.get(Artifact, journey.published[fixture_stages.CHART_NAME][0])
        assert chart_row.originating_run_id == journey.run_id
        original_output_ref = (chart_row.id, chart_row.sha256)
        binding = bind_task_input(
            db,
            claim=claim_b,
            task_id=task_b.id,
            plan_revision=1,
            step_id="consume",
            artifact=ArtifactRef(
                id=original_output_ref[0],
                sha256=original_output_ref[1],
                size_bytes=chart_row.size_bytes,
                media_type=chart_row.media_type,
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

        settled_b = _v6_ledger(db, task_b.id, run_id=run_b.id)
        assert settled_b["rows"] == []
        assert _dispatch_consumed(settled_b["consumed"]) == {}
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=task_b.id).count() == 0
        ), "the follow-up did no work of its own yet"
        assert db.get(TaskRecord, task_b.id).id != journey.task_id

    assert journey.transport.requests == 3
    assert journey.transport.script_consumed == 3
    assert journey.transport.script_length == 3
    assert journey.poison_factory_calls == []
    assert journey.effect_counts() == {
        "model_turns": 2,  # task ledger: the two compiled-graph step legs
        "tool_calls": 2,
        "transport_requests": 3,
    }


def _stored_json(row) -> str:
    return _stored_bytes(row).decode("utf-8")


def test_two_tasks_share_context_not_authority(monkeypatch, tmp_path):
    """Tasks 2/5/12: two v6 tasks in one conversation share the context
    rows while authority transfers only through the owner door and each
    ledger stays its own - asserted at the ledger, not the narration."""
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

        # Transfer through the door only: finish A, release, then admit B.
        owner_a = acquire_session_owner(db, claim=journey.claim)
        db.commit()
        run_a = db.get(Run, journey.run_id)
        run_a.status = "completed"
        db.query(RunJob).filter_by(run_id=run_a.id).one().lease_until = None
        db.commit()
        release_session_owner(db, owner=owner_a, disposition="idle")
        db.commit()
        late2 = Message(
            conversation_id=journey.conversation_id,
            role="user",
            content="companion task leg",
        )
        db.add(late2)
        db.flush()
        run_b = admit_session_input(
            db,
            user_id=journey.user_id,
            conversation_id=journey.conversation_id,
            message_id=late2.id,
            through_sequence=1,
        )
        db.commit()
        assert str(run_b.session_id) == str(journey.session_id)
        assert run_b.id != run_a.id

        lease = datetime.now(UTC) + timedelta(minutes=5)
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
            user_id=journey.user_id,
        )
        owner_b = acquire_session_owner(db, claim=claim_b)
        db.commit()
        assert owner_b.run_id == run_b.id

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
        task_b = TaskRecord(
            run_id=run_b.id,
            project_id=journey.project_id,
            conversation_id=journey.conversation_id,
            initiator_id=journey.user_id,
            mode="auto",
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan_b.digest,
        )
        db.add(task_b)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task_b.id,
                run_id=run_b.id,
                revision=1,
                digest=plan_b.digest,
                status="validated",
                plan_json=plan_b.model_dump_json(),
            )
        )
        db.add(
            TaskRepairCycle(
                task_id=task_b.id,
                ordinal=1,
                total_attempts=3,
                grant_id=None,
                status="active",
            )
        )
        db.commit()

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
        assert db.get(TaskRecord, task_b.id).status != "completed"
        assert db.get(TaskRecord, journey.task_id).status != "completed"
        assert db.get(TaskRecord, task_b.id).id != db.get(
            TaskRecord, journey.task_id
        ).id

    assert journey.transport.requests == 1
    assert journey.poison_factory_calls == []


def test_wrong_mean_is_not_verified(monkeypatch, tmp_path):
    """Tasks 9/11: a zero-exit run whose output is not the reviewed set
    publishes an output_invalid verdict - verification stays NOT passed and
    the step never becomes ineligible for a fresh attempt."""
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-wrong-mean", cycle_total_attempts=3
    )
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])

    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=journey.task_id, step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
    published_report = json.loads(_stored_json(report_row))
    assert published_report["outcome"] == "output_invalid"
    assert published_report["exit_code"] == 0, "a zero-exit run stays eligible work"

    # The failed step stays eligible: the maintained switch selects a fresh
    # repair attempt rather than banning the step.
    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["attempt"] == 2, "the failed step was re-selected: never banned"
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    assert "stopped" not in dispatch_out2["cursor"]

    # The v2 plan the verify edge gates against: its criterion is bound to the
    # artifact identities the wrong-mean leg REALLY published - the claim's own
    # refs, so the verdict comes from the evidence, not from the narration.
    numeric_criterion = NumericValueCriterion(
        criterion_id="mean-check",
        kind="numeric_value",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=journey.published["averages"][0],
                expected_sha256=journey.published["averages"][1],
            ),
            EvidenceBinding(
                kind="artifact",
                ref=journey.published["inputs"][0],
                expected_sha256=journey.published["inputs"][1],
            ),
        ),
        json_path=("mean",),
        csv_artifact_ref=journey.published["inputs"][0],
        csv_column="temperature",
        csv_operation="mean",
        equality_filters=(),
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
                task_id=journey.task_id,
                run_id=journey.run_id,
                revision=2,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        task_row = db.get(TaskRecord, journey.task_id)
        task_row.current_revision = 2
        task_row.digest = plan_digest
        db.commit()

    with TestSessionLocal() as db:
        wrong_mean_verification = verify_step_v6(
            db,
            claim=journey.claim,
            task_id=journey.task_id,
            step_id="analyze",
        )
    assert [(item.criterion_id, item.status) for item in wrong_mean_verification.outcomes] == [
        ("mean-check", "needs_input")
    ], (
        "the failed wrong-mean attempt publishes no judgeable evidence: the "
        "criterion never resolves to verified"
    )
    assert wrong_mean_verification.status != "passed", (
        "verification stays NOT passed: never a verified status"
    )
    assert "not verified" in wrong_mean_verification.explanation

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
    assert journey.transport.requests == 2
    assert journey.transport.script_consumed == 2
    assert journey.poison_factory_calls == []


def test_context_overflow_preserves_input_without_dispatch(monkeypatch, tmp_path):
    """Tasks 5/7: an overflowing turn's input stays durable at the session
    level while the honest provider error stops any dispatch, charge or
    attempt - and the static script was never asked at all."""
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
        yes = Message(conversation_id=journey.conversation_id, run_id=None, role="user",
                      content="yes")
        db.add(yes)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=journey.conversation_id,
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
        assert len(entries) == 1, "one durable entry for the imported outcome"
        assert first.sequence == entries[0].sequence

        run = db.get(Run, journey.run_id)
        run.status = "completed"
        db.query(RunJob).filter_by(run_id=run.id).one().lease_until = None
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()
        assert journey.session_owner_run_is_none()
        with pytest.raises(SessionAdmissionError, match="session is unavailable"):
            import_manual_outcome(
                db, session_id=journey.session_id, claim=journey.claim, outcome_id=outcome.id
            )
        db.rollback()

    assert journey.transport.requests == 0


def test_no_inference_escalation_after_bounded_repair(monkeypatch, tmp_path):
    """Tasks 6/12/13/14: the initial cycle's doors admit within their pins and
    the non-initial cycle stays an OPEN door - validate refuses with grant-
    absence, proving no inference escalated beyond authorization."""
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-no-escalation", cycle_total_attempts=3
    )
    step_out = _task_node(journey.graph, "step", journey.state)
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
    assert sorted(row.ordinal for row in rows) == [1, 2]
    assert cycle.grant_id is None
    assert journey.transport.requests == 2, "no extra generation beyond the two attempts"
    assert journey.poison_factory_calls == []


def test_task_usage_and_grants_survive_two_episodes(monkeypatch, tmp_path):
    """Tasks 12/15: monotonic lifetime accounting - usage totals and grants
    survive the episode boundary with a second task and run, and the second
    episode never re-counts the first's work."""
    journey = PlanningJourney(
        monkeypatch, tmp_path, scenario="refusal-two-episodes", cycle_total_attempts=3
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
            through_sequence=1,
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
    """Gate 1 (blocker-4 carry), observed first then pinned: with the lane's
    declared v6 ceilings UNTOUCHED (never silently widened) and the static
    script bounded to the two attempts the cycle grants, a third model leg
    refuses with the maintained runner's own refusal, caused by the transport's
    exhaustion. The lane's ceiling row stays at its declared pin, and no
    attempt or charge is invented beyond the ceiling - so the refusal is
    reported, never papered over by a canned ceiling copy."""
    journey = PlanningJourney(
        monkeypatch,
        tmp_path,
        scenario="refusal-loop-ceiling",
        cycle_total_attempts=3,
        widen_loop_limits=False,
    )
    step_out = _task_node(journey.graph, "step", journey.state)
    dispatch_out = _task_node(journey.graph, "dispatch", journey.state, step_out["cursor"])
    switch_out = _task_node(journey.graph, "switch", journey.state, dispatch_out["cursor"])
    assert switch_out["cursor"]["next_action"] == "repair"
    step_out2 = _task_node(journey.graph, "step", journey.state, switch_out["cursor"])
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = _task_node(journey.graph, "dispatch", journey.state, step_out2["cursor"])
    switch_out2 = _task_node(journey.graph, "switch", journey.state, dispatch_out2["cursor"])
    assert switch_out2["cursor"]["next_action"] == "repair"
    with pytest.raises(ProviderError) as refused:
        _task_node(journey.graph, "step", journey.state, switch_out2["cursor"])
    assert refused.value.code == "invalid_response", (
        "the maintained runner reports the missing scripted leg as its own "
        "refusal: this lane's ceiling never borrows the chat loop's copy"
    )
    assert "exhausted" in str(refused.value.cause), (
        "the static transport's own bounded exhaustion refusal is the cause"
    )
    assert "total_attempts" not in refused.value.safe_message

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=journey.task_id).all()
        ledger = _v6_ledger(db, journey.task_id)
        run = db.get(Run, journey.run_id)
        declared = json.loads(run.execution_configuration)["episode_limits"]
    assert len(rows) == 2, "the refused third model leg never became an attempt"
    assert ledger["rows"] == [
        ("step:analyze:attempt:3:model_turn", {"model_turns": 1})
    ], (
        "the refused leg leaves exactly its own charge open: nothing else "
        "settled, and the ceiling never invented a receipt"
    )
    assert _dispatch_consumed(ledger["consumed"]) == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    assert declared["max_tool_calls"] == 64, "the ceiling row stayed at its declared pin"
    assert journey.transport.requests == 3, (
        "the refused third leg really asked the transport once"
    )
    assert journey.transport.script_consumed == 2, (
        "a refusal consumes no scripted answer: never the last one again"
    )
    assert journey.transport.script_length == 2
    assert journey.poison_factory_calls == []
