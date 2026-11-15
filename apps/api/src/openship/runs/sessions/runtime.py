"""Live, invocation-scoped dependencies for the conversation graph."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ...providers.contracts import RunModelConfig
from ..tasks.v6_contracts import ExecutionConfigV6


@dataclass(frozen=True, slots=True)
class SessionRuntime:
    """Authority and clients injected for one currently-owned execution.

    Instances are never included in graph state or checkpoint serialization.
    """

    owner: Any
    claim: Any
    execution: ExecutionConfigV6
    model_config: RunModelConfig
    session_factory: Any
    clients: Any
    run_id: UUID

    @property
    def model_binding(self) -> tuple[str, str, str]:
        profile = self.model_config.primary
        return profile.id, profile.profile_revision, profile.model

    def invoke_task_lifecycle(self, conversation_state):
        """Invoke the reused task graph for this admitted v6 task conversation."""
        task_turn = getattr(self.clients, "task_turn", None)
        if task_turn is None:
            raise RuntimeError("the v6 runtime has no task lifecycle executor")
        return task_turn(conversation_state)
