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
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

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
    PythonReportSummaryV2,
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
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.sessions.projections import (
    project_session_summary,
)
from src.openship.runs.tasks.allowances import (
    DIMENSIONS,
    HARD_CAP_CARRIER_KEY,
    TaskAllowanceRecord,
    TaskBaseAllowance,
    WorkCharge,
    allowance_row,
    allowance_snapshot,
    assess_work_admission,
    carried_hard_caps,
    evaluate_allowance,
)
from src.openship.runs.tasks.continuation import (
    admit_task_successor,
    reconcile_session_resume,
    reconcile_wait_to_end,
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
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    prepare_continuation_request,
)
from src.openship.runs.tasks.v6_projections import project_task_summary_v2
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
            # 18F (M4 carrier): the pinned hard caps ride INSIDE this column as
            # ONE versioned key - no new column, no new Alembic revision. The
            # lane pins the caps at the same values its base pins, so the
            # grant-aware pins below read the DURABLE key, not a recompute.
            base_json=json.dumps(
                {**BASE_ALLOWANCE, HARD_CAP_CARRIER_KEY: dict(BASE_ALLOWANCE)},
                sort_keys=True,
            ),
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
        # 18F (M4 hard-cap carrier, landed WITH this flip in one commit): the
        # equality below used to be the projection's STAND-IN for a hard cap
        # that had no durable carrier. The lane now pins the caps in the
        # versioned key inside ``base_json``, so the projection reports the
        # carried cap and a granted dimension shows the grant raising the
        # EFFECTIVE limit only - the carried cap never moves.
        for dimension in DIMENSIONS:
            assert lines[dimension].hard_cap == BASE_ALLOWANCE[dimension]
        for dimension in ("model_turns", "generation_attempts"):
            assert lines[dimension].effective_limit > lines[dimension].hard_cap
        for dimension in set(DIMENSIONS) - {"model_turns", "generation_attempts"}:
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
        assert succeeded_report.status == "succeeded"
        # The documented choice (19C fix round 1): this ledger lane has NO
        # result bytes at all, so the durable verification record's claim
        # stands - honest absence contradicts nothing - while the exit words
        # stay UNKNOWN. Corrupt BYTES (below) are different: they contradict
        # the ledger and demote ``verified`` to False.
        assert succeeded_report.verified is True

        # V2 exit words are envelope evidence only: the failed lane re-reads
        # the committed envelope's certainty and exit, and a succeeded lane
        # without published result bytes keeps the exit UNKNOWN - never a
        # borrowed exit 0.
        assert failed_report.schema_version == 2
        assert failed_report.completion_observed is True
        assert failed_report.exit_code == 2
        assert succeeded_report.schema_version == 2
        assert succeeded_report.completion_observed is False
        assert succeeded_report.exit_code is None

    with TestSessionLocal() as db:
        lane = _ledger_lane(db)
        from src.openship.artifacts.contracts import ArtifactRef
        from src.openship.sandboxes.python_tool import PythonResult

        def _seed_succeeded_with_bytes(result_json: str, ordinal: int) -> ToolOperation:
            operation = ToolOperation(
                run_id=lane["origin"].id,
                project_id=lane["project"].id,
                conversation_id=lane["conversation"].id,
                principal_id=lane["user"].id,
                logical_call_id=f"call-bytes-{ordinal}",
                capability_id="python_execute",
                capability_version="1.0.0",
                manifest_digest="a" * 64,
                arguments_json="{}",
                arguments_digest="b" * 64,
                request_digest="c" * 64,
                configuration_revision="d" * 64,
                execution_bundle_digest="e" * 64,
                status="succeeded",
                result_json=result_json,
                output_artifact_ids="[]",
            )
            db.add(operation)
            db.flush()
            db.add(
                TaskStepAttempt(
                    task_id=lane["task"].id,
                    run_id=lane["origin"].id,
                    plan_revision=int(lane["task"].current_revision),
                    step_id="s1",
                    ordinal=ordinal,
                    graph_version=6,
                    status="succeeded",
                    operation_id=operation.id,
                )
            )
            db.flush()
            return operation

        # The same ledger claim (step ``s1`` is verified) now names a lane
        # with VALID typed success bytes: the exit word is evidence and the
        # verified word may be True together.
        valid_bytes = PythonResult(
            source=ArtifactRef(
                id=lane["source_id"],
                sha256=_SOURCE_DIGEST,
                size_bytes=12,
                media_type="application/json",
            ),
            outputs={},
            exit_code=0,
            stdout="ok\n",
            stderr="",
        ).model_dump_json()
        valid_lane = _seed_succeeded_with_bytes(valid_bytes, ordinal=3)
        db.commit()

        # A lane whose result bytes are PRESENT but contract-invalid: corrupt
        # evidence, never a verified public report.
        corrupt_lane = _seed_succeeded_with_bytes("{not-json", ordinal=4)
        db.commit()

        # The EMPTY STRING is present, contract-invalid JSON too - presence is
        # ``is not None``, not truthiness, so it fails closed the same way.
        empty_lane = _seed_succeeded_with_bytes("", ordinal=5)
        db.commit()

        valid_report = project_python_report(db, valid_lane)
        corrupt_report = project_python_report(db, corrupt_lane)
        empty_report = project_python_report(db, empty_lane)
        assert valid_report is not None
        assert valid_report.verified is True, "valid bytes plus the ledger claim verify"
        assert valid_report.completion_observed is True
        assert valid_report.exit_code == 0
        assert corrupt_report is not None
        assert corrupt_report.status == "succeeded"
        assert corrupt_report.completion_observed is False, "corrupt bytes never claim completion"
        assert corrupt_report.exit_code is None, "corrupt bytes never invent an exit"
        assert corrupt_report.verified is False, "corrupt bytes contradict the ledger claim"
        assert empty_report is not None
        assert empty_report.status == "succeeded"
        assert empty_report.completion_observed is False, "empty present bytes never claim completion"
        assert empty_report.exit_code is None, "empty present bytes never invent an exit"
        assert empty_report.verified is False, "present empty bytes contradict the ledger claim"

        # Strict contract: coercions are rejected BEFORE the certainty/exit
        # validator can be satisfied, and mismatches refuse outright.
        for coercions in (
            {"completion_observed": False, "exit_code": "0"},
            {"completion_observed": "false", "exit_code": None},
            {"completion_observed": True, "exit_code": 1.0},
        ):
            with pytest.raises(ValidationError):
                PythonReportSummaryV2(
                    schema_version=2,
                    report_id=None,
                    operation_id=uuid.uuid4(),
                    status="succeeded",
                    error_code=None,
                    source_links=(),
                    report_links=(),
                    verified=False,
                    **coercions,
                )
        for mismatches in (
            {"completion_observed": True, "exit_code": None},
            {"completion_observed": False, "exit_code": 3},
        ):
            with pytest.raises(ValidationError):
                PythonReportSummaryV2(
                    schema_version=2,
                    report_id=None,
                    operation_id=uuid.uuid4(),
                    status="succeeded",
                    error_code=None,
                    source_links=(),
                    report_links=(),
                    verified=False,
                    **mismatches,
                )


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
        # report summary - error code, source and report links, and the V2
        # exit word with its completion certainty - is equal on
        # both the operations-page read and the reloaded snapshot. The exit
        # words are durable-envelope evidence the shared projection re-reads.
        snapshot = read_snapshot(db, lane["user"].id, str(lane["conversation"].id))
        assert snapshot.session is not None
        assert (
            snapshot.session.model_dump(mode="json")
            == read_back["session.updated"].payload["session"]
        )
        assert set(snapshot.task_summaries) == {lane["task"].id}
        for event_type in envelopes:
            assert (
                snapshot.task_summaries[lane["task"].id].model_dump(mode="json")
                == read_back[event_type].payload["task"]
            )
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
        assert (
            failed_read.source_links
            == snapshot.task_summaries[lane["task"].id].source_links
        )
        assert (
            failed_read.report_links
            == snapshot.task_summaries[lane["task"].id].report_links
        )
        # The reloaded snapshot carries the same V2 exit words the durable
        # envelope proves - and the envelope-less succeeded lane keeps the
        # exit unknown, identical to the operations-page read.
        assert failed_read.schema_version == 2
        assert failed_read.completion_observed is True
        assert failed_read.exit_code == 2
        succeeded_read = by_operation_id[lane["succeeded_operation"].id].python_report
        assert succeeded_read is not None
        assert succeeded_read.exit_code is None
        assert succeeded_read.completion_observed is False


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
    contributes NULL there, and the projection itself decides that.

    17A4 closes 17A3's observation β: the pin now drives the ACTUAL
    ``public_task_projection`` the run read route calls (imported from
    ``runs/routes.py``, no source edit) so the origin≡successor identity is
    pinned through the real route-level function, not a restatement.
    """
    from src.openship.runs.routes import public_task_projection

    with TestSessionLocal() as db:
        lane = _ledger_lane(db)

        origin_read = project_run_response(
            lane["origin"], task=public_task_projection(db, lane["origin"])
        )
        successor_read = project_run_response(
            lane["successor"], task=public_task_projection(db, lane["successor"])
        )
        assert origin_read.task is not None and successor_read.task is not None
        assert origin_read.task.task_id == lane["task"].id
        assert successor_read.task.task_id == lane["task"].id
        assert origin_read.task.model_dump(
            mode="json"
        ) == successor_read.task.model_dump(mode="json")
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
            task=public_task_projection(db, db.get(Run, legacy_run.id)),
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


def test_delivery_hook_survives_two_schema_two_rows():
    """P7/MIN-1 pin: a parked v6 wait whose task ledger carries TWO schema-2
    decision rows - a consumed successor row plus an OPEN row - survives the
    delivery hook: the decision read is the task-scoped ``.all()`` read with
    the multiplicity guard the wait-to-END disposition uses (continuation.py's
    shape), so no ``MultipleResultsFound`` crosses and a recorded successor
    composes through 16C (the hook reconciles nothing). A genuinely ambiguous
    ledger - two recorded successors, or several settled rows with no
    recorded successor - refuses with the reused ``policy_change_before_claim``
    code and writes NOTHING. (The ledger's own uniqueness
    - uq_task_decisions_open_task - forbids two OPEN rows per task, so the
    ambiguous shapes are built from settled rows.)"""
    from src.openship.messaging.delivery import resolved_wait_reconciliation

    def _two_row_lane(db, *, resumed_rows: int, open_rows: int, settled_rows: int):
        """The hook's lane shape with a schema-2 ledger of the named shape."""
        user, project, conversation, origin, task = _identity(
            db, task_status="waiting", run_status="waiting_input"
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            owner_run_id=origin.id,
            owner_fence=1,
            status="active",
        )
        db.add(session)
        db.flush()
        origin.session_id = session.id
        future = datetime.now(UTC) + timedelta(hours=1)
        for _row in range(resumed_rows):
            # Production shape: every run owns a distinct conversation.
            successor_conversation = Conversation(
                user_id=user.id, project_id=project.id, title="successor lane"
            )
            db.add(successor_conversation)
            db.flush()
            successor = Run(
                conversation_id=successor_conversation.id,
                project_id=project.id,
                status="queued",
                kind="chat",
                graph_version=6,
            )
            db.add(successor)
            db.flush()
            db.add(
                TaskDecisionRecord(
                    task_id=task.id,
                    run_id=origin.id,
                    request_id=uuid.uuid4(),
                    kind="execution_continuation",
                    plan_revision=1,
                    expected_digest="e" * 64,
                    state="confirmed",
                    resuming_run_id=successor.id,
                    schema_version=2,
                    expires_at=future,
                )
            )
            db.flush()
        for _row in range(open_rows):
            db.add(
                TaskDecisionRecord(
                    task_id=task.id,
                    run_id=origin.id,
                    request_id=uuid.uuid4(),
                    kind="execution_continuation",
                    plan_revision=1,
                    expected_digest="e" * 64,
                    state="open",
                    schema_version=2,
                    expires_at=future,
                )
            )
            db.flush()
        for _row in range(settled_rows):
            # Settled rows record no successor and keep the lane's shape
            # legal: the ledger's conditional uniques bound OPEN rows only,
            # so several confirmed rows for one task are durable state.
            db.add(
                TaskDecisionRecord(
                    task_id=task.id,
                    run_id=origin.id,
                    request_id=uuid.uuid4(),
                    kind="execution_continuation",
                    plan_revision=1,
                    expected_digest="e" * 64,
                    state="confirmed",
                    schema_version=2,
                    expires_at=future,
                )
            )
            db.flush()
        db.commit()
        return conversation, session, task

    with TestSessionLocal() as db:
        conversation, seeded, task = _two_row_lane(
            db, resumed_rows=1, open_rows=1, settled_rows=0
        )
        run = db.get(Run, task.run_id)
        assert resolved_wait_reconciliation(db, run) is False
        # Nothing was written on the composition: the hook neither reconciles
        # a recorded successor's pair nor touches the session head or ledger.
        session = db.get(ConversationSession, seeded.id)
        assert session.accepted_head_id is None
        assert session.accepted_checkpoint_id is None
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 0
        )
        states = sorted(
            row.state
            for row in db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .all()
        )
        assert states == ["confirmed", "open"]
        assert db.query(Event).filter_by(conversation_id=conversation.id).count() == 0

    for resumed_rows, open_rows, settled_rows in ((2, 0, 0), (0, 0, 2)):
        with TestSessionLocal() as db:
            conversation, seeded, task = _two_row_lane(
                db,
                resumed_rows=resumed_rows,
                open_rows=open_rows,
                settled_rows=settled_rows,
            )
            run = db.get(Run, task.run_id)
            with pytest.raises(TaskDecisionError) as refused:
                resolved_wait_reconciliation(db, run)
            assert refused.value.code == "policy_change_before_claim"
            session = db.get(ConversationSession, seeded.id)
            assert session.accepted_head_id is None
            assert session.accepted_checkpoint_id is None
            assert (
                db.query(SessionCheckpointReceipt)
                .filter(SessionCheckpointReceipt.session_id == session.id)
                .count()
                == 0
            )
            assert (
                db.query(Event).filter_by(conversation_id=conversation.id).count() == 0
            )


def test_wait_to_end_refuses_a_null_owner_authority():
    """P8/MIN-2 pin: a session carrying no live execution authority
    (``owner_run_id`` NULL) refuses the wait-to-END disposition with
    ``scope_mismatch`` even when the injected token mirrors the NULL - the
    16C symmetry guard mirrored from the session-resume reconciler keeps
    authority BEFORE any write, so config, head and receipts stay exactly
    where the settled stop left them and ZERO event rows land."""
    from tests.test_task_continuation_handoff import _seed_resolved_stop_lane

    with TestSessionLocal() as db:
        task, _decision_id = _seed_resolved_stop_lane(db)
        origin = db.get(Run, task.run_id)
        seeded = db.get(ConversationSession, origin.session_id)
        seeded.owner_run_id = None
        db.commit()
        mirrored = SessionOwner(seeded.id, seeded.epoch, None, seeded.owner_fence)
        with pytest.raises(TaskDecisionError) as refused:
            reconcile_wait_to_end(db, owner=mirrored, task_id=task.id)
        assert refused.value.code == "scope_mismatch"
        db.commit()
        # The refusal wrote NOTHING: no receipt, no head trio, no event row,
        # and the settled stop's ledger stays where the apply door left it.
        session = db.get(ConversationSession, origin.session_id)
        assert session.accepted_head_id is None
        assert session.accepted_checkpoint_id is None
        assert session.accepted_checkpoint_digest is None
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 0
        )
        assert (
            db.query(Event).filter_by(conversation_id=task.conversation_id).count() == 0
        )
        decision = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        )
        assert decision.state == "confirmed"
        assert decision.resuming_run_id is None
        assert db.get(Run, task.run_id).status == "completed"
        assert task.status == "cancelled"


def test_decision_result_task_summary_matches_reload(client, monkeypatch):
    """P6 pin (Task 15's matrix, regression-pinned not re-implemented): the
    v6 decision route replays ``task`` through the ONE shared projection -
    the result's task summary is field-for-field equal to the
    ``project_task_summary_v2`` reload taken after the commit - while the
    refusal matrix (422 malformed body, 404 foreign scope, 409 conflict,
    410 expired) and the replay-before/after-expiry legs keep granting
    exactly one grant per request."""
    from types import SimpleNamespace

    from src.openship.auth.routes import require_jwt
    from tests.conftest import pin_lane_clock
    from tests.test_task_decisions_v6 import _seed_v6_lane

    # The route compares the seeded request against the clock it reads, so the
    # lane pins that clock to the seed's own instant; the expiry legs below
    # restate ``expires_at`` around it and keep meaning the same thing.
    lane_now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    pin_lane_clock(monkeypatch, lane_now)

    def _open_request_payload(db) -> tuple[uuid.UUID, uuid.UUID, dict]:
        task = _seed_v6_lane(db)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=lane_now,
        )
        origin = db.get(Run, task.run_id)
        payload = {
            "schema_version": 2,
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "session_id": str(origin.session_id),
            "epoch": 1,
            "task_id": str(task.id),
            "originating_run_id": str(task.run_id),
            "plan_revision": int(task.current_revision),
            "expected_digest": request.expected_digest,
            "allowance_revision": 1,
            "action": "continue_execution",
            "answer": None,
        }
        return task.id, task.initiator_id, payload

    try:
        with TestSessionLocal() as db:
            task_id, initiator, payload = _open_request_payload(db)
            db.commit()
        route = f"/api/tasks/{task_id}/decisions"
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=initiator
        )
        first = client.post(route, json=payload)
        assert first.status_code == 200
        committed = first.json()
        assert committed["schema_version"] == 2
        assert committed["resuming_run_id"] is not None
        # The result's task IS the shared projection: a reload of the same
        # durable state replays the summary field-for-field (the local
        # apply-side assembly is replaced at this surface).
        with TestSessionLocal() as fresh:
            summary = project_task_summary_v2(fresh, task_id=task_id)
            assert summary is not None
            assert committed["task"] == summary.model_dump(mode="json")
        # Replay-before-expiry: the same committed command returns the one
        # committed result and grants nothing new.
        replay = client.post(route, json=payload)
        assert replay.status_code == 200
        assert replay.json()["grant_id"] == committed["grant_id"]
        # Replay-after-expiry cannot grant twice: moving the wall clock past
        # the consumed request keeps the replay a 200 with the SAME grant.
        with TestSessionLocal() as db:
            (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=task_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
            db.commit()
        after_expiry = client.post(route, json=payload)
        assert after_expiry.status_code == 200
        assert after_expiry.json()["grant_id"] == committed["grant_id"]
        with TestSessionLocal() as fresh:
            assert fresh.query(TaskGrantRecord).filter_by(task_id=task_id).count() == 1
            # Hygiene (the decisions_v6 pattern): retire the past-expiry row.
            (
                fresh.query(TaskDecisionRecord)
                .filter_by(task_id=task_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2027, 12, 31, 0, 0, tzinfo=UTC)
            fresh.commit()
        # The refusal matrix stays: malformed body 422, foreign scope 404,
        # allowance-revision conflict 409, expired request 410.
        assert (
            client.post(route, json=dict(payload, action="raise_alarm")).status_code
            == 422
        )
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=uuid.uuid4()
        )
        assert client.post(route, json=payload).status_code == 404
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=initiator
        )
        assert (
            client.post(route, json=dict(payload, allowance_revision=3)).status_code
            == 409
        )
        with TestSessionLocal() as db:
            expired_id, expired_initiator, expired_payload = _open_request_payload(db)
            (
                db.query(TaskDecisionRecord)
                .filter_by(task_id=expired_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
            db.commit()
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=expired_initiator
        )
        assert (
            client.post(
                f"/api/tasks/{expired_id}/decisions", json=expired_payload
            ).status_code
            == 410
        )
        with TestSessionLocal() as fresh:
            assert (
                fresh.query(TaskGrantRecord).filter_by(task_id=expired_id).count() == 0
            )
            # Hygiene: retire the past-expiry fixture row for shared lanes.
            (
                fresh.query(TaskDecisionRecord)
                .filter_by(task_id=expired_id)
                .filter(TaskDecisionRecord.schema_version == 2)
                .one()
            ).expires_at = datetime(2027, 12, 31, 0, 0, tzinfo=UTC)
            fresh.commit()
    finally:
        client.app.dependency_overrides.pop(require_jwt, None)


def test_v6_moments_emit_schema2_events_on_production_paths():
    """Parent §208 + amendment 9ec1655 pin: the MAINTAINED doors emit - not a
    test helper calling ``append_schema2_event``. A real ``admit_task_successor``
    success mints one ``task.continuation_requested`` row in its own transaction;
    a real ``reconcile_session_resume`` cursor-swap success mints
    ``task.continued`` + ``session.updated`` after the receipt and head move,
    with payloads field-equal to ``project_*`` reloads. A crash replay lands
    each real moment EXACTLY once (the replay-equal early return emits nothing
    again) and the stale/forged-authority lanes persist ZERO event rows."""
    from tests.test_task_continuation_handoff import _seed_recorded_successor

    def _live_lane(db):
        """The committed recorded-successor lane with live session authority."""
        task, decision_id = _seed_recorded_successor(db)
        row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .filter(TaskDecisionRecord.resuming_run_id.is_not(None))
            .one()
        )
        successor = db.get(Run, row.resuming_run_id)
        session = db.get(ConversationSession, db.get(Run, task.run_id).session_id)
        session.owner_run_id = successor.id
        session.owner_fence = successor.fence
        db.commit()
        return task, decision_id, successor, session

    # Admission success alone: the crash order that lost the whole transaction
    # keeps the durable lane event-free, and the replay lands the moment once.
    with TestSessionLocal() as db:
        task, decision_id, successor, _seeded = _live_lane(db)
        admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.rollback()
        assert (
            db.query(Event).filter_by(conversation_id=task.conversation_id).count() == 0
        )
        admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        rows = db.query(Event).filter_by(conversation_id=task.conversation_id).all()
        assert [row.type for row in rows] == ["task.continuation_requested"]
        summary = project_task_summary_v2(db, task_id=task.id)
        assert summary is not None
        assert json.loads(rows[0].payload) == {
            "schema_version": 2,
            "task": summary.model_dump(mode="json"),
        }

    # The reconciler's own transaction: the internal 16A admission plus the
    # cursor swap land their moments; a crash before commit loses them all and
    # the replay converges to EXACTLY one row per real moment, then the
    # replay-equal re-entry emits NOTHING again.
    with TestSessionLocal() as db:
        task, decision_id, successor, seeded = _live_lane(db)
        live_owner = SessionOwner(
            seeded.id, seeded.epoch, seeded.owner_run_id, seeded.owner_fence
        )
        reconcile_session_resume(db, owner=live_owner, decision_id=decision_id)
        db.rollback()
        assert (
            db.query(Event).filter_by(conversation_id=task.conversation_id).count() == 0
        )
        cursor = reconcile_session_resume(db, owner=live_owner, decision_id=decision_id)
        db.commit()
        assert cursor.run_id == successor.id
        rows = db.query(Event).filter_by(conversation_id=task.conversation_id).all()
        assert sorted(row.type for row in rows) == [
            "session.updated",
            "task.continuation_requested",
            "task.continued",
        ]
        by_type = {row.type: row for row in rows}
        summary = project_task_summary_v2(db, task_id=task.id)
        session = db.get(ConversationSession, seeded.id)
        for event_type in ("task.continuation_requested", "task.continued"):
            assert json.loads(by_type[event_type].payload) == {
                "schema_version": 2,
                "task": summary.model_dump(mode="json"),
            }
        assert json.loads(by_type["session.updated"].payload) == {
            "schema_version": 2,
            "session": project_session_summary(db, session).model_dump(mode="json"),
        }
        replay = reconcile_session_resume(db, owner=live_owner, decision_id=decision_id)
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert (
            db.query(Event).filter_by(conversation_id=task.conversation_id).count() == 3
        )

    # Refusal lanes mint nothing: a stale token from the pre-handoff owner and
    # a forged tuple both refuse under authority-before-write - ZERO event
    # rows survive their rollback.
    for owner_shape in ("stale", "forged"):
        with TestSessionLocal() as db:
            task, decision_id, successor, seeded = _live_lane(db)
            origin = db.get(Run, task.run_id)
            if owner_shape == "stale":
                stale = SessionOwner(seeded.id, seeded.epoch, origin.id, 1)
            else:
                stale = SessionOwner(seeded.id, seeded.epoch, uuid.uuid4(), 7)
            with pytest.raises(TaskDecisionError) as refused:
                reconcile_session_resume(db, owner=stale, decision_id=decision_id)
            assert refused.value.code == "scope_mismatch"
            db.commit()
            assert (
                db.query(Event).filter_by(conversation_id=task.conversation_id).count()
                == 0
            )


def test_alpha_seam_run_and_task_views_stay_task_consistent():
    """17A-2 (α seam at events/service.py:587, closed with a pin, not an
    invented lane): the schema-1 ``tasks`` view skips by the RUN's graph
    word while the task-based ``task_summaries`` view keys the TASK's.
    Where both views exist for durable lanes the discriminators AGREE -
    046 pairs every v6 member run with a v6 task - so the run view skips
    exactly what the task view projects; a hand-corrupted lane whose
    words disagree diverges in this seam's key only and is pinned AS-IS:
    each view keeps following its own word, and no third discriminator
    is invented to harmonize it."""
    with TestSessionLocal() as db:
        user, _project, conversation, origin, task = _identity(
            db, task_status="completed", run_status="completed"
        )
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        # Durable v6 lane: the views agree - the run-based skip matches
        # the task-based projection, one task in exactly one view.
        assert snapshot.tasks == []
        assert set(snapshot.task_summaries) == {task.id}

        # Corrupt word one: the RUN reads v5 while its TASK stays v6.
        # The seam follows its own word (the legacy view now carries the
        # run's summary) and the task-based view stays UNMOVED.
        origin.graph_version = 5
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert [row.run_id for row in snapshot.tasks] == [origin.id]
        assert set(snapshot.task_summaries) == {task.id}

        # Corrupt word two: the RUN reads v6 while its TASK moved to v5 -
        # the run-based skip drops the legacy view and the task-based
        # view projects nothing. The corrupt pair surfaces in NEITHER
        # view; both sides kept following their own key, honestly.
        origin.graph_version = 6
        task.graph_version = 5
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert snapshot.tasks == []
        assert set(snapshot.task_summaries) == set()


def test_pending_decision_surfaces_the_open_row_never_a_wrong_id():
    """17A-3 (O5 seam, multiplicity-tolerant ``.all()`` read with the MIN-1
    guard): the pending-decision read never RENDERS a wrong id when the
    ledger's OPEN set is not singular. The ledger's own conditional unique
    (``uq_task_decisions_open_task``) closes the duplicate-OPEN corrupt
    seed at the door today - the second OPEN row cannot land - so this
    pin: the one OPEN row's EXACT request_id crosses the boundary; the
    duplicate OPEN seed refuses with the ledger's IntegrityError and
    ZERO effect on the read; and settled multiplicity renders NULL -
    never a fabricated or arbitrary id."""
    with TestSessionLocal() as db:
        _user, _project, _conversation, origin, task = _identity(
            db, task_status="waiting", run_status="waiting_input"
        )
        future = datetime.now(UTC) + timedelta(hours=1)

        def _open_row():
            return TaskDecisionRecord(
                task_id=task.id,
                run_id=origin.id,
                request_id=uuid.uuid4(),
                kind="execution_continuation",
                plan_revision=1,
                expected_digest="e" * 64,
                state="open",
                schema_version=2,
                expires_at=future,
            )

        open_row = _open_row()
        db.add(open_row)
        db.commit()
        summary = project_task_summary_v2(db, task_id=task.id)
        assert summary is not None
        assert summary.pending_decision_id == open_row.request_id

        with pytest.raises(IntegrityError):
            db.add(_open_row())
            db.flush()
        db.rollback()
        # The corrupt duplicate never lands and the read is unmoved: the
        # same, exact id still surfaces - never a wrong one.
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 1
        )
        assert (
            project_task_summary_v2(db, task_id=task.id).pending_decision_id
            == open_row.request_id
        )

        # Settled multiplicity renders no id at all: with no OPEN row
        # behind it, the read fabricates nothing.
        open_row.state = "confirmed"
        db.commit()
        for _settled in range(2):
            db.add(
                TaskDecisionRecord(
                    task_id=task.id,
                    run_id=origin.id,
                    request_id=uuid.uuid4(),
                    kind="execution_continuation",
                    plan_revision=1,
                    expected_digest="e" * 64,
                    state="confirmed",
                    schema_version=2,
                    expires_at=future,
                )
            )
        db.commit()
        assert project_task_summary_v2(db, task_id=task.id).pending_decision_id is None


def test_pending_decision_binding_is_scoped_and_allowlisted():
    """19D: the authenticated snapshot's decision-binding projection.

    The binding is a READ of the persisted OPEN request row: the request
    fields come from the row's own columns, and the session identity
    fields cross ONLY through the row's validated allowlist inside
    ``request_json`` (``session_id``/``session_epoch``/``allowance_revision``
    — written by the maintained allocation door). The read mints nothing
    and recomputes no authority. Pins: the exact allowlisted values cross
    the boundary while raw ``request_json`` and its private markers never
    do — and neither does the row's owner column; a settled row claims
    NONE binding (fabricating nothing); an allowlist that is absent,
    partial or un-decodable projects NO binding (fail closed, no partial
    render, no marker leak); and the map is scoped to the conversation's
    own v6 task rows — a foreign conversation's open decision renders
    only in its own snapshot, never here."""
    with TestSessionLocal() as db:
        user, _project, conversation, origin, task = _identity(
            db, task_status="waiting", run_status="waiting_input"
        )
        future = datetime.now(UTC) + timedelta(hours=1)
        session_id = uuid.uuid4()
        open_row = TaskDecisionRecord(
            task_id=task.id,
            run_id=origin.id,
            request_id=uuid.uuid4(),
            kind="execution_continuation",
            plan_revision=1,
            expected_digest="e" * 64,
            state="open",
            schema_version=2,
            expires_at=future,
            request_json=json.dumps(
                {
                    "session_id": str(session_id),
                    "session_epoch": 3,
                    "allowance_revision": 7,
                    "usage": REQUEST_MARK,
                },
                sort_keys=True,
            ),
        )
        db.add(open_row)
        db.commit()

        # Foreign-task absence, seeded BEFORE the read: another
        # conversation's open decision must not render here.
        other_user, _other_project, other_conversation, other_origin, other_task = _identity(
            db, task_status="waiting", run_status="waiting_input"
        )
        db.add(
            TaskDecisionRecord(
                task_id=other_task.id,
                run_id=other_origin.id,
                request_id=uuid.uuid4(),
                kind="repair_cycle",
                plan_revision=1,
                expected_digest="f" * 64,
                state="open",
                schema_version=2,
                expires_at=future,
                request_json=json.dumps(
                    {"session_id": str(session_id), "session_epoch": 1, "allowance_revision": 1},
                    sort_keys=True,
                ),
            )
        )
        db.commit()

        snapshot = read_snapshot(db, user.id, str(conversation.id))
        assert set(snapshot.task_decisions) == {task.id}
        binding = snapshot.task_decisions[task.id]
        assert binding.session_id == session_id
        assert binding.epoch == 3
        assert binding.allowance_revision == 7
        assert binding.request.request_id == open_row.request_id
        assert binding.request.task_id == task.id
        assert binding.request.origin_run_id == origin.id
        assert binding.request.expected_digest == "e" * 64
        assert binding.request.state == "open"
        payload = snapshot.model_dump_json()
        # The raw payload never crosses: not the marker, not the private
        # usage body, not the row's owner column.
        assert REQUEST_MARK not in payload
        assert str(user.id) not in payload

        other_snapshot = read_snapshot(db, other_user.id, str(other_conversation.id))
        assert set(other_snapshot.task_decisions) == {other_task.id}
        assert other_snapshot.task_decisions[other_task.id].session_id == session_id

        # Settled rows claim nothing: the read fabricates no binding.
        open_row.state = "confirmed"
        db.commit()
        assert read_snapshot(db, user.id, str(conversation.id)).task_decisions == {}

    # Fail-closed lanes: an OPEN row whose request_json carries no
    # allowlist (the ledger default), a PARTIAL allowlist, and un-decodable
    # bytes carrying the private marker — each projects NO binding, and
    # the marker never reaches the payload either.
    for request_json in (None, json.dumps({"session_epoch": 2}), "{oops" + REQUEST_MARK):
        with TestSessionLocal() as db:
            user, _project, conversation, origin, task = _identity(
                db, task_status="waiting", run_status="waiting_input"
            )
            row = TaskDecisionRecord(
                task_id=task.id,
                run_id=origin.id,
                request_id=uuid.uuid4(),
                kind="execution_continuation",
                plan_revision=1,
                expected_digest="e" * 64,
                state="open",
                schema_version=2,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            if request_json is not None:
                row.request_json = request_json
            db.add(row)
            db.commit()
            snapshot = read_snapshot(db, user.id, str(conversation.id))
            assert snapshot.task_decisions == {}
            assert REQUEST_MARK not in snapshot.model_dump_json()


_NO_CARRIER = object()


# ---------------------------------------------------------------------------
# 18F (Task 18 close): the durable hard-cap carrier (M4) plus the cycle-
# terminal ``task.repair_exhausted`` emitter (17A-1). Two durable facts pin
# here, both carried by records that already exist at head:
#
# * the public allowance line's ``hard_cap`` is the DURABLE carried cap: ONE
#   versioned key inside ``task_allowances.base_json`` (Alembic head stays
#   ``planning046`` - no new column, no new Alembic revision), written by the
#   maintained first-use door and read back dimension by dimension. Grants
#   raise ``effective_limit`` only, and a dimension the carrier does not pin
#   keeps the documented equality stand-in, so pre-carrier rows stay
#   byte-compatible (P8).
# * the moment one repair cycle's pinned ``total_attempts`` no longer admits
#   another attempt mints exactly ONE ``task.repair_exhausted`` schema-2 event
#   through the maintained emission door, keyed by (conversation, run); every
#   refusal path mints none, and the envelope carries only the public task
#   summary the shared projection produces (P9/P10).
# ---------------------------------------------------------------------------

_RECEIPT_WRITE_DIGEST = "8" * 64
_RECEIPT_CHECKPOINT_DIGEST = "7" * 64
_ATTEMPT_RESULT_DIGEST = "3" * 64


def _carrier_lane(db, *, carried=_NO_CARRIER, base=None, grants=()):
    """One v6 task lane whose allowance row carries (or does not) the key.

    ``carried`` is written into the ledger column as asked: the sentinel seeds
    a pre-carrier row, ``{}`` pins nothing, a partial map pins only the
    dimensions it names. The door-written form is pinned separately by the
    first-use leg, so the projection pins below read exactly the bytes this
    lane asks for and nothing else.
    """
    user, project, conversation, origin, task = _identity(db, task_status="planned")
    db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=origin.id,
            revision=1,
            digest="a" * 64,
            plan_json=_plan_json(1, ("s1",)),
        )
    )
    db.flush()
    payload = dict(base if base is not None else BASE_ALLOWANCE)
    if carried is not _NO_CARRIER:
        payload[HARD_CAP_CARRIER_KEY] = carried
    db.add(
        TaskAllowanceRecord(
            task_id=task.id,
            base_json=json.dumps(payload, sort_keys=True),
            count=1,
            revision=1,
        )
    )
    db.flush()
    decision = None
    if grants:
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=origin.id,
            request_id=uuid.uuid4(),
            kind="execution_continuation",
            plan_revision=1,
            expected_digest="e" * 64,
            state="confirmed",
            schema_version=2,
            expires_at=datetime(2026, 12, 20, tzinfo=UTC),
        )
        db.add(decision)
        db.flush()
        for kind, increments in grants:
            db.add(
                TaskGrantRecord(
                    task_id=task.id,
                    origin_run_id=origin.id,
                    decision_id=decision.id,
                    kind=kind,
                    increments_json=json.dumps(increments, sort_keys=True),
                    allowance_revision=1,
                    state="consumed",
                )
            )
        db.flush()
    db.commit()
    return {
        "user": user,
        "project": project,
        "conversation": conversation,
        "run": origin,
        "task": task,
        "decision": decision,
    }


def test_hard_cap_carrier_is_pinned_by_the_first_use_door():
    """P8/D10: the maintained first-use door pins the caps DURABLY beside the
    base - one versioned key inside ``base_json`` - and nothing else in the
    column moves (no new column, no new Alembic revision). D10: the carrier is
    an OPERATOR ceiling, so a first use that pins none says so honestly; the
    pinned base never masquerades as a cap that blocks continuation. With no
    durable cap the public line keeps its equality stand-in per dimension."""
    with TestSessionLocal() as db:
        _user, _project, _conversation, origin, task = _identity(
            db, task_status="planned"
        )
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=origin.id,
                revision=1,
                digest="a" * 64,
                plan_json=_plan_json(1, ("s1",)),
            )
        )
        db.flush()
        row = allowance_row(db, task.id)
        persisted = json.loads(row.base_json)
        assert persisted[HARD_CAP_CARRIER_KEY] == {}
        assert {
            key: amount
            for key, amount in persisted.items()
            if key != HARD_CAP_CARRIER_KEY
        } == BASE_ALLOWANCE
        assert carried_hard_caps(row) == {}
        db.commit()
        lines = {
            line.dimension: line
            for line in project_task_summary_v2(db, task_id=task.id).allowance_lines
        }
        assert set(lines) == set(DIMENSIONS)
        for dimension in DIMENSIONS:
            assert (
                lines[dimension].hard_cap
                == lines[dimension].effective_limit
                == BASE_ALLOWANCE[dimension]
            )


def test_carried_hard_cap_is_the_durable_source_not_a_recomputed_projection():
    """P8: the public line reports the CARRIED value even where the ledger's
    arithmetic disagrees with it - a carry pinned below the base is never
    raised toward the base, and a grant raises ``effective_limit`` only."""
    carried = {**BASE_ALLOWANCE, "model_turns": 96, "output_tokens": 1_000}
    with TestSessionLocal() as db:
        lane = _carrier_lane(
            db,
            carried=carried,
            grants=(("execution_continuation", {"model_turns": 128}),),
        )
        summary = project_task_summary_v2(db, task_id=lane["task"].id)
        lines = {line.dimension: line for line in summary.allowance_lines}
        assert set(lines) == set(DIMENSIONS)
        assert lines["model_turns"].hard_cap == 96
        assert (
            lines["model_turns"].effective_limit == BASE_ALLOWANCE["model_turns"] + 128
        )
        assert lines["output_tokens"].hard_cap == 1_000
        assert lines["output_tokens"].effective_limit == BASE_ALLOWANCE["output_tokens"]
        for dimension in ("steps", "tool_calls", "generation_attempts", "active_ms"):
            assert (
                lines[dimension].hard_cap
                == BASE_ALLOWANCE[dimension]
                == lines[dimension].effective_limit
            )
        row = db.get(TaskAllowanceRecord, lane["task"].id)
        assert json.loads(row.base_json)[HARD_CAP_CARRIER_KEY] == carried
        assert carried_hard_caps(row) == carried


def test_dimension_the_carrier_does_not_pin_keeps_the_documented_stand_in():
    """P8 tolerance: a dimension the carried map does not name has no durable
    cap to report, so it keeps the equality stand-in; the named ones keep
    their carried value."""
    carried = {
        dimension: amount
        for dimension, amount in BASE_ALLOWANCE.items()
        if dimension != "model_turns"
    }
    with TestSessionLocal() as db:
        lane = _carrier_lane(
            db,
            carried=carried,
            grants=(("execution_continuation", {"model_turns": 128}),),
        )
        lines = {
            line.dimension: line
            for line in project_task_summary_v2(
                db, task_id=lane["task"].id
            ).allowance_lines
        }
        assert lines["model_turns"].hard_cap == lines["model_turns"].effective_limit
        assert (
            lines["model_turns"].effective_limit == BASE_ALLOWANCE["model_turns"] + 128
        )
        for dimension, amount in carried.items():
            assert lines[dimension].hard_cap == amount


def test_pre_carrier_row_keeps_its_byte_compatible_equality_read():
    """P8 tolerance: a row written before the carrier existed (no versioned key
    anywhere) still decodes its base and still reports one equality per
    dimension - the documented stand-in, honestly not durable."""
    with TestSessionLocal() as db:
        lane = _carrier_lane(
            db,
            carried=_NO_CARRIER,
            grants=(("execution_continuation", {"model_turns": 128}),),
        )
        row = db.get(TaskAllowanceRecord, lane["task"].id)
        assert HARD_CAP_CARRIER_KEY not in json.loads(row.base_json)
        assert json.loads(row.base_json) == BASE_ALLOWANCE
        lines = {
            line.dimension: line
            for line in project_task_summary_v2(
                db, task_id=lane["task"].id
            ).allowance_lines
        }
        for dimension in DIMENSIONS:
            assert lines[dimension].hard_cap == lines[dimension].effective_limit
        assert (
            lines["model_turns"].effective_limit == BASE_ALLOWANCE["model_turns"] + 128
        )


def test_carrier_key_never_poisons_the_ledger_snapshot():
    """P8: the maintained snapshot still reads the six-dimension base with the
    versioned key present - the charge-before-dispatch evaluation is
    unchanged - and the caps read through their own accessor."""
    from tests.test_task_decisions_v6 import _seed_v6_lane

    carried = {**BASE_ALLOWANCE, "model_turns": 96}
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db, base_allowance={HARD_CAP_CARRIER_KEY: carried})
        run = db.get(Run, task.run_id)
        snapshot = allowance_snapshot(db, task_id=task.id, run=run)
        assert snapshot.base == TaskBaseAllowance()
        assert evaluate_allowance(snapshot, WorkCharge(tool_calls=1)).allowed
        row = db.get(TaskAllowanceRecord, task.id)
        assert carried_hard_caps(row) == carried


@pytest.mark.parametrize(
    "carrier",
    ["not-a-map", {"steps": "many"}, {"steps": -1}, {"not_a_dimension": 4}],
)
def test_corrupt_hard_cap_carrier_fails_closed_without_writing(carrier):
    """The ledger's corrupt-data family is ValueError, so a carried map that is
    not a dimension-to-non-negative-integer map fails closed at both the
    snapshot door and the cap accessor - nothing is written and nothing is
    reported as a cap."""
    with TestSessionLocal() as db:
        lane = _carrier_lane(db, carried=carrier)
        row = db.get(TaskAllowanceRecord, lane["task"].id)
        before = (row.base_json, row.consumed_json, row.revision, row.count)
        with pytest.raises(ValueError, match="hard-cap carrier"):
            allowance_snapshot(db, task_id=lane["task"].id, run=lane["run"])
        with pytest.raises(ValueError, match="hard-cap carrier"):
            carried_hard_caps(row)
        after = (row.base_json, row.consumed_json, row.revision, row.count)
        assert before == after


def _repair_exhaustion_lane(
    db, *, total_attempts, consumed=None, private=True, plan="v6"
):
    """One settled v6 failure lane, seeded only as the durable 046 records.

    The lane is what the repair route reads back: a live claim (run, fence,
    worker, unexpired lease), the plan for the current revision, the pinned
    allowance row, ONE ACTIVE repair cycle carrying the pinned
    ``total_attempts``, and one settled failed step attempt whose published
    report row cross-checks the attempt's settled digests - so the freshness
    rule is current and the only bounded decision left is the cycle's attempt
    bound. ``consumed`` seeds an exhausted task allowance instead, for the
    refusal legs. ``private`` seeds the private session state (accepted
    checkpoint identity, owner fence, a checkpoint receipt, a grant whose
    request envelope carries a marker) whose absence from the public envelope
    the P10 leg pins. ``plan="v5"`` seeds the plan row the bounded-repair
    lanes seed - a shape the public v6 projection cannot read - for the leg
    that pins what the emitter does then.
    """
    from types import SimpleNamespace

    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import (
        CapabilityRef,
        PublishedToolResult,
        ToolFailure,
    )
    from src.openship.runs.models import RunJob
    from src.openship.runs.queue import Claim
    from src.openship.runs.tasks.contracts import TaskContext
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest

    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    user, project, conversation, origin, task = _identity(db, task_status="planned")
    origin.fence = 1
    db.flush()
    if plan == "v6":
        plan_json = _plan_json(1, ("s1",))
    else:
        from src.openship.runs.tasks.contracts import TaskPlan, TaskStep

        plan_json = TaskPlan(
            revision=1,
            intent="Chart the supplied observations and report their averages.",
            steps=(
                TaskStep(
                    id="s1",
                    intent="Chart the observations and report their averages.",
                    capability=python_ref,
                    completion_checks=("The chart and averages both exist.",),
                ),
            ),
            available_capabilities=(python_ref,),
            status="validated",
        ).model_dump_json()
    db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=origin.id,
            revision=1,
            digest="a" * 64,
            plan_json=plan_json,
        )
    )
    db.flush()
    accepted_head = uuid.uuid4()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        accepted_head_id=accepted_head,
        accepted_checkpoint_id=CHECKPOINT_MARK,
        accepted_checkpoint_digest="9" * 64,
        input_frontier=7,
        owner_run_id=origin.id,
        owner_fence=9,
        status="active",
    )
    db.add(session)
    db.flush()
    origin.session_id = session.id
    origin.execution_configuration = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=session.id,
        session_epoch=session.epoch,
        input_frontier=0,
        allowed_capabilities=(python_ref,),
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=origin.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Repair the failed step until its cycle runs out.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=32,
            max_tool_calls=64,
            max_model_turns=128,
            max_generation_attempts=256,
            max_output_tokens=48_000,
        ),
    ).model_dump_json()
    db.flush()
    lease = datetime.now(UTC) + timedelta(minutes=5)
    worker = "exhaustion-worker"
    db.add(
        RunJob(
            run_id=origin.id,
            fence=1,
            owner_id=worker,
            lease_until=lease,
        )
    )
    db.flush()
    db.add(
        TaskAllowanceRecord(
            task_id=task.id,
            base_json=json.dumps(
                {**BASE_ALLOWANCE, HARD_CAP_CARRIER_KEY: dict(BASE_ALLOWANCE)},
                sort_keys=True,
            ),
            consumed_json=json.dumps(consumed or {}, sort_keys=True),
            count=1,
            revision=1,
        )
    )
    db.flush()
    cycle = TaskRepairCycle(
        task_id=task.id,
        ordinal=1,
        total_attempts=total_attempts,
        grant_id=None,
        status="active",
    )
    db.add(cycle)
    db.flush()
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
                display_name="repair-source.json",
                size_bytes=12,
                sha256=_SOURCE_DIGEST,
                relative_storage_key=f"repair/{source_id}.json",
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
                relative_storage_key=f"repair/{diagnostic_id}.json",
                source="generated",
                status="ready",
            ),
        ]
    )
    db.flush()
    finished = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    operation = ToolOperation(
        run_id=origin.id,
        project_id=project.id,
        conversation_id=conversation.id,
        principal_id=user.id,
        logical_call_id="call-settled",
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="a" * 64,
        arguments_json="{}",
        arguments_digest="b" * 64,
        request_digest="c" * 64,
        configuration_revision="d" * 64,
        execution_bundle_digest="e" * 64,
        status="failed",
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
    report = FailedPythonReportV1(
        schema_version=1,
        operation_id=operation.id,
        run_id=origin.id,
        task_id=task.id,
        step_id="s1",
        attempt=1,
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
            plan_revision=1,
            step_id="s1",
            ordinal=1,
            graph_version=6,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            status="failed",
            operation_id=operation.id,
            diagnostic_artifact_id=diagnostic_id,
            diagnostic_digest=_DIAGNOSTIC_DIGEST,
            input_digest=_SOURCE_DIGEST,
            result_digest=_ATTEMPT_RESULT_DIGEST,
            evidence_json=json.dumps(
                [f"artifact:{diagnostic_id}:{_DIAGNOSTIC_DIGEST}"]
            ),
            created_at=finished - timedelta(seconds=30),
            finished_at=finished,
        )
    )
    db.flush()
    if private:
        db.add(
            SessionCheckpointReceipt(
                session_id=session.id,
                checkpoint_id=RECEIPT_MARK,
                write_digest=_RECEIPT_WRITE_DIGEST,
                checkpoint_digest=_RECEIPT_CHECKPOINT_DIGEST,
            )
        )
        db.flush()
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=origin.id,
            request_id=uuid.uuid4(),
            kind="execution_continuation",
            plan_revision=1,
            expected_digest="e" * 64,
            state="confirmed",
            schema_version=2,
            expires_at=datetime(2026, 12, 20, tzinfo=UTC),
            request_json=json.dumps(
                {"schema_version": 2, "marker": REQUEST_MARK, "envelope": ENVELOPE_MARK}
            ),
        )
        db.add(decision)
        db.flush()
        db.add(
            TaskGrantRecord(
                task_id=task.id,
                origin_run_id=origin.id,
                decision_id=decision.id,
                kind="execution_continuation",
                increments_json=json.dumps({"model_turns": 128}, sort_keys=True),
                allowance_revision=1,
                state="consumed",
            )
        )
        db.flush()
    claim = Claim(
        run_id=origin.id,
        fence=1,
        lease_until=lease,
        worker_id=worker,
        user_id=user.id,
    )
    invocation = SimpleNamespace(
        claim=claim,
        session_factory=TestSessionLocal,
        task_context=SimpleNamespace(task_id=task.id),
    )
    published = PublishedToolResult(
        operation_id=operation.id,
        status="failed",
        result=report.model_dump(mode="json"),
        error=ToolFailure(
            code="python_exception",
            message="the step's python run raised",
        ),
    )
    db.commit()
    return {
        "task": task,
        "conversation": conversation,
        "session": session,
        "claim": claim,
        "invocation": invocation,
        "published": published,
        "worker_id": worker,
        "accepted_head_id": str(accepted_head),
        "receipt_write_digest": _RECEIPT_WRITE_DIGEST,
        "receipt_checkpoint_digest": _RECEIPT_CHECKPOINT_DIGEST,
    }


def test_exhausted_repair_cycle_emits_exactly_one_public_event():
    """P9: the graph's OWN exhaustion determination - a settled failure whose
    ACTIVE cycle already carries its pinned ``total_attempts`` - stops the
    lane AND mints one public moment, through the maintained emission door."""
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=1)
        route = _settled_failure_repair(seeded["invocation"], seeded["published"])
        assert route is not None
        assert route["stopped"] == "allowance_exhausted"
        assert route["next_action"] == "stop"
        events = (
            db.query(Event)
            .filter_by(conversation_id=seeded["conversation"].id)
            .filter(Event.type == "task.repair_exhausted")
            .all()
        )
        assert len(events) == 1


def test_crash_replay_of_the_exhaustion_route_lands_one_event():
    """P9 exactly-once: replaying the route for the same settled failure (the
    worker crashed and the graph re-ran it) converges on exactly one row for
    that (conversation, run) - never a second public moment."""
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=1)
        for _replay in range(3):
            route = _settled_failure_repair(seeded["invocation"], seeded["published"])
            assert route is not None
            assert route["stopped"] == "allowance_exhausted"
        events = (
            db.query(Event)
            .filter_by(
                conversation_id=seeded["conversation"].id,
                run_id=seeded["claim"].run_id,
            )
            .filter(Event.type == "task.repair_exhausted")
            .all()
        )
        assert len(events) == 1


@pytest.mark.parametrize("total_attempts", [2, 3])
def test_repair_still_admissible_mints_no_exhaustion_event(total_attempts):
    """P9 zero: a settled failure inside a cycle that can still run another
    attempt routes to that repair and mints nothing - the exhaustion moment
    belongs to the cycle bound, not to every settled failure."""
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=total_attempts)
        route = _settled_failure_repair(seeded["invocation"], seeded["published"])
        assert route is not None
        assert route["next_action"] == "repair"
        assert (
            db.query(Event)
            .filter_by(
                conversation_id=seeded["conversation"].id,
                type="task.repair_exhausted",
            )
            .count()
            == 0
        )


def test_allowance_refusal_routes_mint_no_exhaustion_event():
    """P9 zero on the refusal paths that report the SAME stop word as the
    cycle bound: the read-only admission ask and the ``select_repair``
    disposition refusal mint nothing at all, and the ledger stays untouched
    (reading an allowance charges nothing)."""
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(
            db,
            total_attempts=2,
            consumed={"tool_calls": BASE_ALLOWANCE["tool_calls"]},
        )
        admission = assess_work_admission(
            db,
            claim=seeded["claim"],
            task_id=seeded["task"].id,
            charge=WorkCharge(model_turns=1, tool_calls=1),
        )
        # The read reached the ledger's first-use door, so the lane ends the
        # transaction it opened before any further session reads it - the same
        # lane discipline the v6 allowance tests keep after a ledger read.
        db.commit()
        assert not admission.allowed
        assert admission.blocker == "task"
        assert admission.dimension == "tool_calls"
        route = _settled_failure_repair(seeded["invocation"], seeded["published"])
        assert route is not None
        assert route["stopped"] == "allowance_exhausted"
        assert (
            db.query(Event)
            .filter_by(
                conversation_id=seeded["conversation"].id,
                type="task.repair_exhausted",
            )
            .count()
            == 0
        )
        row = db.get(TaskAllowanceRecord, seeded["task"].id)
        assert json.loads(row.consumed_json) == {
            "tool_calls": BASE_ALLOWANCE["tool_calls"]
        }
        assert row.revision == 1


def test_lane_without_a_projectable_summary_mints_no_payload():
    """The emitter's boundary, pinned honestly: durable rows the public v6
    projection cannot read (the bounded-repair lanes' v5-shaped plan row)
    mint NO event - the stop still owns its words, but no payload is invented
    and the graph never crashes over this read."""
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=1, plan="v5")
        route = _settled_failure_repair(seeded["invocation"], seeded["published"])
        assert route is not None
        assert route["stopped"] == "allowance_exhausted"
        assert (
            db.query(Event)
            .filter_by(
                conversation_id=seeded["conversation"].id,
                type="task.repair_exhausted",
            )
            .count()
            == 0
        )


def test_exhaustion_envelope_carries_only_the_public_projection():
    """P10: the emitted envelope is exactly the shared public task summary -
    emit-time and reload agree - and none of the private session state seeded
    beside it (accepted checkpoint identity, owner fence, checkpoint receipts,
    grant request envelopes) crosses into it.
    """
    from src.openship.runs.task_graph import _settled_failure_repair

    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=1)
        _settled_failure_repair(seeded["invocation"], seeded["published"])
        row = (
            db.query(Event)
            .filter_by(
                conversation_id=seeded["conversation"].id,
                type="task.repair_exhausted",
            )
            .one()
        )
        summary = project_task_summary_v2(db, task_id=seeded["task"].id)
        assert json.loads(row.payload) == {
            "schema_version": 2,
            "task": json.loads(summary.model_dump_json()),
        }
        payload = row.payload
        for marker in (
            ENVELOPE_MARK,
            REQUEST_MARK,
            CHECKPOINT_MARK,
            RECEIPT_MARK,
            POISON_MARK,
            seeded["accepted_head_id"],
            seeded["receipt_write_digest"],
            seeded["receipt_checkpoint_digest"],
            seeded["worker_id"],
        ):
            assert marker not in payload
        for field in (
            "accepted_head_id",
            "accepted_checkpoint_id",
            "accepted_checkpoint_digest",
            "owner_fence",
            "owner_run_id",
            "checkpoint_receipt",
            "increments",
            "request_json",
            "continuation",
            "secret",
            "credential",
        ):
            assert f'"{field}' not in payload
