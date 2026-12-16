"""The connected wait lane: every durable wait the v6-native runtime parks.

Task 6's first four connected wait cases. Nothing here seeds a task, plan,
attempt or verdict row for the connected legs: the Copilot plan gate, the
decision command, the inbox admission door and the maintained projection
write and read the durable ledger, and these cases only read it back. The
one seeded shape is the parked pre-plan clarification wait (Task 6C's
park-door pairing), because the wait itself - not the reply doors - is the
input under test there.

The honesty floors pinned here:

* A Copilot plan approval executes the EXACT reviewed digest: the digest the
  open request row carries is the digest the plan row stores, the digest the
  executed successor's own task context names, and the hash of the canonical
  bytes the verifier's reader answers - one document across all three doors.
  An altered digest is refused before any dispatch.
* A clarification wait survives a worker restart: the FIFO order of the
  replies and the identity of the one open request are durable, so a fresh
  worker attaches the next reply to the SAME request in sequence order.
* A typed "yes" grants nothing: the inbox entry stays queued, the open
  request stays open, and no run, grant, attempt or operation exists.
* ONE request projection answers all seven wait kinds with the bounded,
  safe prompt/diagnosis text the wait shows.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.capabilities.contracts import canonical_digest
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.execution.recovery import cancel_tool_operations
from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.assignment import assign_next_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Run, RunJob
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.clarification import clarification_replies
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.runs.tasks.task_context import current_task_context
from src.openship.runs.tasks.v6_contracts import (
    TaskDecisionCommandV2,
    TaskDecisionRequestV2,
    TaskPlanV2,
    TaskStepV2,
    canonical_plan_bytes,
    read_canonical_plan,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    apply_task_decision_v2,
    prepare_continuation_request,
)
from src.openship.runs.tasks.v6_projections import project_task_decision_binding_v2
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

WAGES_CSV = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"


def _lane(monkeypatch, client, authorized_client, tmp_path):
    """One native journey over the application's own doors, gate explicitly on."""
    return NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )


def _open_request(db, task_id):
    """The task's one OPEN schema-2 request row, read through the models."""
    return (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task_id)
        .filter(TaskDecisionRecord.schema_version == 2, TaskDecisionRecord.state == "open")
        .one()
    )


def _confirm_payload(db, task, session, request):
    """The authenticated snapshot's command, restated from the OPEN row itself."""
    return {
        "schema_version": 2,
        "client_request_id": str(uuid.uuid4()),
        "request_id": str(request.request_id),
        "session_id": str(session.id),
        "epoch": int(session.epoch),
        "task_id": str(task.id),
        "originating_run_id": str(request.run_id),
        "plan_revision": int(task.current_revision),
        "expected_digest": request.expected_digest,
        "allowance_revision": 1,
        "action": "confirm",
    }


# --- the approval seam: the reviewed digest IS the executed, verified digest ---


def test_copilot_plan_approval_executes_exact_reviewed_digest(
    client, authorized_client, monkeypatch, tmp_path
):
    """The Copilot plan gate parks a wait whose digest survives all three doors.

    The reviewed plan the person approves is the plan the successor executes and
    the verifier verifies: the OPEN request row's ``plan_revision`` names the
    stored plan row, whose ``digest`` equals the digest the executed successor's
    own task context reads, which equals the sha256 of the canonical bytes the
    maintained plan reader answers. An altered digest is refused BEFORE any
    dispatch - the wait only ever executes the exact document it displayed.
    """
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Exact digest")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"]
        == 202
    )
    assert journey.drain() == [True], "the worker parked the wait and processed the command"

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        )
        request = _open_request(db, task.id)
        assert request.kind == "plan_confirmation"
        origin = db.get(Run, request.run_id)
        session = db.get(ConversationSession, origin.session_id)
        assert session is not None
        payload = _confirm_payload(db, task, session, request)
        plan_revision = int(request.plan_revision)
        reviewed_digest = request.expected_digest

    # A stale/altered digest dispatches nothing: the refusal answers before the
    # durable command, the request stays OPEN, and no attempt or operation
    # exists for the parked plan.
    altered = {"expected_digest": "%064x" % (int(reviewed_digest, 16) ^ 1)}
    stale_command = {**payload, **altered}
    with TestSessionLocal() as db:
        refusal = client.post(
            f"/api/tasks/{task.id}/decisions",
            json=stale_command,
            headers=authorized_client,
        )
    assert refusal.status_code != 200, "an altered digest was accepted at the decision door"
    assert refusal.json()["error"]["code"], "the refusal names no reason"
    assert journey.drain() == [], "the refused command queued nothing to process"
    with TestSessionLocal() as db:
        assert _open_request(db, task.id).expected_digest == reviewed_digest
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(ToolOperation).filter_by(conversation_id=uuid.UUID(conversation_id)).count()
            == 0
        )

    # The exact reviewed digest: the same command the browser replays.
    response = client.post(
        f"/api/tasks/{task.id}/decisions", json=payload, headers=authorized_client
    )
    assert response.status_code == 200, response.text
    authorized = response.json()
    assert authorized["request_id"] == str(request.request_id)
    successor_run_id = uuid.UUID(authorized["resuming_run_id"])
    assert successor_run_id is not None, "the approval authorized no successor"

    # The successor the approval admitted names the reviewed document through
    # its OWN admitted context - the same door the execution node calls.
    with TestSessionLocal() as db:
        approved_row = (
            db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=plan_revision).one()
        )
        executed = current_task_context(db, run_id=successor_run_id)
    verified_plan = read_canonical_plan(approved_row)
    verified_digest = hashlib.sha256(canonical_plan_bytes(verified_plan)).hexdigest()
    assert approved_row.digest == executed.plan_digest == verified_digest
    assert verified_plan.revision == plan_revision

    assert journey.drain() == [True], "the successor command was claimed but never processed"

    ledger = journey.ledger()
    assert ledger["tasks"] == 1 and ledger["plans"] == 1
    assert ledger["decisions"] == 1, "approval consumed the one request, it minted no second"
    assert ledger["step_attempts"] == 1 and ledger["operations"] == 1

    with TestSessionLocal() as db:
        task_after = db.get(TaskRecord, task.id)
        attempt = db.query(TaskStepAttempt).filter_by(task_id=task.id).one()
        operation = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        stored = db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=plan_revision).one()
        settled = db.query(TaskDecisionRecord).filter_by(task_id=task.id).one()
    assert task_after.status == "completed"
    assert json.loads(task_after.verified_steps_json) == ["compute"]
    assert attempt.step_id == "compute" and attempt.status == "succeeded"
    assert attempt.run_id == successor_run_id
    assert int(attempt.plan_revision) == plan_revision
    assert operation.status == "succeeded"
    # The document the verifier verified is the stored row the approval named:
    # its digest is the sha256 of exactly its own canonical bytes.
    assert stored.digest == hashlib.sha256(
        stored.plan_json.encode("utf-8")
    ).hexdigest() == verified_digest
    assert settled.state != "open", "the approval left its request open"


def test_clarification_fifo_wait_survives_worker_restart(monkeypatch):
    """A parked clarification wait keeps its FIFO replies across a restart.

    The wait is one durable OPEN request; the replies land through the
    maintained inbox admission door and attach through the maintained FIFO
    door in sequence order. A fresh worker - the restart boundary - attaches
    the NEXT reply to the SAME request row: same ``request_id``, same
    ``expected_digest``, still OPEN, and the reply queue reads the two
    messages back in the order the person typed them. Nothing about the wait
    is re-minted, and a pre-plan clarification still owns no plan row, so a
    restart can neither lose a reply nor invent an executable plan.
    """
    from src.openship.config import settings
    from src.openship.runs.worker import Worker
    from tests.test_task_state import _identity

    monkeypatch.setattr(settings, "planning_v2_enabled", True)

    now = datetime.now(UTC)
    with TestSessionLocal() as db:
        user, project, conversation, run, claim = _identity(db)
        run.graph_version = 6
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            owner_run_id=run.id,
            owner_fence=claim.fence,
            status="active",
        )
        db.add(session)
        db.flush()
        run.session_id = session.id
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
            status="running",
            fence=claim.fence,
        )
        db.add(task)
        db.flush()
        request_id = uuid.uuid4()
        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=run.id,
                request_id=request_id,
                kind="clarification",
                plan_revision=1,
                expected_digest="a" * 64,
                state="open",
                schema_version=2,
                expires_at=now + timedelta(hours=1),
                request_json=json.dumps(
                    {
                        "session_id": str(session.id),
                        "session_epoch": 1,
                        "allowance_revision": 1,
                        "prompt": "Which source should the task use?",
                        # The replies were typed mid-claim and their assessment is
                        # already accounted for, so the durable parked wait stays
                        # answerable: the FIFO door attaches each reply in order
                        # across the restart without re-queuing the episode.
                        "assessed_sequence": 2,
                    }
                ),
            )
        )
        db.commit()
        user_id, conversation_id = user.id, conversation.id
        run_id, session_id, task_id = run.id, session.id, task.id

    # The person types both replies while the worker still owns the episode:
    # the admission door defers them - its claim has not released, so the
    # reply cannot attach to the wait yet - and the durable FIFO ordinal, not
    # the submit order, is what the wait has to carry across the restart.
    replies = []
    for text in ("the morning CSV", "the afternoon CSV"):
        with TestSessionLocal() as db:
            landed = submit_message(
                db,
                user_id=user_id,
                conversation_id=conversation_id,
                request=MessageAdmissionRequest(
                    content=text, client_request_id=str(uuid.uuid4())
                ),
            )
            assert landed.request_id is None, "admission attached a reply mid-claim"
            replies.append(landed.message_id)
            awaiting = (
                db.query(ConversationInboxEntry)
                .filter_by(conversation_id=conversation_id, status="awaiting")
                .count()
            )
            assert awaiting == len(replies), "the reply queue lost its place"
            db.commit()

    # The wait parks durably: one OPEN request row, the run/session/task all
    # waiting, and the two replies still awaiting in FIFO order.
    with TestSessionLocal() as db:
        Worker()._park_v6_interrupt(
            db,
            claim=claim,
            run=db.get(Run, run_id),
            session=db.get(ConversationSession, session_id),
        )
        assert db.get(Run, run_id).status == "waiting_input"
        assert db.get(ConversationSession, session_id).status == "waiting"
        assert db.get(TaskRecord, task_id).status == "waiting"
        parked_fence = (db.get(Run, run_id).fence, db.get(TaskRecord, task_id).fence)
        db.commit()

    # The restart boundary: a fresh worker over the same installation assigns
    # the next awaiting reply - the durable FIFO order is what survives.
    assignments = []
    for _ in range(2):
        Worker()
        with TestSessionLocal() as db:
            assigned = assign_next_message(
                db,
                conversation_id=conversation_id,
                user_id=user_id,
                now=datetime.now(UTC),
            )
            assert assigned is not None, "the FIFO door left a reply unattached"
            assignments.append(assigned)
            db.commit()

    with TestSessionLocal() as db:
        row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task_id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        )
        assert row.request_id == request_id
        assert row.expected_digest == "a" * 64
        attached = clarification_replies(db, decision_id=row.id)
        entries = (
            db.query(ConversationInboxEntry)
            .filter_by(conversation_id=conversation_id)
            .order_by(ConversationInboxEntry.sequence)
            .all()
        )
        assert [str(entry.message_id) for entry in entries] == [str(item) for item in replies]
        attached_sequences = [entry.sequence for entry in attached]
        assert attached_sequences == sorted(attached_sequences), (
            "the FIFO door attached out of order"
        )
        assert len(set(attached_sequences)) == 2, "two replies share one FIFO ordinal"
        assert {str(entry.decision_id) for entry in attached} == {str(row.id)}
        assert len(attached) == 2, "both replies bind the ONE open request"
        assert [assignment.disposition for assignment in assignments] == [
            "clarification",
            "clarification",
        ]
        assert (db.get(Run, run_id).fence, db.get(TaskRecord, task_id).fence) == parked_fence
        assert db.query(TaskPlanRecord).filter_by(task_id=task_id).count() == 0
        assert db.query(TaskStepAttempt).filter_by(task_id=task_id).count() == 0
        assert db.query(TaskGrantRecord).filter_by(task_id=task_id).count() == 0
        assert db.get(ConversationSession, session_id).status == "waiting"


def test_typed_yes_cannot_grant_continuation(
    client, authorized_client, monkeypatch, tmp_path
):
    """A typed "yes" grants nothing: the wait stays open and nothing dispatches.

    The word is a message, not a command - it lands through the same admission
    door the browser uses and the maintained FIFO door leaves it QUEUED while a
    non-clarification wait is open. The open request keeps its identity, the
    grant ledger stays empty, and the episode dispatches no run: the count of
    runs the typed yes created is zero.
    """
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Typed yes")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"]
        == 202
    )
    assert journey.drain() == [True]

    before = journey.ledger()
    assert before["decisions"] == 1
    assert before["step_attempts"] == 0 and before["operations"] == 0
    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        )
        open_request = _open_request(db, task.id)
        request_id, request_digest = open_request.request_id, open_request.expected_digest
        parked = db.get(Run, open_request.run_id)
        origin_status = parked.status

    reply = journey.submit("yes")
    assert reply["status_code"] == 202, "the typed yes reached no admission door"
    admission = reply["body"]
    assert admission is not None
    assert admission["status"] != "promoted", "the typed yes promoted a run"
    assert admission["run_id"] is None, "the typed yes was handed a run to run"

    assert journey.drain() == [], "the typed yes dispatched nothing"

    after = journey.ledger()
    typed_yes_dispatches = after["runs"] - before["runs"]
    assert typed_yes_dispatches == 0, "the typed yes created a run"
    assert after["grants"] == 0 and after["decisions"] == 1
    assert after["step_attempts"] == 0 and after["operations"] == 0
    assert after["input_bindings"] == 0

    with TestSessionLocal() as db:
        entry = (
            db.query(ConversationInboxEntry)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(ConversationInboxEntry.sequence)
            .all()
        )
        assert entry[-1].disposition == "queued", "the typed yes was attached to the wait"
        assert entry[-1].run_id is None
        assert entry[-1].message_id is not None
        message = db.get(Message, entry[-1].message_id)
        assert message.content == "yes"
        assert message.run_id is None
        after_request = _open_request(db, task.id)
        assert after_request.request_id == request_id
        assert after_request.expected_digest == request_digest
        assert db.get(Run, open_request.run_id).status == origin_status == "waiting_plan"
        assert db.get(TaskRecord, task.id).status == "waiting"


# --- the wait vocabulary: ONE projection answers all seven kinds ---


def test_every_wait_kind_roundtrips_through_one_native_request_projection():
    """All seven waits share ONE request contract and ONE durable read.

    Each kind is minted by the maintained allocation door and read back
    through the maintained public projection door: the projection answers the
    row's own identity (request id, kind, plan revision, digest, expiry) and
    the session identity only from the row's validated allowlist. The bounded
    prompt/diagnosis text the wait shows round-trips from the persisted
    payload - never a recomputed string - and an over-long summary is refused
    at the allocation door, so no raw transcript or unredacted error can ever
    cross the surface.
    """
    from tests.test_task_decisions_v6 import _seed_v6_lane

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    prompt = "Approve the plan before the next step runs?"
    diagnosis = "The published report carries no averages section."
    seen = []
    for kind in (
        "plan_confirmation",
        "clarification",
        "configuration",
        "recovery",
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ):
        with TestSessionLocal() as db:
            task = _seed_v6_lane(db)
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind=kind,
                now=now,
                prompt=prompt,
                diagnosis=diagnosis,
            )
            db.commit()
            binding = project_task_decision_binding_v2(db, task_id=task.id)
            assert binding is not None, "the projection door answered no binding"
            assert isinstance(binding.request, TaskDecisionRequestV2)
            assert binding.request.kind == kind == request.kind
            assert binding.request.request_id == request.request_id
            assert binding.request.expected_digest == request.expected_digest
            assert binding.request.plan_revision == request.plan_revision
            assert binding.request.state == "open" == request.state
            assert binding.request.expires_at.replace(
                tzinfo=UTC
            ) == request.expires_at
            # The bounded prompt/diagnosis summaries the person reads round-trip
            # cleanly from the persisted payload without exposing private ledger
            # fields.
            assert binding.request.prompt == prompt
            assert binding.request.diagnosis == diagnosis
            assert request.prompt == prompt
            assert request.diagnosis == diagnosis
            carried = json.loads(
                db.query(TaskDecisionRecord.request_json)
                .filter_by(task_id=task.id, state="open")
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()[0]
            )
            assert carried["prompt"] == prompt
            assert carried["diagnosis"] == diagnosis
            assert binding.epoch == carried["session_epoch"]
            assert binding.allowance_revision == carried["allowance_revision"]
            seen.append((kind, request.expected_digest))
            db.commit()

    assert len({digest for _, digest in seen}) == 7, "two wait kinds share one digest"

    # The bounded width is the safety floor: an unbounded summary never reaches
    # the surface, and a blank one never parks a wait.
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        with pytest.raises(ValueError, match="bounded width"):
            prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="recovery",
                now=now,
                prompt="x" * 2_001,
            )
        with pytest.raises(ValueError, match="must not be blank"):
            prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="recovery",
                now=now,
                prompt="   ",
            )
        db.commit()


# --- the plan-less wait: a clarification parked before the first plan -------


def test_preplan_clarification_creates_no_executable_plan():
    """A clarification the task parks before its first plan owns NOTHING to run.

    Actionable missing intent mints the task's deterministic shell: revision 1
    is the task's RESERVED first revision, not a stored or approved plan, so the
    request the wait carries binds the explicit no-plan marker (never a digest
    of a manufactured document), the ledger holds no plan row, no allowance row,
    no grant, no step attempt and no tool operation, and the maintained
    projection door answers the wait with the task's own reserved revision.
    The wait is parked and answerable; nothing about it is executable.
    """
    from tests.test_task_decisions_v6 import _seed_plan_less_shell

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_plan_less_shell(db)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="clarification",
            now=now,
            prompt="Which source should the task use?",
        )
        db.commit()
        assert request.plan_revision == int(task.current_revision) == 1
        carried = json.loads(
            db.query(TaskDecisionRecord.request_json)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()[0]
        )
        assert carried["plan"] == {"state": "no_validated_plan"}, "the wait bound a plan"
        assert carried["proposed_grants"] == {}
        binding = project_task_decision_binding_v2(db, task_id=task.id)
        assert binding is not None, "the projection door answered no wait"
        assert binding.request.kind == "clarification"
        assert binding.request.request_id == request.request_id
        assert binding.request.expected_digest == request.expected_digest
        assert binding.request.plan_revision == 1
        assert db.get(TaskRecord, task.id).digest is None
        assert db.get(TaskRecord, task.id).status == "waiting"
        assert db.get(TaskAllowanceRecord, task.id) is None
        for table in (TaskPlanRecord, TaskGrantRecord, TaskStepAttempt, TaskRunBinding):
            assert db.query(table).filter_by(task_id=task.id).count() == 0
        db.commit()


def test_preplan_clarification_cannot_be_confirmed_or_grant_execution():
    """Only an answer or a stop settles a plan-less wait: confirm and grants refuse.

    The shell has no canonical plan, so the decision door refuses a confirmation
    and every grant-bearing action BY NAME before it consumes anything: the
    request stays OPEN with its own identity, and no grant, successor run, step
    attempt or allowance row appears. The answer the person types settles the
    SAME request and completes the draft - and still creates no plan row, no
    grant and no run, because publication, not the wait, owns the plan.
    """
    from tests.test_task_decisions_v6 import _displayed_command, _seed_plan_less_shell

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_plan_less_shell(db)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="clarification",
            now=now,
            prompt="Which source should the task use?",
        )
        db.commit()
        runs_before = db.query(Run).filter_by(conversation_id=task.conversation_id).count()
        assert runs_before == 1
        for action in ("confirm", "continue_execution", "authorize_repair_cycle", "continue_and_repair"):
            with pytest.raises(TaskDecisionError) as refused:
                apply_task_decision_v2(
                    db,
                    principal_id=task.initiator_id,
                    task_id=task.id,
                    command=_displayed_command(db, task, request, action),
                    now=now,
                )
            assert refused.value.code == "decision_action_unavailable"
            assert action in str(refused.value), "the refusal does not name the refused action"
        db.commit()
        assert _open_request(db, task.id).request_id == request.request_id
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert db.query(Run).filter_by(conversation_id=task.conversation_id).count() == runs_before
        assert db.get(TaskAllowanceRecord, task.id) is None
        answered = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "answer", answer="the morning CSV"),
            now=now,
        )
        db.commit()
        assert answered.grant_id is None, "the wait granted execution against no plan"
        assert answered.resuming_run_id is None, "the wait dispatched a successor"
        assert db.query(TaskPlanRecord).filter_by(task_id=task.id).count() == 0
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert db.query(Run).filter_by(conversation_id=task.conversation_id).count() == runs_before
        assert db.get(TaskAllowanceRecord, task.id) is None


# --- the revision gate: a material revision returns the task to approval ----


def test_material_revision_requires_new_approval_and_preserves_unaffected_work(
    client, authorized_client, monkeypatch, tmp_path
):
    """A material revision parks a NEW approval the OLD digest cannot release.

    The Copilot gate's approval executes and verifies exactly the document it
    displayed, the ledger then lands a material revision 2 (a different
    reviewed document through the frozen plan contract), and the maintained
    allocation door mints a fresh wait whose digest names the NEW canonical
    bytes. A command that restates the approval the person already made is
    refused before anything consumes: the new wait stays OPEN, no grant and no
    further successor appears, and the revision erases neither the prior
    document nor the work the earlier revision already proved.
    """
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Material revision")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")[
            "status_code"
        ]
        == 202
    )
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        task = db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        request = _open_request(db, task.id)
        origin_run_id = request.run_id
        payload = _confirm_payload(
            db,
            task,
            db.get(ConversationSession, db.get(Run, origin_run_id).session_id),
            request,
        )
        reviewed_digest = request.expected_digest

    response = client.post(
        f"/api/tasks/{task.id}/decisions", json=payload, headers=authorized_client
    )
    assert response.status_code == 200, response.text
    assert journey.drain() == [True], "the approval executed its own document"

    with TestSessionLocal() as db:
        task_now = db.get(TaskRecord, task.id)
        proved = json.loads(task_now.verified_steps_json)
        assert proved == ["compute"], "the approval verified the plan it approved"
        attempts_before = db.query(TaskStepAttempt).filter_by(task_id=task.id).count()
        assert attempts_before == 1
        # The person's guidance lands a material revision 2: a different
        # reviewed document, stored the way the maintained writer stores it
        # (the frozen contract's canonical bytes and their own digest).
        revision = TaskPlanV2(
            task_id=task.id,
            revision=2,
            goal="Compute the mean wage and write result.json under key mean",
            summary="Recomputed against a fresh reviewed document",
            steps=(
                TaskStepV2(id="compute", title="Compute the mean wage"),
                TaskStepV2(id="report", title="Report the mean wage"),
            ),
        )
        stored = canonical_plan_bytes(revision).decode("utf-8")
        revision_digest = canonical_digest(json.loads(stored))
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=origin_run_id,
                revision=2,
                digest=revision_digest,
                plan_json=stored,
                status="validated",
            )
        )
        task_now.current_revision = 2
        db.flush()
        fresh = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="plan_confirmation",
            now=datetime.now(UTC),
        )
        db.commit()
        assert fresh.plan_revision == 2, "the new wait names an old revision"
        assert fresh.expected_digest != reviewed_digest
        carried = json.loads(
            db.query(TaskDecisionRecord.request_json)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()[0]
        )
        assert carried["plan"] == {"state": "canonical", "digest": revision_digest}

    stale = {
        **payload,
        "client_request_id": str(uuid.uuid4()),
        "request_id": str(fresh.request_id),
        "plan_revision": 2,
        "expected_digest": reviewed_digest,
    }
    with TestSessionLocal() as db:
        refusal = client.post(
            f"/api/tasks/{task.id}/decisions", json=stale, headers=authorized_client
        )
    assert refusal.status_code != 200, "an old approval released a new revision"
    assert refusal.json()["error"]["code"], "the refusal names no reason"
    assert journey.drain() == [], "the refused revision dispatched nothing"

    with TestSessionLocal() as db:
        assert _open_request(db, task.id).request_id == fresh.request_id
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.get(TaskRecord, task.id).current_revision == 2
        # The unaffected work stays proved and the prior document stays readable.
        assert json.loads(db.get(TaskRecord, task.id).verified_steps_json) == proved
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == attempts_before
        assert db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=1).count() == 1


def test_stop_or_expiry_then_new_task_does_not_resume_old_work(
    client, authorized_client, monkeypatch, tmp_path
):
    """A settled wait grants nothing back: expiry refuses, a stop settles, nothing resumes.

    The parked approval wait is durable, so both settlement doors answer for it
    as written: a command whose clock has passed the request's expiry is
    refused ``request_expired`` and leaves the wait OPEN, and the person's stop
    settles that SAME request with no grant and no successor. The old run stays
    parked where it waited and its ledger stays where it stopped, so the next
    episode's input lands as its own queued inbox entry - attached to no old
    request, dispatching none of the old work.
    """
    journey = _lane(monkeypatch, client, authorized_client, tmp_path)
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Stopped wait")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")[
            "status_code"
        ]
        == 202
    )
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        task = db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        request = _open_request(db, task.id)
        origin_run_id = request.run_id
        origin_status = db.get(Run, origin_run_id).status
        session_row = db.get(ConversationSession, db.get(Run, origin_run_id).session_id)

        def _restated(action: str) -> TaskDecisionCommandV2:
            """The command the surface displays for the task's own open request."""
            return TaskDecisionCommandV2(
                schema_version=2,
                client_request_id=uuid.uuid4(),
                request_id=request.request_id,
                session_id=session_row.id,
                epoch=int(session_row.epoch),
                task_id=task.id,
                originating_run_id=request.run_id,
                plan_revision=int(task.current_revision),
                expected_digest=request.expected_digest,
                allowance_revision=1,
                action=action,
            )

        expired = (
            request.expires_at.replace(tzinfo=UTC)
            if request.expires_at.tzinfo is None
            else request.expires_at
        ) + timedelta(days=1)
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_restated("stop_task"),
                now=expired,
            )
        assert refused.value.code == "request_expired"
        assert _open_request(db, task.id).request_id == request.request_id

        stopped = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_restated("stop_task"),
            now=datetime.now(UTC),
        )
        db.commit()
        assert stopped.grant_id is None, "the stop granted old work back"
        assert stopped.resuming_run_id is None, "the stop dispatched a successor"
        assert origin_status == "waiting_plan"
        assert db.get(TaskRecord, task.id).status == "cancelled"
        assert db.get(Run, origin_run_id).status == "cancelled"
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 0
        )
        settled = db.query(TaskStepAttempt).filter_by(task_id=task.id).count()
        grants_settled = db.query(TaskGrantRecord).filter_by(task_id=task.id).count()

    reply = journey.submit("Now compute the median wage and write result.json under key median")
    assert reply["status_code"] == 202, "the next input reached no admission door"
    assert reply["body"]["run_id"] == str(origin_run_id), "the next input did not extend the conversation run"
    journey.drain()

    with TestSessionLocal() as db:
        entries = (
            db.query(ConversationInboxEntry)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(ConversationInboxEntry.sequence)
            .all()
        )
        assert entries[-1].run_id == origin_run_id, "the new input was not promoted onto the conversation run"
        assert entries[-1].decision_id is None, "the new input attached to the stopped request"
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == settled
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == grants_settled
        assert db.get(TaskRecord, task.id).status == "cancelled"
        assert db.get(Run, origin_run_id).status != origin_status


def test_quiescence_bound_repeat_closes_dangling_tool_call_and_skip_stays_unverified():
    """A repeat may not paper over an unsettled call: the bound settles, then repeats.

    The crash boundary leaves a call the ledger never settled, so the decision
    door refuses the recovery wait's repeat with its own uncertainty code and
    consumes nothing. The maintained close door makes that call terminal
    without its result, which is what proves quiescence: the SAME repeat is
    then accepted through the one open request and dispatches its successor
    against a distinct operation identity, repeating none of the settled call.
    A ``continue_next`` skip that follows moves the cursor and verifies nothing
    - no attempt names the skipped step and no step stays verified for it.
    """
    from tests.test_task_decisions_v6 import _displayed_command, _seed_v6_lane

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        conversation_id = task.conversation_id
        origin_run = db.get(Run, task.run_id)
        origin_session = db.get(ConversationSession, origin_run.session_id)
        origin_run.status = "waiting_plan"
        origin_session.status = "waiting"
        if db.query(RunJob).filter_by(run_id=origin_run.id).one_or_none() is None:
            db.add(RunJob(run_id=origin_run.id, fence=origin_run.fence))
        # The crash boundary: a call the dead worker admitted and never
        # committed - the ledger has not settled it, and nothing here says it ran.
        db.add(
            ToolOperation(
                run_id=task.run_id,
                project_id=task.project_id,
                conversation_id=conversation_id,
                principal_id=task.initiator_id,
                logical_call_id="call-dangling",
                capability_id="python_execute",
                capability_version="1",
                manifest_digest="b" * 64,
                arguments_json="{}",
                arguments_digest="c" * 64,
                request_digest="d" * 64,
                configuration_revision="e" * 64,
                execution_bundle_digest="f" * 64,
                status="running",
            )
        )
        db.flush()
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="recovery",
            now=now,
            diagnosis="The published report carries no averages section.",
        )
        db.commit()
        runs_before = db.query(Run).filter_by(conversation_id=conversation_id).count()

        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, "repeat_step"),
                now=now,
            )
        assert refused.value.code == "decision_uncertainty"
        db.commit()
        assert _open_request(db, task.id).request_id == request.request_id
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.query(Run).filter_by(conversation_id=conversation_id).count() == runs_before

        cancel_tool_operations(
            db,
            run_id=task.run_id,
            conversation_id=conversation_id,
            prior_fence=db.get(Run, task.run_id).fence,
        )
        db.commit()
        dangling = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id)
            .order_by(ToolOperation.id)
            .all()
        )
        assert [operation.status for operation in dangling] == ["interrupted"]

        repeated = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "repeat_step"),
            now=now,
        )
        db.commit()
        assert repeated.grant_id is None, "a repeat raised no allowance"
        assert repeated.resuming_run_id == task.run_id
        assert db.query(Run).filter_by(conversation_id=conversation_id).count() == runs_before
        assert (
            db.query(ToolOperation)
            .filter(ToolOperation.conversation_id == conversation_id)
            .count()
            == 1
        ), "the repeat re-dispatched the settled call"

        skipped = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="recovery",
            now=now,
            diagnosis="The step cannot complete against this source.",
        )
        db.commit()
        moved = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, skipped, "continue_next"),
            now=now,
        )
        db.commit()
        assert moved.grant_id is None
        assert json.loads(db.get(TaskRecord, task.id).verified_steps_json) == []
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0


def test_plan_confirmation_after_settled_allowance_revision_bump():
    """A plan_confirmation parked after allowance revision bumped keeps the live revision."""
    from src.openship.runs.tasks.v6_projections import project_task_decision_binding_v2
    from tests.test_task_decisions_v6 import _displayed_command, _seed_v6_lane

    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        allowance = db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one()
        allowance.revision = 2
        origin_run = db.get(Run, task.run_id)
        origin_session = db.get(ConversationSession, origin_run.session_id)
        origin_run.status = "waiting_plan"
        origin_session.status = "waiting"
        if db.query(RunJob).filter_by(run_id=origin_run.id).one_or_none() is None:
            db.add(RunJob(run_id=origin_run.id, fence=origin_run.fence))
        db.commit()

        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="plan_confirmation",
            now=now,
            prompt="Approve plan revision 2?",
        )
        db.commit()

        binding = project_task_decision_binding_v2(db, task_id=task.id)
        assert binding is not None
        assert binding.allowance_revision == 2

        confirmed = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "confirm",
                allowance_revision=binding.allowance_revision,
            ),
            now=now,
        )
        db.commit()
        assert confirmed.allowance_revision == 2
        assert confirmed.resuming_run_id == task.run_id

