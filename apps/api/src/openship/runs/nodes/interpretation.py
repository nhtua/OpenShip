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
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError

from ...capabilities.contracts import FrozenModel
from ...providers.contracts import ChatMessage, ModelRequest
from ...providers.errors import ProviderError
from ..sessions.context import build_session_context, build_stage_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.evidence import (
    EvidenceCatalog,
    EvidenceReferenceError,
    format_selected_attachments,
    render_stage_prompt,
    require_citations,
)
from ..sessions.runtime import SessionRuntime
from ..sessions.stages import (
    StageKey,
    commit_stage_input,
    load_committed_stage,
)
from ..sessions.state import ConversationEntry, ConversationState
from ..tasks.clarification import create_pre_plan_clarification
from ..tasks.inference import (
    _ASSESSMENT_KEYS,
    _correction_prompt,
    _envelope,
    _unwrap,
)
from ..tasks.state import TaskStateError
from ..tasks.v6_decisions import PROMPT_LIMIT
from ..tasks.v6_state import task_for_run
from ..titles import clean_title, is_first_user_turn

#: The one contract this stage answers with. ``classification`` is the whole
# vocabulary: an unreadable envelope is a refusal, never a defaulted task.
INTERPRETATION_PURPOSE = "interpretation"
_CLASSIFICATIONS = frozenset({"informational", "clarification", "task", "blocked"})
_INTERPRETATION_KEYS = _ASSESSMENT_KEYS | {"title"}


class Interpretation(FrozenModel):
    classification: Literal["informational", "clarification", "task", "blocked"]
    explanation: str = ""
    citation_tokens: tuple[str, ...] = ()
    missing_information: tuple[str, ...] = ()
    title: str | None = None


def _interpretation_stage_key(
    entries: tuple[ConversationEntry, ...],
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    *,
    purpose: str = INTERPRETATION_PURPOSE,
    attempt: int = 1,
) -> StageKey:
    """The identity of one interpretation stage: the admitted context and its receipt.

    The evidence digest is the shared catalog's own digest, so interpretation
    and planning are pinned to the same admitted records: a stage cannot claim
    a turn was interpreted over evidence the later planning stage does not see.
    """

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
        purpose=purpose,
        plan_revision=0,
        step_id=purpose,
        attempt=attempt,
        input_digest=digest(bound),
        evidence_digest=catalog.digest,
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def _request_interpretation(
    state: ConversationState,
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    extra_messages: tuple[ChatMessage, ...] = (),
    *,
    is_first_turn: bool = False,
) -> ModelRequest:
    """The bounded question this stage asks over the admitted history."""
    context = build_session_context(
        state,
        execution=runtime.execution,
        model_config=runtime.model_config,
        active_run_id=runtime.run_id,
        episode_run_ids=getattr(runtime, "episode_run_ids", ()),
    )
    instruction = ChatMessage(
        role="user",
        content=_interpretation_prompt(runtime, catalog, is_first_turn=is_first_turn),
    )
    return ModelRequest(
        messages=context.messages + (instruction,) + extra_messages,
        max_output_tokens=min(
            runtime.model_config.limits.max_output_tokens,
            runtime.execution.loop_limits.max_output_tokens_per_request,
        ),
        tools=(),
        tool_choice="none",
        required_capabilities=frozenset({"streaming"}),
    )


def _interpretation_prompt(
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    *,
    is_first_turn: bool = False,
) -> str:
    """The one question the interpretation stage asks, over the shared receipt.

    The citation surface is the same one the planning stage renders: both
    stages see the same admitted message and upload tokens, so an answer that
    cites something outside that receipt is refused by the same door rather
    than by a second, drifting list.
    """
    capabilities = (
        ", ".join(sorted({str(ref.id) for ref in runtime.execution.allowed_capabilities})) or "none"
    )
    citations = render_stage_prompt(
        catalog, purpose="interpret the admitted conversation turn"
    )
    attached = format_selected_attachments(
        catalog, getattr(runtime.execution, "selected_artifacts", ()) or ()
    )
    title_field = (
        ", optional title (a short, at-most-50-character conversation title summarizing the request)"
        if is_first_turn
        else ""
    )
    return "\n".join(
        (
            (
                "You are the interpretation stage of one continuing conversation run. "
                "You have no tools: answer with text only, exactly one JSON object and "
                "no prose around it."
            ),
            citations.prompt,
            *((attached,) if attached else ()),
            (
                "classification is one of informational|clarification|task|blocked; "
                "failure is one of none|known|material|uncertain|denied|policy|budget. "
                "Begin explanation with 'reasoning: single-hop|multi-step — ' "
                "before classifying (single-hop = direct text, no tools; "
                "multi-step = needs tools)."
            ),
            (
                f"The capabilities this run may use: {capabilities}. "
                "Name none of them in your answer."
            ),
            (
                "Only top-level key: assessment, wrapping the fields below: "
                "classification, failure, optional explanation, "
                "optional evidence_refs (the citation tokens above it cites) and "
                f"optional missing_information{title_field}; nothing outside these keys is accepted. "
                "Never capabilities, never source, never task."
            ),
        )
    )


def _plan_stage_of(classification: str, explanation: str) -> str:
    """The cursor stage an interpreted turn earns.

    Any ``task`` classification ALWAYS routes directly to ``task``
    (``draft_plan``), regardless of whether ``explanation`` includes a
    ``reasoning:`` sentinel. An ``informational`` classification escalates to
    ``task`` only when the forced reasoning block reports ``multi-step``;
    single-hop informational turns stay on ``answer``, and ``clarification`` /
    ``blocked`` stay on ``not_ready``.
    """
    if classification == "task":
        return "task"
    if classification == "informational":
        return "task" if _reasoning_is_multi_step(explanation) else "answer"
    return {
        "clarification": "not_ready",
        "blocked": "not_ready",
    }[classification]


def _reasoning_is_multi_step(explanation: str) -> bool:
    """Was the forced reasoning block's verdict multi-step?

    The envelope accepts no extra keys, so the reasoning verdict rides inside
    ``explanation``: the prompt requires it to open with
    ``reasoning: single-hop|multi-step — <complexity assessment>``. Only an
    explicit ``multi-step`` verdict — a multi-tool or multi-stage intent such
    as search -> fetch -> process -> continue — earns the ``task`` stage; a
    single-hop turn stays on the ``answer`` route even when it was
    classified as work, because nothing here invents a plan.
    """
    head, _, _ = explanation.partition("—")
    marker, _, verdict = head.partition(":")
    return "reasoning" in marker and "multi-step" in verdict


def _assessment_of(envelope: dict) -> Interpretation:
    """Read the model's envelope as an interpretation, or refuse truthfully.

    The stage reuses the maintained assessment shape: it must carry an
    ``assessment`` object whose classification the server can name. Nothing is
    defaulted, so a missing, unreadable or foreign shape is a refusal.
    """
    data = _unwrap(envelope.get("assessment"), "assessment")
    if not isinstance(data, dict) or not set(data) <= _INTERPRETATION_KEYS:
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
            title=clean_title(data.get("title")),
        )
    except ValidationError as invalid:
        raise ProviderError("invalid_response", cause=invalid) from invalid


def build_nodes(
    *, runtime_factory: Callable[[], SessionRuntime], corrections: int = 0
) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""
    if not isinstance(corrections, int) or isinstance(corrections, bool) or corrections < 0:
        raise ValueError("corrections must not be negative")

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
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        # The same admitted receipt the planning stage reads: one catalog, one
        # digest, one citation surface. Interpretation commits it the way
        # planning replays it, so neither stage can plan over records the
        # other was never shown. A runtime that carries no durable session -
        # the unit door's stand-in - refuses here, before any model call.
        durable_session = session_factory()
        if durable_session is None:
            raise ProviderError("configuration_error")
        with durable_session as db:
            stage_context = build_stage_context(
                db,
                state=conversation_state,
                runtime=runtime,
                purpose="interpret",
            )
        catalog = stage_context.catalog
        stage_key = _interpretation_stage_key(conversation_state.entries, runtime, catalog)
        input_key = StageKey(
            session_id=session_id,
            epoch=runtime.execution.session_epoch,
            run_id=runtime.run_id,
            purpose="stage-input",
            plan_revision=0,
            step_id=None,
            attempt=None,
            input_digest=stage_context.input_digest,
            evidence_digest=stage_context.evidence_digest,
            model_binding=stage_context.model_binding,
        )
        input_ref = input_key.identity
        committed = None
        with session_factory() as db:
            committed = load_committed_stage(db, stage_key)
            if committed is None:
                input_ref = commit_stage_input(db, key=input_key, context=stage_context)
                db.commit()

        class Unreadable(Exception):
            def __init__(self, code: str, error: ProviderError, raw_text: str) -> None:
                self.code = code
                self.error = error
                self.raw_text = raw_text
                super().__init__(error.safe_message)

        correction_messages: list[ChatMessage] = []

        def parse(generated):
            text = generated if isinstance(generated, str) else _text_of(generated)
            try:
                interpretation = _assessment_of(_envelope(text))
            except ProviderError as refused:
                raise Unreadable("interpretation_invalid", refused, text) from refused
            try:
                require_citations(catalog, interpretation.citation_tokens)
            except EvidenceReferenceError as refused:
                error = ProviderError(
                    "invalid_response",
                    safe_message=f"The interpretation cited an un-admitted record ({refused}).",
                    cause=refused,
                )
                raise Unreadable("evidence_reference_invalid", error, text) from refused
            return interpretation.model_dump(mode="json")

        first_turn = is_first_user_turn(conversation_state.entries)
        payload = None
        refusal_code = "interpretation_invalid"
        for attempt in range(corrections + 1):
            try:
                payload = runtime.run_stage(
                    "interpret",
                    lambda: _request_interpretation(
                        conversation_state,
                        runtime,
                        catalog,
                        tuple(correction_messages),
                        is_first_turn=first_turn,
                    ),
                    key=stage_key,
                    parse=parse,
                )
                break
            except Unreadable as refused:
                refusal_code = refused.code
                if attempt >= corrections:
                    return {
                        "cursor": {
                            "stage": "refusal",
                            "run_id": str(runtime.run_id),
                            "refusal_code": refusal_code,
                        },
                        "refusal_code": refusal_code,
                    }
                if refused.raw_text.strip():
                    correction_messages.append(
                        ChatMessage(role="assistant", content=refused.raw_text)
                    )
                correction_messages.append(
                    ChatMessage(role="user", content=_correction_prompt(refused.error))
                )
        classification = payload["classification"]
        wanted = tuple(str(item) for item in (payload.get("missing_information") or ()))
        if classification == "clarification" and wanted:
            # Actionable missing intent: the turn asks for work this runtime
            # cannot plan yet, so the maintained door mints the deterministic
            # task shell that owns the clarification request. Revision 1 stays
            # the task's reserved first revision, ``digest`` stays None (the
            # explicit no-plan marker) and no plan row or executable authority
            # is written here; an informational, conversational or unreadable
            # turn never reaches this door, so it mints no task and dispatches
            # no tool.
            prompt = ("What is still missing: " + "; ".join(wanted))[:PROMPT_LIMIT]
            try:
                with session_factory() as db:
                    existing_task = task_for_run(db, runtime.run_id)
                    if existing_task is not None and existing_task.digest is not None:
                        # The run already owns a planned task, so the clarification
                        # parks a durable wait on THAT task instead of minting a
                        # pre-plan shell (which would fight the published plan).
                        return {
                            "interpretation": payload,
                            "cursor": {
                                "stage": "prepare_wait",
                                "run_id": str(runtime.run_id),
                                "wait_kind": "clarification",
                                "task_id": str(existing_task.id),
                                "plan_revision": int(existing_task.current_revision),
                                "prompt": prompt,
                            },
                        }
                    request = create_pre_plan_clarification(
                        db,
                        runtime.claim,
                        prompt=prompt,
                        now=datetime.now(UTC),
                    )
                    db.commit()
            except TaskStateError as blocked:
                raise ProviderError("configuration_error", cause=blocked) from blocked
            return {
                "interpretation": payload,
                "cursor": {
                    "stage": "prepare_wait",
                    "run_id": str(runtime.run_id),
                    "wait_kind": "clarification",
                    "task_id": str(request.task_id),
                    "plan_revision": int(request.plan_revision),
                    "prompt": prompt,
                },
            }
        stage = _plan_stage_of(classification, payload.get("explanation") or "")
        result: dict = {
            "interpretation": payload,
            "cursor": {
                "stage": stage,
                "run_id": str(runtime.run_id),
                # The receipt this stage committed: planning replays exactly
                # this admission instead of re-deriving - and drifting - its
                # own, and refuses if the digests no longer match.
                "stage_input_ref": input_ref,
                # A fresh user turn plans a brand-new revision: it never owes
                # the previous turn's step set, so planning skips the revision
                # classifier for it.
                "new_turn_plan": stage == "task",
            },
        }
        if stage in ("answer", "task"):
            result["task_cursor"] = None
        return result

    def refusal(state: dict) -> dict:
        """The truthful end of an unreadable interpretation or plan: zero dispatch."""
        runtime_factory()
        code = (
            (state.get("cursor") or {}).get("refusal_code")
            or state.get("refusal_code")
            or "interpretation_invalid"
        )
        if code == "evidence_reference_invalid":
            explanation = (
                "This runtime could not verify the admitted evidence references, so it "
                "started no task and dispatched no tool. Nothing was changed."
            )
        elif code == "plan_invalid":
            explanation = (
                "This runtime could not validate the proposed plan, so it "
                "started no task and dispatched no tool. Nothing was changed."
            )
        else:
            explanation = (
                "This runtime could not read the interpretation of that turn, so it "
                "started no task and dispatched no tool. Nothing was changed."
            )
        return {
            "assistant_response": explanation,
            "finish_reason": "refusal",
            "usage": None,
            "refusal_code": code,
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
