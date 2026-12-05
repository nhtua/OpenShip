from typing import Literal
from uuid import UUID

from pydantic import Field

from ...capabilities.contracts import FrozenModel


class SessionIdentity(FrozenModel):
    session_id: UUID
    conversation_id: UUID
    project_id: UUID
    epoch: int = Field(ge=1)
    graph_version: Literal[6]
    state_version: Literal[1]


class SessionOwner(FrozenModel):
    session_id: UUID
    epoch: int = Field(ge=1)
    run_id: UUID
    fence: int = Field(ge=1)
