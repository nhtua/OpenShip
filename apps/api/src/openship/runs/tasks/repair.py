"""Bounded repair decisions read from durable records only.

Every function here is pure over the records a v6 lane leaves behind:
``TaskProgressV2`` attempt rows, published ``PythonExecutionReportV1`` rows
from the blocker-1 chain, and criterion outcomes. Nothing mutates the
database, calls the model, or dispatches anything - 14B wires the graph,
14C owns the attempt bound, and Task 15 owns the recovery choice for
failures that were never settled.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, ValidationError

from ...capabilities.contracts import SHA256_PATTERN, FrozenModel, canonical_json
from ...sandboxes.reports import PythonExecutionReportV1
from .allowances import AllowanceAdmission
from .checks import CriterionResult
from .v6_contracts import (
    RepairDisposition,
    SettledFailure,
    TaskProgressV2,
)

_BLOCKER_KINDS = frozenset({"task", "episode", "hard"})
_SETTLED_FAILURE_STATUSES = frozenset({"failed", "interrupted"})
_TRACE_FILE_LINE_RE = re.compile(r'File "[^"\n]+", line \d+')
_SHA256_RE = re.compile(SHA256_PATTERN)


class RepairAssessmentKey(FrozenModel):
    """One assessment slot, bound stage-for-stage to durable digests.

    A verdict may only be read back while every digest it was taken under
    still matches the latest settled attempt's records: a key with a missing
    or lagging report/check digest is not assessable at all, so stale
    evidence can neither match a new attempt nor carry a cached verdict.
    """

    schema_version: Literal[1] = 1
    stage: str = Field(min_length=1, max_length=32, pattern=r"^[a-z][a-z_]{0,31}$")
    task_digest: str = Field(pattern=SHA256_PATTERN)
    plan_digest: str = Field(pattern=SHA256_PATTERN)
    attempt_digest: str = Field(pattern=SHA256_PATTERN)
    source_digest: str = Field(pattern=SHA256_PATTERN)
    input_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    report_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    check_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    evidence_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)


def _canonical_value(value: Any) -> Any:
    """Canonicalize records for hashing; non-finite floats become sentinels.

    A digest is an identity, so it must not depend on Python float equality
    (``nan != nan``): NaN and infinities are mapped to canonical strings
    before the JSON digest, and any value JSON cannot represent that is not
    one of those sentinels fails loudly in ``canonical_json``.
    """
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _canonical_value(item) for key, item in value.items()}
    raise ValueError(f"cannot canonicalize {type(value).__name__} for a digest")


def failure_fingerprint(
    report: PythonExecutionReportV1,
    findings: tuple[CriterionResult, ...],
) -> str:
    """Evidence identity of one failure: report content + sorted outcomes.

    Deliberately excludes per-attempt identity (operation, attempt ordinal):
    two settled attempts that published the same failure evidence share one
    fingerprint, which is how a repeated failure is detected. A changed
    source or input digest changes it, so stale evidence cannot masquerade
    as fresh. The digest is over the canonicalized, sorted finding cells -
    never over Python float equality.
    """
    identity = _canonical_value(
        {
            "task_id": str(report.task_id) if report.task_id is not None else None,
            "step_id": report.step_id,
            "outcome": report.outcome,
            "source_digest": report.source_digest,
            "report_findings": sorted(report.findings),
            "evidence_refs": sorted(report.evidence_refs),
        }
    )
    cells = sorted(
        canonical_json(
            [
                result.criterion_id,
                result.status,
                _canonical_value(result.explanation),
                sorted(str(ref) for ref in result.evidence_refs),
            ]
        ).decode("utf-8")
        for result in findings
    )
    payload = canonical_json({"identity": identity, "findings": cells})
    return hashlib.sha256(payload).hexdigest()


def no_progress_signature(
    report: PythonExecutionReportV1,
    *,
    input_digests: tuple[str, ...],
) -> str | None:
    """Normalized early-stop signature for a settled Python exception.

    Hashes task/step, canonical input digests, outcome, exit code, exception
    type, and sanitized exception message while excluding source/version IDs,
    filenames, line numbers, and per-attempt/op identities. Returns ``None``
    when required diagnostic facts are missing or unavailable. Use only for
    early stop, never for evidence reuse or authority.
    """
    if (
        not report.completion_observed
        or report.exit_code is None
        or report.outcome != "python_exception"
        or report.task_id is None
        or not report.step_id
        or not report.diagnostics.diagnostics_available
    ):
        return None
    exc_type = report.diagnostics.exception_type
    exc_message = report.diagnostics.exception_message
    if not exc_type or not exc_type.strip() or exc_message is None:
        return None
    sanitized_message = _TRACE_FILE_LINE_RE.sub(
        'File "<file>", line <line>', exc_message.strip()
    )
    payload = canonical_json(
        {
            "task_id": str(report.task_id),
            "step_id": report.step_id,
            "input_digests": sorted(input_digests),
            "outcome": report.outcome,
            "exit_code": report.exit_code,
            "exception_type": exc_type.strip(),
            "exception_message": sanitized_message,
        }
    )
    return hashlib.sha256(payload).hexdigest()


def repair_assessment_is_current(
    key: RepairAssessmentKey,
    *,
    latest_report_digest: str | None,
    latest_check_digest: str | None,
    latest_plan_digest: str | None = None,
    latest_source_digest: str | None = None,
    latest_evidence_digest: str | None = None,
) -> bool:
    """May the verdict under this key be read back at all?

    Only while the key's report and check digests (plus any supplied canonical
    plan, source, and evidence digests) exist and still equal the latest
    settled attempt's. A missing or lagging digest is refused - not a cached
    verdict for a stale attempt.
    """
    if (
        key.report_digest is None
        or key.check_digest is None
        or latest_report_digest is None
        or latest_check_digest is None
        or key.report_digest != latest_report_digest
        or key.check_digest != latest_check_digest
    ):
        return False
    if latest_plan_digest is not None and key.plan_digest != latest_plan_digest:
        return False
    if latest_source_digest is not None and key.source_digest != latest_source_digest:
        return False
    return not (
        latest_evidence_digest is not None
        and key.evidence_digest != latest_evidence_digest
    )


def _identity_digest(label: str) -> str:
    """Deterministic identity digest for a key slot with no stored digest.

    Task, plan revision and attempt identity are proven by their ids, not by
    stored content: their key slots bind the identity itself, so a key can
    never be compared across two different records. The staleness rule this
    feeds only ever compares the CONTENT slots (report and check).
    """
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def repeated_failure_pair(
    task: TaskProgressV2,
    *,
    step_id: str,
    cycle_id: UUID | None = None,
    fingerprints: tuple[tuple[str, str], ...],
) -> tuple[int, int] | None:
    """The ordinals of the two latest settled failures sharing one fingerprint.

    Counted from the task's DURABLE attempt rows - never in-memory counters or
    cursors. ``fingerprints`` maps attempt id to the evidence digest the caller
    computed with ``failure_fingerprint`` over that attempt's PUBLISHED rows;
    an attempt with no published evidence contributes nothing, so an
    unprovable pair never stops the repair. Only the two latest settled
    failures on this step inside this cycle are compared: they are the pair a
    further attempt would repeat, so equal digests mean no progress.
    """
    settled = sorted(
        (
            row
            for row in task.attempts
            if row.step_id == step_id
            and row.status in _SETTLED_FAILURE_STATUSES
            and row.completed_at is not None
            and (cycle_id is None or row.cycle_id == cycle_id)
        ),
        key=lambda row: row.ordinal,
    )
    if len(settled) < 2:
        return None
    latest, previous = settled[-1], settled[-2]
    marks = dict(fingerprints)
    latest_mark = marks.get(str(latest.attempt_id))
    previous_mark = marks.get(str(previous.attempt_id))
    if latest_mark is None or previous_mark is None or latest_mark != previous_mark:
        return None
    return (previous.ordinal, latest.ordinal)


def cycle_attempts_exhausted(
    task: TaskProgressV2,
    *,
    step_id: str,
    cycle_id: UUID | None = None,
    total_attempts: int,
) -> int | None:
    """The next ordinal the cycle's attempt bound no longer admits, else None.

    The bound is the admitted cycle's ``total_attempts`` (the config ceiling
    pinned when the cycle was opened): attempts inside one cycle for one step
    are counted from the durable attempt rows, so a crashed-and-resumed worker
    sees the same bound it would otherwise have double-run. ``None`` means the
    next attempt is still admissible; the ordinal returned is the one that is
    not - so the refusal can name the number it actually refused.
    """
    if type(total_attempts) is not int or total_attempts < 1:
        raise ValueError("the cycle attempt bound must be a positive integer")
    rows = [
        row
        for row in task.attempts
        if row.step_id == step_id and (cycle_id is None or row.cycle_id == cycle_id)
    ]
    if not rows:
        return None
    next_ordinal = max(row.ordinal for row in rows) + 1
    return next_ordinal if next_ordinal > total_attempts else None


def assessment_is_current_for_claim(
    task: TaskProgressV2,
    *,
    failure: SettledFailure,
    latest_report_digest: str | None,
    latest_check_digest: str | None,
    plan_digest: str | None = None,
    latest_plan_digest: str | None = None,
    source_digest: str | None = None,
    latest_source_digest: str | None = None,
    evidence_digest: str | None = None,
    latest_evidence_digest: str | None = None,
) -> bool:
    """Is the assessment under this claim still fresh at all?

    The key binds the claim's own published rows (its report digest and the
    check digest the attempt settled) and is read back through 14A's
    ``repair_assessment_is_current`` against the LATEST published digests. A
    claim whose evidence lags - a newer published report or check row exists -
    is not assessable, so the repair decision must not be taken from it at
    all. Unproven claims (no durable settled row) are never current.
    """
    attempt = next(
        (row for row in task.attempts if row.attempt_id == failure.attempt_id), None
    )
    if attempt is None or attempt.status not in _SETTLED_FAILURE_STATUSES:
        return False
    key = RepairAssessmentKey(
        schema_version=1,
        stage="repair",
        task_digest=_identity_digest(f"task:{task.task_id}"),
        plan_digest=plan_digest or _identity_digest(f"plan:{task.plan_revision}"),
        attempt_digest=_identity_digest(f"attempt:{attempt.attempt_id}"),
        source_digest=source_digest or _identity_digest(f"step:{attempt.step_id}"),
        input_digest=attempt.input_digest,
        report_digest=failure.report_digest,
        check_digest=attempt.result_digest,
        evidence_digest=evidence_digest,
    )
    return repair_assessment_is_current(
        key,
        latest_report_digest=latest_report_digest,
        latest_check_digest=latest_check_digest,
        latest_plan_digest=latest_plan_digest,
        latest_source_digest=latest_source_digest,
        latest_evidence_digest=latest_evidence_digest,
    )


def repair_disposition_for_assessment(
    task: TaskProgressV2,
    *,
    failure: SettledFailure,
    allowance: AllowanceAdmission,
    latest_report_digest: str | None,
    latest_check_digest: str | None,
    total_attempts: int,
    fingerprints: tuple[tuple[str, str], ...] = (),
    no_progress_signatures: tuple[tuple[str, str], ...] = (),
) -> RepairDisposition | None:
    """The whole bounded decision, in the order the switch asks it.

    The assessment must be fresh first (a stale claim grants no repair
    disposition and never reaches ``select_repair``), then the step must not
    already be repeating one failure fingerprint or no-progress signature,
    then the cycle's attempt bound must still admit the next ordinal. Only then
    does 14A's ``select_repair`` decide repair-or-allowance-refusal from the
    allowance ledger. ``None`` means no disposition: the caller says the
    bounded stop in words, and every leg here reads records only - nothing
    dispatches or charges.
    """
    if not assessment_is_current_for_claim(
        task,
        failure=failure,
        latest_report_digest=latest_report_digest,
        latest_check_digest=latest_check_digest,
    ):
        return None
    if (
        repeated_failure_pair(
            task,
            step_id=failure.step_id,
            fingerprints=fingerprints,
        )
        is not None
    ):
        return None
    if (
        no_progress_signatures
        and repeated_failure_pair(
            task,
            step_id=failure.step_id,
            fingerprints=no_progress_signatures,
        )
        is not None
    ):
        return None
    if (
        cycle_attempts_exhausted(
            task,
            step_id=failure.step_id,
            total_attempts=total_attempts,
        )
        is not None
    ):
        return None
    return select_repair(task, failure=failure, allowance=allowance)


def select_repair(
    task: TaskProgressV2,
    *,
    failure: SettledFailure,
    allowance: AllowanceAdmission,
) -> RepairDisposition | None:
    """Decide one bounded repair from durable records, or decline honestly.

    ``None`` means no repair disposition exists: the claim names no durable
    attempt row, or that row is not a settled failure (a denied, cancelled or
    possibly-run dispatch is Task 15's recovery choice, never auto-repair),
    or the step already verified. A blocked allowance reuses the exact
    ``evaluate_allowance`` outcome - blocker kind and limiting dimension are
    named, never fabricated. The repair action only names the same step's
    next ordinal; nothing is dispatched or charged here.
    """
    if failure.task_id != task.task_id:
        raise ValueError("the failure claim must name the task being progressed")
    attempt = next(
        (row for row in task.attempts if row.attempt_id == failure.attempt_id), None
    )
    if attempt is None:
        return None
    if attempt.step_id != failure.step_id or attempt.ordinal != failure.ordinal:
        raise ValueError(
            "the failure claim must match the durable attempt row it names"
        )
    if attempt.status not in _SETTLED_FAILURE_STATUSES or attempt.completed_at is None:
        return None
    if attempt.step_id in task.verified_step_ids:
        return None

    if not allowance.allowed:
        blocker = allowance.blocker
        dimension = allowance.dimension
        if blocker not in _BLOCKER_KINDS or dimension is None:
            raise ValueError(
                "a blocked allowance must carry the blocker kind and limiting dimension "
                "its evaluation already named"
            )
        return RepairDisposition(
            action="refuse",
            reason="allowance_exhausted",
            blocker=blocker,
            dimension=dimension,
            message=(
                f"Repair of step {attempt.step_id} is not admissible: "
                f"the {blocker} allowance is exhausted in the {dimension} dimension."
            )[:512],
        )

    same_step = [row for row in task.attempts if row.step_id == attempt.step_id]
    next_ordinal = max(row.ordinal for row in same_step) + 1
    return RepairDisposition(
        action="repair",
        step_id=attempt.step_id,
        next_ordinal=next_ordinal,
        message=(
            f"The settled failure on step {attempt.step_id} is admissible: "
            f"the same step's next attempt ordinal is {next_ordinal}."
        )[:512],
    )


def _decoded_step_ids(value: str | None) -> tuple[str, ...]:
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, ValueError):
        return ()
    return tuple(str(item) for item in decoded) if isinstance(decoded, list) else ()


def _plan_revision_of(payload: str | None) -> int | None:
    """The plan revision an exhaustion moment names, or None when unreadable."""
    try:
        task = json.loads(payload or "").get("task") or {}
        return int(task["plan_revision"])
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


def _emit_repair_exhausted(invocation, task_id: UUID) -> None:
    """Mint ONE public ``task.repair_exhausted`` moment in its own transaction.

    Exactly-once is the ledger's, not an in-memory flag: keyed by
    ``(run, plan revision)`` under the maintained conversation scope lock.
    """
    from ...events.schemas import TaskRepairExhaustedEvent
    from ...events.service import append_schema2_event
    from ..models import Event
    from ..service import _lock_active_conversation_scope
    from .contracts import TaskPlan
    from .models import TaskPlanRecord, TaskRecord
    from .v6_contracts import TaskPlanV2
    from .v6_projections import project_task_summary_v2
    from .verification import VerificationError

    with invocation.session_factory() as db:
        task = db.get(TaskRecord, task_id)
        if task is None:
            return
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one_or_none()
        )
        _lock_active_conversation_scope(
            db,
            user_id=invocation.claim.user_id,
            conversation_id=task.conversation_id,
        )
        # One native run extends across turns, so the exhaustion moment is
        # keyed by (run, plan revision): a cycle exhausted under a later plan
        # is a different moment the reader must still see.
        landed = any(
            _plan_revision_of(row[0]) == int(task.current_revision)
            for row in db.query(Event.payload)
            .filter(
                Event.conversation_id == task.conversation_id,
                Event.type == "task.repair_exhausted",
                Event.run_id == invocation.claim.run_id,
            )
            .all()
        )
        if not landed:
            summary = None
            if plan_row is not None:
                plan_is_v6 = True
                try:
                    TaskPlanV2.model_validate_json(plan_row.plan_json)
                except (TypeError, ValidationError):
                    plan_is_v6 = False
                if plan_is_v6:
                    summary = project_task_summary_v2(db, task_id=task_id)
                else:
                    try:
                        TaskPlan.model_validate_json(plan_row.plan_json)
                        summary = None
                    except (TypeError, ValidationError):
                        raise VerificationError(
                            "plan_invalid",
                            "the stored plan is not a valid v6 plan",
                        ) from None
            if summary is not None:
                append_schema2_event(
                    db,
                    conversation_id=task.conversation_id,
                    run_id=invocation.claim.run_id,
                    event_type="task.repair_exhausted",
                    envelope=TaskRepairExhaustedEvent(
                        schema_version=2,
                        task=summary,
                    ),
                    actor_id=task.initiator_id,
                )
        db.commit()


def _settled_failure_repair(invocation, published) -> dict | None:
    """Route one settled v6 failure through 14A/14C/v6 bounded repair rules.

    Reads durable records only: the settled ``TaskStepAttempt`` row, the
    published diagnostic ``Artifact`` row, the active ``TaskRepairCycle``, and
    the allowance ledger. Stops early (without emitting ``task.repair_exhausted``)
    when two settled attempts repeat either ``failure_fingerprint`` or
    ``no_progress_signature``. Emits ``task.repair_exhausted`` once only on
    cycle exhaustion.
    """
    from ...artifacts.models import Artifact
    from ...execution.python_publication import decode_python_report
    from .allowances import WorkCharge, assess_work_admission
    from .models import TaskPlanRecord, TaskRecord, TaskRepairCycle, TaskStepAttempt
    from .v6_contracts import TaskAttemptV2
    from .v6_state import task_for_run
    from .verification import _stored_bytes

    envelope = published.result if published is not None else None
    if not isinstance(envelope, dict):
        return None
    with invocation.session_factory() as db:
        task_id = getattr(getattr(invocation, "task_context", None), "task_id", None)
        if task_id is None:
            bound_task = task_for_run(db, invocation.claim.run_id)
            task_id = bound_task.id if bound_task is not None else None
        if task_id is None:
            return None
        attempt_row = (
            db.query(TaskStepAttempt)
            .filter_by(
                task_id=task_id,
                operation_id=published.operation_id,
            )
            .one_or_none()
        )
        if (
            attempt_row is None
            or attempt_row.status not in ("failed", "interrupted")
            or attempt_row.finished_at is None
        ):
            return None
        if (
            envelope.get("step_id") != attempt_row.step_id
            or envelope.get("attempt") != attempt_row.ordinal
        ):
            return None
        diagnostic_id = envelope.get("diagnostic_artifact_id")
        report_digest = envelope.get("report_digest")
        artifact_row = (
            db.get(Artifact, UUID(str(diagnostic_id))) if diagnostic_id else None
        )
        if (
            artifact_row is None
            or artifact_row.status != "ready"
            or report_digest is None
            or report_digest != artifact_row.sha256
            or attempt_row.diagnostic_artifact_id != artifact_row.id
            or (
                attempt_row.diagnostic_digest is not None
                and attempt_row.diagnostic_digest != artifact_row.sha256
            )
        ):
            return None
        latest_on_step = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=attempt_row.task_id, step_id=attempt_row.step_id)
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )
        if latest_on_step[-1].ordinal != attempt_row.ordinal:
            return None
        task = db.get(TaskRecord, attempt_row.task_id)
        active_cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=attempt_row.task_id, status="active")
            .one_or_none()
        )
        if task is None or active_cycle is None:
            return None
        rows = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id)
            .order_by(TaskStepAttempt.step_id, TaskStepAttempt.ordinal)
            .all()
        )
        try:
            progress_v2 = TaskProgressV2(
                schema_version=2,
                task_id=task.id,
                origin_run_id=task.run_id,
                current_run_id=invocation.claim.run_id,
                plan_revision=task.current_revision,
                disposition="pending",
                reason=None,
                attempts=tuple(
                    TaskAttemptV2(
                        schema_version=2,
                        attempt_id=row.id,
                        task_id=row.task_id,
                        run_id=row.run_id,
                        plan_revision=row.plan_revision,
                        step_id=row.step_id,
                        ordinal=row.ordinal,
                        cycle_id=row.cycle_id or active_cycle.id,
                        cycle_ordinal=row.cycle_ordinal or active_cycle.ordinal,
                        operation_id=row.operation_id,
                        status=row.status,
                        input_digest=row.input_digest,
                        result_digest=row.result_digest,
                        started_at=row.created_at,
                        completed_at=row.finished_at,
                    )
                    for row in rows
                ),
                verified_step_ids=_decoded_step_ids(task.verified_steps_json),
                skipped_step_ids=_decoded_step_ids(task.skipped_steps_json),
                pending_decision_id=None,
            )
        except (TypeError, ValueError):
            return None
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one_or_none()
        )
        plan_digest = (
            plan_row.digest
            if plan_row is not None and _SHA256_RE.match(plan_row.digest or "")
            else None
        )
        raw_source_digest = envelope.get("source_digest")
        source_digest = (
            raw_source_digest
            if isinstance(raw_source_digest, str) and _SHA256_RE.match(raw_source_digest)
            else None
        )
        latest_digest = latest_on_step[-1]
        if not assessment_is_current_for_claim(
            progress_v2,
            failure=SettledFailure(
                schema_version=1,
                attempt_id=attempt_row.id,
                task_id=task.id,
                step_id=attempt_row.step_id,
                ordinal=attempt_row.ordinal,
                status=attempt_row.status,
                report_digest=artifact_row.sha256,
            ),
            latest_report_digest=latest_digest.diagnostic_digest,
            latest_check_digest=latest_digest.result_digest,
            plan_digest=plan_digest,
            latest_plan_digest=plan_digest,
            source_digest=source_digest,
            latest_source_digest=source_digest,
        ):
            return None
        published_marks: list[tuple[str, str]] = []
        raw_no_progress: list[tuple[str, PythonExecutionReportV1, str | None, tuple[str, ...]]] = []
        for row in latest_on_step:
            if (
                row.status not in ("failed", "interrupted")
                or row.diagnostic_artifact_id is None
            ):
                continue
            evidence = db.get(Artifact, row.diagnostic_artifact_id)
            if evidence is None or evidence.status != "ready":
                continue
            body = _stored_bytes(evidence)
            if body is None:
                continue
            try:
                decoded_report = decode_python_report(body.decode("utf-8"))
                published_marks.append(
                    (str(row.id), failure_fingerprint(decoded_report, ()))
                )
                op_inputs: tuple[str, ...] = ()
                if row.operation_id is not None:
                    from ...execution.models import ToolOperation

                    op_row = db.get(ToolOperation, row.operation_id)
                    if op_row is not None and op_row.input_artifact_refs not in (None, "", "[]"):
                        try:
                            parsed_refs = json.loads(op_row.input_artifact_refs)
                            if isinstance(parsed_refs, list) and parsed_refs:
                                op_inputs = tuple(sorted(str(item) for item in parsed_refs))
                        except (TypeError, ValueError):
                            pass
                raw_no_progress.append(
                    (str(row.id), decoded_report, row.input_digest, op_inputs)
                )
            except (TypeError, ValueError):
                continue
        use_op_inputs = bool(raw_no_progress) and all(
            item[3] for item in raw_no_progress
        )
        no_progress_marks: list[tuple[str, str]] = []
        for attempt_key, decoded_report, row_input_digest, op_inputs in raw_no_progress:
            sig_inputs = (
                op_inputs
                if use_op_inputs
                else ((row_input_digest,) if row_input_digest else ())
            )
            sig = no_progress_signature(decoded_report, input_digests=sig_inputs)
            if sig is not None:
                no_progress_marks.append((attempt_key, sig))
        repeated_fp = repeated_failure_pair(
            progress_v2,
            step_id=attempt_row.step_id,
            cycle_id=active_cycle.id,
            fingerprints=tuple(published_marks),
        )
        repeated_np = (
            repeated_failure_pair(
                progress_v2,
                step_id=attempt_row.step_id,
                cycle_id=active_cycle.id,
                fingerprints=tuple(no_progress_marks),
            )
            if repeated_fp is None and no_progress_marks
            else None
        )
        repeated = repeated_fp or repeated_np
        if repeated is not None:
            reason_label = (
                "failure fingerprint" if repeated_fp is not None else "no-progress signature"
            )
            return {
                "stopped": "repeated_failure_pair",
                "next_action": "stop",
                "awaiting": (
                    f"No progress: attempt {repeated[0]} and attempt {repeated[1]} "
                    f"on step {attempt_row.step_id} published the same {reason_label}, "
                    f"so another attempt would repeat the same evidence. The retained "
                    f"published error (report {artifact_row.sha256}) is the whole record "
                    f"of this stop, and no fresh model diagnosis ran."
                )[:512],
            }
        exhausted = cycle_attempts_exhausted(
            progress_v2,
            step_id=attempt_row.step_id,
            cycle_id=active_cycle.id,
            total_attempts=active_cycle.total_attempts,
        )
        if exhausted is not None:
            _emit_repair_exhausted(invocation, task.id)
            return {
                "stopped": "allowance_exhausted",
                "next_action": "stop",
                "awaiting": (
                    f"Repair of step {attempt_row.step_id} is not admissible: "
                    f"repair cycle {active_cycle.ordinal} already carries "
                    f"{active_cycle.total_attempts} attempts, so its "
                    f"total_attempts dimension is exhausted for a "
                    f"{exhausted}th attempt - never a silent cap, never an "
                    f"uncapped dispatch. The retained published error "
                    f"(report {artifact_row.sha256}) is the whole record, and "
                    f"no fresh model diagnosis ran."
                )[:512],
            }
        admission = assess_work_admission(
            db,
            claim=invocation.claim,
            task_id=task.id,
            charge=WorkCharge(model_turns=1, tool_calls=1),
        )
        try:
            disposition = select_repair(
                progress_v2,
                failure=SettledFailure(
                    schema_version=1,
                    attempt_id=attempt_row.id,
                    task_id=task.id,
                    step_id=attempt_row.step_id,
                    ordinal=attempt_row.ordinal,
                    status=attempt_row.status,
                    report_digest=artifact_row.sha256,
                ),
                allowance=admission,
            )
        except ValueError as claim_mismatch:
            return {
                "next_action": "wait",
                "awaiting": (
                    "the failure claim does not match the durable records it "
                    f"names ({claim_mismatch}): recovery diagnoses it, repair "
                    "does not."
                )[:512],
            }
    if disposition is None:
        return None
    if disposition.action == "refuse":
        return {
            "stopped": disposition.reason,
            "awaiting": disposition.message,
        }
    return {
        "next_action": "repair",
        "action_step_id": disposition.step_id or attempt_row.step_id,
        "awaiting": disposition.message,
    }
