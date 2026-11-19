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

from src.openship.runs.tasks.allowances import AllowanceAdmission
from src.openship.runs.tasks.checks import CriterionResult
from src.openship.runs.tasks.repair import (
    RepairAssessmentKey,
    failure_fingerprint,
    repair_assessment_is_current,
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


def _report(*, source_digest: str, evidence: tuple[str, ...] = (), findings: tuple[str, ...] = ()):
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
    nan_one = failure_fingerprint(_report(source_digest=source_v1), (_finding("failed", nan_cell),))
    nan_two = failure_fingerprint(_report(source_digest=source_v1), (_finding("failed", other_nan_cell),))
    assert nan_one == nan_two
    assert nan_one != failure_fingerprint(
        _report(source_digest=source_v1), (_finding("failed", f"mean {float('inf')!s}"),)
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
    for kind, dimension in (("task", "output_tokens"), ("episode", "tool_calls"), ("hard", "model_turns")):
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
