"""Full-history model request construction for v6 conversations."""

from __future__ import annotations

import json

from ...providers.contracts import ChatMessage, ModelRequest, RunModelConfig
from ...providers.errors import ProviderError
from ..tasks.v6_contracts import ExecutionConfigV6
from .state import ConversationState


def build_session_context(
    state: ConversationState,
    *,
    execution: ExecutionConfigV6,
    model_config: RunModelConfig,
) -> ModelRequest:
    """Build an untrimmed request and reject overflow before provider dispatch."""
    messages = tuple(
        ChatMessage.model_validate(entry.message.model_dump(mode="python"))
        for entry in sorted(state.entries, key=lambda item: (item.sequence, str(item.id)))
    )
    if not messages:
        raise ProviderError("invalid_request")
    request = ModelRequest(
        messages=messages,
        max_output_tokens=min(
            model_config.limits.max_output_tokens,
            execution.episode_limits.max_output_tokens,
            execution.loop_limits.max_output_tokens_per_request,
        ),
        tools=(),
        tool_choice="none",
        required_capabilities=frozenset({"streaming"}),
    )
    encoded = json.dumps(
        request.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    if len(encoded.encode("utf-8")) > model_config.limits.max_context_bytes:
        raise ProviderError(
            "context_limit_exceeded",
            safe_message=(
                "the full conversation exceeds the context limit for this run; "
                "the message was retained and no model or tool work was dispatched"
            ),
        )
    return request
