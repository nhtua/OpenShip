"""The execution stage of the one continuing conversation graph.

Every step of the one canonical plan runs through the maintained doors: the
step's model turn selects its admitted capability, the durable ledger records
the logical call before the gateway dispatches it, the gateway publishes the
operation, the maintained recorder lands the attempt, and the verdict comes
from ``verify_step_v6`` reading published evidence - never from the model's
words. A step that cannot proceed ends the episode truthfully with the
existing stop vocabulary; nothing here invents a result.

The maintained work ledger is charged on this path too: opening the attempt's
active interval, charging the model turn and the tool call before the call
they authorize, and settling both when the attempt's outcome is committed are
the same doors the v5 dispatch path uses, so a worker that dies mid-turn still
owes that work and a replay of one attempt ordinal re-admits one tally.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError

from ...artifacts.contracts import ArtifactRef
from ...artifacts.models import Artifact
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
from ..tasks.allowances import (
    WorkCharge,
    charge_dispatch_reservation,
    settle_dispatch_reservations,
)
from ..tasks.contracts import TaskCallBinding
from ..tasks.inputs import bind_task_input
from ..tasks.models import TaskRecord, TaskStepAttempt
from ..tasks.state import record_attempt_result, record_task_call
from ..tasks.task_context import current_task_context
from ..tasks.v6_clock import close_active_interval, open_active_interval
from ..tasks.v6_contracts import TaskPlanV2
from ..tasks.v6_state import record_v6_step_verification
from ..tasks.v6_verification import resolve_step_outputs, verify_step_v6


def _allowance_refusal(blocked: ValueError) -> ProviderError:
    """Turn an exhausted allowance ledger into the honest task-level blocker."""

    text = str(blocked)
    for blocker, subject in (
        ("task", "task allowance"),
        ("episode", "episode allowance"),
        ("hard", "request allowance"),
    ):
        marker = f"{blocker}_allowance_exhausted:"
        if marker in text:
            dimension = text.split(marker, 1)[1].split(",")[0].strip()
            return ProviderError(
                "budget_exceeded",
                safe_message=(
                    f"The {subject} for {dimension} is exhausted: this task "
                    "cannot dispatch more work."
                ),
            )
    return ProviderError(
        "configuration_error",
        safe_message="the task work allowance ledger is unavailable for this run.",
    )


def _close_attempt_interval(session_factory, claim, task_id) -> None:
    """Close the attempt's active interval in its own short transaction."""

    with session_factory() as db:
        close_active_interval(db, claim=claim, task_id=task_id, now=datetime.now(UTC))
        db.commit()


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
            # A result-only step declares no capability: its verified outputs
            # come from its declared inputs, so the step is verified without
            # inventing an operation or a model turn.
            return {
                "task_cursor": {
                    **cursor,
                    "step_id": step_now.id,
                    "attempt": attempt,
                    "result_only": True,
                },
                "cursor": {"stage": "verify", "run_id": str(runtime.run_id)},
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
            entries=entries_of(state),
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

        # The attempt's active interval opens before any charge, in its own
        # short transaction, so no ledger row lock spans the provider work
        # that follows. A task whose own active allowance is already spent is
        # refused here, before this attempt charges anything.
        with session_factory() as db:
            try:
                open_active_interval(
                    db,
                    claim=runtime.claim,
                    task_id=context.task_id,
                    now=datetime.now(UTC),
                )
            except ValueError as blocked:
                db.rollback()
                raise _allowance_refusal(blocked) from blocked
            db.commit()

        # The step's model turn is charged to the task ledger before the
        # provider call: a worker that dies mid-turn still owes that work,
        # and a replay of the same attempt ordinal re-admits the same
        # reservation key instead of adding a second tally. Only the first
        # attempt of a step consumes the step itself - a repair attempt reruns
        # the same plan step, so it charges the turn without a second step.
        # The turn also pays a generation attempt and reserves the output
        # ceiling the request declared: the ledger's dimensions name every
        # piece of work this call can spend, so exhaustion is decided on the
        # execution path, not only on a ledger a test drives directly.
        with session_factory() as db:
            try:
                charge_dispatch_reservation(
                    db,
                    claim=runtime.claim,
                    task_id=context.task_id,
                    step_id=step_now.id,
                    attempt_ordinal=attempt,
                    phase="model_turn",
                    charge=WorkCharge(
                        steps=1 if attempt == 1 else 0,
                        model_turns=1,
                        generation_attempts=1,
                        output_tokens=request.max_output_tokens,
                    ),
                )
            except ValueError as blocked:
                db.rollback()
                _close_attempt_interval(session_factory, runtime.claim, context.task_id)
                raise _allowance_refusal(blocked) from blocked
            db.commit()

        generated = step_call(request)
        tool_calls = getattr(generated, "tool_calls", None) or (
            generated.get("tool_calls") if isinstance(generated, dict) else None
        ) or ()
        if not tool_calls:
            # A step that answers in prose has not done its work: the episode
            # ends with the truthful stop the records support, and the
            # published failure keeps its whole evidence.
            _close_attempt_interval(session_factory, runtime.claim, context.task_id)
            return {
                "task_cursor": {**cursor, "stopped": "repair_not_ready"},
                "cursor": {"stage": "not_ready", "run_id": str(runtime.run_id)},
            }
        call = tool_calls[0]
        name = call.get("name") if isinstance(call, dict) else call.name
        arguments = call.get("arguments") if isinstance(call, dict) else call.arguments
        if len(tool_calls) != 1 or name != ref.id:
            _close_attempt_interval(session_factory, runtime.claim, context.task_id)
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
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        by_id = {item.id: item for item in runtime.execution.selected_artifacts}
        # The step's declared inputs materialize as durable authority before
        # the gateway admits the call: an admitted upload binds directly, and
        # a ``step_output`` selector resolves to the producer's published
        # artifact only once that producer carries a current passing verdict.
        # Nothing is invented - an unverified producer resolves to nothing, so
        # the step dispatches without that input and the verifier abstains.
        with session_factory() as db:
            context = current_task_context(db, run_id=runtime.run_id)
            task = db.get(TaskRecord, plan.task_id)
            if task is None:
                raise ProviderError(
                    "configuration_error",
                    safe_message="this run's task is not in the ledger.",
                )
            verified_now = json.loads(task.verified_steps_json or "[]")
            resolved = resolve_step_outputs(
                db,
                task=task,
                task_id=plan.task_id,
                plan=plan,
                step=step,
                skipped=set(
                    json.loads(task.skipped_steps_json or "[]")
                ),
                verified={str(item) for item in verified_now},
                pool={},
            )
            inputs = []
            for binding in step.input_bindings:
                artifact_id = None
                if binding.kind == "artifact" and binding.ref is not None:
                    artifact_id = binding.ref
                elif (
                    binding.kind == "step_output"
                    and binding.selector is not None
                ):
                    artifact_id = resolved["selectors"].get(
                        (binding.selector.step_id, binding.selector.alias)
                    )
                if artifact_id is None:
                    continue
                artifact = by_id.get(artifact_id) or db.get(Artifact, artifact_id)
                if artifact is None:
                    continue
                # The maintained binding door takes an exact reference, never
                # an ORM row: the resolved artifact - an admitted upload or a
                # verified producer's published output - is named by its
                # stored identity here, so the gateway admits the same
                # ArtifactRef the authority row records.
                reference = ArtifactRef(
                    id=artifact.id,
                    sha256=artifact.sha256,
                    size_bytes=artifact.size_bytes,
                    media_type=artifact.media_type,
                )
                bind_task_input(
                    db,
                    claim=runtime.claim,
                    task_id=plan.task_id,
                    plan_revision=plan.revision,
                    step_id=step_id,
                    artifact=reference,
                    purpose="data",
                )
                inputs.append(reference)
            db.commit()

        # The tool call is charged before the gateway runs, in its own short
        # transaction: the ledger's row lock never spans sandbox work, and a
        # worker that dies mid-call still shows the call it may have made.
        with session_factory() as db:
            try:
                charge_dispatch_reservation(
                    db,
                    claim=runtime.claim,
                    task_id=plan.task_id,
                    step_id=step_id,
                    attempt_ordinal=int(cursor["attempt"]),
                    phase="tool_call",
                    charge=WorkCharge(tool_calls=1),
                )
            except ValueError as blocked:
                # The tool call was refused, so this attempt is over: the
                # model turn it already paid for is released here, once,
                # beside the refusal.
                db.rollback()
                settle_dispatch_reservations(
                    db,
                    claim=runtime.claim,
                    task_id=plan.task_id,
                    step_id=step_id,
                    attempt_ordinal=int(cursor["attempt"]),
                )
                db.commit()
                _close_attempt_interval(session_factory, runtime.claim, plan.task_id)
                raise _allowance_refusal(blocked) from blocked
            db.commit()

        dispatch_call = getattr(runtime.clients, "dispatch", None)
        if dispatch_call is None:
            raise ProviderError("configuration_error")
        published = dispatch_call(
            logical_call_id=logical_call_id,
            ref=ref,
            arguments=json.loads(cursor.get("arguments_json") or "{}"),
            inputs=tuple(inputs),
            task_step_context={
                "task_id": str(plan.task_id),
                "plan_revision": plan.revision,
                "step_id": step_id,
            },
        )
        operation_id = published.get("operation_id") if isinstance(published, dict) else published.operation_id
        if not operation_id:
            raise ProviderError("execution_interrupted")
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
            # The attempt's outcome is committed here, so its dispatch charges
            # settle exactly once beside that outcome: the reservation row is
            # the authority, and a second settlement site finds no row and
            # stays a no-op.
            settle_dispatch_reservations(
                db,
                claim=runtime.claim,
                task_id=plan.task_id,
                step_id=step_id,
                attempt_ordinal=int(cursor["attempt"]),
            )
            db.commit()
        _close_attempt_interval(session_factory, runtime.claim, plan.task_id)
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
                    report=report,
                )
        if report.status == "passed":
            verified.append(step_id)
            remaining = [
                step.id
                for step in TaskPlanV2.model_validate_json(
                    json.dumps(state.get("plan") or {})
                ).steps
                if step.id not in verified
            ]
            if not remaining:
                return {
                    "task_cursor": {**cursor, "verified": verified, "stage": "finish_task"},
                    "cursor": {"stage": "finish_task", "run_id": str(runtime.run_id)},
                }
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


def entries_of(state: dict) -> tuple[ConversationEntry, ...]:
    return tuple(
        ConversationEntry.model_validate_json(json.dumps(item))
        for item in state.get("entries") or ()
    )


def _text_of(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return str(result.get("text") or result.get("assistant_response") or "")
    return str(getattr(result, "text", None) or getattr(result, "assistant_response", "") or "")
