"""Full-history model request construction and the shared stage context."""

from __future__ import annotations

import hashlib
import json
from typing import Literal
from uuid import UUID

from pydantic import Field

from ...capabilities.contracts import FrozenModel
from ...providers.contracts import ChatMessage, ModelRequest, RunModelConfig
from ...providers.errors import ProviderError
from ..sessions.evidence import EvidenceCatalog, build_stage_catalog
from ..tasks.v6_contracts import ExecutionConfigV6
from .runtime import SessionRuntime
from .state import ConversationState

StagePurpose = Literal["interpret", "answer", "plan", "execute", "verify", "diagnose"]


class StageContext(FrozenModel):
    """The admitted snapshot one stage is shown, before it asks anything.

    The request is the context-size-admitted surface; the catalog is the
    receipt of the records this scope's admission landed - including the
    committed results of earlier operations, so a later stage can reuse what
    an earlier one published. The digests pin the entries, the frontier and
    the evidence, so a replay that reconstructs a DIFFERENT admission fails
    its digest check instead of quietly planning over drifted records.
    """

    request: ModelRequest
    catalog: EvidenceCatalog
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_binding: str = Field(min_length=1, max_length=255)
    entry_ids: tuple[UUID, ...] = ()
    input_frontier: int = Field(ge=0)


def _stage_input_digest(
    state: ConversationState, catalog: EvidenceCatalog, model_binding: str
) -> str:
    """One digest over the entries, the frontier and the evidence receipt."""

    encoded = json.dumps(
        {
            "entries": [entry.model_dump(mode="json") for entry in state.entries],
            "input_frontier": state.input_frontier,
            "evidence_digest": catalog.digest,
            "model_binding": model_binding,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _canonical_request(request) -> str:
    """One canonical rendering of a stage request, for the replay checks."""

    return json.dumps(
        request.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def build_stage_context(
    db,
    *,
    state: ConversationState,
    runtime: SessionRuntime,
    purpose: StagePurpose,
    input_ref: str | None = None,
) -> StageContext:
    """Name the admitted snapshot one stage is shown, replay-safe.

    Without a reference the receipt is read fresh from the durable rows this
    run's admission landed. With one, the committed input receipt under that
    reference is replayed and its digests checked against this admission: a
    stage handed another turn's receipt - or one whose records drifted - is
    refused before any model call, so the planning stage plans over exactly
    the admission the interpretation stage saw, never a second derivation.
    """

    catalog = build_stage_catalog(
        db,
        session_id=state.session_id,
        run_id=runtime.run_id,
        execution=runtime.execution,
    )
    model_binding = json.dumps(runtime.model_binding, separators=(",", ":"))
    input_digest = _stage_input_digest(state, catalog, model_binding)
    if input_ref is not None:
        # The receipt door lives in the stage ledger; import it here so the
        # ledger never needs this module at its own import time.
        from .stages import load_stage_input

        replayed = load_stage_input(db, ref=input_ref)
        if replayed is None:
            raise ProviderError(
                "configuration_error",
                safe_message=(
                    "this stage was handed an input receipt the ledger never committed."
                ),
            )
        # The stored REQUEST is part of the receipt the next stage is shown,
        # so it is covered too: the door rebuilds the request this admission
        # would produce and compares it against the committed one, byte for
        # byte. A receipt whose request payload was edited in the ledger -
        # same digests, different prompt - is refused here, never handed on.
        request = build_session_context(
            state,
            execution=runtime.execution,
            model_config=runtime.model_config,
        )
        if (
            replayed.catalog.digest != catalog.digest
            or replayed.input_digest != input_digest
            or replayed.model_binding != model_binding
            or _canonical_request(replayed.request) != _canonical_request(request)
        ):
            raise ProviderError(
                "invalid_request",
                safe_message=(
                    "the replayed stage input receipt does not match this admission."
                ),
            )
        # The replay answers with the COMMITTED snapshot itself, not a fresh
        # derivation that happens to agree: the planning stage plans over
        # exactly the admission the interpretation stage saw, and the checks
        # above - catalog, input, model binding AND the stored request - are
        # what license reusing it.
        return replayed
    request = build_session_context(
        state,
        execution=runtime.execution,
        model_config=runtime.model_config,
    )
    return StageContext(
        request=request,
        catalog=catalog,
        input_digest=input_digest,
        evidence_digest=catalog.digest,
        model_binding=model_binding,
        entry_ids=tuple(entry.id for entry in state.entries),
        input_frontier=state.input_frontier,
    )


def build_session_context(
    state: ConversationState,
    *,
    execution: ExecutionConfigV6,
    model_config: RunModelConfig,
    active_run_id: UUID | None = None,
) -> ModelRequest:
    """Build an untrimmed request and reject overflow before provider dispatch.

    The request is the admitted projection, not the whole ledger: entries up to
    this episode's input frontier are history, and the active episode's own
    committed material - a tool result landed after a later user message was
    queued - stays included while that later message stays out. Nothing is
    trimmed or windowed: an oversized projection refuses with
    ``context_limit_exceeded`` before any provider work, preserving the input
    and the session.
    """

    if active_run_id is None:
        task_context = getattr(execution, "task_context", None)
        active = getattr(task_context, "root_run_id", None)
    else:
        active = active_run_id
    # A session that never admitted an input carries no frontier (-1): there
    # is no later-queued boundary to honor, so every committed entry is
    # history. Once a frontier exists, entries past it belong to a later
    # queued input - except the active episode's own material.
    messages = tuple(
        ChatMessage.model_validate(entry.message.model_dump(mode="python"))
        for entry in sorted(state.entries, key=lambda item: (item.sequence, str(item.id)))
        if state.input_frontier < 0
        or entry.sequence <= state.input_frontier
        or entry.provenance.run_id == active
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
    require_request_within_limits(request, model_config=model_config)
    return request


def require_request_within_limits(request: ModelRequest, *, model_config: RunModelConfig) -> None:
    """Refuse a request whose complete canonical bytes exceed the run's budget.

    The question is asked of the request as it will actually be sent - history,
    stage instruction and citation surface together - never of a part of it. A
    stage that appends anything to an admitted request re-asks this door on the
    assembled result, so a history just under the limit plus an instruction that
    crosses it still refuses before any provider object is built or called.
    Nothing is trimmed: the input and the session stay exactly as they are.
    """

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
