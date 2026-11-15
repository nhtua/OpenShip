"""Fixed, conversation-scoped v6 graph for ordinary chat continuity."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Annotated, Any, Literal, get_args
from uuid import UUID, uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError
from typing_extensions import TypedDict

from ..providers.errors import ProviderError
from .sessions.context import build_session_context
from .sessions.runtime import SessionRuntime
from .sessions.state import ConversationEntry, ConversationState, merge_entries

InvocationMode = Literal["new_input", "resume_interrupt", "recover"]


class ConversationGraphState(TypedDict, total=False):
    entries: Annotated[list[dict[str, Any]], lambda left, right: _merge_entry_dicts(left, right)]
    new_input: dict[str, Any]
    invocation_mode: InvocationMode
    committed_request: dict[str, Any]
    active_run_id: str
    session_id: str
    conversation_id: str
    project_id: str
    epoch: int
    graph_version: int
    state_version: int
    input_frontier: int
    model_binding: tuple[str, str, str]
    assistant_response: str
    finish_reason: str | None
    error: str | None
    draft: Any
    cursor: dict[str, Any] | None
    usage: dict[str, Any] | None
    published_entry_id: str


def _merge_entry_dicts(left, right):
    entries = merge_entries(
        tuple(_entry(item) for item in left or ()),
        tuple(_entry(item) for item in right or ()),
    )
    return [entry.model_dump(mode="json") for entry in entries]


def _entry(value: dict[str, Any]) -> ConversationEntry:
    return ConversationEntry.model_validate_json(json.dumps(value))


def _text_result(result) -> tuple[str, str | None, dict | None]:
    if isinstance(result, str):
        return result, "stop", None
    text = (
        result.get("text", result.get("assistant_response"))
        if isinstance(result, dict)
        else getattr(result, "text", None)
    )
    if text is None:
        text = getattr(result, "assistant_response", None)
    if not isinstance(text, str) or not text.strip():
        raise ProviderError("invalid_response")
    usage = (
        result.get("usage")
        if isinstance(result, dict)
        else getattr(result, "usage", None)
    )
    finish_reason = (
        result.get("finish_reason", "stop")
        if isinstance(result, dict)
        else getattr(result, "finish_reason", "stop")
    )
    return text, finish_reason, (
        usage.model_dump(mode="json") if hasattr(usage, "model_dump") else usage
    )


def _generation_stage_key(entries, runtime):
    from .sessions.stages import StageKey

    def digest(value):
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()

    # Ordinary answers have one purpose/step/attempt. The input digest binds
    # the admitted context while excluding this run's own public assistant
    # materialization, which may appear after resume or recovery.
    bound_entries = [
        entry.model_dump(mode="json")
        for entry in entries
        if not (
            entry.provenance.run_id == runtime.run_id
            and entry.message.role == "assistant"
        )
    ]
    return StageKey(
        session_id=runtime.execution.session_id,
        epoch=runtime.execution.session_epoch,
        run_id=runtime.run_id,
        purpose="generation",
        plan_revision=0,
        step_id="ordinary-answer",
        attempt=1,
        input_digest=digest(bound_entries),
        evidence_digest=digest(
            [item.model_dump(mode="json") for item in runtime.execution.selected_artifacts]
        ),
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def build_conversation_graph(
    checkpointer: BaseCheckpointSaver,
    *,
    runtime_factory: Callable[[], SessionRuntime],
):
    """Build a fixed entry/reconcile → interpret → answer/wait → publish graph."""

    def entry_reconcile(state: ConversationGraphState) -> dict:
        runtime = runtime_factory()
        updates: dict[str, Any] = {}
        identity = {
            "session_id": str(runtime.execution.session_id),
            "conversation_id": str(runtime.execution.task_context.conversation_id),
            "project_id": str(runtime.execution.task_context.project_id),
            "epoch": runtime.execution.session_epoch,
            "graph_version": 6,
            "state_version": 1,
            "input_frontier": runtime.execution.input_frontier,
        }
        for key in (
            "session_id",
            "conversation_id",
            "project_id",
            "epoch",
            "graph_version",
            "state_version",
        ):
            if key in state and state[key] != identity[key]:
                raise ProviderError("configuration_error")
        updates.update(identity)
        mode = state.get("invocation_mode", "new_input" if state.get("new_input") else "recover")
        if mode not in get_args(InvocationMode):
            raise ProviderError("invalid_request")
        if mode == "new_input":
            previous_cursor = state.get("cursor") or {}
            if previous_cursor and previous_cursor.get("stage") not in {"finished", "complete"}:
                raise ProviderError(
                    "execution_interrupted",
                    safe_message="The existing conversation episode must be reconciled before new input.",
                )
            raw = state.get("new_input")
            if raw is None:
                raise ProviderError("invalid_request")
            entry = _entry(raw)
            updates["entries"] = [entry.model_dump(mode="json")]
            updates.update(
                finish_reason=None,
                error=None,
                parked=None,
                draft=None,
                cursor=None,
                assistant_response="",
                usage=None,
                active_run_id=str(runtime.run_id),
                model_binding=runtime.model_binding,
            )
        elif mode == "recover":
            if not state.get("cursor"):
                raise ProviderError("invalid_request")
            if state.get("active_run_id") != str(runtime.run_id):
                raise ProviderError("lease_lost")
        else:
            raise ProviderError("invalid_request", safe_message="Use a committed resume command.")
        if state.get("active_run_id") == str(runtime.run_id):
            saved_binding = state.get("model_binding")
            if saved_binding is not None and tuple(saved_binding) != runtime.model_binding:
                raise ProviderError("unsupported_capability", safe_message="The active conversation episode is pinned to another model configuration.")
        updates["invocation_mode"] = mode
        return updates

    def interpret(state: ConversationGraphState) -> dict:
        runtime = runtime_factory()
        committed = state.get("committed_request")
        if committed:
            request_id = committed.get("request_id")
            if not request_id:
                raise ProviderError("invalid_request")
            return {"cursor": {"stage": "wait", "request_id": request_id}}
        return {"cursor": {"stage": "answer", "run_id": str(runtime.run_id)}}

    def route(state: ConversationGraphState) -> str:
        return "wait" if (state.get("cursor") or {}).get("stage") == "wait" else "answer"

    def after_answer(state: ConversationGraphState) -> str:
        return "end" if state.get("parked") else "publish"

    def wait(state: ConversationGraphState) -> dict:
        cursor = state.get("cursor") or {}
        request_id = cursor.get("request_id")
        if not request_id:
            raise ProviderError("invalid_request")
        decision = interrupt({"request_id": request_id})
        runtime = runtime_factory()
        saved_binding = state.get("model_binding")
        if saved_binding is not None and tuple(saved_binding) != runtime.model_binding:
            raise ProviderError(
                "unsupported_capability",
                safe_message="A committed decision must resume with its pinned model configuration.",
            )
        validator = getattr(runtime.clients, "validate_decision", None)
        if validator is None or not validator(request_id, decision):
            raise ProviderError("invalid_request")
        return {
            "cursor": None,
            "active_run_id": str(runtime.run_id),
            "assistant_response": "",
            "finish_reason": None,
        }

    def answer(state: ConversationGraphState) -> dict:
        runtime = runtime_factory()
        try:
            entries = tuple(_entry(item) for item in state.get("entries", ()))
        except (TypeError, ValueError, ValidationError) as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        try:
            conversation_state = ConversationState(
                session_id=runtime.execution.session_id,
                conversation_id=runtime.execution.task_context.conversation_id,
                project_id=runtime.execution.task_context.project_id,
                epoch=runtime.execution.session_epoch,
                graph_version=6,
                state_version=1,
                entries=entries,
                input_frontier=runtime.execution.input_frontier,
                artifact_refs=runtime.execution.selected_artifacts,
            )
        except (TypeError, ValueError, ValidationError) as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        task_turn = getattr(runtime.clients, "task_turn", None)
        if task_turn is not None:
            task_result = runtime.invoke_task_lifecycle(conversation_state)
            text, finish_reason, usage = _text_result(task_result)
            return {
                "assistant_response": text,
                "finish_reason": finish_reason,
                "usage": usage,
                "parked": (
                    task_result.get("parked")
                    if isinstance(task_result, dict)
                    else getattr(task_result, "parked", None)
                ),
            }
        try:
            request = build_session_context(
                conversation_state,
                execution=runtime.execution,
                model_config=runtime.model_config,
            )
        except ProviderError as refused:
            if refused.code != "context_limit_exceeded":
                raise
            raise
        client = runtime.clients
        answer_call = getattr(client, "answer", None)
        if answer_call is None:
            raise ProviderError("configuration_error")
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        from .sessions.stages import (
            StageResult,
            commit_stage_result,
            load_committed_stage,
            mark_uncommitted_generation_dispositions,
        )

        stage_key = _generation_stage_key(entries, runtime)
        result = None
        db = session_factory()
        if db is not None:
            with db:
                result = load_committed_stage(db, stage_key)
        if result is not None:
            result = result.payload
        else:
            db = session_factory()
            if db is not None:
                with db:
                    mark_uncommitted_generation_dispositions(
                        db, session_id=runtime.execution.session_id, run_id=runtime.run_id
                    )
                    db.commit()
            generated = answer_call(request)
            text, finish_reason, usage = _text_result(generated)
            payload = {
                "text": text,
                "finish_reason": finish_reason,
                "usage": usage,
            }
            references = {}
            attempt_id = getattr(client, "last_attempt_id", None)
            if attempt_id is not None:
                references["attempt_id"] = str(attempt_id)
            db = session_factory()
            if db is not None:
                with db:
                    commit_stage_result(
                        db,
                        key=stage_key,
                        result=StageResult(payload=payload, references=references),
                    )
                    db.commit()
            result = payload
        text = result["text"]
        finish_reason = result["finish_reason"]
        usage = result["usage"]
        return {
            "assistant_response": text,
            "finish_reason": finish_reason,
            "usage": usage,
        }

    def publish(state: ConversationGraphState) -> dict:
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
                    else _entry(entry)
                )
                return {
                    "entries": [published.model_dump(mode="json")],
                    "published_entry_id": str(published.id),
                }
        # Framework-only invocation still writes the answer to persistent state.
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

    builder = StateGraph(ConversationGraphState)
    builder.add_node("entry_reconcile", entry_reconcile)
    builder.add_node("interpret", interpret)
    builder.add_node("answer", answer)
    builder.add_node("wait", wait)
    builder.add_node("publish", publish)
    builder.set_entry_point("entry_reconcile")
    builder.add_edge("entry_reconcile", "interpret")
    builder.add_conditional_edges("interpret", route, {"answer": "answer", "wait": "wait"})
    builder.add_conditional_edges(
        "answer", after_answer, {"publish": "publish", "end": END}
    )
    builder.add_edge("wait", "answer")
    builder.add_edge("publish", END)
    return builder.compile(checkpointer=checkpointer)
