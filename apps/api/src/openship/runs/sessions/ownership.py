"""Runtime-only ownership token for a conversation checkpoint writer."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class SessionOwner:
    session_id: UUID
    epoch: int
    run_id: UUID
    fence: int
