"""Validated requests and responses for conversation message admission."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, field_validator

from ..schemas import TurnSubmitRequest


class MessageAdmissionRequest(TurnSubmitRequest):
    # The scenario this turn's admission runs under. Only the pinned episode
    # names one: its exact ceilings are validated pre-claim against the
    # resolved profile, the operator limits and the contract ceilings
    # (:mod:`runs.sessions.admission`), so naming a scenario can never enlarge
    # an episode past what the admitted snapshot carries - a ceiling the
    # snapshot cannot admit is refused, not quietly lowered. An ordinary turn
    # names nothing and keeps the deployment's defaults.
    scenario: Literal["pinned-episode"] | None = None

    @field_validator("content")
    @classmethod
    def _nonblank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class MessageAdmissionResponse(BaseModel):
    message_id: UUID
    disposition: Literal["clarification", "queued"] | None
    status: Literal["awaiting", "attached", "queued", "promoted", "failed"]
    run_id: UUID | None = None
    request_id: UUID | None = None
