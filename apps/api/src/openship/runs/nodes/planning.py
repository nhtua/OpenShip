"""The planning stage of the one continuing conversation graph.

One canonical executable plan contract: the model drafts a plan, the server
validates it into one :class:`TaskPlanV2` over the admitted records, the
maintained writer stores exactly those canonical bytes, and every later
reader - execution and verification - reads the same document back. The
stage shares the interpretation stage's citation catalog: both render the
same tokens over the same admitted message and upload identities.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable

from pydantic import ValidationError

from ...providers.contracts import ChatMessage, ModelRequest
from ...providers.errors import ProviderError
from ..sessions.context import build_session_context, build_stage_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.evidence import (
    EvidenceCatalog,
    render_stage_prompt,
)
from ..sessions.runtime import SessionRuntime
from ..sessions.stages import (
    StageKey,
    StageResult,
    commit_stage_result,
    load_committed_stage,
)
from ..sessions.state import ConversationEntry, ConversationState
from ..tasks.inference import _envelope, _unwrap, validate_plan_draft
from ..tasks.state import save_plan
from ..tasks.task_context import TaskExecutionContext
from ..tasks.v6_contracts import TaskPlanV2


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _stage_key(
    entries: tuple[ConversationEntry, ...],
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    *,
    purpose: str,
    surface: str,
    attempt: int = 1,
) -> StageKey:
    """One stage's identity: the admitted context and the catalog it cites."""
    bound = [entry.model_dump(mode="json") for entry in entries]
    return StageKey(
        session_id=runtime.execution.session_id,
        epoch=runtime.execution.session_epoch,
        run_id=runtime.run_id,
        purpose=purpose,
        plan_revision=1,
        step_id=purpose,
        attempt=attempt,
        input_digest=_digest({"entries": bound, "surface": surface}),
        evidence_digest=_digest([item.model_dump(mode="json") for item in catalog.artifact_refs]),
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def _draft_prompt(runtime: SessionRuntime, catalog: EvidenceCatalog) -> str:
    """The one question the planning stage asks, in the conversation shape."""
    capabilities = ", ".join(sorted(ref.id for ref in runtime.execution.allowed_capabilities))
    citations = render_stage_prompt(catalog, purpose="draft_plan")
    return "\n".join(
        (
            "Stage: draft the executable plan for the admitted turn.",
            citations.prompt,
            (
                "You are the planning stage of one continuing conversation run. "
                "Answer with text only, exactly one JSON object and no prose around it."
            ),
            (
                "Its only top-level key is plan, whose value names goal, summary, "
                "constraints and steps. Each step names id, title, capability (one of "
                f"{capabilities}), input_names (names of the admitted artifacts above) "
                "and reviewed_checks."
            ),
            (
                "A reviewed numeric check names kind numeric_value, required, csv_input "
                "(one of the admitted artifact names), csv_column, csv_operation, json_path "
                "and output_alias; it never names the expected value."
            ),
        )
    )


def build_nodes(
    *,
    runtime_factory: Callable[[], SessionRuntime],
) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""

    def draft_plan(state: dict) -> dict:
        runtime = runtime_factory()
        entries = tuple(
            ConversationEntry.model_validate_json(json.dumps(item))
            for item in state.get("entries") or ()
        )
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        # The planning stage names its evidence from the durable ledger: a
        # runtime without one cannot say which admitted turn it plans, so it
        # refuses before any model call rather than guessing an identity.
        ledger = session_factory()
        if ledger is None:
            raise ProviderError("configuration_error")
        # The planning stage replays the interpretation stage's admitted
        # receipt instead of re-deriving its own: the reference is the one
        # interpretation committed, and the replayed digests must match this
        # admission, so a plan can never be drafted over records the turn it
        # interprets was never shown.
        input_ref = (state.get("cursor") or {}).get("stage_input_ref")
        if input_ref is None:
            raise ProviderError(
                "configuration_error",
                safe_message=(
                    "this stage was not handed the admitted receipt its "
                    "interpretation committed."
                ),
            )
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
        with ledger as db:
            stage_context = build_stage_context(
                db,
                state=conversation_state,
                runtime=runtime,
                purpose="plan",
                input_ref=input_ref,
            )
        catalog = stage_context.catalog
        # Task identity: only the publication of a validated canonical plan
        # creates the task row, and its id is this admitted message's.
        task_id = uuid.uuid5(
            runtime.execution.session_id,
            f"task:{catalog.admitted_message_ids[0]}",
        )
        prompt = _draft_prompt(runtime, catalog)
        stage_key = _stage_key(entries, runtime, catalog, purpose="draft_plan", surface=prompt)
        committed = None
        with session_factory() as db:
            committed = load_committed_stage(db, stage_key)
        if committed is not None:
            payload = committed.payload
        else:
            base = build_session_context(
                conversation_state,
                execution=runtime.execution,
                model_config=runtime.model_config,
            )
            request = ModelRequest(
                messages=base.messages
                + (ChatMessage(role="user", content=prompt),),
                max_output_tokens=min(
                    runtime.model_config.limits.max_output_tokens,
                    runtime.execution.episode_limits.max_output_tokens,
                ),
                tools=(),
                tool_choice="none",
            )
            draft_call = getattr(runtime.clients, "draft_plan", None)
            if draft_call is None:
                raise ProviderError("configuration_error")
            generated = draft_call(request)
            text = generated if isinstance(generated, str) else _text_of(generated)
            try:
                envelope = _envelope(text)
                draft = _unwrap(envelope.get("plan"), "plan")
                plan = validate_plan_draft(
                    draft,
                    task_id=task_id,
                    revision=1,
                    execution=runtime.execution,
                    catalog=catalog,
                )
            except ProviderError:
                # The draft is not one this stage declares: the turn ends
                # truthfully with no task row and no dispatch, exactly as an
                # unreadable interpretation does.
                return {
                    "cursor": {"stage": "refusal", "run_id": str(runtime.run_id)},
                    "task_id": None,
                    "plan": None,
                }
            payload = {"plan": plan.model_dump(mode="json"), "task_id": str(task_id)}
            with session_factory() as db:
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
        return {
            "task_id": payload["task_id"],
            "plan": payload["plan"],
            "cursor": {"stage": "publish_plan", "run_id": str(runtime.run_id)},
        }

    def publish_plan(state: dict) -> dict:
        runtime = runtime_factory()
        raw_plan = state.get("plan")
        raw_task_id = state.get("task_id")
        if not raw_plan or not raw_task_id:
            raise ProviderError("configuration_error")
        try:
            plan = TaskPlanV2.model_validate_json(json.dumps(raw_plan))
        except ValidationError as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        context = TaskExecutionContext.from_admitted(
            run_id=runtime.run_id,
            execution=runtime.execution,
            task_id=None,
            plan_revision=0,
        )
        with session_factory() as db:
            save_plan(db, runtime.claim, plan, expected_revision=0, context=context)
            db.commit()
        return {
            "task_id": str(plan.task_id),
            "plan": plan.model_dump(mode="json"),
            "task_cursor": {"step_index": 0, "verified": []},
            "cursor": {"stage": "task_step", "run_id": str(runtime.run_id)},
        }

    def plan_gate(state: dict) -> dict:
        """A Copilot plan stops before any dispatch: approval is what authorizes work.

        Publication never enters execution on a Copilot run. The plan is
        published (the durable ledger carries it) and this stage ends the
        episode at the approval boundary: no step, operation or input
        binding is created, and nothing is dressed up as a result. The
        durable plan-confirmation wait and its resume are the approval
        path's own doors - this stage stops, it never mints consent.
        """
        raw_plan = state.get("plan")
        if not raw_plan:
            raise ProviderError("configuration_error")
        plan = TaskPlanV2.model_validate_json(json.dumps(raw_plan))
        steps = ", ".join(step.id for step in plan.steps)
        return {
            "assistant_response": (
                f"The plan for {plan.goal} is published and waits for your "
                f"approval: {steps} are named but no tool ran and nothing was "
                "changed."
            ),
            "finish_reason": "copilot_plan_waits",
            "cursor": None,
        }

    return {
        "draft_plan": draft_plan,
        "publish_plan": publish_plan,
        "plan_gate": plan_gate,
    }


def _text_of(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return str(result.get("text") or result.get("assistant_response") or "")
    return str(getattr(result, "text", None) or getattr(result, "assistant_response", "") or "")
