"""Read-only task summary contracts; projection logic lives elsewhere."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field

from ...artifacts.contracts import ArtifactRef
from ...capabilities.contracts import FrozenModel


class AllowanceLine(FrozenModel):
    dimension: str = Field(min_length=1, max_length=64)
    consumed: int = Field(ge=0)
    reserved: int = Field(ge=0)
    effective_limit: int = Field(ge=0)
    hard_cap: int = Field(ge=0)


class TaskSummaryV2(FrozenModel):
    schema_version: Literal[2] = 2
    task_id: UUID
    origin_run_id: UUID
    current_run_id: UUID
    plan_revision: int = Field(ge=1)
    disposition: Literal["pending", "verified", "partial", "blocked", "stopped"]
    step_count: int = Field(ge=0)
    attempt_count: int = Field(ge=0)
    cycle_count: int = Field(ge=0)
    source_links: tuple[str, ...] = ()
    report_links: tuple[str, ...] = ()
    verified_outputs: tuple[ArtifactRef, ...] = ()
    allowance_lines: tuple[AllowanceLine, ...] = ()
    pending_decision_id: UUID | None = None
