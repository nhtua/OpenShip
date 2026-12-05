"""Bounded download input and validated data-file formats."""

import csv
import io
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.openship.artifacts.contracts import ArtifactRef, StagedArtifact
from src.openship.capabilities.contracts import ToolFailure


class DownloadArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str = Field(min_length=1, max_length=4096)


class DownloadResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact: ArtifactRef
    name: str
    format: Literal["csv", "json"]
    sample: str


class DownloadObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: bytes
    name: str
    format: Literal["csv", "json"]
    staged: StagedArtifact | None = None


class DownloadEnvelope(BaseModel):
    """Explicit success/failure discriminant for the download capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["succeeded", "failed"]
    observation: DownloadObservation | None = None
    failure: ToolFailure | None = None

    @model_validator(mode="after")
    def _status_matches_payloads(self) -> "DownloadEnvelope":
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


def validate_download(name: str, content: bytes) -> Literal["csv", "json"]:
    """Validate supported UTF-8 data; do not infer format from an HTTP MIME label."""
    try:
        text = content.decode("utf-8-sig")
        if not text or any(ord(char) < 32 and char not in "\n\r\t" for char in text):
            raise ValueError("invalid text")
        if name.lower().endswith(".json"):
            json.loads(text, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            return "json"
        if name.lower().endswith(".csv"):
            rows = csv.reader(io.StringIO(text, newline=""), strict=True)
            if not next(rows, None):
                raise ValueError("empty CSV")
            for _ in rows:
                pass
            return "csv"
    except (UnicodeError, ValueError, csv.Error, RecursionError):
        raise ValueError("unsupported or invalid data file") from None
    raise ValueError("unsupported or invalid data file")
