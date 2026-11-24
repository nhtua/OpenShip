"""The execution stage of the one continuing conversation graph.

Every step of the one canonical plan runs through the maintained doors: the
step's model turn selects its admitted capability, the durable ledger records
the logical call before the gateway dispatches it, the gateway publishes the
operation, the maintained recorder lands the attempt, and the verdict comes
from ``verify_step_v6`` reading published evidence - never from the model's
words. A step that cannot proceed ends the episode truthfully with the
existing stop vocabulary; nothing here invents a result.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from uuid import UUID

from pydantic import ValidationError

from ...capabilities.catalog import resolve_capability
from ...capabilities.definitions import get_tool_definition
from ...execution.errors import CapabilityError
from ...providers.contracts import ChatMessage, ModelRequest, ToolDefinition
from ...providers.errors import ProviderError
from ..models import ProviderAttempt
from ..sessions.context import build_session_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.runtime import SessionRuntime
from ..sessions.state import ConversationEntry, ConversationState
from ..tasks.contracts import TaskCallBinding
from ..tasks.inputs import bind_task_input
from ..tasks.models import TaskStepAttempt
from ..tasks.state import record_attempt_result, record_task_call
from ..tasks.task_context import current_task_context
from ..tasks.v6_contracts import TaskPlanV2
from ..tasks.v6_state import record_v6_step_verification
from ..tasks.v6_verification import verify_step_v6


def _step_instruction(plan: TaskPlanV2, step_id: str) -> str:
    return (
        f"Stage: carry out plan step {step_id} of the admitted plan. "
        "Call exactly the tool this step selected, with the arguments it needs."
    )


def build_nodes(
    *,
    runtime_factory: Callable[[], SessionRuntime],
) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""

    def task_step(state: dict) -> dict:
        runtime = runtime_factory()
        raw_plan = state.get("plan")
        cursor = dict(state.get("task_cursor") or {})
        if not raw_plan:
            raise ProviderError("configuration_error")
        try:
            plan = TaskPlanV2.model_validate_json(json.dumps(raw_plan))
        except ValidationError as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        verified = list(cursor.get("verified") or ())
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        with session_factory() as db:
            context = current_task_context(db, run_id=runtime.run_id)
            attempts = {
                step_id: db.query(TaskStepAttempt)
                .filter_by(task_id=context.task_id, step_id=step_id)
                .count()
                for step_id in (step.id for step in plan.steps)
            }
            model_turns = (
                db.query(ProviderAttempt).filter_by(run_id=runtime.run_id).count()
            )
        entries = tuple(
            ConversationEntry.model_validate_json(json.dumps(item))
            for item in state.get("entries") or ()
        )
        for step in plan.steps:
            if step.id in verified:
                continue
            if not set(step.dependencies) <= set(verified):
                continue
            step_now = step
            break
        else:
            return {
                "task_cursor": {**cursor, "stage": "finished"},
                "cursor": {"stage": "finish_task", "run_id": str(runtime.run_id)},
            }
        attempt = attempts[step_now.id] + 1
        capability = step_now.capability
        if capability is None:
            # A step that selects nothing is not executable work: the episode
            # ends with the honest gap, never a silent skip.
            return {
                "task_cursor": {**cursor, "stopped": "step_not_selectable"},
                "cursor": {"stage": "not_ready", "run_id": str(runtime.run_id)},
            }
        ref = next(
            (item for item in runtime.execution.allowed_capabilities if item.id == capability.id),
            None,
        )
        if ref is None:
            raise ProviderError(
                "unsupported_capability",
                safe_message="the capability this step pinned is not in this run's snapshot.",
            )
        enabled = {item.id for item in runtime.execution.allowed_capabilities}
        try:
            manifest = resolve_capability(ref, enabled)
            definition = get_tool_definition(manifest)
        except (CapabilityError, LookupError):
            raise ProviderError(
                "unsupported_capability",
                safe_message="the capability this step pinned is no longer authorized.",
            ) from None
        if not definition.model_selectable:
            raise ProviderError(
                "unsupported_capability",
                safe_message="the capability this step pinned is not model-selectable.",
            )
        tool_definition = ToolDefinition(
            name=manifest.id,
            description=definition.description,
            parameters=manifest.input_schema,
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
        base = build_session_context(
            conversation_state,
            execution=runtime.execution,
            model_config=runtime.model_config,
        )
        request = ModelRequest(
            messages=base.messages
            + (ChatMessage(role="user", content=_step_instruction(plan, step_now.id)),),
            tools=(tool_definition,),
            tool_choice="auto",
            max_output_tokens=min(
                runtime.model_config.limits.max_output_tokens,
                runtime.execution.episode_limits.max_output_tokens,
            ),
        )
        step_call = getattr(runtime.clients, "step_turn", None)
        if step_call is None:
            raise ProviderError("configuration_error")
        generated = step_call(request)
        tool_calls = getattr(generated, "tool_calls", None) or (
            generated.get("tool_calls") if isinstance(generated, dict) else None
        ) or ()
        if not tool_calls:
            # A step that answers in prose has not done its work: the episode
            # ends with the truthful stop the records support, and the
            # published failure keeps its whole evidence.
            return {
                "task_cursor": {**cursor, "stopped": "repair_not_ready"},
                "cursor": {"stage": "not_ready", "run_id": str(runtime.run_id)},
            }
        call = tool_calls[0]
        name = call.get("name") if isinstance(call, dict) else call.name
        arguments = call.get("arguments") if isinstance(call, dict) else call.arguments
        if len(tool_calls) != 1 or name != ref.id:
            raise ProviderError(
                "unsupported_capability",
                safe_message="the model asked for a tool this plan step does not own.",
            )
        logical_call_id = f"model:{model_turns + 1}:call:0"
        with session_factory() as db:
            record_task_call(
                db,
                runtime.claim,
                binding=TaskCallBinding(
                    schema_version=1,
                    run_id=runtime.run_id,
                    plan_revision=plan.revision,
                    step_id=step_now.id,
                    attempt=attempt,
                    logical_call_id=logical_call_id,
                ),
                context=context,
            )
            db.commit()
        return {
            "task_cursor": {
                **cursor,
                "step_id": step_now.id,
                "step_capability": ref.id,
                "attempt": attempt,
                "logical_call_id": logical_call_id,
                "arguments_json": json.dumps(arguments),
            },
            "cursor": {"stage": "dispatch", "run_id": str(runtime.run_id)},
        }

    def dispatch(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        step_id = cursor.get("step_id")
        capability_id = cursor.get("step_capability")
        logical_call_id = cursor.get("logical_call_id")
        if not step_id or not capability_id or not logical_call_id:
            raise ProviderError(
                "configuration_error",
                safe_message="the dispatched step is not readable.",
            )
        try:
            plan = TaskPlanV2.model_validate_json(json.dumps(state.get("plan") or {}))
        except ValidationError as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        step = next((item for item in plan.steps if item.id == step_id), None)
        if step is None:
            raise ProviderError("configuration_error")
        ref = next(
            (item for item in runtime.execution.allowed_capabilities if item.id == capability_id),
            None,
        )
        if ref is None:
            raise ProviderError(
                "unsupported_capability",
                safe_message="the capability this step pinned is not in this run's snapshot.",
            )
        by_id = {item.id: item for item in runtime.execution.selected_artifacts}
        inputs = tuple(
            by_id[binding.ref]
            for binding in step.input_bindings
            if binding.kind == "artifact" and binding.ref in by_id
        )
        # The v6 chat-tool input authority resolves each admitted upload to a
        # durable task binding before the gateway admits the call: bind each
        # artifact the step names, so the operation's pins carry the same
        # canonical plan the writer stored and the verifier reads.
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        with session_factory() as db:
            for binding in step.input_bindings:
                if binding.kind == "artifact" and binding.ref in by_id:
                    bind_task_input(
                        db,
                        claim=runtime.claim,
                        task_id=UUID(str(plan.task_id)),
                        plan_revision=plan.revision,
                        step_id=step_id,
                        artifact=by_id[binding.ref],
                        purpose="data",
                    )
        dispatch_call = getattr(runtime.clients, "dispatch", None)
        if dispatch_call is None:
            raise ProviderError("configuration_error")
        published = dispatch_call(
            logical_call_id=logical_call_id,
            ref=ref,
            arguments=json.loads(cursor.get("arguments_json") or "{}"),
            inputs=inputs,
            task_step_context={
                "task_id": str(plan.task_id),
                "plan_revision": plan.revision,
                "step_id": step_id,
            },
        )
        operation_id = published.get("operation_id") if isinstance(published, dict) else published.operation_id
        if not operation_id:
            raise ProviderError("execution_interrupted")
        session_factory = runtime.session_factory
        with session_factory() as db:
            context = current_task_context(db, run_id=runtime.run_id)
            record_attempt_result(
                db,
                runtime.claim,
                step_id=step_id,
                attempt=int(cursor["attempt"]),
                operation_id=UUID(str(operation_id)),
                context=context,
            )
            db.commit()
        return {
            "task_cursor": {**cursor, "operation_id": str(operation_id)},
            "cursor": {"stage": "verify", "run_id": str(runtime.run_id)},
        }

    def verify(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        step_id = cursor.get("step_id")
        if not step_id:
            # An edge that names no step cannot claim the task finished: only
            # the durable ledger's current plan says when the work is done, and
            # that route comes from the step node. Here the turn is interrupted
            # and will not be re-executed, so nothing is dressed up as a verdict.
            raise ProviderError(
                "execution_interrupted",
                safe_message=(
                    "The verification edge names no step of this run's plan and "
                    "will not be repeated automatically."
                ),
            )
        session_factory = runtime.session_factory
        verified = list(cursor.get("verified") or ())
        with session_factory() as db:
            report = verify_step_v6(
                db,
                claim=runtime.claim,
                task_id=UUID(str(state["task_id"])),
                step_id=step_id,
            )
            if report.status == "passed":
                record_v6_step_verification(
                    db,
                    claim=runtime.claim,
                    task_id=UUID(str(state["task_id"])),
                    verified_step_ids=(*verified, step_id),
                )
        if report.status == "passed":
            verified.append(step_id)
            return {
                "task_cursor": {**cursor, "verified": verified},
                "cursor": {"stage": "task_step", "run_id": str(runtime.run_id)},
            }
        # The verdict did not pass: the episode ends with the truthful stop
        # the records support - the existing repair-not-ready vocabulary - and
        # nothing re-dispatches the step here.
        return {
            "task_cursor": {**cursor, "stopped": "repair_not_ready"},
            "cursor": {"stage": "not_ready", "run_id": str(runtime.run_id)},
        }

    def finish_task(state: dict) -> dict:
        runtime_factory()
        plan = TaskPlanV2.model_validate_json(json.dumps(state.get("plan") or {}))
        verified = list((state.get("task_cursor") or {}).get("verified") or ())
        steps = ", ".join(step.id for step in plan.steps)
        verified_text = ", ".join(verified)
        return {
            "assistant_response": (
                f"The plan ran and verified: {verified_text} of the steps "
                f"({steps}) carry a passing verdict over published evidence."
            ),
            "finish_reason": "verified",
            "usage": None,
            "cursor": None,
        }

    return {"task_step": task_step, "dispatch": dispatch, "verify": verify, "finish_task": finish_task}
