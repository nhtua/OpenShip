"""Authenticated task decision commands: the legacy v5 route and the v6 route."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...auth.models import User
from ...auth.routes import require_jwt
from ...capabilities.contracts import SHA256_PATTERN, FrozenModel
from ...database.session import get_db
from ..models import Run
from .contracts import TaskDecisionCommand
from .decisions import apply_decision
from .projections import TaskProgressProjection
from .task_context import current_task_context
from .v6_contracts import TaskDecisionCommandV2, TaskDecisionResultV2
from .v6_decisions import TaskDecisionError, apply_task_decision_v2
from .v6_projections import project_task_summary_v2

router = APIRouter()

#: The v6 route maps each internal refusal code of ``apply_task_decision_v2``
#: onto HTTP per spec §3; codes not listed here are conflicts, staleness or
#: incompatibility - the 409 family.
_V6_HTTP_STATUS_BY_CODE = {
    "scope_mismatch": 404,
    "request_expired": 410,
}

# --- Legacy v5 surface ------------------------------------------------------
#
# The run-scoped route and its schema-1 response stay byte-for-byte; only the
# router object gains a sibling so the v6 task-scoped route below can share
# this module's include.

legacy_router = APIRouter(prefix="/api/runs", tags=["runs"])


@legacy_router.post("/{run_id}/task-decisions", response_model=TaskProgressProjection)
def decide_task(
    run_id: uuid.UUID,
    command: TaskDecisionCommand,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        context = None
        run = db.get(Run, run_id)
        if run is not None and (run.graph_version or 1) == 6:
            context = current_task_context(db, run_id=run_id)
        result = apply_decision(
            db,
            principal_id=user.id,
            run_id=run_id,
            command=command,
            now=datetime.now(UTC),
            context=context,
        )
        db.commit()
        return result
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "decision_conflict",
                    "message": "Decision unavailable",
                }
            },
        ) from exc
    except Exception:
        db.rollback()
        raise


# --- v6 task-scoped surface --------------------------------------------------
#
# URL, body and principal must agree with every persisted binding: the route
# parses the identifiers explicitly at this boundary (the frozen contract keeps
# UUID-typed fields and refuses no strings) and the durable door refuses
# everything else.


class TaskDecisionCommandV2Body(FrozenModel):
    """The v6 command as HTTP JSON: UUIDs parse explicitly at the boundary."""

    schema_version: Literal[2]
    client_request_id: uuid.UUID
    request_id: uuid.UUID
    session_id: uuid.UUID
    epoch: int = Field(ge=1)
    task_id: uuid.UUID
    originating_run_id: uuid.UUID
    plan_revision: int = Field(ge=1)
    expected_digest: str = Field(pattern=SHA256_PATTERN)
    allowance_revision: int = Field(ge=1)
    action: Literal[
        "confirm",
        "reject",
        "answer",
        "resume_configuration",
        "abort",
        "repeat_step",
        "continue_next",
        "continue_execution",
        "authorize_repair_cycle",
        "continue_and_repair",
        "stop_task",
        "provide_guidance",
    ]
    answer: str | None = Field(default=None, max_length=10_000)

    @field_validator(
        "client_request_id",
        "request_id",
        "session_id",
        "task_id",
        "originating_run_id",
        mode="before",
    )
    @classmethod
    def _parse_uuid(cls, value: object) -> object:
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError as exc:
                raise ValueError("decision identifiers must be UUIDs") from exc
        return value


v6_router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@v6_router.post(
    "/{task_id}/decisions",
    response_model=TaskDecisionResultV2,
)
def decide_task_v2(
    task_id: uuid.UUID,
    body: TaskDecisionCommandV2Body,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        result = apply_task_decision_v2(
            db,
            principal_id=user.id,
            task_id=task_id,
            # The boundary model is parsed; the durable door speaks the frozen
            # v6 contract, so the identifiers cross once, here.
            command=TaskDecisionCommandV2(**body.model_dump()),
            now=datetime.now(UTC),
        )
        db.commit()
        # Spec D3/P6: the result's task summary crosses the wire as the ONE
        # shared projection read after the commit - field-for-field equal to
        # the reload of the same durable state (the durable door's local
        # assembly is restated here, never on the wire). The v6 door has
        # already refused every non-v6 task with its 404-mapped scope codes,
        # so this projection is a summary, never NULL, and the refusal matrix
        # and replay-before-expiry legs above stay byte-unchanged.
        return TaskDecisionResultV2(
            schema_version=result.schema_version,
            request_id=result.request_id,
            task_id=result.task_id,
            originating_run_id=result.originating_run_id,
            resuming_run_id=result.resuming_run_id,
            grant_id=result.grant_id,
            allowance_revision=result.allowance_revision,
            task=project_task_summary_v2(db, task_id=task_id),
        )
    except TaskDecisionError as refusal:
        db.rollback()
        raise HTTPException(
            status_code=_V6_HTTP_STATUS_BY_CODE.get(refusal.code, 409),
            detail={
                "error": {
                    "code": refusal.code,
                    "message": str(refusal),
                }
            },
        ) from refusal
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "decision_conflict",
                    "message": "Decision unavailable",
                }
            },
        ) from exc
    except Exception:
        db.rollback()
        raise


router.include_router(legacy_router)
router.include_router(v6_router)
