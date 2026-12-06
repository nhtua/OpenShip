"""Bounded request and observation contracts for format-agnostic web fetching."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

from src.openship.capabilities.contracts import ToolFailure


class WebFetchContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WebFetchArguments(WebFetchContract):
    url: str = Field(min_length=1, max_length=4096)
    max_chars: StrictInt = Field(default=8192, ge=256, le=8192)


class WebFetchObservation(WebFetchContract):
    url: str = Field(min_length=1, max_length=4096)
    status_code: StrictInt = Field(ge=100, le=599)
    title: str = Field(default="", max_length=512)
    text_snippet: str = Field(default="", max_length=8192)
    truncated: StrictBool = False


class WebFetchEnvelope(WebFetchContract):
    """Explicit success/failure discriminant for the web_fetch capability."""

    status: Literal["succeeded", "failed"]
    observation: WebFetchObservation | None = None
    failure: ToolFailure | None = None

    @model_validator(mode="after")
    def _status_matches_payloads(self) -> WebFetchEnvelope:
        if self.status == "succeeded":
            if self.observation is None:
                raise ValueError("succeeded envelope requires an observation")
            if self.failure is not None:
                raise ValueError("succeeded envelope must not carry a failure")
        else:
            if self.observation is not None:
                raise ValueError("failed envelope must not carry an observation")
            if self.failure is None:
                raise ValueError("failed envelope requires a failure")
        return self
