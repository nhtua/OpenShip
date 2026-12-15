"""Durable worker with deterministic model and search transports for chat-v2."""

from __future__ import annotations

import json
import os
from pathlib import Path

import src.openship.providers.runner as provider_runner
from src.openship.capabilities.contracts import canonical_json
from src.openship.providers.contracts import ProviderEvent, ToolCall
from src.openship.tools.search import http as search_http
from tests.full_stack.synthetic_worker import _synthetic_transport


def _record_model_turn(profile, request, tool_name: str | None, arguments: dict | None = None) -> None:
    record = {
        "profile_id": profile.id,
        "model": profile.model,
        "message_count": len(request.messages),
        "tool_names": [tool.name for tool in request.tools],
        "tool_result_count": sum(message.role == "tool" for message in request.messages),
        "selected_tool": tool_name,
        "arguments": arguments,
    }
    path = Path(os.environ["SYNTHETIC_MODEL_CALL_LOG"])
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, canonical_json(record) + b"\n")
    finally:
        os.close(descriptor)


class SyntheticToolChatAdapter:
    """Emulate search and exact saved-file continuation without a model API."""

    async def stream(self, request, config, control):
        control.raise_if_stopped()
        prior_results = [message for message in request.messages if message.role == "tool"]
        latest_user = next(
            (message.content for message in reversed(request.messages) if message.role == "user"),
            "",
        )
        selected = None
        arguments = None
        # The merged workspace_read capability serves both the listing and
        # the exact-file read: the adapter tells the two phases apart by the
        # prior tool RESULT's shape (entries vs. sha256/content), never by a
        # tool name, because one name now carries both operations.
        prior_result = None
        if prior_results:
            try:
                prior_result = json.loads(prior_results[-1].content)["result"]
            except (KeyError, TypeError, ValueError):
                prior_result = None
        if request.tools and "read the saved artifact" in latest_user.lower() and not prior_results:
            selected = next((item for item in request.tools if item.name == "workspace_read"), None)
            arguments = {"operation": "list_dir", "path": ".", "limit": 20}
        elif isinstance(prior_result, dict) and "entries" in prior_result:
            files = [item for item in prior_result.get("entries", []) if item.get("type") == "file"]
            if files:
                selected = next((item for item in request.tools if item.name == "workspace_read"), None)
                arguments = {
                    "operation": "read_file",
                    "path": files[0]["path"],
                    "start_line": 1,
                    "max_lines": 200,
                    "max_bytes": 16384,
                }
            else:
                _record_model_turn(config, request, None)
                yield ProviderEvent(
                    type="text_delta",
                    text="There are no saved files in this conversation.",
                )
                yield ProviderEvent(type="stream_finished", reason="stop", actual_model=config.model)
                return
        elif request.tools and not prior_results:
            selected = next(
                (item for item in request.tools if item.name == "brave_web_search"),
                request.tools[0],
            )
            arguments = {"query": "synthetic automatic chat search", "max_results": 1}

        if selected is not None:
            _record_model_turn(config, request, selected.name, arguments)
            yield ProviderEvent(
                type="tool_call_ready",
                tool_call=ToolCall(
                    provider_call_id=f"synthetic-model-call-{len(prior_results)}",
                    name=selected.name,
                    arguments=arguments or {},
                ),
            )
            yield ProviderEvent(
                type="stream_finished",
                reason="tool_calls",
                actual_model=config.model,
            )
            return

        _record_model_turn(config, request, None)
        if isinstance(prior_result, dict) and "sha256" in prior_result:
            read_result = prior_result
            text = (
                f"Read exact workspace file {read_result['path']} lines "
                f"{read_result['start_line']}-{read_result['end_line']} with "
                f"SHA-256 {read_result['sha256']}: {read_result['content']}"
            )
        else:
            text = "The synthetic search returned one result."
        yield ProviderEvent(
            type="text_delta",
            text=text,
        )
        yield ProviderEvent(
            type="stream_finished",
            reason="stop",
            actual_model=config.model,
        )


def _synthetic_adapter(profile):
    if profile.adapter == "openai":
        return SyntheticToolChatAdapter()
    return _original_build_adapter(profile)


_original_build_adapter = provider_runner.build_adapter


def main() -> None:
    # Only the two external boundaries are synthetic; the API, queue, worker,
    # graph, gateway, database, artifact store and transcript remain real.
    search_http.PinnedHttpTransport = _synthetic_transport
    provider_runner.build_adapter = _synthetic_adapter
    from tests.full_stack.legacy_worker_harness import main as worker_main

    worker_main()


if __name__ == "__main__":
    main()
