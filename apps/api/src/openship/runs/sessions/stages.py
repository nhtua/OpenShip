"""Immutable identities and payloads for replay-safe conversation stages."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from pydantic import Field
from sqlalchemy.orm import Session

from ...capabilities.contracts import FrozenModel
from ..models import ProviderAttempt
from .models import SessionStageRecord


class StageKey(FrozenModel):
    session_id: UUID
    epoch: int = Field(ge=1)
    run_id: UUID
    purpose: str = Field(min_length=1, max_length=64)
    plan_revision: int = Field(ge=0)
    step_id: str | None = None
    attempt: int | None = Field(default=None, ge=1)
    iteration: int | None = Field(default=None, ge=0)
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_binding: str = Field(min_length=1, max_length=255)

    @property
    def identity(self) -> str:
        exclude = {"iteration"} if self.iteration is None else None
        encoded = json.dumps(
            self.model_dump(mode="json", exclude=exclude),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode()).hexdigest()


class StageResult(FrozenModel):
    payload: dict[str, Any] = Field(default_factory=dict)
    references: dict[str, str] = Field(default_factory=dict)


def load_committed_stage(db: Session, key: StageKey) -> StageResult | None:
    row = (
        db.query(SessionStageRecord)
        .filter(
            SessionStageRecord.session_id == key.session_id,
            SessionStageRecord.stage_key == key.identity,
            SessionStageRecord.digest == key.identity,
        )
        .one_or_none()
    )
    if row is None:
        return None
    if not row.result_reference:
        raise ValueError("committed session stage is malformed")
    try:
        return StageResult.model_validate_json(row.result_reference)
    except ValueError as invalid:
        raise ValueError("committed session stage is malformed") from invalid


def commit_stage_result(db: Session, *, key: StageKey, result: StageResult) -> StageResult:
    existing = load_committed_stage(db, key)
    if existing is not None:
        if existing != result:
            raise ValueError("session stage identity was committed with a different result")
        return existing
    row = SessionStageRecord(
        session_id=key.session_id,
        stage_key=key.identity,
        digest=key.identity,
        result_reference=result.model_dump_json(),
    )
    db.add(row)
    db.flush()
    return result


def commit_stage_input(db: Session, *, key: StageKey, context) -> str:
    """Append one stage's immutable input receipt to the stage ledger.

    The receipt names the admitted snapshot a stage was shown - its entry and
    evidence references, its digests, its frontier and its model binding - not
    credentials and not a second transcript. It is distinct from a completed
    generation result: committing it says this stage's question was asked over
    exactly this admission, so a later stage can replay the SAME receipt
    through :func:`load_stage_input` instead of re-deriving - and drifting -
    its own. Returns the receipt's stable reference: the stage key identity.
    """

    commit_stage_result(
        db,
        key=key,
        result=StageResult(payload=context.model_dump(mode="json"), references={}),
    )
    return key.identity


def load_stage_input(db: Session, *, ref: str) -> object | None:
    """Re-read one committed input receipt by its stable reference."""

    row = (
        db.query(SessionStageRecord)
        .filter(
            SessionStageRecord.session_id.is_not(None),
            SessionStageRecord.stage_key == ref,
            SessionStageRecord.digest == ref,
        )
        .one_or_none()
    )
    if row is None:
        return None
    if not row.result_reference:
        raise ValueError("committed session stage input is malformed")
    from .context import StageContext

    try:
        stored = StageResult.model_validate_json(row.result_reference)
        return StageContext.model_validate_json(json.dumps(stored.payload))
    except (TypeError, ValueError) as invalid:
        raise ValueError("committed session stage input is malformed") from invalid


def mark_uncommitted_generation_dispositions(
    db: Session, *, session_id: UUID, run_id: UUID
) -> int:
    """Make successful-but-unreferenced paid attempts explicit, not recoverable."""
    referenced_attempts: set[str] = set()
    references = (
        db.query(SessionStageRecord.result_reference)
        .filter(SessionStageRecord.session_id == session_id)
        .all()
    )
    for (raw_result,) in references:
        try:
            result = StageResult.model_validate_json(raw_result)
        except (TypeError, ValueError) as invalid:
            raise ValueError("committed session stage is malformed") from invalid
        attempt_id = result.references.get("attempt_id")
        if attempt_id:
            referenced_attempts.add(attempt_id)

    attempts = (
        db.query(ProviderAttempt)
        .filter(
            ProviderAttempt.run_id == run_id,
            ProviderAttempt.outcome == "succeeded",
            ProviderAttempt.error_code.is_(None),
        )
        .with_for_update()
        .all()
    )
    updated = 0
    for attempt in attempts:
        if str(attempt.id) in referenced_attempts:
            continue
        attempt.outcome = "failed"
        attempt.error_code = "response_not_committed"
        updated += 1
    db.flush()
    return updated
