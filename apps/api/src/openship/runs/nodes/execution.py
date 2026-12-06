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

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func

from ...artifacts.contracts import ArtifactRef
from ...artifacts.models import Artifact
from ...capabilities.catalog import resolve_capability
from ...capabilities.definitions import get_tool_definition, task_tool_definitions
from ...capabilities.policy import (
    policy_changed_for_capabilities_since,
    read_effective_tool_policy,
)
from ...execution.errors import CapabilityError
from ...execution.models import ToolOperation
from ...providers.contracts import ChatMessage, ModelRequest, ToolCall, ToolDefinition
from ...providers.errors import SAFE_MESSAGES, ProviderError
from ...sandboxes.profiles import (
    MANAGED_PROFILE_IDS,
    eligible_profiles,
)
from ..models import ProviderAttempt, Run, RunTranscriptRecord
from ..sessions.context import build_session_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.evidence import (
    build_stage_catalog,
    read_projected_bytes,
    render_stage_prompt,
    resolve_inspected_projection,
)
from ..sessions.history import append_session_entry
from ..sessions.models import SessionEntry
from ..sessions.runtime import SessionRuntime
from ..sessions.stages import StageKey
from ..sessions.state import ConversationEntry, ConversationState, EntryProvenance
from ..tasks.allowances import (
    WorkCharge,
    charge_dispatch_reservation,
    release_dispatch_reservations,
    settle_dispatch_reservations,
)
from ..tasks.contracts import TaskCallBinding
from ..tasks.inputs import bind_task_input, bind_workspace_reads_for_step
from ..tasks.models import TaskRecord, TaskStepAttempt
from ..tasks.state import record_attempt_result, record_task_call
from ..tasks.task_context import current_task_context
from ..tasks.v6_clock import close_active_interval, open_active_interval
from ..tasks.v6_contracts import (
    ExecutionConfigV6,
    TaskPlanV2,
    TaskStepV2,
    canonical_plan_bytes,
)
from ..tasks.v6_state import record_v6_step_verification
from ..tasks.v6_verification import resolve_step_outputs, verify_step_v6
from ..transcript import append_transcript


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


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _serialize_tool_call(call: Any) -> dict[str, Any]:
    if isinstance(call, dict):
        return {
            "provider_call_id": call.get("provider_call_id"),
            "name": call.get("name"),
            "arguments": call.get("arguments"),
        }
    return {
        "provider_call_id": getattr(call, "provider_call_id", None),
        "name": getattr(call, "name", None),
        "arguments": getattr(call, "arguments", None),
    }


def _policy_enabled_ids(session_factory, *, run_id, execution) -> frozenset[str]:
    """Re-read enablement before every model request: policy may have moved."""
    with session_factory() as db:
        policy = read_effective_tool_policy(db)
        if not policy.state_available:
            raise ProviderError(
                "unsupported_capability",
                safe_message="the tool policy this run pinned is no longer available.",
            )
        run = db.get(Run, run_id)
        revision = run.tool_policy_revision if run is not None else None
        changed = {
            ref.id
            for ref in execution.allowed_capabilities
            if policy_changed_for_capabilities_since(
                db,
                frozenset({ref.id}),
                revision,
                current_revision=policy.revision,
            )
        }
        return policy.effective_ids - changed


def _selected_task_input_ids(arguments: dict) -> tuple[UUID, ...]:
    """Read only exact artifact identities named by the consumer tool call."""
    selected: list[UUID] = []
    for key in ("artifact_id", "artifact_ids", "input_artifact_ids"):
        if key not in arguments:
            continue
        raw = arguments[key]
        if key == "artifact_id":
            values: tuple[Any, ...] = (raw,)
        elif isinstance(raw, list):
            values = tuple(raw)
        else:
            raise ProviderError(
                "unsupported_capability",
                safe_message=f"Task input selection refused: task_input_selection_invalid ({key})",
            )
        for value in values:
            try:
                selected.append(UUID(str(value)))
            except (TypeError, ValueError, AttributeError):
                raise ProviderError(
                    "unsupported_capability",
                    safe_message=f"Task input selection refused: task_input_selection_invalid ({key})",
                ) from None
    if "input_ids" in arguments:
        aliases = arguments["input_ids"]
        if not isinstance(aliases, dict):
            raise ProviderError(
                "unsupported_capability",
                safe_message="Task input selection refused: task_input_selection_invalid (input_ids)",
            )
        for value in aliases.values():
            try:
                selected.append(UUID(str(value)))
            except (TypeError, ValueError, AttributeError):
                raise ProviderError(
                    "unsupported_capability",
                    safe_message="Task input selection refused: task_input_selection_invalid (input_ids)",
                ) from None
    return tuple(dict.fromkeys(selected))


def _bind_workspace_inputs_for_step(
    db,
    *,
    claim,
    task_id,
    plan_revision: int,
    step_id: str,
    capability_id: str,
    selected_artifact_ids: tuple[UUID, ...],
):
    """Bind the committed workspace reads the step's own call named.

    The maintained selector is the ONE origin rule for a call-named input:
    an artifact identity with no committed read behind it refuses as
    ``task_input_workspace_read_required``, several reads behind it as
    ``task_input_workspace_read_ambiguous``, and a read whose published
    bytes no longer match its record as ``task_input_workspace_read_changed``.
    Artifacts the step already bound from its declared inputs never come
    here - an admitted upload carries its own admission authority, and
    demanding a read origin for it would refuse a legitimate step.
    """
    if capability_id == "workspace_read_file" or task_id is None:
        # The read is the producer itself: binding its own output would make
        # the step consume its own not-yet-published artifact.
        return ()
    try:
        return bind_workspace_reads_for_step(
            db,
            claim=claim,
            task_id=task_id,
            plan_revision=plan_revision,
            step_id=step_id,
            selected_artifact_ids=selected_artifact_ids,
        )
    except HTTPException as refused:
        raise _project_gateway_refusal(refused, include_code_in_fallback=True) from None


def _project_gateway_refusal(
    refused: HTTPException, *, include_code_in_fallback: bool = False
) -> ProviderError:
    """Keep the maintained refusal code while exposing only safe copy."""
    detail = refused.detail
    error = detail.get("error") if isinstance(detail, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str):
        return ProviderError(
            "execution_interrupted",
            safe_message="the tool authority check rejected this step.",
            cause=refused,
        )
    if code.startswith("task_input_") and code not in SAFE_MESSAGES:
        return ProviderError("task_input_refusal_unclassified", cause=refused)
    if code not in SAFE_MESSAGES:
        return ProviderError(
            "execution_interrupted",
            safe_message="the tool authority check rejected this step.",
            cause=refused,
        )

    from ...execution.gateway import _PRE_DISPATCH_MESSAGES

    return ProviderError(
        code,
        safe_message=_PRE_DISPATCH_MESSAGES.get(
            code,
            SAFE_MESSAGES.get(
                code,
                (
                    f"Task input binding refused: {code}"
                    if include_code_in_fallback
                    else "the tool authority check rejected this step."
                ),
            ),
        ),
        cause=refused,
    )


def _criterion_contract_lines(step) -> list[str]:
    """Render each step completion criterion so execution matches verification."""
    lines: list[str] = []
    for criterion in getattr(step, "completion_criteria", ()) or ():
        bindings = [
            binding.selector.alias if binding.selector is not None else str(binding.ref)
            for binding in (getattr(criterion, "evidence_bindings", ()) or ())
        ]
        target = ", ".join(bindings) or "output"
        kind = getattr(criterion, "kind", None)
        cid = getattr(criterion, "criterion_id", "check")
        if kind == "json_shape":
            keys = ", ".join(criterion.required_keys)
            lines.append(
                f"Required output check ({cid} -> {target}): write a JSON object (not an array) with top-level keys [{keys}]."
            )
        elif kind == "required_keys":
            keys = ", ".join(criterion.keys)
            lines.append(
                f"Required output check ({cid} -> {target}): write a JSON object (not an array) with top-level keys [{keys}]."
            )
        elif kind == "image_structure":
            lines.append(
                f"Required output check ({cid} -> {target}): PNG image at least {criterion.minimum_width}x{criterion.minimum_height} px."
            )
        elif kind == "numeric_value":
            path = ".".join(criterion.json_path or ())
            lines.append(
                f"Required output check ({cid} -> {target}): JSON numeric path {path} matching {criterion.csv_operation}({criterion.csv_column})."
            )
        elif kind == "semantic":
            lines.append(
                f"Required output check ({cid} -> {target}): {criterion.predicate or 'semantic'} — {criterion.question}"
            )
    return lines


def _step_instruction(
    plan: TaskPlanV2,
    step: TaskStepV2,
    *,
    catalog,
    execution: ExecutionConfigV6,
    excerpts: dict[str, tuple[bytes, int]] | None = None,
    repair_diagnosis: str | None = None,
) -> str:
    artifact_names = {ref.id: ref.display_name or str(ref.id) for ref in catalog.artifact_refs}
    declared_inputs: list[str] = []
    for binding in step.input_bindings:
        if binding.kind == "artifact" and binding.ref is not None:
            declared_inputs.append(f"{artifact_names.get(binding.ref, str(binding.ref))} ({binding.ref})")
        elif binding.kind == "step_output" and binding.selector is not None:
            declared_inputs.append(f"{binding.selector.step_id}:{binding.selector.alias}")
    lines = [
        f"Stage: carry out plan step {step.id} ({step.title}) of the admitted plan.",
        "Call exactly the tool this step selected, with the arguments it needs.",
    ]
    if step.intent:
        lines.append(f"Intent: {step.intent}")
    if step.profile_id:
        lines.append(f"Sandbox profile: {step.profile_id}")
    if repair_diagnosis:
        lines.append(f"Prior attempt diagnosis: {repair_diagnosis}")
    lines.append(f"Declared inputs: {', '.join(declared_inputs) or 'none'}")
    lines.append(f"Output aliases: {', '.join(step.output_aliases) or 'none'}")
    lines.extend(_criterion_contract_lines(step))
    connectors = ", ".join(f"{ref.kind}:{ref.id}" for ref in execution.connector_refs) or "none"
    lines.append(f"Available connectors: {connectors}")
    eligible = eligible_profiles(execution.profile_catalog, MANAGED_PROFILE_IDS)
    if eligible:
        lines.append("Available sandbox profiles:")
        for profile_id in eligible:
            meta = execution.profile_catalog.profiles[profile_id].metadata
            lines.append(
                f"- {profile_id} ({meta.label}): use for "
                f"{', '.join(meta.use_for) or 'general'}; limitations: "
                f"{', '.join(meta.limitations) or 'none'}"
            )
    lines.append(render_stage_prompt(catalog, purpose="execute", excerpts=excerpts).prompt)
    return "\n".join(lines)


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
            max_ordinal_before = (
                db.query(func.max(ProviderAttempt.model_turn_ordinal))
                .filter(ProviderAttempt.run_id == runtime.run_id)
                .scalar()
            )
            attempts_before = (
                db.query(func.count(ProviderAttempt.id))
                .filter(ProviderAttempt.run_id == runtime.run_id)
                .scalar()
                or 0
            )
        repair_step_id = cursor.get("repair_step_id")
        for step in plan.steps:
            if step.id in verified:
                continue
            if repair_step_id is not None and step.id != repair_step_id:
                continue
            if not set(step.dependencies) <= set(verified):
                continue
            step_now = step
            break
        else:
            return {
                "task_cursor": {**cursor, "stage": "finished"},
                "cursor": {"stage": "synthesize_answer", "run_id": str(runtime.run_id)},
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
        enabled = _policy_enabled_ids(
            session_factory, run_id=runtime.run_id, execution=runtime.execution
        )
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
        definitions = {
            tool.name: tool
            for tool in task_tool_definitions(runtime.execution, enabled)
        }
        tool_definition = definitions.get(ref.id)
        if tool_definition is None and not eligible_profiles(
            runtime.execution.profile_catalog, MANAGED_PROFILE_IDS
        ):
            # shortcut: task_tool_definitions describes the task-python tool only
            # with a ready profile enum; a run whose runtime was never offered a
            # profile keeps its profile-free description. Upgrade once v6 always
            # mounts a profile catalog.
            tool_definition = ToolDefinition(
                name=manifest.id,
                description=definition.description,
                parameters=manifest.input_schema,
            )
        if tool_definition is None:
            raise ProviderError(
                "unsupported_capability",
                safe_message=(
                    f"The capability this plan step needs is no longer authorized: {ref.id}."
                ),
            )
        with session_factory() as db:
            catalog = build_stage_catalog(
                db,
                session_id=runtime.execution.session_id,
                run_id=runtime.run_id,
                execution=runtime.execution,
            )
            projection = resolve_inspected_projection(db, catalog)
        excerpts = read_projected_bytes(
            projection,
            model_max_context_bytes=getattr(
                getattr(runtime.model_config, "limits", None),
                "max_context_bytes",
                None,
            ),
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
            active_run_id=runtime.run_id,
            episode_run_ids=getattr(runtime, "episode_run_ids", ()),
        )
        repair_diagnosis = (
            str(cursor["repair_diagnosis"])
            if cursor.get("repair_diagnosis")
            and (cursor.get("repair_step_id") in (None, step_now.id))
            else None
        )
        request = ModelRequest(
            messages=base.messages
            + (
                ChatMessage(
                    role="user",
                    content=_step_instruction(
                        plan,
                        step_now,
                        catalog=catalog,
                        execution=runtime.execution,
                        excerpts=excerpts,
                        repair_diagnosis=repair_diagnosis,
                    ),
                ),
            ),
            tools=(tool_definition,),
            tool_choice="auto",
            max_output_tokens=runtime.model_config.limits.max_output_tokens,
        )

        stage_key = StageKey(
            session_id=runtime.execution.session_id,
            epoch=runtime.execution.session_epoch,
            run_id=runtime.run_id,
            purpose="execute",
            plan_revision=plan.revision,
            step_id=step_now.id,
            attempt=attempt,
            input_digest=_digest(
                {
                    "entries": [entry.model_dump(mode="json") for entry in conversation_state.entries],
                    "request": request.model_dump(mode="json"),
                }
            ),
            evidence_digest=_digest(
                {
                    "plan": json.loads(canonical_plan_bytes(plan).decode("utf-8")),
                    "artifacts": [
                        item.model_dump(mode="json")
                        for item in runtime.execution.selected_artifacts
                    ],
                }
            ),
            model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
        )
        admitted = False
        reservation_replayed = False
        stage_returned = False

        def admit(request):
            nonlocal admitted, reservation_replayed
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
                    reservation = charge_dispatch_reservation(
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
            reservation_replayed = reservation.replayed
            admitted = True

        def parse(generated):
            attempt_id = getattr(runtime.clients, "last_attempt_id", None)
            turn_ordinal = None
            if attempt_id is not None:
                with session_factory() as db:
                    attempt_row = db.get(ProviderAttempt, UUID(str(attempt_id)))
                    if attempt_row is not None and attempt_row.model_turn_ordinal is not None:
                        turn_ordinal = attempt_row.model_turn_ordinal
            if turn_ordinal is None:
                turn_ordinal = 0 if max_ordinal_before is None else int(max_ordinal_before) + 1
            raw_calls = (
                generated.get("tool_calls")
                if isinstance(generated, dict)
                else getattr(generated, "tool_calls", None)
            ) or ()
            serialized_calls = [_serialize_tool_call(call) for call in raw_calls]
            if len(serialized_calls) > 1 or (
                len(serialized_calls) == 1 and serialized_calls[0]["name"] != ref.id
            ):
                raise ProviderError(
                    "unsupported_capability",
                    safe_message="the model asked for a tool this plan step does not own.",
                )
            return {
                "text": _text_of(generated),
                "tool_calls": serialized_calls,
                "model_turn_ordinal": turn_ordinal,
            }

        def _settle_and_close() -> None:
            if not admitted:
                return
            try:
                with session_factory() as db:
                    try:
                        current_attempt_count = (
                            db.query(func.count(ProviderAttempt.id))
                            .filter(ProviderAttempt.run_id == runtime.run_id)
                            .scalar()
                            or 0
                        )
                        provider_started = (
                            stage_returned or current_attempt_count > attempts_before
                        )
                        if provider_started:
                            settle_dispatch_reservations(
                                db,
                                claim=runtime.claim,
                                task_id=context.task_id,
                                step_id=step_now.id,
                                attempt_ordinal=attempt,
                            )
                        elif not reservation_replayed:
                            release_dispatch_reservations(
                                db,
                                claim=runtime.claim,
                                task_id=context.task_id,
                                step_id=step_now.id,
                                attempt_ordinal=attempt,
                            )
                        db.commit()
                    except (HTTPException, ValueError):
                        db.rollback()
            finally:
                try:
                    _close_attempt_interval(session_factory, runtime.claim, context.task_id)
                except (HTTPException, ValueError):
                    pass

        try:
            generated = runtime.run_stage(
                "step_turn",
                lambda: request,
                key=stage_key,
                parse=parse,
                before=admit,
            )
            stage_returned = True
            tool_calls = generated.get("tool_calls") or ()
            if not tool_calls:
                # A step that answers in prose has not done its work: settle
                # the dispatched reservation and close the active interval so
                # the reservation row does not leak open.
                if admitted:
                    with session_factory() as db:
                        try:
                            settle_dispatch_reservations(
                                db,
                                claim=runtime.claim,
                                task_id=context.task_id,
                                step_id=step_now.id,
                                attempt_ordinal=attempt,
                            )
                            db.commit()
                        except (HTTPException, ValueError):
                            db.rollback()
                    _close_attempt_interval(session_factory, runtime.claim, context.task_id)
                return {
                    "task_cursor": {**cursor, "stopped": "repair_not_ready"},
                    "cursor": {"stage": "not_ready", "run_id": str(runtime.run_id)},
                }
            call = tool_calls[0]
            arguments = call["arguments"]
            turn_ordinal = int(generated["model_turn_ordinal"])
            logical_call_id = f"model:{turn_ordinal}:call:0"
            provider_call_id = f"run:{runtime.run_id}:{logical_call_id}"
            call_stable_id = f"tool-call:{runtime.run_id}:{logical_call_id}"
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
                existing_entry = (
                    db.query(SessionEntry)
                    .filter_by(
                        session_id=runtime.execution.session_id,
                        stable_id=call_stable_id,
                    )
                    .one_or_none()
                )
                if existing_entry is not None:
                    transcript_row = db.get(
                        RunTranscriptRecord, UUID(existing_entry.reference_id)
                    )
                    if transcript_row is None:
                        raise ProviderError("configuration_error")
                    assistant_msg = ChatMessage.model_validate_json(
                        transcript_row.message_json
                    )
                    if assistant_msg.continuation is not None:
                        assistant_msg = assistant_msg.model_copy(
                            update={"continuation": None}
                        )
                    assistant_entry = ConversationEntry(
                        id=existing_entry.id,
                        sequence=existing_entry.sequence,
                        provenance=EntryProvenance(
                            kind="transcript",
                            record_id=transcript_row.id,
                            run_id=runtime.run_id,
                        ),
                        message=assistant_msg,
                    )
                else:
                    assistant_msg = ChatMessage(
                        role="assistant",
                        content=str(generated.get("text") or ""),
                        tool_calls=(
                            ToolCall(
                                provider_call_id=provider_call_id,
                                name=ref.id,
                                arguments=arguments,
                            ),
                        ),
                        continuation=None,
                    )
                    transcript_entry = append_transcript(
                        db, runtime.claim, turn_ordinal, assistant_msg
                    )
                    transcript_row = (
                        db.query(RunTranscriptRecord)
                        .filter_by(
                            run_id=runtime.run_id, ordinal=transcript_entry.ordinal
                        )
                        .one()
                    )
                    session_entry = append_session_entry(
                        db,
                        session_id=runtime.execution.session_id,
                        stable_id=call_stable_id,
                        provenance="transcript",
                        reference_type="transcript",
                        reference_id=transcript_row.id,
                    )
                    assistant_entry = ConversationEntry(
                        id=session_entry.id,
                        sequence=session_entry.sequence,
                        provenance=EntryProvenance(
                            kind="transcript",
                            record_id=transcript_row.id,
                            run_id=runtime.run_id,
                        ),
                        message=assistant_msg,
                    )
                db.commit()
        except BaseException:
            _settle_and_close()
            raise
        return {
            "entries": [assistant_entry.model_dump(mode="json")],
            "task_cursor": {
                **cursor,
                "step_id": step_now.id,
                "step_capability": ref.id,
                "attempt": attempt,
                "logical_call_id": logical_call_id,
                "provider_call_id": provider_call_id,
                "model_turn_ordinal": turn_ordinal,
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
            # A consuming step also binds what the tool call itself named: the
            # committed workspace reads behind those artifact identities become
            # durable task inputs the gateway admits, so a later step feeds the
            # bytes an earlier read published. Artifacts the step already bound
            # from its declared inputs are not re-selected - they carry their
            # own admission authority, and demanding a workspace-read origin for
            # an admitted upload would refuse the step that legitimately names it.
            already_bound = {item.id for item in inputs}
            call_selected = tuple(
                item
                for item in _selected_task_input_ids(
                    json.loads(cursor.get("arguments_json") or "{}")
                )
                if item not in already_bound
            )
            for bound in _bind_workspace_inputs_for_step(
                db,
                claim=runtime.claim,
                task_id=plan.task_id,
                plan_revision=plan.revision,
                step_id=step_id,
                capability_id=capability_id,
                selected_artifact_ids=call_selected,
            ):
                if bound.artifact is not None and bound.artifact.id not in {
                    ref.id for ref in inputs
                }:
                    inputs.append(bound.artifact)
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
        def _settle_dispatch_attempt() -> None:

            # The reservation row is the authority: a second settlement site

            # finds no row and stays a no-op, so this site can run on every

            # exit of the attempt.

            try:

                with session_factory() as db:

                    settle_dispatch_reservations(

                        db,

                        claim=runtime.claim,

                        task_id=plan.task_id,

                        step_id=step_id,

                        attempt_ordinal=int(cursor["attempt"]),

                    )

                    db.commit()

            except (HTTPException, ValueError):

                pass

            try:

                _close_attempt_interval(session_factory, runtime.claim, plan.task_id)

            except (HTTPException, ValueError):

                pass



        try:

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
            provider_call_id = str(
                cursor.get("provider_call_id") or f"run:{runtime.run_id}:{logical_call_id}"
            )
            turn_ordinal = (
                int(cursor["model_turn_ordinal"])
                if cursor.get("model_turn_ordinal") is not None
                else int(logical_call_id.split(":")[1])
            )
            result_stable_id = f"tool-result:{runtime.run_id}:{logical_call_id}"
            op_uuid = UUID(str(operation_id))
            with session_factory() as db:
                context = current_task_context(db, run_id=runtime.run_id)
                record_attempt_result(
                    db,
                    runtime.claim,
                    step_id=step_id,
                    attempt=int(cursor["attempt"]),
                    operation_id=op_uuid,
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
                existing_entry = (
                    db.query(SessionEntry)
                    .filter_by(
                        session_id=runtime.execution.session_id,
                        stable_id=result_stable_id,
                    )
                    .one_or_none()
                )
                if existing_entry is not None:
                    transcript_row = db.get(
                        RunTranscriptRecord, UUID(existing_entry.reference_id)
                    )
                    if transcript_row is None:
                        raise ProviderError("configuration_error")
                    tool_msg = ChatMessage.model_validate_json(transcript_row.message_json)
                    if tool_msg.continuation is not None:
                        tool_msg = tool_msg.model_copy(update={"continuation": None})
                    tool_entry = ConversationEntry(
                        id=existing_entry.id,
                        sequence=existing_entry.sequence,
                        provenance=EntryProvenance(
                            kind="transcript",
                            record_id=transcript_row.id,
                            run_id=runtime.run_id,
                            operation_id=op_uuid,
                        ),
                        message=tool_msg,
                    )
                else:
                    operation = db.get(ToolOperation, op_uuid)
                    tool_payload: dict[str, Any] = {
                        "operation_id": str(op_uuid),
                        "status": (
                            operation.status
                            if operation is not None
                            else (
                                published.get("status")
                                if isinstance(published, dict)
                                else getattr(published, "status", "succeeded")
                            )
                        ),
                    }
                    if operation is not None:
                        if operation.result_json:
                            try:
                                tool_payload["result"] = json.loads(operation.result_json)
                            except (ValueError, TypeError):
                                tool_payload["result"] = operation.result_json
                        output_ids = json.loads(operation.output_artifact_ids or "[]")
                        if output_ids:
                            tool_payload["output_artifact_ids"] = output_ids
                        if operation.error_code:
                            tool_payload["error_code"] = operation.error_code
                    tool_content_json = json.dumps(
                        tool_payload, sort_keys=True, separators=(",", ":")
                    )
                    tool_msg = ChatMessage(
                        role="tool",
                        content=tool_content_json,
                        name=capability_id,
                        tool_call_id=provider_call_id,
                    )
                    transcript_entry = append_transcript(
                        db, runtime.claim, turn_ordinal, tool_msg
                    )
                    transcript_row = (
                        db.query(RunTranscriptRecord)
                        .filter_by(
                            run_id=runtime.run_id, ordinal=transcript_entry.ordinal
                        )
                        .one()
                    )
                    session_entry = append_session_entry(
                        db,
                        session_id=runtime.execution.session_id,
                        stable_id=result_stable_id,
                        provenance="transcript",
                        reference_type="transcript",
                        reference_id=transcript_row.id,
                    )
                    tool_entry = ConversationEntry(
                        id=session_entry.id,
                        sequence=session_entry.sequence,
                        provenance=EntryProvenance(
                            kind="transcript",
                            record_id=transcript_row.id,
                            run_id=runtime.run_id,
                            operation_id=op_uuid,
                        ),
                        message=tool_msg,
                    )
                db.commit()
            return {
                "entries": [tool_entry.model_dump(mode="json")],
                "task_cursor": {**cursor, "operation_id": str(operation_id)},
                "cursor": {"stage": "verify", "run_id": str(runtime.run_id)},
            }
        except HTTPException as refused:

            # The maintained gateway refuses with a coded HTTP failure: keep

            # its code and expose only safe copy, never the provider detail.

            raise _project_gateway_refusal(refused) from None

        finally:

            # The attempt ends either way - published result or refused

            # gateway call - so its charges settle and its interval closes

            # exactly once after the dispatch completed or failed.

            _settle_dispatch_attempt()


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
        next_cursor = {
            **cursor,
            "verified": verified,
            "verification_passed": report.status == "passed",
            "verification_report": report.model_dump(mode="json"),
        }
        if report.status == "passed":
            for stale_key in (
                "repair_step_id",
                "repair_diagnosis",
                "failure_fingerprint",
                "source_parent_id",
                "stopped",
                "limiting_dimension",
                "awaiting",
            ):
                next_cursor.pop(stale_key, None)
        return {
            "task_cursor": next_cursor,
            "cursor": {"stage": "assess_next", "run_id": str(runtime.run_id)},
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
