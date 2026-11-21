"""Credential-free pins for the shared durable→public projections layer (17A1-17A3).

Every seeded row is durable 046 state; the public shapes are projected, never
stored. Private ledger state (accepted checkpoint identity, owner run/fence,
checkpoint receipts, grant internals, planning envelopes) is seeded on the
lanes precisely to prove it stays out of the public payloads.

17A2 adds the event-envelope pins: schema-2 envelopes ride the persisted
``Event(type, payload-JSON)`` rows carrying the same shared contracts the
reload reads produce, schema-1 decode stays byte-identical, and a persisted
envelope from an unserved schema refuses on the read path with the maintained
coded family, naming nothing private.

17A3 adds the reload half of the read side: snapshots carry the nullable
session summary and task summaries keyed by task ID, run reads carry the
shared task summary for v6 members, operation reads carry the nullable
python-report summary, and the event-vs-snapshot and origin-vs-successor
identity pins complete across emit and reload.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.connectors.models import (
    Connector,
    ConnectorRevision,
    CredentialVersion,
)
from src.openship.events.service import (
    append_event,
    read_snapshot,
    stream_events,
)
from src.openship.execution.models import ToolOperation
from src.openship.execution.projections import (
    project_python_report,
)
from src.openship.execution.python_publication import FailedPythonReportV1
from src.openship.execution.reads import read_operation_page
from src.openship.resources.models import ConnectorBlocker
from src.openship.runs.models import Event, Run
from src.openship.runs.schemas import project_run_response
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
)
from src.openship.runs.sessions.projections import (
    project_session_summary,
)
from src.openship.runs.tasks.allowances import (
    DIMENSIONS,
    TaskAllowanceRecord,
    TaskBaseAllowance,
)
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
from src.openship.runs.tasks.v6_decisions import TaskDecisionError
from src.openship.runs.tasks.v6_projections import project_task_summary_v2
from src.openship.runs.tasks.v6_state import task_for_run
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

BASE_ALLOWANCE = {
    dimension: getattr(TaskBaseAllowance(), dimension) for dimension in DIMENSIONS
}
ENVELOPE_MARK = "PRIVATE-ENVELOPE-MARKER"  # rayloc:ignore
REQUEST_MARK = "PRIVATE-REQUEST-JSON-MARKER"  # rayloc:ignore
CHECKPOINT_MARK = "private-accepted-checkpoint"  # rayloc:ignore
RECEIPT_MARK = "private-checkpoint-receipt"  # rayloc:ignore
POISON_MARK = "private-poison-envelope"  # rayloc:ignore
_SOURCE_DIGEST = "1" * 64
_DIAGNOSTIC_DIGEST = "2" * 64
_PLAN_GOAL = "Project the durable ledger to public summaries"
_PLAN_SUMMARY = "One reviewed plan an honest reader can pin."


def _plan_json(revision: int, step_ids: tuple[str, ...]) -> str:
    """A current-revision plan the durable contract itself validates."""
    steps = []
    for index, step_id in enumerate(step_ids):
        steps.append(
            TaskStepV2(
                id=step_id,
                title=f"Step {step_id}",
                dependencies=tuple(step_ids[:index]),
            )
        )
    return TaskPlanV2(
        schema_version=2,
        revision=revision,
        goal=_PLAN_GOAL,
        summary=_PLAN_SUMMARY,
        steps=tuple(steps),
    ).model_dump_json()


def _identity(db, *, task_status: str, run_status: str = "running"):
    """User, project, conversation, v6 origin run and v6 task, as seeded."""
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"public_{suffix}",
        email=f"public_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"public {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="public api"
    )
    db.add(conversation)
    db.flush()
    origin = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status=run_status,
        kind="chat",
        graph_version=6,
    )
    db.add(origin)
    db.flush()
    task = TaskRecord(
        run_id=origin.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
        current_revision=1,
        status=task_status,
    )
    db.add(task)
    db.commit()
    return user, project, conversation, origin, task


def _seed_python_attempt(
    db,
    *,
    user,
    project,
    conversation,
    origin,
    task,
    source_id: uuid.UUID,
    diagnostic_id: uuid.UUID | None,
    logical_call: str,
    ordinal: int,
    step_id: str,
    operation_status: str,
):
    """One durable python operation plus its committed step-attempt row."""
    operation = ToolOperation(
        run_id=origin.id,
        project_id=project.id,
        conversation_id=conversation.id,
        principal_id=user.id,
        logical_call_id=logical_call,
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="a" * 64,
        arguments_json="{}",
        arguments_digest="b" * 64,
        request_digest="c" * 64,
        configuration_revision="d" * 64,
        execution_bundle_digest="e" * 64,
        status=operation_status,
        input_artifact_refs=json.dumps(
            [
                {
                    "id": str(source_id),
                    "sha256": _SOURCE_DIGEST,
                    "size_bytes": 12,
                    "media_type": "application/json",
                }
            ]
        ),
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    if operation_status == "failed":
        report = FailedPythonReportV1(
            schema_version=1,
            operation_id=operation.id,
            run_id=origin.id,
            task_id=task.id,
            step_id=step_id,
            attempt=ordinal,
            outcome="python_exception",
            error_code="python_exception",
            completion_observed=True,
            exit_code=2,
            source_artifact_id=source_id,
            source_digest=_SOURCE_DIGEST,
            exception_type="ValueError",
            exception_message="bad value",
            diagnostic_artifact_id=diagnostic_id,
            diagnostic_digest=_DIAGNOSTIC_DIGEST,
            report_digest=_DIAGNOSTIC_DIGEST,
            evidence_refs=(f"artifact:{diagnostic_id}:{_DIAGNOSTIC_DIGEST}",),
        )
        operation.error_code = "python_exception"
        operation.result_json = report.model_dump_json()
    db.add(
        TaskStepAttempt(
            task_id=task.id,
            run_id=origin.id,
            plan_revision=int(task.current_revision),
            step_id=step_id,
            ordinal=ordinal,
            graph_version=6,
            status="failed" if operation_status == "failed" else "succeeded",
            operation_id=operation.id,
            diagnostic_artifact_id=diagnostic_id,
            evidence_json=json.dumps([f"artifact:{source_id}:{_SOURCE_DIGEST}"]),
        )
    )
    db.flush()
    return operation


def _ledger_lane(db):
    """A delivered-but-partial v6 task lane with the whole 046 ledger seeded."""
    user, project, conversation, origin, task = _identity(
        db, task_status="verification_pending"
    )
    source_id = uuid.uuid4()
    diagnostic_id = uuid.uuid4()
    db.add_all(
        [
            Artifact(
                id=source_id,
                project_id=project.id,
                conversation_id=conversation.id,
                kind="upload",
                media_type="application/json",
                display_name="ledger-source.json",
                size_bytes=12,
                sha256=_SOURCE_DIGEST,
                relative_storage_key=f"ledger/{source_id}.json",
                source="generated",
            ),
            Artifact(
                id=diagnostic_id,
                project_id=project.id,
                conversation_id=conversation.id,
                kind="upload",
                media_type="application/json",
                display_name=f"python-report-{origin.id}.json",
                size_bytes=24,
                sha256=_DIAGNOSTIC_DIGEST,
                relative_storage_key=f"ledger/{diagnostic_id}.json",
                source="generated",
            ),
        ]
    )
    db.flush()
    task.current_revision = 2
    for revision, steps in ((1, ("s1",)), (2, ("s1", "s2", "s3"))):
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=origin.id,
                revision=revision,
                digest="a" * 64,
                plan_json=_plan_json(revision, steps),
            )
        )
    db.flush()
    db.add(
        TaskAllowanceRecord(
            task_id=task.id,
            base_json=json.dumps(BASE_ALLOWANCE, sort_keys=True),
            consumed_json=json.dumps({"steps": 5}, sort_keys=True),
            reserved_json=json.dumps({"model_turns": 2}, sort_keys=True),
            count=1,
            revision=1,
        )
    )
    db.flush()
    failed_operation = _seed_python_attempt(
        db,
        user=user,
        project=project,
        conversation=conversation,
        origin=origin,
        task=task,
        source_id=source_id,
        diagnostic_id=diagnostic_id,
        logical_call="call-failed",
        ordinal=1,
        step_id="s1",
        operation_status="failed",
    )
    succeeded_operation = _seed_python_attempt(
        db,
        user=user,
        project=project,
        conversation=conversation,
        origin=origin,
        task=task,
        source_id=source_id,
        diagnostic_id=None,
        logical_call="call-succeeded",
        ordinal=2,
        step_id="s1",
        operation_status="succeeded",
    )
    db.add_all(
        [
            TaskRepairCycle(
                task_id=task.id, ordinal=1, total_attempts=2, status="exhausted"
            ),
            TaskRepairCycle(
                task_id=task.id,
                ordinal=2,
                total_attempts=2,
                grant_id=uuid.uuid4(),
                status="active",
            ),
        ]
    )
    db.flush()
    origin.status = "completed"
    successor = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="queued",
        kind="chat",
        graph_version=6,
    )
    db.add(successor)
    db.flush()
    db.add(TaskRunBinding(task_id=task.id, run_id=successor.id))
    db.flush()
    decision = TaskDecisionRecord(
        task_id=task.id,
        run_id=successor.id,
        request_id=uuid.uuid4(),
        kind="repair_cycle",
        plan_revision=2,
        expected_digest="e" * 64,
        state="open",
        request_json=json.dumps({"schema_version": 2, "marker": REQUEST_MARK}),
        expires_at=datetime(2026, 12, 20, tzinfo=UTC),
        schema_version=2,
    )
    db.add(decision)
    db.flush()
    for kind, increments in (
        ("execution_continuation", {"model_turns": 128}),
        ("repair_cycle", {"generation_attempts": 256}),
    ):
        db.add(
            TaskGrantRecord(
                task_id=task.id,
                origin_run_id=origin.id,
                decision_id=decision.id,
                kind=kind,
                increments_json=json.dumps(increments, sort_keys=True),
                allowance_revision=2,
                state="consumed",
            )
        )
    db.flush()
    db.add_all(
        [
            TaskInputBinding(
                task_id=task.id,
                plan_revision=1,
                step_id="s1",
                artifact_id=uuid.uuid4(),
                purpose="input",
                artifact_sha256="f" * 64,
            ),
            TaskInputBinding(
                task_id=task.id,
                plan_revision=2,
                step_id="s1",
                artifact_id=source_id,
                purpose="input",
                artifact_sha256=_SOURCE_DIGEST,
            ),
        ]
    )
    db.flush()
    task.verified_steps_json = json.dumps(["s1"])
    task.verified_outputs_json = json.dumps(
        [
            {
                "id": str(source_id),
                "sha256": _SOURCE_DIGEST,
                "size_bytes": 12,
                "media_type": "application/json",
            }
        ]
    )
    successor.execution_configuration = json.dumps({"marker": ENVELOPE_MARK})
    db.commit()
    return {
        "user": user,
        "project": project,
        "conversation": conversation,
        "origin": origin,
        "successor": successor,
        "task": task,
        "decision": decision,
        "failed_operation": failed_operation,
        "succeeded_operation": succeeded_operation,
        "source_id": source_id,
        "diagnostic_id": diagnostic_id,
    }


def test_run_success_does_not_imply_task_verified():
    """Parent-verbatim pin: a succeeded run never implies a verified task."""
    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        summary = project_task_summary_v2(db, task_id=lane["task"].id)
        assert summary.disposition == "partial"
        assert summary.plan_revision == 2

        failed_report = project_python_report(db, lane["failed_operation"])
        assert failed_report is not None
        assert failed_report.status == "failed"
        assert failed_report.verified is False

        succeeded_report = project_python_report(db, lane["succeeded_operation"])
        assert succeeded_report is not None
        assert succeeded_report.status == "succeeded"
        assert succeeded_report.verified is True
        assert succeeded_report.error_code is None


def test_private_state_absent_from_public_payload():
    """Parent-verbatim pin: private ledger state never reaches public shapes."""
    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        session = ConversationSession(
            conversation_id=lane["conversation"].id,
            project_id=lane["project"].id,
            epoch=1,
            graph_version=6,
            state_version=1,
            accepted_head_id=uuid.uuid4(),
            accepted_checkpoint_id=CHECKPOINT_MARK,
            accepted_checkpoint_digest="9" * 64,
            input_frontier=7,
            status="active",
            owner_run_id=lane["origin"].id,
            owner_fence=9,
        )
        db.add(session)
        db.flush()
        db.add(
            SessionCheckpointReceipt(
                session_id=session.id,
                checkpoint_id=RECEIPT_MARK,
                write_digest="8" * 64,
                checkpoint_digest="7" * 64,
            )
        )
        db.flush()
        connector = Connector(
            id=uuid.uuid4(),
            kind="brave",
            visibility="global",
            project_id=None,
            name="Synthetic global search",
            current_revision=1,
            enabled=True,
            managed_by_user_id=lane["user"].id,
            created_by_user_id=lane["user"].id,
        )
        credential = CredentialVersion(
            id=uuid.uuid4(),
            connector_id=connector.id,
            visibility="global",
            project_id=None,
            kind="brave_api_key",
            schema_version=1,
            key_id="public-lane-v1",
            nonce=b"n" * 12,
            ciphertext=b"c" * 16,
            state="active",
        )
        db.add_all([connector, credential])
        db.flush()
        db.add(
            ConnectorRevision(
                id=uuid.uuid4(),
                connector_id=connector.id,
                revision=1,
                schema_version=1,
                visibility="global",
                project_id=None,
                configuration_json="{}",
                configuration_digest="b" * 64,
                credential_version_id=credential.id,
                created_by_user_id=lane["user"].id,
            )
        )
        db.flush()
        db.add(
            ConnectorBlocker(
                id=uuid.uuid4(),
                project_id=lane["project"].id,
                conversation_id=lane["conversation"].id,
                run_id=lane["successor"].id,
                connector_kind="brave",
                connector_visibility="global",
                connector_project_id=None,
                connector_id=connector.id,
                connector_revision=1,
                credential_version_id=credential.id,
                configuration_digest="b" * 64,
                request_id=uuid.uuid4(),
                reason="credential_store_unavailable",
                state="waiting",
                expires_at=datetime(2026, 12, 20, tzinfo=UTC),
            )
        )
        lane["successor"].session_id = session.id
        lane["successor"].status = "waiting_connector"
        db.commit()

        summary = project_session_summary(db, session)
        dumped = summary.model_dump_json()
        for private in (
            str(session.accepted_head_id),
            CHECKPOINT_MARK,
            str(session.accepted_checkpoint_digest),
            str(session.owner_run_id),
            REQUEST_MARK,
            ENVELOPE_MARK,
            RECEIPT_MARK,
        ):
            assert private not in dumped
        assert set(json.loads(dumped).keys()) <= {
            "schema_version",
            "session_id",
            "epoch",
            "status",
            "run_id",
            "task_id",
            "blocker",
        }
        assert summary.status == "executing"
        assert summary.run_id == lane["successor"].id
        assert summary.task_id == lane["task"].id
        assert summary.blocker is not None
        assert summary.blocker.reason == "credential_store_unavailable"
        assert summary.blocker.connector_kind == "brave"


def test_session_status_words_project_from_durable_state():
    """Durable session state alone names the public status word."""
    with TestSessionLocal() as db:
        _user, project, conversation, origin, task = _identity(
            db, task_status="waiting", run_status="waiting_connector"
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="waiting",
        )
        db.add(session)
        db.flush()
        origin.session_id = session.id
        db.commit()
        summary = project_session_summary(db, session)
        assert summary.status == "waiting"
        assert summary.run_id == origin.id
        assert summary.task_id == task.id
        assert summary.blocker is None

    with TestSessionLocal() as db:
        _user, project, conversation, origin, _task = _identity(
            db, task_status="unknown", run_status="completed"
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=3,
            graph_version=6,
            state_version=1,
            status="archived",
        )
        db.add(session)
        db.flush()
        origin.session_id = session.id
        db.commit()
        summary = project_session_summary(db, session)
        assert summary.status == "archived"
        assert summary.run_id is None
        assert summary.task_id is None
        assert summary.epoch == 3


def test_task_summary_projection_matches_durable_ledger():
    """Every summary field equals durable ledger truth, not run state."""
    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        summary = project_task_summary_v2(db, task_id=lane["task"].id)
        assert summary.task_id == lane["task"].id
        assert summary.origin_run_id == lane["origin"].id
        assert summary.current_run_id == lane["successor"].id
        assert summary.plan_revision == 2
        assert summary.step_count == 3
        assert summary.attempt_count == 2
        assert summary.cycle_count == 2
        assert summary.source_links == (str(lane["source_id"]),)
        assert summary.report_links == (str(lane["diagnostic_id"]),)
        assert summary.pending_decision_id == lane["decision"].request_id

        lines = {line.dimension: line for line in summary.allowance_lines}
        assert set(lines) == set(DIMENSIONS)
        assert lines["steps"].consumed == 5
        assert lines["steps"].reserved == 0
        assert lines["steps"].effective_limit == BASE_ALLOWANCE["steps"]
        assert lines["model_turns"].consumed == 0
        assert lines["model_turns"].reserved == 2
        assert lines["model_turns"].effective_limit == (
            BASE_ALLOWANCE["model_turns"] + 128
        )
        assert lines["generation_attempts"].effective_limit == (
            BASE_ALLOWANCE["generation_attempts"] + 256
        )
        for dimension in DIMENSIONS:
            assert lines[dimension].hard_cap == lines[dimension].effective_limit

        assert [ref.model_dump(mode="json") for ref in summary.verified_outputs] == [
            {
                "id": str(lane["source_id"]),
                "sha256": _SOURCE_DIGEST,
                "size_bytes": 12,
                "media_type": "application/json",
            }
        ]

    with TestSessionLocal() as db:
        user, project, conversation, _origin, task = _identity(
            db, task_status="planned", run_status="running"
        )
        summary = project_task_summary_v2(db, task_id=task.id)
        assert summary.disposition == "pending"
        assert summary.pending_decision_id is None
        assert summary.allowance_lines == ()
        assert project_task_summary_v2(db, task_id=uuid.uuid4()) is None

        legacy_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            kind="chat",
            graph_version=5,
        )
        db.add(legacy_run)
        db.flush()
        legacy = TaskRecord(
            run_id=legacy_run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=5,
        )
        db.add(legacy)
        db.commit()
        assert project_task_summary_v2(db, task_id=legacy.id) is None


def test_python_report_projection_needs_a_durable_lane():
    """NULL off a python report lane; a failed op never projects verified."""
    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        search = ToolOperation(
            run_id=lane["origin"].id,
            project_id=lane["project"].id,
            conversation_id=lane["conversation"].id,
            principal_id=lane["user"].id,
            logical_call_id="call-search",
            capability_id="brave_search",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="d" * 64,
            execution_bundle_digest="e" * 64,
            status="succeeded",
            output_artifact_ids="[]",
        )
        db.add(search)
        db.flush()
        running = ToolOperation(
            run_id=lane["origin"].id,
            project_id=lane["project"].id,
            conversation_id=lane["conversation"].id,
            principal_id=lane["user"].id,
            logical_call_id="call-running",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="d" * 64,
            execution_bundle_digest="e" * 64,
            status="running",
            output_artifact_ids="[]",
        )
        db.add(running)
        db.commit()

        assert project_python_report(db, search) is None
        assert project_python_report(db, running) is None

        failed_report = project_python_report(db, lane["failed_operation"])
        assert failed_report is not None
        assert failed_report.report_id == lane["diagnostic_id"]
        assert failed_report.operation_id == lane["failed_operation"].id
        assert failed_report.error_code == "python_exception"
        assert failed_report.source_links == (str(lane["source_id"]),)
        assert failed_report.report_links == (str(lane["diagnostic_id"]),)
        assert failed_report.verified is False

        succeeded_report = project_python_report(db, lane["succeeded_operation"])
        assert succeeded_report is not None
        assert succeeded_report.report_id is None
        assert succeeded_report.report_links == ()
        assert succeeded_report.source_links == (str(lane["source_id"]),)
        assert succeeded_report.verified is True
        assert succeeded_report.status == "succeeded"


def test_event_and_snapshot_report_match():
    """Parent-verbatim pin (event side, part 1): an emitted schema-2 event and
    the reload read agree field-for-field on the shared contract — the stored
    envelope is exactly the ``project_*`` JSON the durable state replays."""
    from src.openship.events.schemas import (
        SessionUpdatedEvent,
        TaskContinuationRequestedEvent,
        TaskContinuedEvent,
        TaskRepairExhaustedEvent,
    )
    from src.openship.events.service import append_schema2_event

    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        summary = project_task_summary_v2(db, task_id=lane["task"].id)
        assert summary is not None
        envelopes = {
            "task.continuation_requested": TaskContinuationRequestedEvent(
                schema_version=2,
                task=summary,
            ),
            "task.continued": TaskContinuedEvent(schema_version=2, task=summary),
            "task.repair_exhausted": TaskRepairExhaustedEvent(
                schema_version=2,
                task=summary,
            ),
        }
        for event_type, envelope in envelopes.items():
            append_schema2_event(
                db,
                conversation_id=lane["conversation"].id,
                run_id=lane["successor"].id,
                event_type=event_type,
                envelope=envelope,
                actor_id=lane["user"].id,
            )
        session = ConversationSession(
            conversation_id=lane["conversation"].id,
            project_id=lane["project"].id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
        )
        db.add(session)
        db.flush()
        lane["successor"].session_id = session.id
        db.flush()
        append_schema2_event(
            db,
            conversation_id=lane["conversation"].id,
            run_id=lane["successor"].id,
            event_type="session.updated",
            envelope=SessionUpdatedEvent(
                schema_version=2,
                session=project_session_summary(db, session),
            ),
            actor_id=lane["user"].id,
        )
        db.commit()

        stream = stream_events(
            db,
            lane["user"].id,
            str(lane["conversation"].id),
            after_sequence=-1,
        )
        read_back = {event.type: event for event in stream.events}
        assert set(read_back) == set(envelopes) | {"session.updated"}
        reloaded = project_task_summary_v2(db, task_id=lane["task"].id)
        for event_type in envelopes:
            assert read_back[event_type].payload == {
                "schema_version": 2,
                "task": reloaded.model_dump(mode="json"),
            }
        assert read_back["session.updated"].payload == {
            "schema_version": 2,
            "session": project_session_summary(db, session).model_dump(mode="json"),
        }

        # P2 reload half: one snapshot of the SAME durable state taken after
        # the emission (events written at t0, read at t1, nothing mutated
        # between) replays every emitted field verbatim, and the operation's
        # report summary - error code, source and report links - is equal on
        # both the operations-page read and the reloaded snapshot. The public
        # report shape carries no exit word: exit codes stay durable-envelope
        # state until an operation-event emitter names them (Task 18 side).
        snapshot = read_snapshot(
            db, lane["user"].id, str(lane["conversation"].id)
        )
        assert snapshot.session is not None
        assert snapshot.session.model_dump(mode="json") == read_back[
            "session.updated"
        ].payload["session"]
        assert set(snapshot.task_summaries) == {lane["task"].id}
        for event_type in envelopes:
            assert snapshot.task_summaries[lane["task"].id].model_dump(
                mode="json"
            ) == read_back[event_type].payload["task"]
        page = read_operation_page(db, lane["origin"].id, limit=50)
        assert page.items == tuple(snapshot.runs[0].operations)
        by_operation_id = {item.id: item for item in page.items}
        for key in ("failed_operation", "succeeded_operation"):
            projected = project_python_report(db, lane[key])
            assert projected is not None
            on_the_page = by_operation_id[lane[key].id].python_report
            assert on_the_page is not None
            assert on_the_page.model_dump(mode="json") == projected.model_dump(
                mode="json"
            )
        failed_read = by_operation_id[lane["failed_operation"].id].python_report
        assert failed_read.error_code == "python_exception"
        assert failed_read.source_links == snapshot.task_summaries[
            lane["task"].id
        ].source_links
        assert failed_read.report_links == snapshot.task_summaries[
            lane["task"].id
        ].report_links


def test_legacy_schema1_event_bytes_decode_unchanged():
    """P5 pin: schema-1 event payloads still read back as written, and the
    maintained raw fallback for legacy non-JSON payloads stays intact."""
    written = {
        "schema_version": 1,
        "run_id": None,
        "revision": 0,
        "request_id": str(uuid.uuid4()),
        "kind": "clarification",
        "prompt": "Which revision?",
        "expires_at": datetime(2026, 12, 20, tzinfo=UTC).isoformat(),
    }

    with TestSessionLocal() as db:
        user, project, conversation, origin, _task = _identity(
            db, task_status="planned", run_status="running"
        )
        written["run_id"] = str(origin.id)
        append_event(
            db,
            conversation.id,
            origin.id,
            "task.decision_requested",
            written,
        )
        db.add(
            Event(
                project_id=project.id,
                conversation_id=conversation.id,
                run_id=None,
                sequence=1,
                type="test.legacy_unparseable",
                payload="{not json",
            )
        )
        conversation.next_event_sequence = 2
        db.commit()

        stream = stream_events(
            db,
            user.id,
            str(conversation.id),
            after_sequence=-1,
        )
        assert [event.type for event in stream.events] == [
            "task.decision_requested",
            "test.legacy_unparseable",
        ]
        assert stream.events[0].payload == written
        assert stream.events[1].payload == {"raw": "{not json"}


def test_unknown_event_schema_version_refuses_without_leak():
    """A hand-crafted persisted envelope from an unserved schema refuses on
    both read paths with the maintained coded family and a private-free body."""
    with TestSessionLocal() as db:
        user, project, conversation, _origin, _task = _identity(
            db, task_status="planned", run_status="running"
        )
        db.add(
            Event(
                project_id=project.id,
                conversation_id=conversation.id,
                run_id=None,
                sequence=0,
                type="task.continued",
                payload=json.dumps({"schema_version": 3, "marker": POISON_MARK}),
            )
        )
        conversation.next_event_sequence = 1
        db.commit()

        with pytest.raises(TaskDecisionError) as refused:
            stream_events(
                db,
                user.id,
                str(conversation.id),
                after_sequence=-1,
            )
        assert refused.value.code == "scope_mismatch"
        assert POISON_MARK not in str(refused.value)
        with pytest.raises(TaskDecisionError):
            read_snapshot(db, user.id, str(conversation.id))


def test_schema2_event_types_validate_their_envelope_on_write():
    """No hand-crafted payload can smuggle a foreign schema_version onto a
    row: the emission door checks the envelope against its mapped schema."""
    from src.openship.events.service import append_schema2_event

    with TestSessionLocal() as db:
        _user, _project, conversation, origin, _task = _identity(
            db, task_status="planned", run_status="running"
        )
        with pytest.raises(ValidationError):
            append_schema2_event(
                db,
                conversation_id=conversation.id,
                run_id=origin.id,
                event_type="task.continued",
                envelope={"schema_version": 3, "marker": POISON_MARK},
            )
        with pytest.raises(ValidationError):
            append_schema2_event(
                db,
                conversation_id=conversation.id,
                run_id=origin.id,
                event_type="session.updated",
                envelope={"schema_version": 2},
            )
        with pytest.raises(TaskDecisionError) as out_of_scope:
            append_schema2_event(
                db,
                conversation_id=conversation.id,
                run_id=origin.id,
                event_type="task.progress",
                envelope={"schema_version": 2},
            )
        assert out_of_scope.value.code == "scope_mismatch"


def test_task_identity_survives_the_handoff_on_public_reads():
    """P9 pin: origin-run and successor-run reads carry the same task identity
    and the same shared summary; the queued successor binding is the handoff.
    v5 run reads keep their legacy schema-1 view - the v6 projection only ever
    contributes NULL there, and the projection itself decides that."""
    from src.openship.runs.tasks.projections import read_task_summary

    def public_task_view(run):
        """The same choice the run read makes: v6 members take the shared
        schema-2 projection, everything else keeps the maintained legacy read."""
        task_row = task_for_run(db, run.id)
        if task_row is not None and task_row.graph_version == 6:
            return project_task_summary_v2(db, task_id=task_row.id)
        return read_task_summary(db, run.id)

    with TestSessionLocal() as db:
        lane = _ledger_lane(db)

        origin_read = project_run_response(
            lane["origin"], task=public_task_view(lane["origin"])
        )
        successor_read = project_run_response(
            lane["successor"], task=public_task_view(lane["successor"])
        )
        assert origin_read.task is not None and successor_read.task is not None
        assert origin_read.task.task_id == lane["task"].id
        assert successor_read.task.task_id == lane["task"].id
        assert origin_read.task.model_dump(mode="json") == successor_read.task.model_dump(
            mode="json"
        )
        assert origin_read.task.origin_run_id == lane["origin"].id
        assert origin_read.task.current_run_id == lane["successor"].id

    with TestSessionLocal() as db:
        user, project, conversation, _origin, _task = _identity(
            db, task_status="planned", run_status="running"
        )
        legacy_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            kind="chat",
            graph_version=5,
        )
        db.add(legacy_run)
        db.flush()
        legacy = TaskRecord(
            run_id=legacy_run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=5,
        )
        db.add(legacy)
        db.commit()
        legacy_read = project_run_response(
            db.get(Run, legacy_run.id),
            task=public_task_view(db.get(Run, legacy_run.id)),
        )
        assert legacy_read.task is not None
        assert legacy_read.task.schema_version == 1
        assert project_task_summary_v2(db, task_id=legacy.id) is None


def test_session_status_words_survive_the_reload():
    """P10 reload pin (the ``idle|blocked`` legs O3 left, closed here): every
    public status word comes from the durable session row alone - a running
    run never dresses ``idle`` as ``executing`` - and the archived-then-read
    snapshot keeps ``archived``, all five words read end-to-end."""
    with TestSessionLocal() as db:
        user, project, conversation, origin, task = _identity(
            db, task_status="waiting", run_status="running"
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="idle",
        )
        db.add(session)
        db.flush()
        origin.session_id = session.id
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert snapshot.session is not None
        assert snapshot.session.status == "idle"
        assert snapshot.session.run_id == origin.id
        assert snapshot.session.task_id == task.id
        assert set(snapshot.task_summaries) == {task.id}

        session.status = "blocked"
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert snapshot.session.status == "blocked"

    with TestSessionLocal() as db:
        user, project, conversation, origin, task = _identity(
            db, task_status="completed", run_status="completed"
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=2,
            graph_version=6,
            state_version=1,
            status="archived",
        )
        db.add(session)
        db.flush()
        origin.session_id = session.id
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert snapshot.session.status == "archived"
        assert snapshot.session.run_id is None
        assert snapshot.session.epoch == 2
        assert snapshot.task_summaries[task.id].disposition == "verified"
