"""The interpretation stage of the one continuing conversation graph.

Interpretation reads the admitted conversation and answers what kind of turn
this is: an informational answer, a needed clarification, executable work or a
genuine blocker. It never invents executable work: an envelope the server cannot
read ends in a truthful refusal with zero task rows and zero tool dispatch, and
never in a ``task`` fallback. Citation validation is owned by the later stage
context; the stage only records the tokens the model named.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Literal

from pydantic import ValidationError

from ...capabilities.contracts import FrozenModel
from ...providers.contracts import ChatMessage, ModelRequest
from ...providers.errors import ProviderError
from ..sessions.context import build_session_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.runtime import SessionRuntime
from ..sessions.stages import (
    StageKey,
    StageResult,
    commit_stage_result,
    load_committed_stage,
)
from ..sessions.state import ConversationEntry, ConversationState
from ..tasks.inference import (
    _ASSESSMENT_KEYS,
    _envelope,
    _unwrap,
)

#: The one contract this stage answers with. ``classification`` is the whole
# vocabulary: an unreadable envelope is a refusal, never a defaulted task.
INTERPRETATION_PURPOSE = "interpretation"
_CLASSIFICATIONS = frozenset({"informational", "clarification", "task", "blocked"})


class Interpretation(FrozenModel):
    classification: Literal["informational", "clarification", "task", "blocked"]
    explanation: str = ""
    citation_tokens: tuple[str, ...] = ()
    missing_information: tuple[str, ...] = ()


def _interpretation_stage_key(
    entries: tuple[ConversationEntry, ...], runtime: SessionRuntime
) -> StageKey:
    """The identity of this interpretation turn: the admitted context only."""

    def digest(value):
        return hashlib.sha256(
            json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()

    bound = [entry.model_dump(mode="json") for entry in entries]
    return StageKey(
        session_id=runtime.execution.session_id,
        epoch=runtime.execution.session_epoch,
        run_id=runtime.run_id,
        purpose=INTERPRETATION_PURPOSE,
        plan_revision=0,
        step_id=INTERPRETATION_PURPOSE,
        attempt=1,
        input_digest=digest(bound),
        evidence_digest=digest(
            [item.model_dump(mode="json") for item in runtime.execution.selected_artifacts]
        ),
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def _request_interpretation(
    state: ConversationState,
    runtime: SessionRuntime,
) -> ModelRequest:
    """The bounded question this stage asks over the admitted history."""
    context = build_session_context(
        state,
        execution=runtime.execution,
        model_config=runtime.model_config,
    )
    instruction = ChatMessage(role="user", content=_interpretation_prompt(runtime))
    return ModelRequest(
        messages=context.messages + (instruction,),
        max_output_tokens=min(
            runtime.model_config.limits.max_output_tokens,
            runtime.execution.loop_limits.max_output_tokens_per_request,
        ),
        tools=(),
        tool_choice="none",
        required_capabilities=frozenset({"streaming"}),
    )


def _interpretation_prompt(runtime: SessionRuntime) -> str:
    """The one question the interpretation stage asks, in the conversation shape.

    This stage owns its own prompt: the task-run prompt the maintained inference
    module builds belongs to a run that has a plan, sandbox profiles and tool
    allowances, and a conversation turn has none of those yet. Only the fields a
    conversation runtime always carries appear here, so an unreadable answer is a
    property of the model, never of a missing task contract.
    """
    capabilities = (
        ", ".join(sorted({str(ref.id) for ref in runtime.execution.allowed_capabilities})) or "none"
    )
    return "\n".join(
        (
            (
                "You are the interpretation stage of one continuing conversation run. "
                "You have no tools: answer with text only, exactly one JSON object and "
                "no prose around it."
            ),
            "Stage: interpret the admitted conversation turn.",
            (
                "classification is one of informational|clarification|task|blocked; "
                "failure is one of none|known|material|uncertain|denied|policy|budget."
            ),
            (
                "Answer with exactly one JSON object and nothing around it. Its only "
                f"top-level key is assessment, whose value is that object itself. Allowed capabilities: {capabilities}."
            ),
        )
    )


def _assessment_of(envelope: dict) -> Interpretation:
    """Read the model's envelope as an interpretation, or refuse truthfully.

    The stage reuses the maintained assessment shape: it must carry an
    ``assessment`` object whose classification the server can name. Nothing is
    defaulted, so a missing, unreadable or foreign shape is a refusal.
    """
    data = _unwrap(envelope.get("assessment"), "assessment")
    if not isinstance(data, dict) or not set(data) <= _ASSESSMENT_KEYS:
        raise ProviderError(
            "invalid_response",
            safe_message=(
                "The interpretation envelope is not one assessment this stage "
                "declares."
            ),
        )
    classification = data.get("classification")
    if classification not in _CLASSIFICATIONS:
        raise ProviderError(
            "invalid_response",
            safe_message=(
                "The interpretation names a classification this runtime does "
                "not have; it is never defaulted to a task."
            ),
        )
    try:
        return Interpretation(
            classification=classification,
            explanation=str(data.get("explanation") or ""),
            citation_tokens=tuple(str(item) for item in (data.get("evidence_refs") or ())),
            missing_information=tuple(
                str(item) for item in (data.get("missing_information") or ())
            ),
        )
    except ValidationError as invalid:
        raise ProviderError("invalid_response", cause=invalid) from invalid


def build_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""

    def interpret(state: dict) -> dict:
        runtime = runtime_factory()
        entries = tuple(
            ConversationEntry.model_validate_json(json.dumps(item))
            for item in state.get("entries") or ()
        )
        session_id = runtime.execution.session_id
        try:
            conversation_state = ConversationState(
                session_id=session_id,
                conversation_id=runtime.execution.task_context.conversation_id,
                project_id=runtime.execution.task_context.project_id,
                epoch=runtime.execution.session_epoch,
                graph_version=6,
                state_version=STATE_VERSION,
                entries=entries,
                input_frontier=runtime.execution.input_frontier,
                artifact_refs=runtime.execution.selected_artifacts,
            )
        except (TypeError, ValueError, ValidationError) as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        stage_key = _interpretation_stage_key(conversation_state.entries, runtime)
        session_factory = runtime.session_factory
        committed = None
        ledger = session_factory() if session_factory is not None else None
        if ledger is not None:
            with ledger as db:
                committed = load_committed_stage(db, stage_key)
        if committed is not None:
            payload = committed.payload
        else:
            request = _request_interpretation(conversation_state, runtime)
            interpret_call = getattr(runtime.clients, "interpret", None)
            if interpret_call is None:
                raise ProviderError("configuration_error")
            generated = interpret_call(request)
            text = generated if isinstance(generated, str) else _text_of(generated)
            try:
                envelope = _envelope(text)
                interpretation = _assessment_of(envelope)
            except ProviderError:
                # An unreadable envelope ends the turn truthfully: the stage
                # records no interpretation and the graph routes to the refusal
                # end, which creates no task and dispatches no tool.
                return {
                    "cursor": {"stage": "refusal", "run_id": str(runtime.run_id)},
                }
            payload = interpretation.model_dump(mode="json")
            ledger = session_factory() if session_factory is not None else None
            if ledger is not None:
                with ledger as db:
                    commit_stage_result(
                        db,
                        key=stage_key,
                        result=StageResult(
                            payload=payload,
                            references={
                                key: str(value)
                                for key, value in (
                                    ("attempt_id", getattr(runtime.clients, "last_attempt_id", None)),
                                )
                                if value is not None
                            },
                        ),
                    )
                    db.commit()
        classification = payload["classification"]
        routing = {
            "informational": "answer",
            "clarification": "not_ready",
            "task": "not_ready",
            "blocked": "not_ready",
        }[classification]
        return {
            "interpretation": payload,
            "cursor": {"stage": routing, "run_id": str(runtime.run_id)},
        }

    def refusal(state: dict) -> dict:
        """The truthful end of an unreadable interpretation: zero dispatch."""
        runtime_factory()
        explanation = (
            "This runtime could not read the interpretation of that turn, so it "
            "started no task and dispatched no tool. Nothing was changed."
        )
        return {
            "assistant_response": explanation,
            "finish_reason": "refusal",
            "usage": None,
            "refusal_code": "interpretation_invalid",
            "cursor": None,
            "draft": None,
        }

    def not_ready(state: dict) -> dict:
        """The truthful end of a task-classified turn until planning lands.

        Planning, dispatch and verification belong to the next task; this
        runtime says so instead of pretending the turn was informational or
        silently routing it through an older engine. Zero task rows and zero
        dispatches exist when this end publishes.
        """
        runtime_factory()
        interpretation = state.get("interpretation") or {}
        wanted = "; ".join(str(item) for item in interpretation.get("missing_information") or ())
        wanted_prefix = f" What is still missing: {wanted}." if wanted else ""
        return {
            "assistant_response": (
                "This turn asked for work this runtime does not yet execute: the "
                "task path is not ready. No task was created and no tool was "
                f"dispatched, and the conversation stays exactly as it is."
                f"{wanted_prefix}"
            ),
            "finish_reason": "not_ready",
            "usage": None,
            "refusal_code": "task_path_not_ready",
            "cursor": None,
            "draft": None,
        }

    return {"interpret": interpret, "refusal": refusal, "not_ready": not_ready}


def _text_of(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return str(result.get("text") or result.get("assistant_response") or "")
    return str(getattr(result, "text", None) or getattr(result, "assistant_response", "") or "")
