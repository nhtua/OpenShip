"""The one continuing conversation graph for the v6-native runtime.

One factory, one fixed topology and one guarded saver: the worker invokes this
graph on the session's root thread, and every stage of an episode - reconcile,
interpret, answer, wait, publish - runs inside it. There is no nested task
graph, no run-local in-memory saver and no older runtime behind any node.

Nodes are the named stage services in ``runs/nodes``: each performs its owned
ledger transitions and returns only serializable deltas, so the checkpoint
never carries a client, a credential or a live claim.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Annotated, Any, Literal, get_args

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, StateGraph
from pydantic import ValidationError
from typing_extensions import TypedDict

from ..providers.contracts import ChatMessage, ModelRequest
from ..providers.errors import ProviderError
from .nodes.execution import build_nodes as build_execution_nodes
from .nodes.interpretation import build_nodes as build_interpretation_nodes
from .nodes.planning import build_nodes as build_planning_nodes
from .nodes.publication import build_nodes as build_publication_nodes
from .nodes.reasoning import build_nodes as build_reasoning_nodes
from .nodes.repair import build_nodes as build_repair_nodes
from .nodes.waits import build_wait_nodes
from .sessions.context import (
    build_session_context,
    build_stage_context,
)
from .sessions.eligibility import STATE_VERSION
from .sessions.evidence import (
    EvidenceCatalog,
    EvidenceReferenceError,
    answer_basis,
    cited_tokens,
    read_projected_bytes,
    render_stage_prompt,
    require_citations,
    resolve_inspected_projection,
)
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
    interpretation: dict[str, Any] | None
    assistant_response: str
    finish_reason: str | None
    refusal_code: str | None
    error: str | None
    draft: Any
    task_id: str | None
    plan: dict[str, Any] | None
    task_cursor: dict[str, Any] | None
    cursor: dict[str, Any] | None
    usage: dict[str, Any] | None
    published_entry_id: str
    parked: str | None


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

    # Ordinary answers have one purpose/step/attempt. The input digest binds the
    # admitted context while excluding this run's own public assistant
    # materialization, which may appear after a resume or a recovery.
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
    """Build the fixed entry/reconcile -> interpret -> answer/wait -> publish graph."""

    def entry_reconcile(state: ConversationGraphState) -> dict:
        runtime = runtime_factory()
        updates: dict[str, Any] = {}
        identity = {
            "session_id": str(runtime.execution.session_id),
            "conversation_id": str(runtime.execution.task_context.conversation_id),
            "project_id": str(runtime.execution.task_context.project_id),
            "epoch": runtime.execution.session_epoch,
            "graph_version": 6,
            "state_version": STATE_VERSION,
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
                interpretation=None,
                refusal_code=None,
                assistant_response="",
                usage=None,
                task_id=None,
                plan=None,
                task_cursor=None,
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
                raise ProviderError(
                    "unsupported_capability",
                    safe_message="The active conversation episode is pinned to another model configuration.",
                )
        updates["invocation_mode"] = mode
        return updates

    def interpret(state: ConversationGraphState) -> dict:
        committed = state.get("committed_request")
        if committed:
            request_id = committed.get("request_id")
            if not request_id:
                raise ProviderError("invalid_request")
            return {"cursor": {"stage": "wait", "request_id": request_id}}
        return interpretation_nodes["interpret"](state)

    def route(state: ConversationGraphState) -> str:
        stage = (state.get("cursor") or {}).get("stage")
        if stage == "prepare_wait":
            return "prepare_wait"
        if stage == "wait":
            return "wait"
        if stage == "refusal":
            return "refusal"
        if stage == "not_ready":
            return "not_ready"
        if stage == "task":
            return "plan"
        return "answer"

    def after_answer(state: ConversationGraphState) -> str:
        return "end" if state.get("parked") else "publish"

    def after_wait(state: ConversationGraphState) -> str:
        # The graph's own resume pin: a committed decision resumes on the model
        # configuration the episode was admitted with, and the client door's
        # verdict on the resume identity is what releases the wait at all - the
        # choice itself is never read from this value, ``resume_decision`` reads
        # it back from the ledger.
        runtime = runtime_factory()
        saved_binding = state.get("model_binding")
        if saved_binding is not None and tuple(saved_binding) != runtime.model_binding:
            raise ProviderError(
                "unsupported_capability",
                safe_message="A committed decision must resume with its pinned model configuration.",
            )
        cursor = state.get("cursor") or {}
        validator = getattr(runtime.clients, "validate_decision", None)
        if validator is not None and not validator(cursor.get("request_id"), cursor.get("resumed")):
            raise ProviderError("invalid_request")
        return "resume_decision"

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
        from .sessions.stages import (
            StageKey,
            commit_stage_input,
        )

        # The answer stage is shown the same admitted receipt the reasoning
        # stages share: one catalog, one citation surface, one committed stage
        # input before the stage pays. Its instruction names the admitted
        # tokens; the stage's own later response never re-enters its own input.
        request = build_session_context(
            conversation_state,
            execution=runtime.execution,
            model_config=runtime.model_config,
            active_run_id=runtime.run_id,
            episode_run_ids=getattr(runtime, "episode_run_ids", ()),
        )
        # A runtime over a durable session is shown the same admitted receipt
        # the reasoning stages share: one catalog, one citation surface, one
        # committed stage input before the stage pays. The receipt read and the
        # evidence-byte read happen over their own read-only session, closed
        # before any ledger transaction opens - the store's file I/O never runs
        # inside a transaction that owns a row. The receipt is then committed
        # in a short transaction of its own that RE-CHECKS the session and run
        # identities the read was taken over before it writes: a receipt for a
        # session or run that changed while the bytes were being read is refused
        # instead of committed over stale identities.
        read_db = session_factory()
        answer_catalog: EvidenceCatalog | None = None
        excerpts: dict[str, tuple[bytes, int]] = {}
        if read_db is not None:
            try:
                stage_context = build_stage_context(
                    read_db,
                    state=conversation_state,
                    runtime=runtime,
                    purpose="answer",
                )
                try:
                    projection = resolve_inspected_projection(
                        read_db,
                        stage_context.catalog,
                        max_refs=8,
                    )
                except EvidenceReferenceError as invalid:
                    raise ProviderError(
                        "invalid_request",
                        safe_message=(
                            "the evidence this answer was shown no longer proves the "
                            "identity its receipt named."
                        ),
                    ) from invalid
            finally:
                # The read transaction closes here, before the byte read and
                # long before the receipt commit opens its own: no transaction
                # ever spans the store's file I/O.
                read_db.close()
            try:
                excerpts = read_projected_bytes(projection, max_bytes_per_ref=512)
            except EvidenceReferenceError as invalid:
                raise ProviderError(
                    "invalid_request",
                    safe_message=(
                        "a record this answer's receipt marked inspected no longer "
                        "proves its own bytes."
                    ),
                ) from invalid
            # The receipt's ``inspected`` stamp comes only from this byte half:
            # the read session above closed before any file I/O ran, so the
            # stamp is the store door's verdict - bytes read and rehashed -
            # taken with no session open. Records the byte half dropped keep
            # their ``metadata`` name and refuse an inspected citation.
            answer_catalog = stage_context.catalog.stamp_inspection(
                frozenset(excerpts)
            )
            input_key = StageKey(
                session_id=runtime.execution.session_id,
                epoch=runtime.execution.session_epoch,
                run_id=runtime.run_id,
                purpose="stage-input",
                plan_revision=0,
                step_id="answer",
                attempt=None,
                input_digest=stage_context.input_digest,
                evidence_digest=stage_context.evidence_digest,
                model_binding=stage_context.model_binding,
            )
            from ..artifacts.models import Artifact
            from ..execution.models import ToolOperation
            from .models import Run
            from .sessions.models import ConversationSession

            with session_factory() as db:
                session_row = db.get(ConversationSession, runtime.execution.session_id)
                run_row = db.get(Run, runtime.run_id)
                if (
                    session_row is None
                    or session_row.epoch != runtime.execution.session_epoch
                    or session_row.graph_version != 6
                    or run_row is None
                    or run_row.graph_version != 6
                ):
                    raise ProviderError(
                        "invalid_request",
                        safe_message=(
                            "the session or run this receipt names is no longer the "
                            "admission the evidence was read over."
                        ),
                    )
                for _projected_ref, identities in projection:
                    for identity in identities:
                        if isinstance(identity, tuple):
                            _payload_bytes, expected_digest = identity
                            fresh_op = db.get(ToolOperation, _projected_ref.operation_id)
                            if (
                                fresh_op is None
                                or fresh_op.status not in ("succeeded", "failed")
                                or fresh_op.result_digest != expected_digest
                            ):
                                raise ProviderError(
                                    "invalid_request",
                                    safe_message=(
                                        "a record whose bytes this answer read no longer "
                                        "proves the identity it was read for."
                                    ),
                                )
                            continue
                        # The receipt's evidence digests were computed over
                        # exactly the records whose bytes this read resolved:
                        # re-check each one's durable identity beside the
                        # commit, so a record swapped or lost while the bytes
                        # were in flight cannot leave a receipt claiming it
                        # was inspected.
                        fresh = db.get(Artifact, identity.id)
                        if (
                            fresh is None
                            or fresh.status != "ready"
                            or fresh.sha256 != identity.sha256
                            or fresh.size_bytes != identity.size_bytes
                        ):
                            raise ProviderError(
                                "invalid_request",
                                safe_message=(
                                    "a record whose bytes this answer read no longer "
                                    "proves the identity it was read for."
                                ),
                            )
                commit_stage_input(db, key=input_key, context=stage_context)
                db.commit()
            citations = render_stage_prompt(
                answer_catalog,
                purpose="answer from the admitted evidence",
                excerpts=excerpts,
            )
            request = ModelRequest(
                messages=request.messages
                + (
                    ChatMessage(
                        role="user",
                        content=(
                            "Answer only from the admitted conversation and cite "
                            "only these admitted records:\n" + citations.prompt
                            + "\nDeclare the basis of your answer on a final line: "
                            "'Basis: conversational' for an answer over the "
                            "conversation itself, or 'Basis: artifact' for one "
                            "resting on a record's bytes - an artifact-basis "
                            "answer must cite only records shown as [inspected]. "
                            "An answer that declares no basis is refused."
                        ),
                    ),
                ),
                max_output_tokens=request.max_output_tokens,
                tools=(),
                tool_choice="none",
                required_capabilities=request.required_capabilities,
            )

        def parse(generated):
            text, finish_reason, usage = _text_result(generated)
            if answer_catalog is not None:
                # The answer is only as honest as the receipt it was shown, and
                # only about what it actually cites. Its basis is DECLARED,
                # never guessed: the contract's ``Basis:`` line names either
                # ``conversational`` (an answer over the conversation itself)
                # or ``artifact`` (a claim resting on record bytes). An answer
                # that declares no basis declares nothing - omission is not
                # proof, so the stage refuses it. Every citation must resolve
                # in the receipt AND name a record whose bytes this turn's
                # projection actually rendered, artifact or operation alike: a
                # record the receipt marked inspected but the bounded window
                # never reached is named, not read, and a claim resting on it
                # is refused. An artifact-basis claim must cite at least one
                # record whose bytes this turn rendered - message citations name
                # conversation, never record bytes, so artifact basis behind
                # messages alone is refused; a conversational-basis answer
                # cites no record bytes at all and publishes whatever record
                # names its prose happens to mention.
                projected = frozenset(excerpts)
                basis = answer_basis(text)
                if basis is None:
                    raise ProviderError(
                        "invalid_response",
                        safe_message=(
                            "The answer never declared its basis under the stage "
                            "contract, so nothing proves what it rested on."
                        ),
                    )
                try:
                    cited = require_citations(
                        answer_catalog, cited_tokens(text), projected=projected
                    )
                except EvidenceReferenceError as invalid:
                    raise ProviderError(
                        "invalid_response",
                        safe_message=(
                            "The answer cited a record this turn's admission never "
                            "landed or whose bytes this turn never read."
                        ),
                    ) from invalid
                if basis == "artifact":
                    if not any(ref.kind in ("artifact", "operation", "report") for ref in cited):
                        raise ProviderError(
                            "invalid_response",
                            safe_message=(
                                "The answer declared its claim resting on record "
                                "bytes but cited no record this turn's projection "
                                "rendered - a message citation names conversation, "
                                "never record bytes."
                            ),
                        )
                elif any(ref.kind in ("artifact", "operation", "report") for ref in cited):
                    raise ProviderError(
                        "invalid_response",
                        safe_message=(
                            "The answer declared a conversational basis but cited "
                            "record bytes it does not rest on."
                        ),
                    )
            return {"text": text, "finish_reason": finish_reason, "usage": usage}

        result = runtime.run_stage(
            "answer",
            lambda: request,
            key=_generation_stage_key(entries, runtime),
            parse=parse,
        )
        return {
            "assistant_response": result["text"],
            "finish_reason": result["finish_reason"],
            "usage": result["usage"],
        }

    interpretation_nodes = build_interpretation_nodes(
        runtime_factory=runtime_factory, corrections=1
    )
    publication_nodes = build_publication_nodes(runtime_factory=runtime_factory)
    planning_nodes = build_planning_nodes(
        runtime_factory=runtime_factory, corrections=1
    )
    execution_nodes = build_execution_nodes(runtime_factory=runtime_factory)
    reasoning_nodes = build_reasoning_nodes(
        runtime_factory=runtime_factory, corrections=1
    )
    repair_nodes = build_repair_nodes(
        runtime_factory=runtime_factory, corrections=1
    )
    wait_nodes = build_wait_nodes(runtime_factory=runtime_factory)
    refuse = interpretation_nodes["refusal"]
    not_ready = interpretation_nodes["not_ready"]
    publish = publication_nodes["publish"]
    draft_plan = planning_nodes["draft_plan"]
    publish_plan = planning_nodes["publish_plan"]
    prepare_wait = wait_nodes["prepare_wait"]
    wait = wait_nodes["wait"]
    resume_decision = wait_nodes["resume_decision"]
    task_step = execution_nodes["task_step"]
    dispatch = execution_nodes["dispatch"]
    verify = execution_nodes["verify"]
    assess_next = reasoning_nodes["assess_next"]
    synthesize_answer = reasoning_nodes["synthesize_answer"]
    diagnose_failure = repair_nodes["diagnose_failure"]
    prepare_repair = repair_nodes["prepare_repair"]
    repair_stop = repair_nodes["repair_stop"]

    def after_draft(state: ConversationGraphState) -> str:
        return "refusal" if (state.get("cursor") or {}).get("stage") == "refusal" else "publish_plan"

    def after_publish(state: ConversationGraphState) -> str:
        # A Copilot run or an expanded-scope revision parks a durable approval
        # wait: the maintained request door lands the plan-confirmation request
        # BEFORE the interrupt, and no step, operation or input binding is
        # created until that decision exists.
        if (state.get("cursor") or {}).get("stage") == "plan_gate":
            return "prepare_wait"
        return "task_step"

    def after_step(state: ConversationGraphState) -> str:
        stage = (state.get("cursor") or {}).get("stage")
        if stage == "dispatch":
            return "dispatch"
        if stage in ("finish_task", "synthesize_answer"):
            return "synthesize_answer"
        if stage == "verify":
            # A result-only step declares no capability: its step node named
            # the verification edge itself, so the graph runs the verify node
            # on the step's declared verified inputs - no operation is
            # invented and no model turn is paid.
            return "verify"
        return "not_ready"

    def after_assess(state: ConversationGraphState) -> str:
        stage = (state.get("cursor") or {}).get("stage")
        if stage in (
            "diagnose_failure",
            "prepare_repair",
            "draft_plan",
            "task_step",
            "synthesize_answer",
            "prepare_wait",
            "repair_stop",
        ):
            return stage
        return "not_ready"

    def after_diagnose(state: ConversationGraphState) -> str:
        stage = (state.get("cursor") or {}).get("stage")
        return "prepare_repair" if stage == "prepare_repair" else "repair_stop"

    def after_resume(state: ConversationGraphState) -> str:
        # The stage the committed action unlocked, or the truthful copy a stop
        # settles: a decision that ends the episode publishes what it says and
        # dispatches nothing.
        stage = (state.get("cursor") or {}).get("stage")
        if stage in ("task_step", "draft_plan", "diagnose_failure", "synthesize_answer"):
            return stage
        return "publish"

    builder = StateGraph(ConversationGraphState)
    builder.add_node("entry_reconcile", entry_reconcile)
    builder.add_node("interpret", interpret)
    builder.add_node("answer", answer)
    builder.add_node("wait", wait)
    builder.add_node("prepare_wait", prepare_wait)
    builder.add_node("resume_decision", resume_decision)
    builder.add_node("refusal", refuse)
    builder.add_node("not_ready", not_ready)
    builder.add_node("draft_plan", draft_plan)
    builder.add_node("publish_plan", publish_plan)
    builder.add_node("task_step", task_step)
    builder.add_node("dispatch", dispatch)
    builder.add_node("verify", verify)
    builder.add_node("assess_next", assess_next)
    builder.add_node("diagnose_failure", diagnose_failure)
    builder.add_node("prepare_repair", prepare_repair)
    builder.add_node("repair_stop", repair_stop)
    builder.add_node("synthesize_answer", synthesize_answer)
    builder.add_node("publish", publish)
    builder.set_entry_point("entry_reconcile")
    builder.add_edge("entry_reconcile", "interpret")
    builder.add_conditional_edges(
        "interpret",
        route,
        {
            "answer": "answer",
            "wait": "wait",
            "prepare_wait": "prepare_wait",
            "refusal": "refusal",
            "not_ready": "not_ready",
            "plan": "draft_plan",
        },
    )
    builder.add_conditional_edges(
        "answer", after_answer, {"publish": "publish", "end": END}
    )
    builder.add_conditional_edges(
        "draft_plan",
        after_draft,
        {"publish_plan": "publish_plan", "refusal": "refusal"},
    )
    builder.add_conditional_edges(
        "publish_plan",
        after_publish,
        {"task_step": "task_step", "prepare_wait": "prepare_wait"},
    )
    builder.add_edge("prepare_wait", "wait")
    builder.add_conditional_edges(
        "task_step",
        after_step,
        {
            "dispatch": "dispatch",
            "synthesize_answer": "synthesize_answer",
            "verify": "verify",
            "not_ready": "not_ready",
        },
    )
    builder.add_edge("dispatch", "verify")
    builder.add_edge("verify", "assess_next")
    builder.add_conditional_edges(
        "assess_next",
        after_assess,
        {
            "diagnose_failure": "diagnose_failure",
            "prepare_repair": "prepare_repair",
            "draft_plan": "draft_plan",
            "task_step": "task_step",
            "synthesize_answer": "synthesize_answer",
            "prepare_wait": "prepare_wait",
            "repair_stop": "repair_stop",
            "not_ready": "not_ready",
        },
    )
    builder.add_conditional_edges(
        "diagnose_failure",
        after_diagnose,
        {"prepare_repair": "prepare_repair", "repair_stop": "repair_stop"},
    )
    builder.add_edge("prepare_repair", "task_step")
    builder.add_conditional_edges(
        "wait",
        after_wait,
        {"resume_decision": "resume_decision"},
    )
    builder.add_conditional_edges(
        "resume_decision",
        after_resume,
        {
            "publish": "publish",
            "task_step": "task_step",
            "draft_plan": "draft_plan",
            "diagnose_failure": "diagnose_failure",
            "synthesize_answer": "synthesize_answer",
        },
    )
    builder.add_edge("refusal", "publish")
    builder.add_edge("not_ready", "publish")
    builder.add_edge("repair_stop", "publish")
    builder.add_edge("synthesize_answer", "publish")
    builder.add_edge("publish", END)
    return builder.compile(checkpointer=checkpointer)
