"""Idempotent repair of application-ledger deltas after checkpoint lag."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from ...capabilities.contracts import FrozenModel


class DispatchRecord(FrozenModel):
    operation_id: UUID
    status: Literal["pending", "dispatched", "started", "succeeded", "failed", "cancelled"]


class DispatchReconciliation(FrozenModel):
    committed: tuple[UUID, ...]
    uncertain: tuple[UUID, ...]
    preserved: tuple[UUID, ...]
    dispatches: tuple[DispatchRecord, ...]

    @property
    def automatic_executions(self) -> int:
        return 0


def reconcile_pending_dispatch(
    dispatches: tuple[DispatchRecord, ...], *, committed_operation_ids: set[UUID]
) -> DispatchReconciliation:
    """Classify dispatch references; Task 11 wires this to v6 operation publication."""
    committed_set = set(committed_operation_ids)
    committed: list[UUID] = []
    uncertain: list[UUID] = []
    preserved: list[UUID] = []
    for dispatch in dispatches:
        if dispatch.operation_id in committed_set:
            committed.append(dispatch.operation_id)
        elif dispatch.status in {"pending", "dispatched", "started"}:
            uncertain.append(dispatch.operation_id)
        else:
            preserved.append(dispatch.operation_id)
    return DispatchReconciliation(
        committed=tuple(committed),
        uncertain=tuple(uncertain),
        preserved=tuple(preserved),
        dispatches=dispatches,
    )


class PublicationReconciliation(FrozenModel):
    identity: UUID
    content: str
    created: bool


def reconcile_publication(
    *, content: str, checkpoint_identity: UUID | None, existing_identity: UUID | None
) -> PublicationReconciliation:
    """Resolve either commit order from an existing message or checkpoint reference."""
    if (
        checkpoint_identity is not None
        and existing_identity is not None
        and checkpoint_identity != existing_identity
    ):
        raise ValueError("public response identity conflicts with the committed response")
    identity = checkpoint_identity or existing_identity
    if identity is None:
        raise ValueError("public response has no committed identity")
    return PublicationReconciliation(
        identity=identity,
        content=content,
        created=existing_identity is None,
    )
