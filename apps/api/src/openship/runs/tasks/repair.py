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
    attempt = next((row for row in task.attempts if row.attempt_id == failure.attempt_id), None)
    if attempt is None:
        return None
    if attempt.step_id != failure.step_id or attempt.ordinal != failure.ordinal:
        raise ValueError("the failure claim must match the durable attempt row it names")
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
