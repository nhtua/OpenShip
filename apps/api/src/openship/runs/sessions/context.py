"""Full-history model request construction and the shared stage context."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from typing import Literal
from uuid import UUID

from pydantic import Field

from ...capabilities.contracts import FrozenModel
from ...providers.contracts import (
    ChatMessage,
    ModelRequest,
    RunModelConfig,
    declared_capabilities,
)
from ...providers.errors import ProviderError
from ..sessions.evidence import EvidenceCatalog, build_stage_catalog
from ..tasks.v6_contracts import ExecutionConfigV6
from .runtime import SessionRuntime
from .state import ConversationState

StagePurpose = Literal[
    "interpret",
    "answer",
    "plan",
    "execute",
    "verify",
    "diagnose",
    "assess",
    "synthesize",
]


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
    input_frontier: int = Field(ge=-1)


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
    episode_run_ids: Collection[UUID] | None = None,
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
    resolved_episode_run_ids = (
        getattr(runtime, "episode_run_ids", ())
        if episode_run_ids is None
        else episode_run_ids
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
            active_run_id=runtime.run_id,
            episode_run_ids=resolved_episode_run_ids,
        )
        if (
            replayed.catalog.digest != catalog.digest
            or replayed.input_digest != input_digest
            or replayed.model_binding != model_binding
            or _canonical_request(replayed.request) != _canonical_request(request)
        ):
            from ..tasks.v6_state import task_for_run

            existing_task = task_for_run(db, runtime.run_id) if purpose == "plan" else None
            post_step_revision = (
                purpose == "plan"
                and existing_task is not None
                and existing_task.current_revision >= 1
                and replayed.catalog.session_id == catalog.session_id
                and replayed.catalog.run_id == catalog.run_id
                and replayed.model_binding == model_binding
                and replayed.catalog.digest != catalog.digest
            )
            if not post_step_revision:
                raise ProviderError(
                    "invalid_request",
                    safe_message=(
                        "the replayed stage input receipt does not match this admission."
                    ),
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
        active_run_id=runtime.run_id,
        episode_run_ids=resolved_episode_run_ids,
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


def _supports_raw_tool_history(model_config: RunModelConfig) -> bool:
    """Return True iff every configured profile accepts OpenAI Chat Completions tool messages."""

    profiles = [
        profile
        for profile in (
            getattr(model_config, "primary", None),
            *(getattr(model_config, "fallbacks", None) or ()),
        )
        if profile is not None
    ]
    for profile in profiles:
        if not hasattr(profile, "adapter") and not hasattr(profile, "capabilities"):
            continue
        if getattr(profile, "adapter", None) != "openai":
            return False
        if getattr(profile, "api_version", "chat-completions") != "chat-completions":
            return False
        if getattr(profile, "capabilities", None) is None:
            return False
        if "tool_calls" not in declared_capabilities(profile):
            return False
    return True


def _render_tool_calls_text(message: ChatMessage) -> str:
    lines = [message.content] if message.content else []
    for call in message.tool_calls or ():
        args = json.dumps(call.arguments, sort_keys=True, separators=(",", ":"))
        lines.append(f"[tool_call id={call.provider_call_id} name={call.name}] {args}")
    return "\n".join(lines)


def _render_tool_result_text(message: ChatMessage) -> str:
    return f"[tool_result id={message.tool_call_id} name={message.name}] {message.content}"


def _unique_call_id(
    raw_id: str,
    *,
    run_id: UUID | None,
    sequence: int,
    call_idx: int,
    seen: set[str],
) -> str:
    if raw_id not in seen:
        seen.add(raw_id)
        return raw_id
    if run_id is not None:
        run_scoped = f"run:{run_id}:{raw_id}"
        if len(run_scoped) <= 128 and run_scoped not in seen:
            seen.add(run_scoped)
            return run_scoped
    seq_scoped = f"seq:{sequence}:{call_idx}:{raw_id}"[:128]
    if seq_scoped not in seen:
        seen.add(seq_scoped)
        return seq_scoped
    digest = hashlib.sha256(f"{sequence}:{call_idx}:{raw_id}".encode()).hexdigest()[:16]
    fallback = f"seq:{sequence}:{call_idx}:{digest}"[:128]
    seen.add(fallback)
    return fallback


def build_session_context(
    state: ConversationState,
    *,
    execution: ExecutionConfigV6,
    model_config: RunModelConfig,
    active_run_id: UUID | None = None,
    episode_run_ids: Collection[UUID] = (),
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

    task_context = getattr(execution, "task_context", None)
    root_run_id = getattr(task_context, "root_run_id", None)
    active_ids = {
        rid
        for rid in (active_run_id, root_run_id, *episode_run_ids)
        if rid is not None
    }
    # A session that never admitted an input carries no frontier (-1): there
    # is no later-queued boundary to honor, so every committed entry is
    # history. Once a frontier exists, entries past it belong to a later
    # queued input - except the active episode's own material.
    candidates = [
        entry
        for entry in sorted(state.entries, key=lambda item: (item.sequence, str(item.id)))
        if state.input_frontier < 0
        or entry.sequence <= state.input_frontier
        or getattr(getattr(entry, "provenance", None), "run_id", None) in active_ids
        or getattr(getattr(entry, "provenance", None), "kind", None) == "operation"
    ]

    paired_assistants: dict[int, tuple[int, ...]] = {}
    paired_tools: set[int] = set()
    for idx, entry in enumerate(candidates):
        msg = entry.message
        calls = getattr(msg, "tool_calls", None)
        if getattr(msg, "role", None) != "assistant" or not calls:
            continue
        count = len(calls)
        if idx + count >= len(candidates):
            continue
        entry_run_id = getattr(getattr(entry, "provenance", None), "run_id", None)
        available_by_key: dict[tuple[str, str], list[int]] = {}
        window_valid = True
        for pos in range(idx + 1, idx + 1 + count):
            t_entry = candidates[pos]
            t_msg = t_entry.message
            if (
                pos in paired_tools
                or getattr(t_msg, "role", None) != "tool"
                or not getattr(t_msg, "tool_call_id", None)
                or not getattr(t_msg, "name", None)
                or getattr(getattr(t_entry, "provenance", None), "run_id", None) != entry_run_id
            ):
                window_valid = False
                break
            available_by_key.setdefault((t_msg.tool_call_id, t_msg.name), []).append(pos)
        if not window_valid:
            continue
        claimed_positions: list[int] = []
        for call in calls:
            positions = available_by_key.get((call.provider_call_id, call.name))
            if not positions:
                claimed_positions = []
                break
            claimed_positions.append(positions.pop(0))
        if len(claimed_positions) == count:
            paired_assistants[idx] = tuple(claimed_positions)
            paired_tools.update(claimed_positions)

    raw_tools = _supports_raw_tool_history(model_config)
    seen_call_ids: set[str] = set()
    rewritten_tool_ids: dict[int, str] = {}
    projected: list[ChatMessage] = []
    for idx, entry in enumerate(candidates):
        msg = entry.message
        role = getattr(msg, "role", None)
        if role == "assistant" and getattr(msg, "tool_calls", None):
            if idx in paired_assistants:
                if raw_tools:
                    entry_run_id = getattr(getattr(entry, "provenance", None), "run_id", None)
                    updated_calls = []
                    for call_idx, (call, tool_pos) in enumerate(
                        zip(msg.tool_calls, paired_assistants[idx], strict=True)
                    ):
                        effective_id = _unique_call_id(
                            call.provider_call_id,
                            run_id=entry_run_id,
                            sequence=entry.sequence,
                            call_idx=call_idx,
                            seen=seen_call_ids,
                        )
                        rewritten_tool_ids[tool_pos] = effective_id
                        updated_calls.append(
                            call
                            if effective_id == call.provider_call_id
                            else call.model_copy(update={"provider_call_id": effective_id})
                        )
                    payload = msg.model_dump(mode="python", exclude={"continuation"})
                    payload["tool_calls"] = tuple(updated_calls)
                    projected.append(ChatMessage.model_validate(payload))
                else:
                    projected.append(
                        ChatMessage(role="assistant", content=_render_tool_calls_text(msg))
                    )
            elif msg.content.strip():
                projected.append(ChatMessage(role="assistant", content=msg.content))
        elif role == "tool":
            if idx in paired_tools and raw_tools:
                payload = msg.model_dump(mode="python", exclude={"continuation"})
                payload["tool_call_id"] = rewritten_tool_ids[idx]
                projected.append(ChatMessage.model_validate(payload))
            else:
                projected.append(
                    ChatMessage(role="assistant", content=_render_tool_result_text(msg))
                )
        else:
            projected.append(
                ChatMessage.model_validate(
                    msg.model_dump(mode="python", exclude={"continuation"})
                )
            )

    messages = tuple(projected)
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
