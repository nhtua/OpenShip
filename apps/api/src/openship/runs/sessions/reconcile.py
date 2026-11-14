"""Idempotent repair of application-ledger deltas after checkpoint lag."""

from __future__ import annotations

from uuid import UUID


def reconcile_pending_dispatch(dispatches, *, committed_operation_ids):
    """Project known operations and mark orphaned dispatches uncertain, never retry them."""
    committed = set(committed_operation_ids)
    result = list(committed)
    for dispatch in dispatches:
        operation_id = dispatch["operation_id"]
        if operation_id in committed:
            result.append(operation_id)
        elif dispatch.get("status") in {"pending", "dispatched", "started"}:
            uncertain = dict(dispatch)
            uncertain.update(status="uncertain", automatic_executions=0)
            result.append(uncertain)
        else:
            result.append(dispatch)
    return tuple(result)


def reconcile_publication(*, identity: UUID, content: str, checkpoint_identity, existing_identity):
    """Resolve publication from its durable identity without generating content."""
    if checkpoint_identity not in (None, identity) or existing_identity not in (None, identity):
        raise ValueError("public response identity conflicts with the committed response")
    return identity, content
