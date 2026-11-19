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
import math
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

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


def repair_assessment_is_current(
    key: RepairAssessmentKey,
    *,
    latest_report_digest: str | None,
    latest_check_digest: str | None,
) -> bool:
    """May the verdict under this key be read back at all?

    Only while the key's report and check digests exist and still equal the
    latest settled attempt's. A missing or lagging digest is refused - not
    a cached verdict for a stale attempt.
    """
    return (
        key.report_digest is not None
        and key.check_digest is not None
        and latest_report_digest is not None
        and latest_check_digest is not None
        and key.report_digest == latest_report_digest
        and key.check_digest == latest_check_digest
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
        plan_digest=_identity_digest(f"plan:{task.plan_revision}"),
        attempt_digest=_identity_digest(f"attempt:{attempt.attempt_id}"),
        source_digest=_identity_digest(f"step:{attempt.step_id}"),
        input_digest=attempt.input_digest,
        report_digest=failure.report_digest,
        check_digest=attempt.result_digest,
    )
    return repair_assessment_is_current(
        key,
        latest_report_digest=latest_report_digest,
        latest_check_digest=latest_check_digest,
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
) -> RepairDisposition | None:
    """The whole bounded decision, in the order the switch asks it.

    The assessment must be fresh first (a stale claim grants no repair
    disposition and never reaches ``select_repair``), then the step must not
    already be repeating one failure fingerprint, then the cycle's attempt
    bound must still admit the next ordinal. Only then does 14A's ``select_repair``
    decide repair-or-allowance-refusal from the allowance ledger. ``None``
    means no disposition: the caller says the bounded stop in words, and every
    leg here reads records only - nothing dispatches or charges.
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
