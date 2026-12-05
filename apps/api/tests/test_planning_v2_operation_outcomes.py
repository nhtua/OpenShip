"""Credential-free pins for the v6 Python operation outcome lane (Task 19C).

The exit word and its completion certainty ride the ONE shared
``PythonReportSummaryV2`` projection: the reload re-reads it from the durable
validated publication envelopes (the ``PythonResult`` success bytes or the
``FailedPythonReportV1`` failure envelope), never from run or task status. The
``python.operation_outcome`` event is minted only inside a real terminal
publication transaction on a v6 Planning run (the single door gates on the
durable ``Run.graph_version``, never on the production planning flag) -
legacy graph runs publish the same durable state with zero schema-2 outcomes -
and terminal replay, refused/stale publication and a rolled-back publication
mint none, while the committed publication lands its event, operation
transition and outbox notice atomically together. The model is strict:
coercions are rejected before the certainty/exit validator can be satisfied.
A corrupt envelope fails closed: it never becomes an ``exit 0``, a verified
result, or a public payload carrying owner, fence, receipt, checkpoint or raw
diagnostic state.

The lane is the maintained v6 Python gateway lane (mock-transport sandbox,
static pre-generated responses; no model transport is contacted), plus the
maintained legacy sandbox lane for the zero-schema2 boundary.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.contracts import AuthorizationContext
from src.openship.capabilities.definitions import get_tool_definition_by_id
from src.openship.config import settings
from src.openship.events.schemas import PythonOperationOutcomeEvent
from src.openship.execution.admission import acquire_execution_slot, admit_operation
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolAttempt, ToolOperation
from src.openship.execution.projections import (
    append_python_operation_outcome,
    project_python_report,
)
from src.openship.execution.publication import publish_tool_result
from src.openship.execution.python_publication import (
    decode_failed_python_result,
    publish_python_report,
)
from src.openship.execution.reads import read_operation_page
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Event, Outbox, Run
from src.openship.runs.queue import Claim
from src.openship.runs.tasks.models import TaskStepAttempt
from src.openship.sandboxes.python_tool import (
    PythonObservation,
    PythonResult,
    capture_python_source,
)
from src.openship.sandboxes.reports import PythonProcessObservationV1
from src.openship.sandboxes.source_versions import (
    SourceVersion,
    SourceVersionRef,
    capture_source_version,
)
from tests.sandboxes.test_python_tool import PythonLane
from tests.sandboxes.test_tool import Provider, enable_sandbox
from tests.test_python_source_versions import (
    _v6_python_lane,
    _v6_route_arguments,
    _v6_task_step_context,
)

# Synthetic private-state markers: they ride the DURABLE ledger (diagnostic
# stderr, accepted checkpoint identity, checkpoint receipt) precisely to pin
# that none of them crosses into the public outcome envelope.
DIAGNOSTIC_MARKER = "PRIVATE-DIAGNOSTIC-MARKER-DO-NOT-PUBLISH"  # rayloc:ignore
CHECKPOINT_MARKER = "private-accepted-checkpoint"  # rayloc:ignore
RECEIPT_MARKER = "private-checkpoint-receipt"  # rayloc:ignore

_FAILURE_SOURCE = b"values['temperature']\n"
_SUCCESS_SOURCE = b"print('analysis complete')\n"
_ROLLBACK_SOURCE = b"raise SystemExit(7)\n"
_ROLLBACK_STDERR = "Traceback (most recent call last):\nKeyError: 'rollback-probe'\n"
_DEFAULT_FAILURE_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "main.py", line 7, in <module>\n'
    "KeyError: 'temperature'\n"
)

_OUTCOME_KEYS = {
    "schema_version",
    "report_id",
    "operation_id",
    "status",
    "error_code",
    "source_links",
    "report_links",
    "verified",
    "completion_observed",
    "exit_code",
}


def _failure_stream(stderr: str = _DEFAULT_FAILURE_STDERR, exit_code: int = 1) -> bytes:
    return (
        json.dumps({"type": "stderr", "text": stderr})
        + "\n"
        + json.dumps({"type": "execution_complete", "exit_code": exit_code})
        + "\n"
    ).encode()


def _success_stream() -> bytes:
    return b'{"type":"execution_complete","exit_code":0}\n'


def _outcome_events(db, conversation_id) -> list[Event]:
    return list(
        db.query(Event)
        .filter(
            Event.conversation_id == conversation_id,
            Event.type == "python.operation_outcome",
        )
        .all()
    )


def _operation_reads(db, run_id) -> dict:
    return {item.id: item for item in read_operation_page(db, run_id, limit=50).items}


def _seed_durable_python_operation(lane, *, logical_call: str, status: str, result_json: str | None, error_code: str | None):
    """Hand-seeded durable python rows - no publication door has run for them."""
    operation = ToolOperation(
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        principal_id=lane.user.id,
        logical_call_id=logical_call,
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="a" * 64,
        arguments_json=json.dumps(
            {"source": "print(1)\n", "input_ids": {}, "parameters": {}, "output_media": {}}
        ),
        arguments_digest="b" * 64,
        request_digest="c" * 64,
        configuration_revision="d" * 64,
        execution_bundle_digest="e" * 64,
        status=status,
        error_code=error_code,
        result_json=result_json,
        output_artifact_ids="[]",
    )
    lane.db.add(operation)
    lane.db.commit()
    return operation


async def _drive_v6_lane(
    monkeypatch,
    tmp_path,
    failure_stderr: str = _DEFAULT_FAILURE_STDERR,
    pre_publish=None,
):
    """One v6 lane whose first call fails (exit 1) and second call succeeds.

    ``pre_publish`` runs on the seeded lane BEFORE either terminal publication
    commits, so private-state fixtures are already durable at emission time.
    """
    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        if pre_publish is not None:
            pre_publish(lane)
        provider.command_response = lambda _body: httpx.Response(
            200, content=_failure_stream(failure_stderr)
        )
        failure_arguments = _v6_route_arguments(input_ref, _FAILURE_SOURCE)
        published_failure = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=failure_arguments,
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        provider.command_response = lambda _body: httpx.Response(200, content=_success_stream())
        published_success = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _SUCCESS_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        return (
            lane,
            provider,
            task,
            python_ref,
            input_ref,
            published_failure,
            failure_arguments,
            published_success,
        )
    except BaseException:
        lane.db.close()
        raise


@pytest.mark.asyncio
async def test_failed_and_successful_reports_retain_observed_exit_on_reload(monkeypatch, tmp_path):
    """Reload parity for the exit word, proved from the observed typed envelopes.

    Run status alone never proves an exit: each summary word equals the decoded
    durable envelope. The same durable state also keeps the honest unknown (a
    succeeded lane with no validated result envelope) and the fail-closed
    corrupt-envelope read.
    """
    lane, _provider, task, _python_ref, _input_ref, failure, _arguments, success = await _drive_v6_lane(
        monkeypatch, tmp_path
    )
    try:
        assert failure.status == "failed", failure.error
        assert failure.result["exit_code"] == 1
        assert success.status == "succeeded", success.error
        assert success.result["exit_code"] == 0

        lane.db.expire_all()
        reads = _operation_reads(lane.db, lane.run.id)

        failure_read = reads[failure.operation_id].python_report
        assert failure_read is not None
        assert failure_read.schema_version == 2
        assert failure_read.status == "failed"
        durable_failure = lane.db.get(ToolOperation, failure.operation_id)
        ledger = decode_failed_python_result(durable_failure.result_json)
        assert failure_read.exit_code == ledger["exit_code"] == failure.result["exit_code"]
        assert failure_read.completion_observed is (ledger["exit_code"] is not None)
        assert failure_read.verified is False

        success_read = reads[success.operation_id].python_report
        assert success_read is not None
        assert success_read.schema_version == 2
        assert success_read.status == "succeeded"
        assert success_read.exit_code == success.result["exit_code"]
        assert success_read.completion_observed is (success.result["exit_code"] is not None)
        assert success_read.verified is False, "run success alone never verifies"

        # Honest unknown: a succeeded durable lane without a validated result
        # envelope keeps completion UNKNOWN - the exit word is never invented.
        unknown = _seed_durable_python_operation(
            lane, logical_call="call-unknown", status="succeeded", result_json=None, error_code=None
        )
        unknown_read = project_python_report(lane.db, unknown)
        assert unknown_read is not None
        assert unknown_read.completion_observed is False
        assert unknown_read.exit_code is None

        # Corrupt SUCCESS evidence: result bytes present but contract-invalid
        # on a succeeded operation contradict the ledger, so the lane projects
        # honest unknown AND verified=False - never a verified public report.
        corrupt_success = _seed_durable_python_operation(
            lane,
            logical_call="call-corrupt-success",
            status="succeeded",
            result_json="{not-json",
            error_code=None,
        )
        corrupt_read = project_python_report(lane.db, corrupt_success)
        assert corrupt_read is not None
        assert corrupt_read.status == "succeeded"
        assert corrupt_read.completion_observed is False
        assert corrupt_read.exit_code is None
        assert corrupt_read.verified is False, "corrupt bytes never verify, even beside a ledger claim"

        # Valid typed success bytes plus the durable verification record
        # verify TOGETHER: the exit word is evidence and the verified word
        # agrees.
        valid_bytes = PythonResult(
            source=ArtifactRef(
                id=uuid.uuid4(),
                sha256="1" * 64,
                size_bytes=12,
                media_type="application/json",
            ),
            outputs={},
            exit_code=0,
            stdout="ok\n",
            stderr="",
        ).model_dump_json()
        verified_lane = _seed_durable_python_operation(
            lane,
            logical_call="call-verified-success",
            status="succeeded",
            result_json=valid_bytes,
            error_code=None,
        )
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analysis",
                ordinal=9,
                graph_version=6,
                status="succeeded",
                operation_id=verified_lane.id,
            )
        )
        lane.db.flush()
        task.verified_steps_json = json.dumps(["analysis"])
        lane.db.commit()
        verified_read = project_python_report(lane.db, verified_lane)
        assert verified_read is not None
        assert verified_read.completion_observed is True
        assert verified_read.exit_code == 0
        assert verified_read.verified is True, "valid bytes plus the ledger record verify"

        # EMPTY-STRING result bytes are PRESENT, contract-invalid JSON: the
        # ``PythonResult`` decode rejects them exactly like the malformed bytes
        # above, and presence is tested with ``is not None`` (never truthiness),
        # so they take the same corrupt fail-closed path - the ledger's claim
        # about this very operation is contradicted and demoted, not kept.
        empty_success = _seed_durable_python_operation(
            lane,
            logical_call="call-empty-success",
            status="succeeded",
            result_json="",
            error_code=None,
        )
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analysis",
                ordinal=10,
                graph_version=6,
                status="succeeded",
                operation_id=empty_success.id,
            )
        )
        lane.db.flush()
        task.verified_steps_json = json.dumps(["analysis"])
        lane.db.commit()
        empty_read = project_python_report(lane.db, empty_success)
        assert empty_read is not None
        assert empty_read.status == "succeeded"
        assert empty_read.completion_observed is False
        assert empty_read.exit_code is None
        assert empty_read.verified is False, "empty present bytes contradict the ledger claim"

        # Fail closed on a corrupt envelope: the contract contradiction (an
        # exception outcome claiming exit 0) projects NO lane and NO result.
        contradicting = _seed_durable_python_operation(
            lane,
            logical_call="call-contradicting",
            status="failed",
            result_json=json.dumps(
                {
                    "schema_version": 1,
                    "operation_id": str(uuid.uuid4()),
                    "run_id": str(lane.run.id),
                    "outcome": "python_exception",
                    "error_code": "python_exception",
                    "completion_observed": True,
                    "exit_code": 0,
                    "source_artifact_id": str(uuid.uuid4()),
                    "source_digest": "1" * 64,
                }
            ),
            error_code="python_exception",
        )
        assert project_python_report(lane.db, contradicting) is None
        garbage = _seed_durable_python_operation(
            lane,
            logical_call="call-garbage",
            status="failed",
            result_json="{not-json",
            error_code="python_exception",
        )
        assert project_python_report(lane.db, garbage) is None

        page = _operation_reads(lane.db, lane.run.id)
        assert page[unknown.id].python_report.model_dump(mode="json") == unknown_read.model_dump(
            mode="json"
        )
        assert page[contradicting.id].python_report is None
        assert page[contradicting.id].result is None, "corrupt bytes are never a result"
        assert page[garbage.id].python_report is None
        assert page[garbage.id].result is None
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_operation_event_matches_shared_projection(monkeypatch, tmp_path):
    """An emitted schema-2 outcome event and the reload read agree field-for-field."""
    lane, _provider, _task, _python_ref, _input_ref, failure, _arguments, success = await _drive_v6_lane(
        monkeypatch, tmp_path
    )
    try:
        events = _outcome_events(lane.db, lane.conversation.id)
        assert len(events) == 2
        emitted = [(json.loads(event.payload), event) for event in events]
        for payload, event in emitted:
            assert payload["schema_version"] == 2
            assert set(payload) == set(PythonOperationOutcomeEvent.model_fields)
            assert set(payload["operation"]) == _OUTCOME_KEYS

        lane.db.expire_all()
        page = _operation_reads(lane.db, lane.run.id)
        for operation, read_model in (
            (lane.db.get(ToolOperation, failure.operation_id), page[failure.operation_id]),
            (lane.db.get(ToolOperation, success.operation_id), page[success.operation_id]),
        ):
            projected = project_python_report(lane.db, operation)
            assert projected is not None
            on_the_page = read_model.python_report
            assert on_the_page is not None
            matching = [
                payload for payload, _event in emitted if payload["operation"]["operation_id"] == str(operation.id)
            ]
            assert len(matching) == 1, "one outcome event per operation"
            assert matching[0]["operation"] == projected.model_dump(mode="json")
            assert matching[0]["operation"] == on_the_page.model_dump(mode="json")
            assert on_the_page.exit_code == (1 if read_model.status == "failed" else 0)
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_two_operations_in_one_run_emit_two_outcomes(monkeypatch, tmp_path):
    """Operation identity, not run identity: one run, two operations, two events."""
    lane, _provider, _task, _python_ref, _input_ref, failure, _arguments, success = await _drive_v6_lane(
        monkeypatch, tmp_path
    )
    try:
        events = _outcome_events(lane.db, lane.conversation.id)
        assert len(events) == 2
        assert {event.id for event in events} == {events[0].id, events[1].id}
        first_operation_id, second_operation_id = failure.operation_id, success.operation_id
        operation_event_ids = {
            json.loads(event.payload)["operation"]["operation_id"] for event in events
        }
        assert operation_event_ids == {str(first_operation_id), str(second_operation_id)}
        for event in events:
            assert event.run_id == lane.run.id, "both outcomes belong to ONE run"
        lane.db.expire_all()
        assert (
            lane.db.get(Run, lane.run.id).graph_version == 6
        ), "the v6 Planning run row carries the graph version the single door gates on"
        assert lane.db.get(ToolOperation, failure.operation_id).status == "failed"
        assert lane.db.get(ToolOperation, success.operation_id).status == "succeeded"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_replay_and_rollback_do_not_duplicate_outcomes(monkeypatch, tmp_path):
    """Replay, refused/stale publication and rolled-back publication mint none.

    The manual leg drives the maintained failure publication door over a
    running operation: refusal raises before any write, rollback unwinds the
    whole transaction (zero new outcome events, operation still running), and
    only the committed transaction lands event + operation + outbox together.
    The success leg drives the MAINTAINED success publication transaction
    (``publish_tool_result`` routing to ``publish_python_result``) over a
    RUNNING operation and rolls THAT transaction back whole - operation
    transition, completion delivery, outcome event and notices unwound whole,
    and the READY source artifact count unchanged (this lane declares no
    outputs, so no staging→ready transition exists here); the direct
    emission-door append on an already-published operation is kept and
    labelled helper-level only.
    """
    lane, provider, task, python_ref, input_ref, failure, failure_arguments, success = await _drive_v6_lane(
        monkeypatch, tmp_path
    )
    try:
        initial = len(_outcome_events(lane.db, lane.conversation.id))
        assert initial == 2, "both gateway publications minted their outcomes"

        gateway = ToolGateway(lane.session_factory)
        replay = await gateway.execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=failure_arguments,
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.error.code == failure.error.code
        assert replay.error.message == failure.error.message
        assert len(provider.commands) == 2, "the replay dispatches nothing new (two real dispatches total)"
        replay_event_count = len(_outcome_events(lane.db, lane.conversation.id))
        assert replay_event_count == initial

        # Success-path replay: a second publish_python_result-style leg for the
        # succeeded call returns the published result and mints zero new
        # outcome events (and dispatches nothing).
        replay_success = await gateway.execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _SUCCESS_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay_success.status == "succeeded", replay_success.error
        assert replay_success.result["exit_code"] == 0
        assert len(provider.commands) == 2, "the replay dispatches nothing new (two real dispatches total)"
        assert len(_outcome_events(lane.db, lane.conversation.id)) == initial, "success replay mints zero new outcomes"

        # Helper-level rollback, described as what it is: the emission door
        # called DIRECTLY on an already-succeeded, previously published
        # operation unwinds only its own extra append. This is helper-level
        # evidence ONLY - it is not success-publication atomicity, which the
        # maintained-transaction leg below proves.
        succeeded_op = lane.db.get(ToolOperation, success.operation_id)
        with lane.session_factory() as rolled_success_db:
            append_python_operation_outcome(rolled_success_db, operation=succeeded_op)
            rolled_success_db.flush()
            assert len(_outcome_events(rolled_success_db, lane.conversation.id)) == initial + 1
            rolled_success_db.rollback()
        lane.db.expire_all()
        assert (
            len(_outcome_events(lane.db, lane.conversation.id)) - initial == 0
        ), "helper-level rollback mints zero durable outcomes"

        # Success-path rollback through the MAINTAINED success publication
        # transaction: publish_tool_result routes a RUNNING python_execute
        # operation to publish_python_result, which stages the operation
        # transition, the schema-1 completion delivery, the
        # python.operation_outcome event and its notices in ONE transaction
        # before the caller commits. Rolling that transaction back must leave
        # the operation running and every durable count net-zero; the READY
        # source artifact COUNT stays unchanged because this lane declares no
        # outputs - no staging→ready transition exists here.
        success_op_id, success_attempt_id, source_artifact = _manual_running_success_leg(
            lane, task, python_ref, input_ref, "model:1:call:4", _SUCCESS_SOURCE
        )
        lane.db.expire_all()
        base_completed = lane.db.query(Event).filter(
            Event.conversation_id == lane.conversation.id, Event.type == "tool.completed"
        ).count()
        base_outbox = lane.db.query(Outbox).filter(
            Outbox.conversation_id == lane.conversation.id
        ).count()
        base_outcome_notices = lane.db.query(Outbox).filter(
            Outbox.conversation_id == lane.conversation.id,
            Outbox.type == "python.operation_outcome",
        ).count()
        base_ready = lane.db.query(Artifact).filter(
            Artifact.conversation_id == lane.conversation.id, Artifact.status == "ready"
        ).count()
        observation_success = PythonObservation(
            source=source_artifact,
            outputs={},
            exit_code=0,
            stdout="analysis complete\n",
            stderr="",
        )
        with lane.session_factory() as rolled_pub_db:
            staged = publish_tool_result(
                rolled_pub_db,
                lane.claim,
                success_attempt_id,
                observation_success,
                (),
                definition=get_tool_definition_by_id("python_execute"),
            )
            assert staged.status == "succeeded", staged
            assert staged.operation_id == success_op_id
            # In-flight, the whole publication is staged inside the transaction.
            assert rolled_pub_db.get(ToolOperation, success_op_id).status == "succeeded"
            assert len(_outcome_events(rolled_pub_db, lane.conversation.id)) == initial + 1
            assert (
                rolled_pub_db.query(Event)
                .filter(
                    Event.conversation_id == lane.conversation.id,
                    Event.type == "tool.completed",
                )
                .count()
                == base_completed + 1
            )
            assert (
                rolled_pub_db.query(Outbox)
                .filter(Outbox.conversation_id == lane.conversation.id)
                .count()
                == base_outbox + 2
            ), "the schema-1 completion notice and the schema-2 outcome notice are staged"
            assert (
                rolled_pub_db.query(Outbox)
                .filter(
                    Outbox.conversation_id == lane.conversation.id,
                    Outbox.type == "python.operation_outcome",
                )
                .count()
                == base_outcome_notices + 1
            )
            assert rolled_pub_db.get(Artifact, source_artifact.id).status == "ready"
            assert (
                rolled_pub_db.query(Artifact)
                .filter(
                    Artifact.conversation_id == lane.conversation.id,
                    Artifact.status == "ready",
                )
                .count()
                == base_ready
            )
            rolled_pub_db.rollback()
        lane.db.expire_all()
        assert lane.db.get(ToolOperation, success_op_id).status == "running", (
            "the rolled-back success publication leaves the operation running"
        )
        assert len(_outcome_events(lane.db, lane.conversation.id)) == initial, (
            "and zero net-new outcome events"
        )
        assert (
            lane.db.query(Event)
            .filter(
                Event.conversation_id == lane.conversation.id,
                Event.type == "tool.completed",
            )
            .count()
            == base_completed
        ), "and zero net-new completion deliveries"
        assert (
            lane.db.query(Outbox)
            .filter(Outbox.conversation_id == lane.conversation.id)
            .count()
            == base_outbox
        ), "and zero net-new outbox notices"
        assert (
            lane.db.query(Outbox)
            .filter(
                Outbox.conversation_id == lane.conversation.id,
                Outbox.type == "python.operation_outcome",
            )
            .count()
            == base_outcome_notices
        ), "and zero net-new outcome notices"
        assert (
            lane.db.query(Artifact)
            .filter(
                Artifact.conversation_id == lane.conversation.id,
                Artifact.status == "ready",
            )
            .count()
            == base_ready
        ), "and zero net-new artifact readiness"

        # Refusal: a stale claim identity cannot publish even a running leg.
        operation_id, observation, source_ref = _manual_running_leg(
            lane, task, python_ref, input_ref, "model:1:call:3", _ROLLBACK_SOURCE
        )
        stale = Claim(
            run_id=lane.run.id,
            fence=lane.claim.fence + 1,
            lease_until=lane.claim.lease_until,
            worker_id="stale-worker",
            user_id=lane.user.id,
        )
        with lane.session_factory() as refused_db, pytest.raises(HTTPException):
            publish_python_report(
                    refused_db,
                    claim=stale,
                    operation_id=operation_id,
                    observation=observation,
                    source=source_ref,
                )
        lane.db.expire_all()
        assert len(_outcome_events(lane.db, lane.conversation.id)) == initial

        # Rollback: the publication transaction mints its outcome event
        # in-flight but unwinds fully - zero durable new events.
        with lane.session_factory() as rolled_db:
            published_probe = publish_python_report(
                rolled_db,
                claim=lane.claim,
                operation_id=operation_id,
                observation=observation,
                source=source_ref,
            )
            assert published_probe.status == "failed"
            assert len(_outcome_events(rolled_db, lane.conversation.id)) == initial + 1
            rolled_db.rollback()
        lane.db.expire_all()
        rolled_back_event_count = len(_outcome_events(lane.db, lane.conversation.id))
        assert rolled_back_event_count - initial == 0, "rollback mints zero durable outcomes"
        assert lane.db.get(ToolOperation, operation_id).status == "running"

        # Commit: the same door lands event + operation transition + outbox
        # notice atomically - and only then is the outcome durable.
        with lane.session_factory() as committed_db:
            publish_python_report(
                committed_db,
                claim=lane.claim,
                operation_id=operation_id,
                observation=observation,
                source=source_ref,
            )
            committed_db.commit()
        lane.db.expire_all()
        assert len(_outcome_events(lane.db, lane.conversation.id)) == initial + 1
        assert lane.db.get(ToolOperation, operation_id).status == "failed"
        (durable_outcome,) = [
            event
            for event in _outcome_events(lane.db, lane.conversation.id)
            if event.run_id == lane.run.id
            and json.loads(event.payload)["operation"]["operation_id"] == str(operation_id)
        ]
        assert (
            lane.db.query(Outbox)
            .filter(
                Outbox.event_id == durable_outcome.id,
                Outbox.destination == "event",
                Outbox.type == "python.operation_outcome",
            )
            .count()
            == 1
        )
        assert (
            lane.db.query(Event)
            .filter(
                Event.conversation_id == lane.conversation.id,
                Event.type == "tool.failed",
            )
            .count()
            == 2
        )
    finally:
        lane.db.close()


def _manual_running_leg(lane, task, python_ref, input_ref, logical_call: str, source: bytes):
    """Admit one running operation (attempt row + captured source) and hand
    back the client observation the maintained failure door consumes."""
    task.call_bindings_json = json.dumps(
        [
            *json.loads(task.call_bindings_json),
            {
                "schema_version": 1,
                "plan_revision": 1,
                "step_id": "analysis",
                "attempt": 3,
                "logical_call_id": logical_call,
            },
        ]
    )
    lane.db.commit()
    operation = admit_operation(
        lane.db,
        lane.claim,
        AuthorizationContext(
            principal_id=lane.user.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            action="execute_tool",
            target_id=str(lane.run.id),
        ),
        logical_call,
        python_ref,
        _v6_route_arguments(input_ref, source),
        (),
        _v6_task_step_context(task),
    )
    operation.status = "running"
    lane.db.add(
        ToolAttempt(
            operation_id=operation.id,
            ordinal=1,
            fence=lane.claim.fence,
            dispatch_started_at=datetime.now(UTC),
            request_digest=operation.arguments_digest,
            outcome="started",
        )
    )
    lane.db.commit()
    latest = (
        lane.db.query(SourceVersion)
        .filter_by(task_id=task.id, step_id="analysis")
        .order_by(SourceVersion.version.desc())
        .first()
    )
    source_ref = capture_source_version(
        lane.context(),
        lane.claim,
        operation_id=operation.id,
        task_id=task.id,
        step_id="analysis",
        source=source,
        parent_source_id=latest.id if latest is not None else None,
        reason_digest=hashlib.sha256(b"outcome-lane-probe").hexdigest(),
    )
    observation = PythonProcessObservationV1(
        completion_observed=True,
        dispatch_possible=True,
        exit_code=7,
        stderr=_ROLLBACK_STDERR,
    )
    return operation.id, observation, source_ref


def _manual_running_success_leg(lane, task, python_ref, input_ref, logical_call: str, source: bytes):
    """Admit one RUNNING operation with the inputs the maintained SUCCESS door
    consumes: a live execution slot, a started attempt and the captured READY
    source artifact (``capture_python_source``).
    """
    task.call_bindings_json = json.dumps(
        [
            *json.loads(task.call_bindings_json),
            {
                "schema_version": 1,
                "plan_revision": 1,
                "step_id": "analysis",
                "attempt": 4,
                "logical_call_id": logical_call,
            },
        ]
    )
    lane.db.commit()
    operation = admit_operation(
        lane.db,
        lane.claim,
        AuthorizationContext(
            principal_id=lane.user.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            action="execute_tool",
            target_id=str(lane.run.id),
        ),
        logical_call,
        python_ref,
        _v6_route_arguments(input_ref, source),
        (),
        _v6_task_step_context(task),
    )
    slot = acquire_execution_slot(lane.db, lane.claim, operation.id)
    if slot is None:
        raise AssertionError("no execution slot is available for this operation")
    operation.status = "running"
    attempt = ToolAttempt(
        operation_id=operation.id,
        ordinal=1,
        fence=lane.claim.fence,
        dispatch_started_at=datetime.now(UTC),
        request_digest=operation.arguments_digest,
        outcome="started",
    )
    lane.db.add(attempt)
    lane.db.commit()
    source_artifact = capture_python_source(lane.context(), lane.claim, operation.id, source)
    return operation.id, attempt.id, source_artifact


@pytest.mark.asyncio
async def test_outcome_payload_excludes_private_state(monkeypatch, tmp_path):
    """No owner, fence, receipt, checkpoint or diagnostic bytes cross into the event.

    The checkpoint/receipt fixtures are seeded on the durable ledger BEFORE
    either terminal publication transaction runs (the diagnostic marker already
    rides the stream the first publication consumes), so the payloads pinned
    below are runtime products produced with the private state already present
    at emission time.
    """
    from src.openship.runs.sessions.models import (
        ConversationSession,
        SessionCheckpointReceipt,
    )

    seeded_sessions: list[uuid.UUID] = []

    def _seed_private_state(lane) -> None:
        session = ConversationSession(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            epoch=2,
            graph_version=6,
            state_version=1,
            accepted_head_id=uuid.uuid4(),
            accepted_checkpoint_id=CHECKPOINT_MARKER,
            accepted_checkpoint_digest="9" * 64,
            input_frontier=7,
            status="active",
            owner_run_id=lane.run.id,
            owner_fence=9,
        )
        lane.db.add(session)
        lane.db.flush()
        lane.db.add(
            SessionCheckpointReceipt(
                session_id=session.id,
                checkpoint_id=RECEIPT_MARKER,
                write_digest="8" * 64,
                checkpoint_digest="7" * 64,
            )
        )
        lane.db.commit()
        seeded_sessions.append(session.id)

    lane, _provider, _task, _python_ref, _input_ref, failure, _arguments, _success = await _drive_v6_lane(
        monkeypatch,
        tmp_path,
        failure_stderr=(
            "Traceback (most recent call last):\n"
            '  File "main.py", line 7, in <module>\n'
            f"KeyError: '{DIAGNOSTIC_MARKER}'\n"
        ),
        pre_publish=_seed_private_state,
    )
    try:
        lane.db.expire_all()
        events = _outcome_events(lane.db, lane.conversation.id)
        outcome_events = [
            event for event in events if json.loads(event.payload)["operation"]["status"] == "failed"
        ]
        assert len(outcome_events) == 1
        (event,) = outcome_events
        payload = json.loads(event.payload)
        assert set(payload) == {"schema_version", "operation"}
        assert set(payload["operation"]) == _OUTCOME_KEYS

        encoded = json.dumps(payload)
        for marker in (DIAGNOSTIC_MARKER, CHECKPOINT_MARKER, RECEIPT_MARKER):
            assert marker not in encoded
        for word in (
            "owner",
            "fence",
            "worker",
            "checkpoint",
            "receipt",
            "stderr",
            "stdout",
            "exception_type",
            "exception_message",
            "diagnostic_excerpt",
            "diagnostic_digest",
            "report_digest",
            "source_digest",
            "arguments_json",
        ):
            assert word not in json.dumps(sorted(payload["operation"]))

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, failure.operation_id)
        assert DIAGNOSTIC_MARKER in operation.result_json, "private ledger keeps the evidence"
        assert DIAGNOSTIC_MARKER not in event.payload, "the public envelope never does"
        envelope = decode_failed_python_result(operation.result_json)
        assert envelope["exit_code"] == payload["operation"]["exit_code"]
        assert envelope["completion_observed"] == payload["operation"]["completion_observed"]

        lane.db.expire_all()
        (seeded_session_id,) = seeded_sessions
        session_row = lane.db.get(ConversationSession, seeded_session_id)
        assert session_row is not None, "the seeded session row is durable"
        assert session_row.accepted_checkpoint_id == CHECKPOINT_MARKER
        receipt_row = lane.db.query(SessionCheckpointReceipt).filter_by(
            session_id=session_row.id
        ).first()
        assert receipt_row is not None and receipt_row.checkpoint_id == RECEIPT_MARKER
    finally:
        lane.db.close()


def _legacy_running_leg(lane_obj, logical_call: str):
    """Admit one running python op on the legacy lane (no v6 task context)."""
    operation = admit_operation(
        lane_obj.db,
        lane_obj.claim,
        AuthorizationContext(
            principal_id=lane_obj.user.id,
            project_id=lane_obj.project.id,
            conversation_id=lane_obj.conversation.id,
            action="execute_tool",
            target_id=str(lane_obj.run.id),
        ),
        logical_call,
        lane_obj.ref,
        {"source": "raise SystemExit(9)\n", "input_ids": {}, "parameters": {}, "output_media": {}},
        (),
    )
    operation.status = "running"
    lane_obj.db.add(
        ToolAttempt(
            operation_id=operation.id,
            ordinal=1,
            fence=lane_obj.claim.fence,
            dispatch_started_at=datetime.now(UTC),
            request_digest=operation.arguments_digest,
            outcome="started",
        )
    )
    lane_obj.db.commit()
    return operation


@pytest.mark.asyncio
async def test_legacy_python_publication_mints_no_schema2_outcome(monkeypatch, tmp_path):
    """Legacy (``graph_version=1``) runs publish python state with ZERO schema-2.

    Both maintained terminal paths publish unchanged on a legacy graph run -
    the success door (``publish_tool_result`` routing to ``publish_python_result``)
    and the typed-failure door (``publish_python_report``) - with their schema-1
    events, exit words and durable envelopes intact; the single emission door
    refuses any run whose durable ``graph_version`` is not the v6 Planning value.
    The reload read keeps the lane: the gate never hides durable evidence.
    """
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    lane_obj = PythonLane(tmp_path)
    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(200, content=_failure_stream())
    provider.listing = lambda _path: []
    provider.install(monkeypatch)
    try:
        gateway = ToolGateway(lane_obj.context().session_factory)
        published_failure = await gateway.execute_tool(
            claim=lane_obj.claim,
            context=lane_obj.context(),
            logical_call_id="legacy:call:failure",
            ref=lane_obj.ref,
            arguments={"source": "values['temperature']\n", "input_ids": {}, "parameters": {}, "output_media": {}},
            inputs=(),
            control=InvocationControl(),
        )
        assert published_failure.status == "failed", published_failure.error
        assert published_failure.error.code == "provider_unavailable", (
            "the maintained legacy path has no v6 source capture, so the typed "
            "carrier finishes as an availability failure - unchanged by this unit"
        )

        provider.command_response = lambda _body: httpx.Response(200, content=_success_stream())
        published_success = await gateway.execute_tool(
            claim=lane_obj.claim,
            context=lane_obj.context(),
            logical_call_id="legacy:call:success",
            ref=lane_obj.ref,
            arguments={"source": "print('legacy ok')\n", "input_ids": {}, "parameters": {}, "output_media": {}},
            inputs=(),
            control=InvocationControl(),
        )
        assert published_success.status == "succeeded", published_success.error
        assert published_success.result["exit_code"] == 0

        # The typed-failure door on the SAME legacy run, driven inside its own
        # transaction: the legacy source-capture path has no v6 source version,
        # so the door consumes the lane's captured artifact wrapped as a
        # source reference.
        legacy_op = _legacy_running_leg(lane_obj, "legacy:door:failure")
        legacy_artifact_ref = capture_python_source(
            lane_obj.context(), lane_obj.claim, legacy_op.id, b"raise SystemExit(9)\n"
        )
        source_wrapper = SourceVersionRef(
            series_id=uuid.uuid4(),
            version=1,
            artifact=legacy_artifact_ref,
            parent_source_id=None,
            originating_operation_id=legacy_op.id,
            reason_digest="a" * 64,
            source_id=None,
        )
        with lane_obj.session_factory() as legacy_db:
            published_legacy = publish_python_report(
                legacy_db,
                claim=lane_obj.claim,
                operation_id=legacy_op.id,
                observation=PythonProcessObservationV1(
                    completion_observed=True,
                    dispatch_possible=True,
                    exit_code=9,
                    stderr=_ROLLBACK_STDERR,
                ),
                source=source_wrapper,
            )
            assert published_legacy.status == "failed", published_legacy.error
            assert published_legacy.result["exit_code"] == 9
            assert len(_outcome_events(legacy_db, lane_obj.conversation.id)) == 0
            legacy_db.commit()

        assert len(provider.commands) == 2, "only the two gateway legs dispatched"

        lane_obj.db.expire_all()
        assert lane_obj.db.get(Run, lane_obj.run.id).graph_version == 1
        assert _outcome_events(lane_obj.db, lane_obj.conversation.id) == [], (
            "a legacy run mints zero schema-2 outcomes on either terminal path"
        )
        assert (
            lane_obj.db.query(Event)
            .filter(
                Event.conversation_id == lane_obj.conversation.id,
                Event.type == "tool.failed",
            )
            .count()
            == 2
        ), "the schema-1 failure deliveries stay intact"
        assert (
            lane_obj.db.query(Event)
            .filter(
                Event.conversation_id == lane_obj.conversation.id,
                Event.type == "tool.completed",
            )
            .count()
            == 1
        ), "the schema-1 completion delivery stays intact"

        durable_failure = lane_obj.db.get(ToolOperation, published_failure.operation_id)
        assert durable_failure.status == "failed", "the schema-1 failure delivery stays intact"
        legacy_ledger = decode_failed_python_result(
            lane_obj.db.get(ToolOperation, legacy_op.id).result_json
        )
        assert legacy_ledger is not None
        assert legacy_ledger["exit_code"] == 9
        assert legacy_ledger["completion_observed"] is True
        legacy_read = project_python_report(lane_obj.db, lane_obj.db.get(ToolOperation, legacy_op.id))
        assert legacy_read is not None, "the gate never hides the durable lane"
        assert legacy_read.exit_code == 9
        assert legacy_read.completion_observed is True
        durable_success = lane_obj.db.get(ToolOperation, published_success.operation_id)
        assert durable_success.status == "succeeded"
        success_read = project_python_report(lane_obj.db, durable_success)
        assert success_read is not None
        assert success_read.exit_code == 0
        assert success_read.completion_observed is True
    finally:
        lane_obj.db.close()
