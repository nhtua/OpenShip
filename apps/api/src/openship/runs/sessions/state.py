"""Serializable vocabulary for a complete conversation session snapshot."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from ...artifacts.contracts import ArtifactRef
from ...capabilities.contracts import FrozenModel
from ...providers.contracts import ChatMessage


class ConversationIntegrityError(ValueError):
    """Persisted session references or identities cannot be reconciled safely."""


class EntryProvenance(FrozenModel):
    kind: Literal["message", "transcript", "operation", "historical"]
    record_id: UUID
    run_id: UUID | None = None
    operation_id: UUID | None = None


class ConversationEntry(FrozenModel):
    id: UUID
    sequence: int = Field(ge=0)
    provenance: EntryProvenance
    message: ChatMessage

    @model_validator(mode="after")
    def _exclude_private_continuation(self) -> ConversationEntry:
        if self.message.continuation is not None:
            raise ValueError("provider-private continuation cannot enter conversation state")
        return self


class ExecutionCursor(FrozenModel):
    run_id: UUID
    task_id: UUID | None = None
    plan_revision: int | None = Field(default=None, ge=0)
    step_id: str | None = None
    attempt: int | None = Field(default=None, ge=1)
    stage: str
    stage_key: str | None = None
    decision_id: UUID | None = None
    stage_input_ref: str | None = None


class ConversationState(FrozenModel):
    session_id: UUID
    conversation_id: UUID
    project_id: UUID
    epoch: int = Field(ge=1)
    graph_version: Literal[6]
    state_version: Literal[1, 2]
    entries: tuple[ConversationEntry, ...] = ()
    task_ids: tuple[UUID, ...] = ()
    artifact_refs: tuple[ArtifactRef, ...] = ()
    stage_keys: tuple[str, ...] = ()
    input_frontier: int = Field(ge=-1)
    cursor: ExecutionCursor | None = None


def merge_entries(
    left: tuple[ConversationEntry, ...], right: tuple[ConversationEntry, ...]
) -> tuple[ConversationEntry, ...]:
    by_id: dict[UUID, ConversationEntry] = {}
    by_sequence: dict[int, UUID] = {}
    for entry in (*left, *right):
        previous = by_id.get(entry.id)
        if previous is not None:
            if previous != entry:
                raise ConversationIntegrityError(f"entry {entry.id} changed during replay")
            continue
        other_id = by_sequence.get(entry.sequence)
        if other_id is not None and other_id != entry.id:
            raise ConversationIntegrityError(
                f"sequence {entry.sequence} belongs to multiple entries"
            )
        by_id[entry.id] = entry
        by_sequence[entry.sequence] = entry.id
    return tuple(sorted(by_id.values(), key=lambda item: (item.sequence, str(item.id))))
