"""Composed v6 worker lifecycle on a test-owned schema inside ``openship_test``.

The one composed-worker case the plan keeps (the preserved ``plan_invalid``
regression's node ID, never retired): the admitted v6 session plans, executes
and verifies through the PRODUCTION worker on the authorized PostgreSQL lane,
with no saver injected - the worker builds its own :class:`GuardedPostgresSaver`
on its own connection to the one owned schema, so application ledger and
checkpoint guard share the same database.

Everything enters through the application's own doors: auth, the server's
conversation-creation door, the artifact upload door, real inbox admission,
the maintained queue claim and ``Worker.process_job``. No task, plan, attempt,
operation or verdict row is seeded anywhere; the product writes them, and the
stored plan is the canonical :class:`TaskPlanV2` bytes the verifier reads back
- the historical ``plan_invalid`` refusal is what the older split contract
produced here, and this case now answers with the unified one. The only
replaced edges are external: the model SDK transport (pre-generated static
script) and the sandbox transport (the maintained synthetic replay), exactly
as in the credential-free G1a half.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid

import pytest

from src.openship.config import settings
from src.openship.runs.task_graph import build_task_graph
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import parse_canonical_plan
from tests.conftest import configure_profiles, profile_spec
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)

#: Maintained fixture-reuse surface: ``tests/test_task8_end_to_end.py`` imports
#: these profile doors from this module, so the names stay exported even though
#: this case's own journey now configures profiles through the native-journey
#: fixture.
__all__ = [
    "configure_profiles",
    "profile_spec",
    "test_v6_inbox_admission_pins_worker_execution",
    "v6_pg",
]

pytestmark = pytest.mark.postgres


@pytest.fixture
def v6_pg(tmp_path, monkeypatch):
    """One owned schema holding the application AND the guarded saver."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=tmp_path) as scope:
        monkeypatch.setattr(settings, "database_url", scope.sql_url)
        #: The application's doors resolve their session factory at call time,
        #: so the whole journey - auth, creation, admission, snapshot - lands
        #: in the one owned schema.
        monkeypatch.setattr("src.openship.database.session.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.runs.routes.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.events.fanout.SessionLocal", scope.sessions)
        yield scope


def test_v6_inbox_admission_pins_worker_execution(
    v6_pg, client, authorized_client, monkeypatch, tmp_path
):
    """The admitted v6 session plans, executes and verifies through the real worker."""
    scope = v6_pg
    wages = (
        "city,wage\n"
        "Alder,10\n"
        "Birch,20\n"
        "Cedar,30\n"
        "Dogwood,40\n"
        "Elm,50\n"
        "Fir,60\n"
    )
    #: The bridge stays gone on this lane too: a nested task-graph build is a
    #: regression, counted here through the maintained door.
    nested_graphs: list[str] = []
    maintained_build = build_task_graph

    def counting_build_task_graph(*args, **kwargs):
        nested_graphs.append("nested")
        return maintained_build(*args, **kwargs)

    monkeypatch.setattr(
        "src.openship.runs.task_graph.build_task_graph", counting_build_task_graph
    )

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="native-wages",
        tools=True,
        session_factory=scope.sessions,
        #: No saver injected: the production worker builds the guarded saver.
        checkpointer=None,
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Composed worker")
    artifact_id = journey.upload_csv("wages.csv", wages)
    journey.set_agent_mode("auto")

    before = journey.ledger()
    assert (
        before["tasks"]
        == before["plans"]
        == before["step_attempts"]
        == before["operations"]
        == 0
    ), "the composed path seeds no task, plan, attempt or operation row"

    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True], "the production worker processed the one queued command"

    # The inbox-admission leg on the CURRENT contract: the submission lands
    # exactly one inbox entry, the maintained admission door promotes it and
    # binds the run it admits, and the maintained worker claims and processes
    # that run's command (the drain above answered for it).
    from src.openship.runs.inbox.models import ConversationInboxEntry

    with scope.sessions() as db:
        entries = (
            db.query(ConversationInboxEntry)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
    assert len(entries) == 1, "the one submission lands one inbox entry"
    assert entries[0].status == "promoted", "admission promoted the entry"
    assert entries[0].run_id is not None, "the promoted entry names the run it admitted"

    ledger = journey.ledger()
    assert ledger["tasks"] == 1
    assert ledger["plans"] == 1
    assert ledger["step_attempts"] == 1
    assert ledger["operations"] == 1

    from src.openship.artifacts.models import Artifact
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession

    with scope.sessions() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
        attempt = db.query(TaskStepAttempt).filter_by(task_id=task.id).one()
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id, status="succeeded")
            .one()
        )
        uploaded = db.get(Artifact, uuid.UUID(artifact_id))
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            )
            .one()
        )
        origin = db.get(Run, task.run_id)
        sessions = db.query(ConversationSession).filter_by(
            conversation_id=uuid.UUID(conversation_id)
        ).all()

    # The admission pinned the v6 execution the worker must honor.
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6

    pinned = ExecutionConfigV6.model_validate_json(origin.execution_configuration or "")
    assert pinned.graph_version == 6
    assert any(ref.id == "python_execute" for ref in pinned.allowed_capabilities)
    assert len(sessions) == 1, "one session owns the whole composed journey"
    session_row = sessions[0]
    assert session_row.graph_version == 6 and session_row.state_version == 2
    assert origin.graph_version == 6

    # The product-created ledger: a completed task whose verdict landed.
    assert task.status == "completed"
    assert json.loads(task.verified_steps_json) == ["compute"]
    assert attempt.step_id == "compute" and attempt.status == "succeeded"

    # The stored plan is the canonical document the verifier read back: the
    # historical ``plan_invalid`` refusal (a stored row that is not a valid
    # v6 plan) cannot answer this revision, and the row's digest is the
    # stored bytes' own.
    plan = parse_canonical_plan(row.plan_json)
    assert plan.schema_version == 3
    assert plan.revision == row.revision == task.current_revision
    assert row.digest == hashlib.sha256(row.plan_json.encode("utf-8")).hexdigest()
    assert [step.id for step in plan.steps] == ["compute"]
    step = plan.steps[0]
    assert step.capability is not None and step.capability.id == "python_execute"
    assert len(step.completion_criteria) == 1
    criterion = step.completion_criteria[0]
    assert criterion.required and criterion.kind == "numeric_value"
    assert criterion.csv_operation == "mean" and criterion.csv_column == "wage"

    # The staged input the operation pinned is the uploaded CSV's own bytes.
    assert uploaded is not None
    assert uploaded.sha256 == hashlib.sha256(wages.encode()).hexdigest()
    pinned = json.loads(operation.input_artifact_refs)
    staged_sha = {}
    for item in pinned:
        if not isinstance(item, dict):
            continue
        artifact = item.get("artifact", item)
        if isinstance(artifact, dict) and artifact.get("id") is not None:
            staged_sha[str(artifact["id"])] = artifact.get("sha256")
    assert staged_sha.get(str(uploaded.id)) == uploaded.sha256

    # The verified mean is the CSV's own mean, read from the published bytes.
    published_bytes = (journey.store.root / published.relative_storage_key).read_bytes()
    assert json.loads(published_bytes) == {"mean": 35.0}

    # Nothing fell back anywhere: no live provider, no nested task graph.
    assert journey.live_factory_calls == []
    assert nested_graphs == []

    # The waiting-plan leg on the same composed lane: a Copilot plan lands its
    # plan and stops at the approval boundary. The truthful safety claim this
    # leg carries: WITHOUT a bound approval, zero operations, zero attempts and
    # zero input bindings are created. The durable approval wait and its
    # resume are the approval path's own doors (plan amendment: Task 6 owns
    # them), so this round's composed coverage ends at the stop, and the stop
    # is exactly what this case asserts: under Task 6 the parked run stays
    # ``waiting_plan`` rather than settling to ``completed``, which is what lets
    # a nonterminal parked run release its worker.
    copilot_id = journey.create_conversation(title="Composed copilot")
    journey.upload_csv("wages.csv", wages)
    # The account's preference is already 'auto' at revision 2 from the auto
    # leg: the Copilot leg restates it through the same compare-and-swap door
    # at the revision that write landed.
    journey.set_agent_mode("copilot", expected_revision=2)
    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True]
    with scope.sessions() as db:
        copilot_task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(copilot_id))
            .one()
        )
        copilot_run = db.get(Run, copilot_task.run_id)
        assert (
            db.query(ToolOperation).filter_by(run_id=copilot_run.id).count() == 0
        ), "the Copilot stop dispatched nothing"
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=copilot_task.id).count() == 0
        ), "the Copilot stop created no attempt"
        assert (
            db.query(TaskInputBinding).filter_by(task_id=copilot_task.id).count() == 0
        ), "the Copilot stop bound no input"
        assert copilot_run.status == "waiting_plan"  # the durable wait parks it, nonterminal
        assert copilot_task.status == "waiting"  # the task parks its approval too

    # The re-claim leg on the CURRENT contract: a completed run's command
    # generation cannot be claimed a second time - the maintained command door
    # disposes it with its honest refusal - and the refused re-claim moves no
    # ledger row anywhere.
    from src.openship.messaging.models import MessageTransportState
    from src.openship.runs.models import Outbox
    from src.openship.runs.queue import claim_run

    before_reclaim = journey.ledger()
    with scope.sessions() as db:
        transport = db.get(MessageTransportState, 1)
        command = (
            db.query(Outbox)
            .filter(
                Outbox.destination == "command",
                Outbox.type == "run.execute",
                Outbox.conversation_id == uuid.UUID(conversation_id),
            )
            .one()
        )
        re_claim = claim_run(
            db,
            run_id=command.run_id,
            generation=command.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="native-lane-reclaim",
            lease_seconds=600,
        )
    assert re_claim.kind == "disposed", "the completed run refuses a second claim"
    assert re_claim.code == "run_not_executable"
    after_reclaim = journey.ledger()
    assert after_reclaim == before_reclaim, "the refused re-claim moved no ledger row"
