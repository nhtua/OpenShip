"""The publication stage of the one continuing conversation graph.

Publication commits the public assistant entry through the maintained
transcript door and returns only the serializable entry delta the graph merges
into session state. It never decides authority: the run's live owner already
does, and an entry the door refuses to commit is never written to state.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from uuid import UUID, uuid4

from ...providers.errors import ProviderError
from ..sessions.runtime import SessionRuntime
from ..sessions.state import ConversationEntry


def build_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""

    def publish(state: dict) -> dict:
        response = state.get("assistant_response", "")
        if not response:
            raise ProviderError("invalid_response")
        runtime = runtime_factory()
        publisher = getattr(runtime.clients, "publish", None)
        if publisher is not None:
            entry = publisher(response)
            if entry is not None:
                published = (
                    entry
                    if isinstance(entry, ConversationEntry)
                    else ConversationEntry.model_validate_json(
                        entry if isinstance(entry, str) else json.dumps(entry)
                    )
                )
                return {
                    "entries": [published.model_dump(mode="json")],
                    "published_entry_id": str(published.id),
                    "cursor": None,
                    "draft": None,
                }
        # A framework-only invocation (a graph unit without the transcript door)
        # still writes the answer to persistent state, exactly as the maintained
        # stage did: the connected path above is the door the worker installs.
        user_sequence = max(
            (item.get("sequence", -1) for item in state.get("entries", ())),
            default=-1,
        )
        generated = ConversationEntry(
            id=uuid4(),
            sequence=user_sequence + 1,
            provenance={
                "kind": "transcript",
                "record_id": UUID(int=0),
                "run_id": runtime.run_id,
                "operation_id": None,
            },
            message={"role": "assistant", "content": response},
        )
        generated = generated.model_copy(
            update={
                "provenance": generated.provenance.model_copy(
                    update={"record_id": generated.id}
                )
            }
        )
        return {
            "entries": [generated.model_dump(mode="json")],
            "published_entry_id": str(generated.id),
            "cursor": None,
            "draft": None,
        }

    return {"publish": publish}
