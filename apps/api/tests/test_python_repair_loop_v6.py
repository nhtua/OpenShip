"""Repair decisions are read from durable records only - never inferred.

The unit-14A machinery answers one question: may a settled, failure-shaped
attempt be repaired, and if so what does the durable evidence prove? Every
case builds the real record shapes a v6 lane leaves behind - ``TaskProgressV2``
attempt rows, a published ``PythonExecutionReportV1`` from the blocker-1 chain,
and criterion outcomes - and then asks ``select_repair``. Nothing here
dispatches, charges, or touches the database.

The honesty floors pinned here:

* ``failure_fingerprint`` is evidence identity: two settled attempts whose
  published report and findings digest the same content share one fingerprint,
  so a repeated failure is detectable; a changed source or input digest
  changes it, so stale evidence can neither match nor be reused. Non-finite
  numbers hash through canonical sentinels, never Python float equality.
* An assessment key whose report or check digests lag the latest settled
  attempt is refused - missing or stale digests never yield a cached verdict.
* An allowance blocker produces an honest refusal NAMING the limiting
  dimension (reusing ``evaluate_allowance`` outcomes), never a fabricated
  repair.
* A failure claim that is not settled - no durable settled attempt, e.g. a
  denied, cancelled, or possibly-run dispatch - yields NO repair disposition.
  Task 15 owns that recovery choice.
"""

import hashlib
import math
from datetime import UTC, datetime

import pytest

from src.openship.execution.models import ToolAttempt, ToolOperation
from src.openship.runs.tasks.allowances import AllowanceAdmission
from src.openship.runs.tasks.checks import CriterionResult
from src.openship.runs.tasks.repair import (
    RepairAssessmentKey,
    cycle_attempts_exhausted,
    failure_fingerprint,
    repair_assessment_is_current,
    repair_disposition_for_assessment,
    repeated_failure_pair,
    select_repair,
)
from src.openship.runs.tasks.v6_contracts import (
    SettledFailure,
    TaskAttemptV2,
    TaskProgressV2,
)
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
)
from tests.test_task_verification_v6 import (
    AVERAGES,
    CHART,
    CHART_BYTES,
    OBSERVATION_CSV,
    OBSERVATION_CSV_BYTES,
)

TASK = "0b0b0b0b-0b0b-4b0b-8b0b-000000000001"
RUN = "0c0c0c0c-0c0c-4c0c-8c0c-000000000002"
ATTEMPT = "0d0d0d0d-0d0d-4d0d-8d0d-000000000003"
OPERATION = "0e0e0e0e-0e0e-4e0e-8e0e-000000000004"
CYCLE = "0f0f0f0f-0f0f-4f0f-8f0f-000000000005"
ARTIFACT = "1a1a1a1a-1a1a-4a1a-8a1a-000000000006"
PLAN_REV = "2b2b2b2b-2b2b-4b2b-8b2b-000000000007"


def _uuid(value: str):
    from uuid import UUID

    return UUID(value)


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _report(
    *,
    source_digest: str,
    evidence: tuple[str, ...] = (),
    findings: tuple[str, ...] = (),
):
    """One published task-report row from the blocker-1 chain."""
    return PythonExecutionReportV1(
        schema_version=1,
        operation_id=_uuid(OPERATION),
        run_id=_uuid(RUN),
        task_id=_uuid(TASK),
        plan_revision_id=_uuid(PLAN_REV),
        step_id="analysis",
        attempt=1,
        source_artifact_id=_uuid(ARTIFACT),
        source_digest=source_digest,
        outcome="python_exception",
        completion_observed=True,
        exit_code=1,
        diagnostics=DiagnosticSummaryV1(
            stdout="",
            stderr="ValueError: chart write failed",
            exception_type="ValueError",
            exception_message="chart write failed",
            source_line=3,
        ),
        findings=findings,
        evidence_refs=evidence,
    )


def _finding(status: str, explanation: str) -> CriterionResult:
    return CriterionResult(
        criterion_id="required_keys",
        status=status,
        explanation=explanation,
    )


def _failed_attempt(status: str = "failed", completed_at: datetime | None = None):
    return TaskAttemptV2(
        schema_version=2,
        attempt_id=_uuid(ATTEMPT),
        task_id=_uuid(TASK),
        run_id=_uuid(RUN),
        plan_revision=1,
        step_id="analysis",
        ordinal=1,
        cycle_id=_uuid(CYCLE),
        cycle_ordinal=1,
        operation_id=_uuid(OPERATION),
        status=status,
        input_digest=_digest("input-v1"),
        result_digest=_digest("result-v1") if completed_at is not None else None,
        started_at=datetime(2026, 11, 19, tzinfo=UTC),
        completed_at=completed_at,
    )


def _progress(*attempts):
    return TaskProgressV2(
        schema_version=2,
        task_id=_uuid(TASK),
        origin_run_id=_uuid(RUN),
        current_run_id=_uuid(RUN),
        plan_revision=1,
        disposition="pending",
        reason=None,
        attempts=attempts,
        verified_step_ids=(),
        skipped_step_ids=(),
        pending_decision_id=None,
    )


def test_fingerprint_is_evidence_identity():
    source_v1 = _digest("source-v1")
    source_v2 = _digest("source-v2")

    first = _report(source_digest=source_v1)
    second = _report(source_digest=source_v1)  # the SAME evidence from attempt 2
    repeated = (
        _finding("failed", "mean is NaN"),
        _finding("needs_input", "chart is missing"),
    )
    one = failure_fingerprint(first, repeated)
    two = failure_fingerprint(second, tuple(reversed(repeated)))
    assert one == two  # same report+findings digests: one evidence identity

    moved_source = _report(source_digest=source_v2)
    assert failure_fingerprint(moved_source, repeated) != one
    moved_input = _report(source_digest=source_v1, evidence=("input-v2",))
    assert failure_fingerprint(moved_input, repeated) != one

    # NaN-bearing findings hash through canonical sentinels, never float
    # equality: two independently produced NaN cells share one fingerprint.
    nan_cell = f"mean {float('nan')!s}"
    other_nan_cell = f"mean {float('nan')!s}"
    nan_one = failure_fingerprint(
        _report(source_digest=source_v1), (_finding("failed", nan_cell),)
    )
    nan_two = failure_fingerprint(
        _report(source_digest=source_v1), (_finding("failed", other_nan_cell),)
    )
    assert nan_one == nan_two
    assert nan_one != failure_fingerprint(
        _report(source_digest=source_v1),
        (_finding("failed", f"mean {float('inf')!s}"),),
    )
    assert math.isnan(float("nan")) and one != ""


def test_fresh_assessment_requires_current_digests():
    latest_report = _digest("report-v2")
    latest_check = _digest("check-v2")

    stale = RepairAssessmentKey(
        schema_version=1,
        stage="assess",
        task_digest=_digest("task"),
        plan_digest=_digest("plan-v1"),
        attempt_digest=_digest("attempt-1"),
        source_digest=_digest("source-v1"),
        input_digest=_digest("input-v1"),
        report_digest=_digest("report-v1"),
        check_digest=_digest("check-v1"),
    )
    assert not repair_assessment_is_current(
        stale,
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
    )

    missing = RepairAssessmentKey(
        schema_version=1,
        stage="assess",
        task_digest=_digest("task"),
        plan_digest=_digest("plan-v1"),
        attempt_digest=_digest("attempt-1"),
        source_digest=_digest("source-v1"),
        input_digest=_digest("input-v1"),
        report_digest=None,
        check_digest=None,
    )
    assert not repair_assessment_is_current(
        missing,
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
    )

    fresh = RepairAssessmentKey(
        schema_version=1,
        stage="assess",
        task_digest=_digest("task"),
        plan_digest=_digest("plan-v1"),
        attempt_digest=_digest("attempt-1"),
        source_digest=_digest("source-v1"),
        input_digest=_digest("input-v1"),
        report_digest=latest_report,
        check_digest=latest_check,
    )
    assert repair_assessment_is_current(
        fresh,
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
    )


def test_allowance_blocker_refuses_repair_disposition():
    attempt = _failed_attempt(completed_at=datetime(2026, 11, 19, 1, tzinfo=UTC))
    failure = SettledFailure(
        schema_version=1,
        attempt_id=_uuid(ATTEMPT),
        task_id=_uuid(TASK),
        step_id="analysis",
        ordinal=1,
        status="failed",
        report_digest=_digest("report-v1"),
    )
    for kind, dimension in (
        ("task", "output_tokens"),
        ("episode", "tool_calls"),
        ("hard", "model_turns"),
    ):
        admission = AllowanceAdmission(False, kind, dimension)
        disposition = select_repair(
            _progress(attempt),
            failure=failure,
            allowance=admission,
        )
        assert disposition is not None
        assert disposition.action == "refuse"
        assert disposition.blocker == kind
        assert disposition.dimension == dimension
        assert dimension in disposition.message
        assert disposition.reason == "allowance_exhausted"

    admitted = select_repair(
        _progress(attempt),
        failure=failure,
        allowance=AllowanceAdmission(True),
    )
    assert admitted is not None
    assert admitted.action == "repair"
    assert admitted.step_id == "analysis"
    assert admitted.next_ordinal == 2
    assert admitted.blocker is None and admitted.dimension is None


def test_uncertain_failure_selects_no_repair():
    unsettled = _failed_attempt(status="uncertain", completed_at=None)
    failure = SettledFailure(
        schema_version=1,
        attempt_id=_uuid(ATTEMPT),
        task_id=_uuid(TASK),
        step_id="analysis",
        ordinal=1,
        status="uncertain",
        report_digest=None,
    )
    assert (
        select_repair(
            _progress(unsettled),
            failure=failure,
            allowance=AllowanceAdmission(True),
        )
        is None
    )

    # A denied or cancelled dispatch leaves no durable settled attempt row at
    # all: no row, no repair disposition.
    assert (
        select_repair(
            _progress(),
            failure=SettledFailure(
                schema_version=1,
                attempt_id=_uuid(ATTEMPT),
                task_id=_uuid(TASK),
                step_id="analysis",
                ordinal=1,
                status="failed",
                report_digest=None,
            ),
            allowance=AllowanceAdmission(True),
        )
        is None
    )

    running = _failed_attempt(status="running", completed_at=None)
    assert (
        select_repair(
            _progress(running),
            failure=SettledFailure(
                schema_version=1,
                attempt_id=_uuid(ATTEMPT),
                task_id=_uuid(TASK),
                step_id="analysis",
                ordinal=1,
                status="running",
                report_digest=None,
            ),
            allowance=AllowanceAdmission(True),
        )
        is None
    )


# ---------------------------------------------------------------------------
# Unit 14B: the graph re-dispatches the SAME logical step on a settled failure
# (14A's machinery decides; blocker 2's charge-before-dispatch sites account),
# and the durable ``completed`` write exists ONLY behind ``completion_stop_v6``.
# The fingerprint extension below pins attempt-independence: operation and
# attempt identity never enter an evidence fingerprint.
# ---------------------------------------------------------------------------

OPERATION_2 = "0e0e0e0e-0e0e-4e0e-8e0e-000000000009"


def test_fingerprint_ignores_attempt_identity():
    """Attempt identity never enters the evidence identity (14A strengthened).

    Two settled attempts on DIFFERENT operations and ordinals whose published
    evidence carries the same report and findings digests share one fingerprint
    - a repeated failure is detectable; the per-attempt identity (operation,
    attempt ordinal) is deliberately absent from the digest.
    """
    source_v1 = _digest("source-v1")
    repeated = (
        _finding("failed", "mean is NaN"),
        _finding("needs_input", "chart is missing"),
    )
    first = _report(source_digest=source_v1)
    second = first.model_copy(
        update={
            "operation_id": _uuid(OPERATION_2),
            "attempt": 2,
        }
    )
    assert failure_fingerprint(first, repeated) == failure_fingerprint(
        second, tuple(reversed(repeated))
    )

    moved = first.model_copy(update={"source_digest": _digest("source-v2")})
    assert failure_fingerprint(moved, repeated) != failure_fingerprint(first, repeated)


def _repair_model_turn(probe, lane, sources: tuple[bytes, ...]):
    """One async model turn per repair attempt, snapshotting the ledger first.

    Mirrors the 12D ``_lane_model_turn`` discipline: the ledger snapshot runs
    WHILE the provider is called, so a charge that would only land after the
    dispatch is visible as missing here. Each turn answers with its own
    attempt's source: the v1 failure program first, the corrected v2 next.
    """
    from src.openship.providers.contracts import ProviderTurnResult, ToolCall
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import _v6_ledger

    turn = {"index": 0}

    async def _run_model_turn(*_args, **_kwargs):
        with TestSessionLocal() as db:
            probe.append(_v6_ledger(db, lane["task_id"]))
        index = turn["index"]
        turn["index"] += 1
        source = sources[min(index, len(sources) - 1)]
        return ProviderTurnResult(
            text="",
            tool_calls=(
                ToolCall(
                    provider_call_id=f"provider-analyze-{index + 1}",
                    name="python_execute",
                    arguments={
                        "source": source.decode("utf-8"),
                        "input_ids": {},
                        "parameters": {},
                        "output_media": {},
                    },
                ),
            ),
            selected_profile_id="primary",
            finish_reason="tool_calls",
        )

    return _run_model_turn


class _PublishingRepairGateway:
    """The 13D lane gateway, with the REAL publication chains on both legs.

    The failing leg really is: httpx.MockTransport serving the sandbox
    boundary, reviewed ``capture_source_version`` for the durable source row,
    ``stage_python_diagnostic`` and ``publish_python_report`` for the typed
    failure evidence (blocker 1). The corrected leg publishes the zero-exit
    typed rows (the 13D ``_publish`` shape) the numeric criterion binds.
    """

    def __init__(
        self,
        *,
        lane,
        probe,
        store,
        published: dict[str, tuple],
        programs: tuple[bytes, ...],
        streams: tuple[bytes, ...],
    ):
        self.lane = lane
        self.probe = probe
        self.store = store
        self.published = published
        self.programs = programs
        self.streams = streams
        self.operations: list = []
        self.source_ids: list = []
        self.legs = 0

    async def execute_tool(self, **request):
        return await self._leg(request)

    async def _leg(self, request):
        import hashlib
        from types import SimpleNamespace

        from src.openship.capabilities.contracts import (
            AuthorizationContext,
        )
        from src.openship.execution.admission import admit_operation
        from src.openship.sandboxes.source_versions import capture_source_version
        from tests.conftest import TestSessionLocal
        from tests.test_task_allowances_v6 import _v6_ledger

        attempt = self.legs
        self.legs += 1

        # Ledger snapshot at the sandbox boundary: the attempt's charges are
        # open rows here - charged before dispatch, not yet settled.
        with TestSessionLocal() as db:
            self.probe.append(_v6_ledger(db, self.lane["task_id"]))

        authority = AuthorizationContext(
            principal_id=self.lane["user_id"],
            project_id=self.lane["project_id"],
            conversation_id=self.lane["conversation_id"],
            action="execute_tool",
            target_id=str(self.lane["run_id"]),
        )
        context = SimpleNamespace(
            session_factory=TestSessionLocal, artifact_store=self.store
        )

        with TestSessionLocal() as db:
            operation = admit_operation(
                db,
                request["claim"],
                authority,
                request["logical_call_id"],
                request["ref"],
                request["arguments"],
                request["inputs"],
                request.get("task_step_context"),
            )
            operation.status = "running"
            db.add(
                ToolAttempt(
                    operation_id=operation.id,
                    ordinal=1,
                    fence=request["claim"].fence,
                    dispatch_started_at=datetime.now(UTC),
                    request_digest=operation.arguments_digest,
                    outcome="started",
                )
            )
            operation_id = operation.id
            db.commit()
        source_ref = capture_source_version(
            context,
            self.lane["claim"],
            operation_id=operation_id,
            task_id=self.lane["task_id"],
            step_id=request["task_step_context"]["step_id"],
            source=self.programs[attempt],
            parent_source_id=(None if not self.source_ids else self.source_ids[-1]),
            reason_digest=hashlib.sha256(
                f"repair-attempt-{attempt + 1}".encode()
            ).hexdigest(),
        )
        return self._leg_after_capture(
            request, context, operation_id, source_ref, attempt
        )

    def _leg_after_capture(self, request, context, operation_id, source_ref, attempt):
        import json
        import uuid

        import httpx

        from src.openship.capabilities.contracts import (
            PublishedToolResult,
            canonical_digest,
        )
        from src.openship.execution.python_publication import (
            publish_python_report,
            stage_python_diagnostic,
        )
        from src.openship.runs.models import Run
        from src.openship.sandboxes.reports import PythonProcessObservationV1
        from tests.conftest import TestSessionLocal
        from tests.test_task_verification_v6 import _publish

        self.source_ids.append(
            uuid.UUID(str(source_ref.source_id))
            if source_ref.source_id is not None
            else None
        )

        # The maintained httpx machinery at the sandbox boundary: a real
        # client request served by MockTransport - the only stubbed hop.
        def route(_http_request):
            return httpx.Response(
                200,
                content=self.streams[min(attempt, len(self.streams) - 1)],
            )

        with httpx.Client(transport=httpx.MockTransport(route)) as client:
            response = client.post(
                "http://sandbox.test/v1/execute",
                json={
                    "operation": str(operation_id),
                    "source": self.programs[attempt].decode("utf-8"),
                },
            )
        stderr_lines = []
        exit_code = None
        for line in response.content.decode("utf-8").splitlines():
            event = json.loads(line)
            if event.get("type") == "stderr":
                stderr_lines.append(event["text"])
            elif event.get("type") == "execution_complete":
                exit_code = event["exit_code"]
        observation = PythonProcessObservationV1(
            completion_observed=exit_code is not None,
            dispatch_possible=True,
            exit_code=exit_code,
            stderr="".join(stderr_lines),
        )

        if exit_code != 0:
            # The real blocker-1 failure publication: stage the diagnostic,
            # then publish the typed report - which also settles this
            # attempt's charges inside its own transaction (blocker 2).
            stage_python_diagnostic(
                context, self.lane["claim"], operation_id, observation, source_ref
            )
            with TestSessionLocal() as db:
                published = publish_python_report(
                    db,
                    claim=self.lane["claim"],
                    operation_id=operation_id,
                    observation=observation,
                    source=source_ref,
                )
                db.commit()
            self.operations.append(operation_id)
            return published

        with TestSessionLocal() as db:
            run = db.get(Run, self.lane["run_id"])
            operation = db.get(ToolOperation, operation_id)
            result = {"exit_code": 0, "outputs": [], "stdout": CORRECTED_CLAIM}
            averages = _publish(
                db,
                self.store,
                run,
                operation,
                name=AVERAGES,
                media_type="application/json",
                data=AVERAGE_BYTES_V2,
            )
            chart = _publish(
                db,
                self.store,
                run,
                operation,
                name=CHART,
                media_type="image/png",
                data=CHART_BYTES,
            )
            inputs = _publish(
                db,
                self.store,
                run,
                operation,
                name=OBSERVATION_CSV,
                media_type="text/plain",
                data=OBSERVATION_CSV_BYTES,
            )
            self.published.update(
                averages=(averages.id, averages.sha256),
                chart=(chart.id, chart.sha256),
                inputs=(inputs.id, inputs.sha256),
            )
            operation.status = "succeeded"
            operation.result_json = json.dumps(result)
            operation.result_digest = canonical_digest(result)
            operation.output_artifact_ids = json.dumps(
                [str(row.id) for row in (averages, chart, inputs)]
            )
            self.operations.append(operation_id)
            db.commit()
        return PublishedToolResult(
            operation_id=operation_id,
            status="succeeded",
            result=result,
        )


CORRECTED_CLAIM = (
    "wrote averages.json claiming mean 2.0 and chart.png from the observations"
)
CORRECTED_PROGRAM = (
    b"import csv, json, os\n"
    b"values = [float(row['value']) for row in csv.DictReader(open("
    b"os.environ['OPENSHIP_INPUT_DIR'] + '/observations.csv')) "
    b"if row['kind'] == 'obs']\n"
    b"json.dump({'mean': sum(values) / len(values)}, "
    b"open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/averages.json', 'w'))\n"
)
AVERAGE_BYTES_V2 = b'{"mean": 2.0}'


def test_client_gateway_graph_repairs_same_step_then_verifies(monkeypatch, tmp_path):
    """One real v6 journey: settled failure -> same-step repair -> verified.

    The 13D anatomy runs through the COMPILED graph's own nodes: the step
    node charges before it dispatches (the ledger snapshots prove the
    ordering per attempt), the first leg really fails through the maintained
    publication chain (httpx.MockTransport -> capture_source_version ->
    publish_python_report: a settled ``failed`` attempt row with a published
    report row), and the switch - reading ONLY durable records through 14A's
    machinery (a fresh ``RepairAssessmentKey`` over published-row digests,
    ``select_repair`` admitting attempt 2) - routes ``repair`` through the
    existing action gate to the SAME logical step: exactly two dispatches on
    ``analyze``, zero on anything else, every charge settled exactly once per
    attempt. The corrected v2 publishes the typed rows the numeric criterion
    binds; ``verify_step_v6`` passes and ``completion_stop_v6`` says may-
    complete, and THIS unit's durable write lands: ``task.status ==
    "completed"`` read back from the task row.
    """
    from src.openship.artifacts.models import Artifact
    from src.openship.config import settings
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import (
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
    from tests.conftest import TestSessionLocal
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )
    from tests.test_task_verification_v6 import _store

    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch)
    from tests.sandboxes.test_tool import REQUIREMENTS

    # The published-failure chain's runtime_requirements() hop reads the
    # sandbox runtime identity from settings; the lane already pinned the
    # endpoint and deployment above, so this only names the image profile -
    # credential-free, exactly the values enable_sandbox installs.
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list[dict] = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, (_V6_FAILURE_SOURCE, CORRECTED_PROGRAM)),
    )
    published: dict[str, tuple] = {}
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published=published,
        programs=(_V6_FAILURE_SOURCE, CORRECTED_PROGRAM),
        streams=(
            _v6_failure_stream(),
            b'{"type":"execution_complete","exit_code":0}\n',
        ),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    # Attempt 1: charge-before-dispatch on the real ledger, then the failing
    # leg publishes typed failure evidence through blocker 1's chain.
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    # The switch routes the settled failure through 14A's machinery - the
    # SAME step, attempt 2 - and not to verify or wait.
    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    # The ledger after attempt 1: its charges were open at the provider and
    # sandbox snapshots, and the published failure settled them exactly once
    # (the report transaction released the reservation rows).
    assert probe[0]["rows"] == [
        ("step:analyze:attempt:1:model_turn", {"steps": 1, "model_turns": 1})
    ]
    assert probe[0]["consumed"] == {}
    assert probe[1]["rows"] == [
        ("step:analyze:attempt:1:model_turn", {"model_turns": 1, "steps": 1}),
        ("step:analyze:attempt:1:tool_call", {"tool_calls": 1}),
    ]
    assert probe[1]["consumed"] == {}
    with TestSessionLocal() as db:
        after_first = _v6_ledger(db, lane["task_id"])
    assert after_first["rows"] == []
    assert _dispatch_consumed(after_first["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }

    # The durable failure is exactly what 14A reads: a settled attempt row
    # whose report digest is confirmed by the published report row.
    with TestSessionLocal() as db:
        failed_row = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, failed_row.diagnostic_artifact_id)
    assert failed_row.status == "failed"
    assert failed_row.finished_at is not None
    assert report_row is not None and report_row.status == "ready"
    assert report_row.sha256 == failed_row.diagnostic_digest

    # Same logical step, attempt 2: the step node re-selects it under the
    # repair action (the existing charge-before-dispatch sites bump the
    # reservation key's attempt identity), dispatch 2 publishes the typed
    # rows, and the verify edge's gate lets the completion land.
    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out2["cursor"]}
    )
    assert probe[2]["rows"] == [
        ("step:analyze:attempt:2:model_turn", {"model_turns": 1})
    ]
    assert probe[3]["rows"] == [
        ("step:analyze:attempt:2:model_turn", {"model_turns": 1}),
        ("step:analyze:attempt:2:tool_call", {"tool_calls": 1}),
    ]

    # The verify edge gates against the v6 plan revision whose criterion binds
    # the rows dispatch 2 really published (seeded as the 13B/13C lanes seed
    # it, AFTER dispatch and before the verdict).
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
        task = db.get(TaskRecord, lane["task_id"])
        task.current_revision = 2
        task.digest = plan_digest
        db.commit()

    switch_out2 = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out2["cursor"]}
    )
    assert switch_out2["cursor"]["next_action"] == "verify"
    assert switch_out2["cursor"]["action_step_id"] == "analyze"

    verify_out = graph.builder.nodes["verify"].runnable.invoke(
        {**state, "cursor": switch_out2["cursor"]}
    )
    verdict = verify_out["cursor"]
    assert "stopped" not in verdict
    assert verdict["verification_recorded"] == ["analyze"]
    assert verdict["verification_inspected"] == ["analyze"]

    # Exactly two dispatches, both on the SAME logical step, zero dependent
    # dispatch before the step verified; every charge settled exactly once.
    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        task = db.get(TaskRecord, lane["task_id"])
        settled = _v6_ledger(db, lane["task_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert len(rows) == 2
    assert sorted(row.ordinal for row in rows) == [1, 2]
    assert {row.step_id for row in rows} == {"analyze"}
    assert {str(row.operation_id) for row in rows} == {
        str(operation_id) for operation_id in gateway.operations
    }
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }, "each attempt charged before it dispatched and settled exactly once"
    assert settled["usage"] == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    assert cycle.grant_id is None, "the repair fit the seeded cycle; no grant"

    # THE DURABLE WRITE: completion only landed because the verdict passed
    # every required criterion and completion_stop_v6 said may-complete.
    assert task.status == "completed"
    assert task.last_disposition != "uncertain"


def test_failed_attempt_never_marks_step_ineligible(monkeypatch, tmp_path):
    """A settled failed attempt leaves the step selectable, never banned.

    With the repair action admitted, the step node re-selects the SAME step
    for its next attempt (the wiring absent, the committed-step rule would
    make the step node raise "no step is eligible to execute"), and the
    projection keeps naming the step - a failure stays selectable evidence,
    never a skipped or verified step.
    """
    from src.openship.config import settings
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.tasks.state import read_progress
    from src.openship.runs.tasks.task_context import current_task_context
    from tests.conftest import TestSessionLocal
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_task_allowances_v6 import (
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
    )
    from tests.test_task_verification_v6 import _store

    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch)
    from tests.sandboxes.test_tool import REQUIREMENTS

    # The published-failure chain's runtime_requirements() hop reads the
    # sandbox runtime identity from settings; the lane already pinned the
    # endpoint and deployment above, so this only names the image profile -
    # credential-free, exactly the values enable_sandbox installs.
    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list[dict] = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, (_V6_FAILURE_SOURCE, CORRECTED_PROGRAM)),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=(_V6_FAILURE_SOURCE, CORRECTED_PROGRAM),
        streams=(
            _v6_failure_stream(),
            b'{"type":"execution_complete","exit_code":0}\n',
        ),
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
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2

    with TestSessionLocal() as db:
        rows = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .all()
        )
        context = current_task_context(db, run_id=lane["run_id"])
        progress = read_progress(db, run_id=lane["run_id"], context=context)
    assert len(rows) == 1
    assert rows[0].status == "failed"
    assert rows[0].finished_at is not None
    assert "analyze" in progress.step_ids
    assert "analyze" not in progress.verified_steps
    assert "analyze" not in progress.skipped_steps


def test_completed_write_only_when_verified(monkeypatch, tmp_path):
    """``task.status == "completed"`` appears ONLY behind a may-complete gate.

    Three lanes of the 13C shape - passing, a criterion the published rows
    really FAIL, and a criterion nothing can resolve (needs_input) - each
    through the graph's own verify node. Only the passing lane gets this
    unit's durable write; the failed and needs_input lanes stay not-completed
    with the honest blocker, exactly as blocker 3 pinned the refusal.
    """
    from src.openship.runs.tasks.models import TaskRecord
    from tests.conftest import TestSessionLocal
    from tests.test_task_verification_v6 import (
        RequiredKeysCriterion,
        SemanticCriterion,
        _lane,
        _store,
        _verify_edge,
    )

    store = _store(monkeypatch, tmp_path)
    lane_pass = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (RequiredKeysCriterion, "own"),
            (RequiredKeysCriterion, "dependency"),
        ],
        dependency_criteria=[(RequiredKeysCriterion, "dependency")],
    )
    fetch_cursor = _verify_edge(
        lane_pass,
        {
            "action_step_id": "fetch",
            "verification_recorded": [],
            "verification_inspected": [],
        },
    )
    assert fetch_cursor["verification_recorded"] == ["fetch"]
    with TestSessionLocal() as db:
        mid = db.get(TaskRecord, lane_pass["task_id"])
    assert mid.status != "completed", "one verified step is not a completed task"
    render_cursor = _verify_edge(
        lane_pass,
        {
            **fetch_cursor,
            "action_step_id": "render",
            "verification_recorded": fetch_cursor["verification_recorded"],
        },
    )
    assert render_cursor["verification_recorded"] == ["fetch", "render"]
    with TestSessionLocal() as db:
        completed = db.get(TaskRecord, lane_pass["task_id"])
    assert completed.status == "completed"

    store_fail_root = tmp_path / "fail-lane"
    store_fail_root.mkdir()
    store_fail = _store(monkeypatch, store_fail_root)
    lane_fail = _lane(
        monkeypatch,
        tmp_path,
        store=store_fail,
        criteria=[(RequiredKeysCriterion, "chart", ("mean",))],
    )
    fail_cursor = _verify_edge(
        lane_fail,
        {
            "action_step_id": "render",
            "verification_recorded": [],
            "verification_inspected": [],
        },
    )
    assert "stopped" in fail_cursor
    with TestSessionLocal() as db:
        failed = db.get(TaskRecord, lane_fail["task_id"])
    assert failed.status != "completed"
    assert "render" not in fail_cursor["verification_recorded"]

    store_needs_root = tmp_path / "needs-lane"
    store_needs_root.mkdir()
    store_needs = _store(monkeypatch, store_needs_root)
    lane_needs = _lane(
        monkeypatch,
        tmp_path,
        store=store_needs,
        criteria=[(SemanticCriterion, "chart"), (RequiredKeysCriterion, "fabricated")],
    )
    needs_cursor = _verify_edge(
        lane_needs,
        {
            "action_step_id": "render",
            "verification_recorded": [],
            "verification_inspected": [],
        },
    )
    assert "stopped" in needs_cursor
    with TestSessionLocal() as db:
        needs = db.get(TaskRecord, lane_needs["task_id"])
    assert needs.status != "completed"


# ---------------------------------------------------------------------------
# Unit 14C: the attempt bound, the stop rules and the honesty of exhaustion.
# The cycle's total_attempts ceiling (config.py's planning_v2_total_attempts_per_cycle,
# default 3, pinned per cycle here) is the whole bound: the FOURTH selection is
# refused as an honest allowance-blocked stop NAMING the binding dimension, never
# a silent cap and never an uncapped dispatch. Two settled attempts whose published
# evidence carries ONE failure fingerprint stop at dispatch count 2 with a bounded
# "no progress" stop naming both attempt ordinals. Every refusal reuses blocker 1's
# durable publication: the RETAINED error stays published, and NO fresh model
# diagnosis runs - the generation counters prove zero extra generation.
# ---------------------------------------------------------------------------

ATTEMPT_2 = "3b3b3b3b-3b3b-4b3b-8b3b-00000000000a"
ATTEMPT_3 = "4c4c4c4c-4c4c-4c4c-8c4c-00000000000b"


def _widen_v6_loop_limits(lane):
    """Re-pin the lane's OWN run row with wide loop ceilings, then hand it back.

    The lane's defaults pin TWO tool calls (``LoopLimits``): the journeys here
    exercise the cycle's own attempt bound (three dispatches), so the loop
    ceilings are re-pinned on the run row and the same object goes back into
    the lane - session, epoch, catalog, capabilities and episode ceilings stay
    exactly as admitted, so the snapshot pin still proves the records.
    """
    from src.openship.capabilities.contracts import LoopLimits
    from src.openship.runs.models import Run
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from tests.conftest import TestSessionLocal

    pinned = ExecutionConfigV6.model_validate_json(lane["execution"].model_dump_json())
    widened = pinned.model_copy(
        update={
            "loop_limits": LoopLimits(
                deadline_seconds=pinned.loop_limits.deadline_seconds,
                max_tool_calls=8,
                max_model_turns=8,
                max_generation_attempts=8,
                max_output_tokens_per_request=pinned.loop_limits.max_output_tokens_per_request,
                max_total_output_tokens=pinned.loop_limits.max_total_output_tokens,
            )
        }
    )
    with TestSessionLocal() as db:
        run = db.get(Run, lane["run_id"])
        run.execution_configuration = widened.model_dump_json()
        db.commit()
    lane["execution"] = widened
    return lane


def test_stale_assessment_grants_no_repair():
    """A lagging assessment key yields NO fresh assessment, so no repair.

    ``repair_assessment_is_current`` is the pin: a ``RepairAssessmentKey`` whose
    report and check digests lag the LATEST published rows is not assessable at
    all, so the graph never reaches ``select_repair`` on it and no repair
    disposition exists. A key taken from the latest published rows still assesses.
    """
    latest_report = _digest("report-v2")
    latest_check = _digest("check-v2")

    lagging = RepairAssessmentKey(
        schema_version=1,
        stage="repair",
        task_digest=_digest("task"),
        plan_digest=_digest("plan-v1"),
        attempt_digest=_digest("attempt-1"),
        source_digest=_digest("source-v1"),
        input_digest=_digest("input-v1"),
        report_digest=_digest("report-v1"),
        check_digest=_digest("check-v1"),
    )
    assert not repair_assessment_is_current(
        lagging,
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
    )

    current = RepairAssessmentKey(
        schema_version=1,
        stage="repair",
        task_digest=_digest("task"),
        plan_digest=_digest("plan-v1"),
        attempt_digest=_digest("attempt-1"),
        source_digest=_digest("source-v1"),
        input_digest=_digest("input-v1"),
        report_digest=latest_report,
        check_digest=latest_check,
    )
    assert repair_assessment_is_current(
        current,
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
    )

    # No fresh assessment means no repair disposition: the claim whose published
    # rows lag the latest published rows reaches neither a repair action nor a
    # refusal, exactly as the graph routes it to the recovery wait instead.
    first = _failed_attempt(completed_at=datetime(2026, 11, 19, 1, tzinfo=UTC))
    second = first.model_copy(
        update={
            "attempt_id": _uuid(ATTEMPT_2),
            "ordinal": 2,
            "result_digest": latest_check,
        }
    )
    stale_claim = SettledFailure(
        schema_version=1,
        attempt_id=_uuid(ATTEMPT),
        task_id=_uuid(TASK),
        step_id="analysis",
        ordinal=1,
        status="failed",
        report_digest=_digest("report-v1"),
    )
    assert (
        repair_disposition_for_assessment(
            _progress(first, second),
            failure=stale_claim,
            allowance=AllowanceAdmission(True),
            latest_report_digest=latest_report,
            latest_check_digest=latest_check,
            total_attempts=3,
            fingerprints=(),
        )
        is None
    ), "a stale assessment grants no repair disposition (select_repair is not reached)"
    fresh_claim = stale_claim.model_copy(
        update={
            "attempt_id": _uuid(ATTEMPT_2),
            "ordinal": 2,
            "report_digest": latest_report,
        }
    )
    admitted = repair_disposition_for_assessment(
        _progress(first, second),
        failure=fresh_claim,
        allowance=AllowanceAdmission(True),
        latest_report_digest=latest_report,
        latest_check_digest=latest_check,
        total_attempts=3,
        fingerprints=(),
    )
    assert admitted is not None
    assert admitted.action == "repair"
    assert admitted.step_id == "analysis"
    assert admitted.next_ordinal == 3


def test_exhausted_diagnosis_publishes_retained_error_no_fresh_generation(
    monkeypatch, tmp_path
):
    """Exhaustion republishes nothing: the RETAINED error is the whole evidence.

    Three settled failures published their evidence through blocker 1's durable
    chain (a ready diagnostic ``Artifact`` row whose sha proves the attempt
    row's digest). When the cycle's attempts are used up, the switch refuses
    with the RETAINED report named in words and the pinned phrase that no
    fresh model diagnosis ran - and the counters prove it: the ledger is
    identical across the refusal, no new model turn or dispatch happened, and
    the earlier attempt evidence is never reused as a fresh diagnosis.
    """
    from src.openship.artifacts.models import Artifact
    from src.openship.config import settings
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import (
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from tests.conftest import TestSessionLocal
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )
    from tests.test_task_verification_v6 import _store

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    from tests.sandboxes.test_tool import REQUIREMENTS

    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list[dict] = []
    sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# second attempt source\n",
        _V6_FAILURE_SOURCE + b"# third attempt source\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=sources,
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
    assert "no fresh model diagnosis ran" in refusal["awaiting"]
    assert "total_attempts" in refusal["awaiting"]

    # The retained blocker-1 publication is the whole evidence, and the
    # refusal charged nothing: identical ledger readings across the switch,
    # three model turns for three dispatches, none of them a diagnosis.
    with TestSessionLocal() as db:
        before = _v6_ledger(db, lane["task_id"])
        latest = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .order_by(TaskStepAttempt.ordinal.desc())
            .first()
        )
        report_row = db.get(Artifact, latest.diagnostic_artifact_id)
        rows = (db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"])).all()
        task = db.get(TaskRecord, lane["task_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert latest.status == "failed"
    assert latest.finished_at is not None
    assert report_row is not None and report_row.status == "ready"
    assert report_row.sha256 == latest.diagnostic_digest
    assert report_row.sha256 in refusal["awaiting"], (
        "the refusal cites the retained row"
    )
    before_counts = _dispatch_consumed(before["consumed"])
    assert before_counts == {"steps": 1, "model_turns": 3, "tool_calls": 3}
    with TestSessionLocal() as db:
        after = _v6_ledger(db, lane["task_id"])
    assert _dispatch_consumed(after["consumed"]) == before_counts
    assert after["usage"] == before["usage"], "zero extra generation across the refusal"
    assert after["rows"] == []
    assert len(rows) == 3
    assert sorted(row.ordinal for row in rows) == [1, 2, 3]
    assert gateway.legs == 3, "three dispatches: the refusal ran no extra leg"
    assert len(probe) == 6, (
        "one ledger snapshot per dispatch leg (model turn + gateway), none for a diagnosis"
    )
    assert task.status != "completed"
    assert cycle.grant_id is None
    assert {row.status for row in rows} == {"failed"}


def test_no_automatic_fourth_attempt(monkeypatch, tmp_path):
    """Exactly three dispatches per cycle: the fourth selection refuses by name.

    The cycle's ``total_attempts`` bound (the config value pinned at 3 for the
    cycle) is the whole bound: three distinct settled failures on one step
    consume it, and the switch's next selection is an allowance-blocked stop
    NAMING the binding dimension (``total_attempts``), never a silent cap and
    never an uncapped dispatch. The attempt rows, the ledger tallies and the
    ledger's open reservations all prove it, and the step node's own ceiling
    refuses the same way when the refused cursor is forced back through
    selection.
    """
    from src.openship.config import settings
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import (
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from tests.conftest import TestSessionLocal
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )
    from tests.test_task_verification_v6 import _store

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    from tests.sandboxes.test_tool import REQUIREMENTS

    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list[dict] = []
    # Three DIFFERENT sources: three different fingerprints, so the two-match
    # rule cannot stand in for the cycle bound here.
    sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# attempt two\n",
        _V6_FAILURE_SOURCE + b"# attempt three\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=sources,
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

    # The step node's own ceiling is honest too: even a selection that asks
    # for the repair action refuses the fourth ordinal by naming the binding
    # dimension - the bound is never a silent cap and never a dispatch.
    forced_cursor = {
        key: value
        for key, value in refusal.items()
        if key not in ("stopped", "next_action", "awaiting")
    }
    forced_cursor.update({"next_action": "repair", "action_step_id": "analyze"})
    with pytest.raises(ProviderError) as forced:
        graph.builder.nodes["step"].runnable.invoke({**state, "cursor": forced_cursor})
    assert forced.value.code == "budget_exceeded"
    assert "total_attempts" in forced.value.safe_message

    with TestSessionLocal() as db:
        rows = (db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"])).all()
        settled = _v6_ledger(db, lane["task_id"])
        task = db.get(TaskRecord, lane["task_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert len(rows) == 3, "exactly three dispatches - never a fourth"
    assert sorted(row.ordinal for row in rows) == [1, 2, 3]
    assert {row.step_id for row in rows} == {"analyze"}
    assert settled["rows"] == [], "every attempt's charges settled exactly once"
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 3,
        "tool_calls": 3,
    }, "one logical step charged its step once, plus three attempts of work"
    assert settled["usage"] == {"steps": 1, "model_turns": 3, "tool_calls": 3}
    assert gateway.legs == 3
    assert len(probe) == 6, (
        "one snapshot per dispatch leg: three model turns, no diagnosis"
    )
    assert task.status != "completed"
    assert cycle.total_attempts == 3
    assert cycle.grant_id is None
    assert {row.status for row in rows} == {"failed"}


def test_no_progress_stops_after_two_matching_failures(monkeypatch, tmp_path):
    """One fingerprint twice stops at dispatch 2; a moved one respects the cap.

    The durable part is unit-pure (14A's record shapes, 14C's rules): two
    settled attempts whose PUBLISHED report rows carry ONE ``failure_fingerprint``
    make ``repeated_failure_pair`` name both attempt ordinals, and the bounded
    decision grants no repair disposition at all - so the step stops at
    dispatch count two, and the switch says it in words ("no progress" plus
    both ordinals, no fresh diagnosis). A moved fingerprint is progress:
    ``repair_disposition_for_assessment`` still admits the next attempt and
    ``cycle_attempts_exhausted`` refuses only past the cycle's own bound. The
    graph journey then proves the same rules run over the switch's own durable
    rows: three distinct failures dispatch three times, never four.
    """
    first_report = _report(source_digest=_digest("source-v1"))
    second_report = first_report.model_copy(
        update={
            "operation_id": _uuid(OPERATION_2),
            "attempt": 2,
        }
    )
    shared = failure_fingerprint(first_report, ())
    assert shared == failure_fingerprint(second_report, ())

    first = _failed_attempt(completed_at=datetime(2026, 11, 19, 1, tzinfo=UTC))
    second = first.model_copy(
        update={
            "attempt_id": _uuid(ATTEMPT_2),
            "ordinal": 2,
            "result_digest": _digest("check-v2"),
        }
    )
    progress = _progress(first, second)
    marks = ((str(first.attempt_id), shared), (str(second.attempt_id), shared))
    pair = repeated_failure_pair(
        progress,
        step_id="analysis",
        cycle_id=_uuid(CYCLE),
        fingerprints=marks,
    )
    assert pair == (1, 2), "both attempt ordinals are named by the durable rule"
    stale_claim = SettledFailure(
        schema_version=1,
        attempt_id=_uuid(ATTEMPT_2),
        task_id=_uuid(TASK),
        step_id="analysis",
        ordinal=2,
        status="failed",
        report_digest=_digest("report-v2"),
    )
    assert (
        repair_disposition_for_assessment(
            progress,
            failure=stale_claim,
            allowance=AllowanceAdmission(True),
            latest_report_digest=_digest("report-v2"),
            latest_check_digest=_digest("check-v2"),
            total_attempts=3,
            fingerprints=marks,
        )
        is None
    ), "the repeat stops at dispatch two: no third disposition exists"

    moved = _report(source_digest=_digest("source-v2")).model_copy(
        update={"operation_id": _uuid(OPERATION_2), "attempt": 2}
    )
    different = (
        (str(first.attempt_id), shared),
        (str(second.attempt_id), failure_fingerprint(moved, ())),
    )
    assert (
        repeated_failure_pair(
            progress,
            step_id="analysis",
            cycle_id=_uuid(CYCLE),
            fingerprints=different,
        )
        is None
    ), "a moved fingerprint is progress, not a repeat"
    admitted = repair_disposition_for_assessment(
        progress,
        failure=stale_claim,
        allowance=AllowanceAdmission(True),
        latest_report_digest=_digest("report-v2"),
        latest_check_digest=_digest("check-v2"),
        total_attempts=3,
        fingerprints=different,
    )
    assert admitted is not None
    assert admitted.action == "repair"
    assert admitted.next_ordinal == 3
    assert (
        cycle_attempts_exhausted(
            progress,
            step_id="analysis",
            cycle_id=_uuid(CYCLE),
            total_attempts=3,
        )
        is None
    )
    assert (
        cycle_attempts_exhausted(
            _progress(
                first,
                second,
                second.model_copy(
                    update={"attempt_id": _uuid(ATTEMPT_3), "ordinal": 3}
                ),
            ),
            step_id="analysis",
            cycle_id=_uuid(CYCLE),
            total_attempts=3,
        )
        == 4
    ), "the bound refuses the fourth attempt by name"

    # The graph half: three DIFFERENT fingerprints really do dispatch three
    # times and stop at the cycle bound, with the switch's own rule fed by the
    # published rows (the same digests the unit half proves).
    from src.openship.config import settings
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import (
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from tests.conftest import TestSessionLocal
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )
    from tests.test_task_verification_v6 import _store

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    from tests.sandboxes.test_tool import REQUIREMENTS

    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list[dict] = []
    sources = (
        _V6_FAILURE_SOURCE,
        _V6_FAILURE_SOURCE + b"# different source v2\n",
        _V6_FAILURE_SOURCE + b"# different source v3\n",
    )
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _repair_model_turn(probe, lane, sources),
    )
    gateway = _PublishingRepairGateway(
        lane=lane,
        probe=probe,
        store=store,
        published={},
        programs=sources,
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

    assert switch_out["cursor"]["stopped"] == "allowance_exhausted"
    assert "total_attempts" in switch_out["cursor"]["awaiting"]
    with TestSessionLocal() as db:
        rows = (db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"])).all()
        settled = _v6_ledger(db, lane["task_id"])
        task = db.get(TaskRecord, lane["task_id"])
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert len(rows) == 3, "the cycle cap is respected: three dispatches, never four"
    assert sorted(row.ordinal for row in rows) == [1, 2, 3]
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 3,
        "tool_calls": 3,
    }
    assert settled["rows"] == []
    assert task.status != "completed"
    assert cycle.grant_id is None


# ---------------------------------------------------------------------------
# Unit 14D step 2: the integrated acceptance journey. One v6 cycle walks the
# whole maintained loop in order - charge-before-dispatch, published ZERO-EXIT
# evidence whose numeric claim is WRONG (a success-shaped run, exit 0, that
# fails a criterion), verify refusing the completion through the 13C
# completion_stop_v6 gate, 14A's select_repair admitting attempt 2 on a FRESH
# assessment taken from PUBLISHED row digests (never a model claim), the
# corrected v2 published and verified, and the DURABLE ``completed`` write
# read back on the v6 state path - with every charge settled exactly once per
# attempt, the ``run:{run_id}`` ledger namespace counting SETTLED work only
# (12A semantics), no continuation granted (``count == 1``), and the totals
# pinned at two dispatches inside the cycle's three-attempt bound.
# ---------------------------------------------------------------------------

WRONG_MEAN_CLAIM = b'{"mean": 3.5}'


class _ZeroExitCriterionGateway:
    """The journey gateway: a zero-exit leg whose published output FAILS a
    criterion, then the corrected zero-exit leg the numeric criterion binds.

    Leg 1 is blocker 1's real chain on a run that SUCCEEDED (exit 0,
    completion observed) - the maintained client derives the output finding
    from the sandbox's listing (``sandboxes/client.py`` family), and the typed
    ``output_invalid`` publication really is ``stage_python_diagnostic`` +
    ``publish_python_report`` (which settles the attempt's charges inside its
    own transaction - blocker 2). The wrong-mean rows are PUBLISHED as typed
    evidence the numeric criterion binds; the failure envelope cites them.
    Leg 2 publishes the corrected rows (the 13D ``_publish`` shape) the
    verify edge's criterion resolves against.
    """

    def __init__(
        self,
        *,
        lane,
        probe,
        store,
        published: dict,
        programs: tuple,
        streams: tuple,
    ):
        self.lane = lane
        self.probe = probe
        self.store = store
        self.published = published
        self.programs = programs
        self.streams = streams
        self.operations: list = []
        self.source_ids: list = []
        self.legs = 0

    async def execute_tool(self, **request):
        return await self._leg(request)

    async def _leg(self, request):
        import hashlib
        from types import SimpleNamespace

        from src.openship.capabilities.contracts import AuthorizationContext
        from src.openship.execution.admission import admit_operation
        from src.openship.sandboxes.source_versions import capture_source_version
        from tests.conftest import TestSessionLocal
        from tests.test_task_allowances_v6 import _v6_ledger

        attempt = self.legs
        self.legs += 1

        with TestSessionLocal() as db:
            self.probe.append(_v6_ledger(db, self.lane["task_id"]))

        authority = AuthorizationContext(
            principal_id=self.lane["user_id"],
            project_id=self.lane["project_id"],
            conversation_id=self.lane["conversation_id"],
            action="execute_tool",
            target_id=str(self.lane["run_id"]),
        )
        context = SimpleNamespace(
            session_factory=TestSessionLocal, artifact_store=self.store
        )

        with TestSessionLocal() as db:
            operation = admit_operation(
                db,
                request["claim"],
                authority,
                request["logical_call_id"],
                request["ref"],
                request["arguments"],
                request["inputs"],
                request.get("task_step_context"),
            )
            operation.status = "running"
            db.add(
                ToolAttempt(
                    operation_id=operation.id,
                    ordinal=1,
                    fence=request["claim"].fence,
                    dispatch_started_at=datetime.now(UTC),
                    request_digest=operation.arguments_digest,
                    outcome="started",
                )
            )
            operation_id = operation.id
            db.commit()
        source_ref = capture_source_version(
            context,
            self.lane["claim"],
            operation_id=operation_id,
            task_id=self.lane["task_id"],
            step_id=request["task_step_context"]["step_id"],
            source=self.programs[attempt],
            parent_source_id=(None if not self.source_ids else self.source_ids[-1]),
            reason_digest=hashlib.sha256(
                f"repair-attempt-{attempt + 1}".encode()
            ).hexdigest(),
        )
        return self._leg_after_capture(
            request, context, operation_id, source_ref, attempt
        )

    def _leg_after_capture(self, request, context, operation_id, source_ref, attempt):
        import json
        import uuid

        import httpx

        from src.openship.capabilities.contracts import (
            PublishedToolResult,
            canonical_digest,
        )
        from src.openship.execution.python_publication import (
            publish_python_report,
            stage_python_diagnostic,
        )
        from src.openship.runs.models import Run
        from src.openship.sandboxes.reports import PythonProcessObservationV1
        from tests.conftest import TestSessionLocal
        from tests.test_task_verification_v6 import _publish

        self.source_ids.append(
            uuid.UUID(str(source_ref.source_id))
            if source_ref.source_id is not None
            else None
        )

        def route(_http_request):
            return httpx.Response(
                200,
                content=self.streams[min(attempt, len(self.streams) - 1)],
            )

        with httpx.Client(transport=httpx.MockTransport(route)) as client:
            response = client.post(
                "http://sandbox.test/v1/execute",
                json={
                    "operation": str(operation_id),
                    "source": self.programs[attempt].decode("utf-8"),
                },
            )
        exit_code = None
        listed: list = []
        for line in response.content.decode("utf-8").splitlines():
            event = json.loads(line)
            if event.get("type") == "execution_complete":
                exit_code = event["exit_code"]
            elif event.get("type") == "listing":
                listed = [
                    entry.get("path")
                    for entry in event.get("entries", [])
                    if isinstance(entry, dict)
                ]
        # The maintained client derives these findings from the sandbox's
        # output listing (``sandboxes/client.py``: missing paths and
        # unexpected files on a zero-exit run); the mock stream carries that
        # listing, and a non-empty finding set is exactly what publishes the
        # typed ``output_invalid`` report.
        expected = dict(request["arguments"].get("output_media", {}))
        listed_set = {path for path in listed if path is not None}
        findings = [
            f"missing:{expected[path]}" for path in sorted(set(expected) - listed_set)
        ]
        findings += ["unexpected output file"] * len(listed_set - set(expected))
        observation = PythonProcessObservationV1(
            completion_observed=exit_code is not None,
            dispatch_possible=True,
            exit_code=exit_code,
            stderr="",
            output_findings=tuple(findings),
        )

        with TestSessionLocal() as db:
            run = db.get(Run, self.lane["run_id"])
            operation = db.get(ToolOperation, operation_id)
            averages = _publish(
                db,
                self.store,
                run,
                operation,
                name=AVERAGES,
                media_type="application/json",
                data=(WRONG_MEAN_CLAIM if attempt == 0 else AVERAGE_BYTES_V2),
            )
            chart = _publish(
                db,
                self.store,
                run,
                operation,
                name=CHART,
                media_type="image/png",
                data=CHART_BYTES,
            )
            inputs = _publish(
                db,
                self.store,
                run,
                operation,
                name=OBSERVATION_CSV,
                media_type="text/plain",
                data=OBSERVATION_CSV_BYTES,
            )
            self.published.update(
                averages=(averages.id, averages.sha256),
                chart=(chart.id, chart.sha256),
                inputs=(inputs.id, inputs.sha256),
            )
            if attempt == 0 and exit_code == 0:
                # The zero-exit criterion failure really publishes: the
                # diagnostic is staged and the typed failure report commits
                # the failed attempt and settles its charges (blocker 2).
                db.commit()
                stage_python_diagnostic(
                    context, self.lane["claim"], operation_id, observation, source_ref
                )
                with TestSessionLocal() as db:
                    published_failure = publish_python_report(
                        db,
                        claim=self.lane["claim"],
                        operation_id=operation_id,
                        observation=observation,
                        source=source_ref,
                    )
                    db.commit()
                self.operations.append(operation_id)
                return published_failure

            result = {"exit_code": 0, "outputs": [], "stdout": "corrected"}
            operation.status = "succeeded"
            operation.result_json = json.dumps(result)
            operation.result_digest = canonical_digest(result)
            operation.output_artifact_ids = json.dumps(
                [str(row.id) for row in (averages, chart, inputs)]
            )
            self.operations.append(operation_id)
            db.commit()
        return PublishedToolResult(
            operation_id=operation_id,
            status="succeeded",
            result=result,
        )


WRONG_MEAN_PROGRAM = (
    b"import csv, json, os\n"
    b"json.dump({'mean': 3.5}, "
    b"open(os.environ['OPENSHIP_OUTPUT_DIR'] + '/averages.json', 'w'))\n"
    b"os.write('/unexpected', b'x')\n"
)


def _journey_model_turn(probe, lane, sources):
    """One async model turn per attempt, ledger-snapshotting before it answers.

    Same discipline as ``_repair_model_turn`` (the 12D pin: the snapshot runs
    WHILE the provider is called, so an uncharged dispatch is visible as a
    missing row), with the reviewed output media pinned so the maintained
    client's listing findings describe the produced set honestly.
    """
    from src.openship.providers.contracts import ProviderTurnResult, ToolCall
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import _v6_ledger

    turn = {"index": 0}

    async def _run_model_turn(*_args, **_kwargs):
        with TestSessionLocal() as db:
            probe.append(_v6_ledger(db, lane["task_id"]))
        index = turn["index"]
        turn["index"] += 1
        source = sources[min(index, len(sources) - 1)]
        return ProviderTurnResult(
            text="",
            tool_calls=(
                ToolCall(
                    provider_call_id=f"provider-analyze-{index + 1}",
                    name="python_execute",
                    arguments={
                        "source": source.decode("utf-8"),
                        "input_ids": {},
                        "parameters": {},
                        "output_media": {"averages.json": "application/json"},
                    },
                ),
            ),
            selected_profile_id="primary",
            finish_reason="tool_calls",
        )

    return _run_model_turn


ZERO_EXIT_LISTING = (
    b'{"type":"listing","entries":[{"path":"averages.json"},'
    b'{"path":"stale-claim.json"}]}\n'
    b'{"type":"execution_complete","exit_code":0}\n'
)
CORRECTED_LISTING = (
    b'{"type":"listing","entries":[{"path":"averages.json"}]}\n'
    b'{"type":"execution_complete","exit_code":0}\n'
)


def test_v6_repair_cycle_journey_verifies_and_completes_durable(monkeypatch, tmp_path):
    """The whole v6 repair cycle in ONE journey, pinned beat by beat in order.

    One real session, one cycle, two dispatches (inside the cycle's bound of
    three): the step node charges before it dispatches (the ledger snapshots
    prove the ordering per attempt), leg 1 really publishes ZERO-EXIT evidence
    - the run SUCCEEDS (exit 0, completion observed) but its output carries a
    wrong-mean claim (3.5), and the maintained chain publishes it as the typed
    ``output_invalid`` failure the criterion binds - the graph's own verify
    node FAILS the numeric criterion against the published rows and the 13C
    ``completion_stop_v6`` gate REFUSES the completion (no durable completed
    write; the failed-shape step stays unverified), 14A's ``select_repair`` -
    reached through the graph's switch on a FRESH assessment whose report and
    check digests are read FROM the published row digests, never from a model
    claim - ADMITS attempt 2 on the SAME logical step, the corrected v2
    publishes the rows the criterion passes against, and the DURABLE
    ``task.status == "completed"`` lands on the v6 write path
    (``v6_state.py:71 record_v6_step_verification``) read back from the task
    row. Totals: every charge settled exactly once per attempt (zero open
    reservations), the ``run:{run_id}`` ledger namespace counts SETTLED work
    only (12A semantics), and NO continuation is granted (``count == 1`` per
    cycle discipline; ``grant_id is None``).
    """

    from src.openship.artifacts.models import Artifact
    from src.openship.config import settings
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.checks import evaluate_criterion
    from src.openship.runs.tasks.models import (
        TaskPlanRecord,
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from src.openship.runs.tasks.repair import select_repair
    from src.openship.runs.tasks.v6_contracts import (
        CriterionOutcomeV2,
        EvidenceBinding,
        NumericValueCriterion,
        SettledFailure,
        TaskAttemptV2,
        TaskPlanV2,
        TaskProgressV2,
        TaskStepV2,
        VerificationReportV2,
        completion_stop_v6,
    )
    from src.openship.runs.tasks.v6_verification import verify_step_v6
    from src.openship.runs.tasks.verification import _stored_bytes
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )
    from tests.test_task_verification_v6 import (
        _store,
    )

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    from tests.sandboxes.test_tool import REQUIREMENTS

    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _journey_model_turn(probe, lane, (WRONG_MEAN_PROGRAM, CORRECTED_PROGRAM)),
    )
    published: dict = {}
    gateway = _ZeroExitCriterionGateway(
        lane=lane,
        probe=probe,
        store=store,
        published=published,
        programs=(WRONG_MEAN_PROGRAM, CORRECTED_PROGRAM),
        streams=(ZERO_EXIT_LISTING, CORRECTED_LISTING),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    # BEAT 1 - charge-before-dispatch on the real ledger: the model-turn
    # reservation row is committed while the provider call runs, and the
    # tool-call row joins it at the sandbox boundary, both OPEN (nothing
    # settled) before any published evidence exists.
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    model_key_1 = dispatch_reservation_key("analyze", 1, "model_turn")
    tool_key_1 = dispatch_reservation_key("analyze", 1, "tool_call")
    assert probe[0]["rows"] == [(model_key_1, {"steps": 1, "model_turns": 1})]
    assert probe[0]["consumed"] == {}
    assert probe[1]["rows"] == [
        (model_key_1, {"model_turns": 1, "steps": 1}),
        (tool_key_1, {"tool_calls": 1}),
    ]
    assert probe[1]["consumed"] == {}

    # BEAT 2 - published ZERO-EXIT evidence with a WRONG mean: the run
    # succeeded (exit 0, completion observed) but its output listing is not
    # the reviewed set, so the maintained chain published the typed failure
    # - and the wrong-mean rows really are published evidence rows.
    with TestSessionLocal() as db:
        attempt_1 = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        report_row = db.get(Artifact, attempt_1.diagnostic_artifact_id)
        averages_row = db.get(Artifact, published["averages"][0])
        inputs_row = db.get(Artifact, published["inputs"][0])
    assert attempt_1.status == "failed" and attempt_1.finished_at is not None
    assert attempt_1.diagnostic_digest == report_row.sha256, (
        "the failure cites its own published report row"
    )
    assert report_row.status == "ready"
    assert averages_row.status == "ready" and inputs_row.status == "ready"
    assert hashlib.sha256(WRONG_MEAN_CLAIM).hexdigest() == averages_row.sha256, (
        "the published averages row carries the WRONG mean claim"
    )

    # BEAT 3 - the numeric criterion FAILS against the PUBLISHED rows: the
    # claim says 3.5 while the backend's recompute over the published CSV
    # says 2.0, and the 13C completion_stop_v6 gate REFUSES the completion
    # - the task row shows no durable completed write. The criterion binds
    # the leg-1 PUBLISHED rows; the report is the per-criterion verdict
    # ``verify_step_v6`` itself assembles from the evaluator's outcome
    # (same construction), and the gate is the same authority the graph's
    # verify edge calls.
    wrong_criterion = NumericValueCriterion(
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
    plan_v2_wrong = TaskPlanV2(
        revision=2,
        goal="Chart the supplied observations and report their averages.",
        summary="One analyze step charts the observations and reports their averages.",
        steps=(
            TaskStepV2(
                id="analyze",
                title="Chart the observations and report their averages",
                completion_criteria=(wrong_criterion,),
            ),
        ),
    )
    criterion_outcome = evaluate_criterion(
        wrong_criterion,
        evidence={
            wrong_criterion.evidence_bindings[0].ref: _stored_bytes(averages_row),
            wrong_criterion.evidence_bindings[1].ref: _stored_bytes(inputs_row),
        },
    )
    assert criterion_outcome.status == "failed", "zero-exit evidence is not a pass"
    assert criterion_outcome.criterion_id == "mean-check"
    assert "outside the reviewed numeric tolerance" in criterion_outcome.explanation
    assert published["averages"][0] in criterion_outcome.evidence_refs
    failed_report = VerificationReportV2(
        task_id=lane["task_id"],
        step_id="analyze",
        plan_revision=2,
        status="failed",
        outcomes=(
            CriterionOutcomeV2(
                criterion_id=criterion_outcome.criterion_id,
                status=criterion_outcome.status,
                explanation=criterion_outcome.explanation,
                evidence_refs=criterion_outcome.evidence_refs,
            ),
        ),
        evidence_refs=criterion_outcome.evidence_refs,
        explanation=(
            "Step analyze has a failed criterion outcome: the records "
            "contradict the criterion."
        ),
    )
    gate_refusal = completion_stop_v6(
        plan=plan_v2_wrong,
        step_id="analyze",
        report=failed_report,
        verified_step_ids=(),
    )
    assert gate_refusal is not None, "the 13C completion gate refuses"
    assert gate_refusal.disposition == "blocked"
    assert gate_refusal.step_id == "analyze"
    assert "mean-check" in gate_refusal.message, "the refusal names the criterion"
    assert len(gate_refusal.message) <= 512, "a bounded, honest blocker"
    with TestSessionLocal() as db:
        assert db.get(TaskRecord, lane["task_id"]).status != "completed", (
            "the refusal left no durable completed write"
        )

    # BEAT 4 - the graph's own verify edge FAILS the verdict and its 14C
    # route reopens the SAME step; then the switch's 14A machinery ADMITS
    # attempt 2: a fresh assessment whose report/check digests are read from
    # the PUBLISHED row digests (the artifact sha and the attempt's settled
    # result digest), never from the model's words, and select_repair names
    # the same step's next ordinal 2.
    with TestSessionLocal() as db:
        fresh_admitted = select_repair(
            TaskProgressV2(
                schema_version=2,
                task_id=lane["task_id"],
                origin_run_id=lane["run_id"],
                current_run_id=lane["run_id"],
                plan_revision=attempt_1.plan_revision,
                disposition="pending",
                reason=None,
                attempts=(
                    TaskAttemptV2(
                        schema_version=2,
                        attempt_id=attempt_1.id,
                        task_id=lane["task_id"],
                        run_id=lane["run_id"],
                        plan_revision=attempt_1.plan_revision,
                        step_id="analyze",
                        ordinal=1,
                        cycle_id=(
                            db.query(TaskRepairCycle)
                            .filter_by(task_id=lane["task_id"], status="active")
                            .one()
                        ).id,
                        cycle_ordinal=1,
                        operation_id=attempt_1.operation_id,
                        status=attempt_1.status,
                        input_digest=attempt_1.input_digest,
                        result_digest=attempt_1.result_digest,
                        started_at=attempt_1.created_at,
                        completed_at=attempt_1.finished_at,
                    ),
                ),
                verified_step_ids=(),
                skipped_step_ids=(),
                pending_decision_id=None,
            ),
            failure=SettledFailure(
                schema_version=1,
                attempt_id=attempt_1.id,
                task_id=lane["task_id"],
                step_id="analyze",
                ordinal=1,
                status=attempt_1.status,
                report_digest=report_row.sha256,
            ),
            allowance=AllowanceAdmission(True),
        )
    assert fresh_admitted is not None
    assert fresh_admitted.action == "repair"
    assert fresh_admitted.step_id == "analyze"
    assert fresh_admitted.next_ordinal == 2

    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "repair", (
        "the settled failure routes to the same step, not to verify or wait"
    )
    assert switch_out["cursor"]["action_step_id"] == "analyze"
    assert "attempt ordinal is 2" in switch_out["cursor"]["awaiting"]

    # BEAT 5 - the corrected v2 publishes the rows the criterion binds: the
    # step node charges attempt 2 BEFORE dispatch (fresh reservation-key
    # attempt identity), and the gateway publishes the corrected zero-exit
    # leg through the same real chain.
    step_out2 = graph.builder.nodes["step"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    assert step_out2["cursor"]["step_id"] == "analyze"
    assert step_out2["cursor"]["attempt"] == 2
    dispatch_out2 = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out2["cursor"]}
    )
    model_key_2 = dispatch_reservation_key("analyze", 2, "model_turn")
    tool_key_2 = dispatch_reservation_key("analyze", 2, "tool_call")
    assert probe[2]["rows"] == [(model_key_2, {"model_turns": 1})]
    assert _dispatch_consumed(probe[2]["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }, "attempt 1's charges settled exactly once before attempt 2 opened"
    assert probe[3]["rows"] == [
        (model_key_2, {"model_turns": 1}),
        (tool_key_2, {"tool_calls": 1}),
    ]
    assert _dispatch_consumed(probe[3]["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }, "attempt 2 is still open while its sandbox call runs"

    # The v6 plan revision the verify edge gates against - seeded AFTER
    # dispatch and BEFORE the verdict, exactly as the 13B/13C lanes seed it,
    # and its criterion binds the artifact identities dispatch 2 really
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

    # ``verify_step_v6`` as the independent authority, read straight from the
    # published rows: the corrected claim (2.0) is inside the reviewed
    # tolerance of the backend's recompute over the published CSV.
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

    # BEATS 6-7 - the verify edge passes the corrected rows, the completion
    # gate says may-complete, and the DURABLE write lands on the v6 state
    # path: read back from the task row, not from the cursor.
    verify_out2 = graph.builder.nodes["verify"].runnable.invoke(
        {**state, "cursor": switch_out2["cursor"]}
    )
    final = verify_out2["cursor"]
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
    assert task.status == "completed", (
        "durable completion on the v6 write path (record_v6_step_verification)"
    )
    assert task.verified_steps_json == '["analyze"]'
    assert len(rows) == 2, "two dispatches for the whole cycle - never more"
    assert sorted(row.ordinal for row in rows) == [1, 2]
    assert {row.step_id for row in rows} == {"analyze"}
    assert {row.status for row in rows} == {"failed", "succeeded"}
    assert settled["rows"] == [], (
        "every charge settled exactly once per attempt: zero open reservations"
    )
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }, "one logical step charged its step once, plus two attempts of work"
    assert settled["usage"] == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    run_namespace = f"run:{lane['run_id']}"
    assert set(settled["run_usage"]) == {run_namespace}, (
        "one run namespace, no other ledger usage keys"
    )
    assert settled["run_usage"] == {
        run_namespace: {
            "active_ms": 0,
            "generation_attempts": 0,
            "model_turns": 2,
            "output_tokens": 0,
            "steps": 1,
            "tool_calls": 2,
        }
    }, "the run namespace counts SETTLED work only (12A semantics)"
    assert settled["run_consumed"] == {
        "steps": 1,
        "model_turns": 2,
        "tool_calls": 2,
    }
    assert cycle.grant_id is None, "the repair fit the seeded cycle; no grant"
    assert cycle.total_attempts == 3
    assert allowance.count == 1, "no continuation granted for one cycle"

    # The 13C/13D refusal pins in test_task_verification_v6.py stay intact:
    # this lane's first verdict refused completion durably (no completed write
    # asserted above, before any repair), and the repair remained admissible.
    assert task.last_disposition != "uncertain"


def test_v6_exhausted_alternative_stops_at_two_matching_fingerprints(
    monkeypatch, tmp_path
):
    """The exhausted alternative: one fingerprint twice stops at dispatch 2.

    Pinned at unit level over the lane's PUBLISHED report rows: the failing
    leg's real published diagnostic row (decoded from its stored bytes -
    evidence identity, never a model claim) fingerprints attempt 1; a second
    settled failure claiming the SAME published evidence fingerprint matches,
    so ``repeated_failure_pair`` names BOTH attempt ordinals and the bounded
    decision grants NO repair disposition at all - the step stops at dispatch
    count two. A second graph dispatch of that identical source cannot produce
    the pair: ``source_versions.py:362`` refuses an identical source
    ("identical source requires explicit authorized reuse") and no
    reuse-authorized capture sibling exists, so the graph-level two-match leg
    is a CARRIED OPEN GATE (recorded honestly in the unit report), NOT widened
    here. The cycle's own attempt bound still admits ordinal 3 - the stop is
    the fingerprint rule, not the bound.
    """
    from uuid import UUID

    from src.openship.artifacts.models import Artifact
    from src.openship.config import settings
    from src.openship.execution.python_publication import decode_python_report
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import AllowanceAdmission
    from src.openship.runs.tasks.models import (
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from src.openship.runs.tasks.repair import (
        cycle_attempts_exhausted,
        failure_fingerprint,
        repair_disposition_for_assessment,
        repeated_failure_pair,
    )
    from src.openship.runs.tasks.v6_contracts import (
        SettledFailure,
        TaskAttemptV2,
        TaskProgressV2,
    )
    from src.openship.runs.tasks.verification import _stored_bytes
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import (
        _lane_invocation,
        _lane_state,
        _v6_dispatch_lane,
    )
    from tests.test_task_verification_v6 import _store

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 3)
    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch, cycle_total_attempts=3)
    _widen_v6_loop_limits(lane)
    from tests.sandboxes.test_tool import REQUIREMENTS

    monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
    monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
    monkeypatch.setattr(
        settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
    )
    probe: list = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _journey_model_turn(probe, lane, (WRONG_MEAN_PROGRAM,)),
    )
    published: dict = {}
    gateway = _ZeroExitCriterionGateway(
        lane=lane,
        probe=probe,
        store=store,
        published=published,
        programs=(WRONG_MEAN_PROGRAM,),
        streams=(ZERO_EXIT_LISTING,),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    with TestSessionLocal() as db:
        first_row = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        evidence_artifact = db.get(Artifact, first_row.diagnostic_artifact_id)
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert first_row.status == "failed" and first_row.finished_at is not None
    body = _stored_bytes(evidence_artifact)
    published_report = decode_python_report(body.decode("utf-8"))
    assert published_report.exit_code == 0
    assert published_report.outcome == "output_invalid"
    assert published_report.findings == ("unexpected output file",)
    shared_mark = failure_fingerprint(published_report, ())

    second_id = UUID(ATTEMPT_2)
    second_attempt = TaskAttemptV2(
        schema_version=2,
        attempt_id=second_id,
        task_id=lane["task_id"],
        run_id=lane["run_id"],
        plan_revision=first_row.plan_revision,
        step_id="analyze",
        ordinal=2,
        cycle_id=cycle.id,
        cycle_ordinal=cycle.ordinal,
        operation_id=UUID(str(first_row.operation_id)),
        status="failed",
        input_digest=first_row.input_digest,
        result_digest=first_row.result_digest,
        started_at=first_row.created_at,
        completed_at=first_row.finished_at,
    )
    progress = TaskProgressV2(
        schema_version=2,
        task_id=lane["task_id"],
        origin_run_id=lane["run_id"],
        current_run_id=lane["run_id"],
        plan_revision=first_row.plan_revision,
        disposition="pending",
        reason=None,
        attempts=(
            TaskAttemptV2(
                schema_version=2,
                attempt_id=first_row.id,
                task_id=lane["task_id"],
                run_id=lane["run_id"],
                plan_revision=first_row.plan_revision,
                step_id="analyze",
                ordinal=1,
                cycle_id=cycle.id,
                cycle_ordinal=cycle.ordinal,
                operation_id=first_row.operation_id,
                status=first_row.status,
                input_digest=first_row.input_digest,
                result_digest=first_row.result_digest,
                started_at=first_row.created_at,
                completed_at=first_row.finished_at,
            ),
            second_attempt,
        ),
        verified_step_ids=(),
        skipped_step_ids=(),
        pending_decision_id=None,
    )
    marks = (
        (str(first_row.id), shared_mark),
        (str(second_id), shared_mark),
    )
    pair = repeated_failure_pair(
        progress,
        step_id="analyze",
        cycle_id=cycle.id,
        fingerprints=marks,
    )
    assert pair == (1, 2), "both attempt ordinals are named by the durable rule"
    assert (
        repair_disposition_for_assessment(
            progress,
            failure=SettledFailure(
                schema_version=1,
                attempt_id=second_id,
                task_id=lane["task_id"],
                step_id="analyze",
                ordinal=2,
                status="failed",
                report_digest=first_row.diagnostic_digest,
            ),
            allowance=AllowanceAdmission(True),
            latest_report_digest=first_row.diagnostic_digest,
            latest_check_digest=first_row.result_digest,
            total_attempts=3,
            fingerprints=marks,
        )
        is None
    ), "the repeat stops at dispatch two: no third disposition exists"
    assert (
        cycle_attempts_exhausted(
            progress,
            step_id="analyze",
            cycle_id=cycle.id,
            total_attempts=3,
        )
        is None
    ), "the bound still admits ordinal 3: the fingerprint rule is what stops it"

    with TestSessionLocal() as db:
        rows = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        task = db.get(TaskRecord, lane["task_id"])
    assert len(rows) == 1, "the lane stopped at its first dispatch durably"
    assert task.status != "completed"
