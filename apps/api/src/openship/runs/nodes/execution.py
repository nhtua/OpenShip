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

import copy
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
from ...capabilities.contracts import CapabilityDescriptor
from ...capabilities.definitions import (
    ToolDefinitionEntry,
    get_tool_definition,
    get_tool_definition_by_id,
)
from ...capabilities.policy import (
    policy_changed_for_capabilities_since,
    read_effective_tool_policy,
)
from ...execution.errors import CapabilityError
from ...execution.models import ToolOperation
from ...providers.contracts import ChatMessage, ModelRequest, ToolCall, ToolDefinition
from ...providers.errors import SAFE_MESSAGES, ProviderError, describe_validation
from ...sandboxes.profiles import (
    MANAGED_PROFILE_IDS,
    TaskProfileError,
    eligible_profiles,
    resolve_task_requirements,
    runtime_catalog,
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
from ..sessions.stages import (
    StageKey,
    StageResult,
    commit_stage_result,
    load_committed_stage,
)
from ..sessions.state import ConversationEntry, ConversationState, EntryProvenance
from ..tasks.allowances import (
    WorkCharge,
    allowance_snapshot,
    charge_dispatch_reservation,
    release_dispatch_reservations,
    settle_dispatch_reservations,
)
from ..tasks.contracts import TaskCallBinding
from ..tasks.inputs import bind_task_input, bind_task_inputs_for_step
from ..tasks.memory import (
    MemoryErrorV1,
    MemoryFindingV1,
    WorkingMemoryDeltaV1,
    fold_working_memory,
    read_working_memory,
    write_working_memory,
)
from ..tasks.models import TaskRecord, TaskStepAttempt
from ..tasks.state import record_attempt_result, record_task_call
from ..tasks.task_context import current_task_context
from ..tasks.v6_clock import close_active_interval, open_active_interval
from ..tasks.v6_contracts import (
    CriterionOutcomeV2,
    ExecutionConfigV6,
    TaskPlanV2,
    TaskPlanV3,
    TaskStepV2,
    VerificationReportV2,
    canonical_plan_bytes,
    parse_canonical_plan,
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


_SANDBOX_ARTIFACT_INPUT_CAPABILITIES = frozenset(
    {"python_execute", "sandbox_analysis"}
)


def _should_bind_selected_task_inputs(
    capability_id: str,
    entry: ToolDefinitionEntry | None,
) -> bool:
    """Return True when the capability consumes verified artifact bytes as task inputs."""
    if capability_id in _SANDBOX_ARTIFACT_INPUT_CAPABILITIES:
        return True
    return bool(getattr(entry, "requires_prior_read", False))


def _selected_task_input_ids(
    arguments: dict,
    *,
    entry: ToolDefinitionEntry | None = None,
) -> tuple[UUID, ...]:
    """Extract artifact identities named by the consumer tool call via its definition."""
    if entry is not None and callable(getattr(entry, "input_artifact_ids", None)):
        try:
            validated_args = entry.validate_arguments(arguments)
        except (ValidationError, TypeError, ValueError):
            return ()
        return tuple(dict.fromkeys(entry.input_artifact_ids(validated_args)))
    return ()


def _bind_step_task_inputs(
    db,
    *,
    claim,
    task_id,
    plan_revision: int,
    step_id: str,
    selected_artifact_ids: tuple[UUID, ...],
):
    """Bind owned ready artifact inputs selected by a consuming step call."""
    if task_id is None or not selected_artifact_ids:
        return ()
    try:
        return bind_task_inputs_for_step(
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
    """Render each step completion criterion when the step declares criteria."""
    criteria = getattr(step, "completion_criteria", ()) or ()
    if not criteria:
        return []
    lines: list[str] = []
    for criterion in criteria:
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
            path = ".".join(criterion.json_path or ()) or "value"
            if criterion.csv_operation is not None and criterion.csv_column is not None:
                detail = f"matching {criterion.csv_operation}({criterion.csv_column})"
            elif criterion.target is not None:
                detail = f"matching target {criterion.target}"
            else:
                bounds = []
                if criterion.minimum is not None:
                    bounds.append(f">= {criterion.minimum}")
                if criterion.maximum is not None:
                    bounds.append(f"<= {criterion.maximum}")
                detail = " ".join(bounds) or "numeric value"
            lines.append(
                f"Required output check ({cid} -> {target}): JSON numeric path {path} {detail}."
            )
        elif kind == "row_count":
            lines.append(
                f"Required output check ({cid} -> {target}): row count between {criterion.minimum} and {criterion.maximum}."
            )
        elif kind == "date_coverage":
            lines.append(
                f"Required output check ({cid} -> {target}): date coverage from {criterion.start} to {criterion.end}."
            )
        elif kind == "semantic":
            lines.append(
                f"Required output check ({cid} -> {target}): {criterion.predicate or 'semantic'} — {criterion.question}"
            )
        else:
            lines.append(
                f"Required output check ({cid} -> {target}): {kind or 'criterion'}."
            )
    return lines


def _build_step_tool_definition(
    manifest,
    definition: ToolDefinitionEntry,
    descriptor: CapabilityDescriptor,
    execution: ExecutionConfigV6,
) -> ToolDefinition:
    """Build the single-step ToolDefinition from descriptor profile requirements."""
    if not descriptor.profile_requirement.required:
        return ToolDefinition(
            name=manifest.id,
            description=definition.description,
            parameters=descriptor.input_schema,
        )
    eligible = eligible_profiles(execution.profile_catalog, MANAGED_PROFILE_IDS)
    if not eligible:
        return ToolDefinition(
            name=manifest.id,
            description=definition.description,
            parameters=descriptor.input_schema,
        )
    current = runtime_catalog()
    ready_profiles = []
    for profile_id in eligible:
        try:
            resolve_task_requirements(execution, profile_id, current)
        except TaskProfileError:
            continue
        ready_profiles.append(profile_id)
    if not ready_profiles:
        raise ProviderError(
            "unsupported_capability",
            safe_message=(
                f"The capability this plan step needs is no longer authorized: {manifest.id}."
            ),
        )
    parameters = copy.deepcopy(descriptor.input_schema)
    properties = parameters.setdefault("properties", {})
    properties["profile_id"] = {
        "type": "string",
        "enum": ready_profiles,
        "description": (
            "Purpose-selected sandbox profile for this task. Choose from the "
            "available descriptions; no image or runtime override is accepted."
        ),
    }
    required = list(parameters.get("required", []))
    if "profile_id" not in required:
        required.append("profile_id")
    parameters["required"] = required

    purposes = []
    for profile_id in ready_profiles:
        metadata = execution.profile_catalog.profiles[profile_id].metadata
        use_for = ", ".join(metadata.use_for[:2]) or metadata.label
        purposes.append(f"{profile_id}: {metadata.label} ({use_for})")
    description = (
        f"{definition.description} Choose profile_id by purpose: "
        + "; ".join(purposes)
        + "."
    )
    encoded = description.encode("utf-8")
    if len(encoded) > 1024:
        description = encoded[:1024].decode("utf-8", "ignore").rstrip()
    return ToolDefinition(
        name=manifest.id,
        description=description,
        parameters=parameters,
    )


def _effective_runtime_params(
    step: Any,
    *,
    capability_id: str,
    is_repair: bool,
) -> dict[str, Any]:
    """Return step runtime_params, allowing python_execute repair calls to update source."""
    params = dict(getattr(step, "runtime_params", None) or {})
    if is_repair and capability_id == "python_execute":
        params.pop("source", None)
        params.pop("source_id", None)
    return params


def _step_instruction(
    plan: TaskPlanV2,
    step: TaskStepV2,
    *,
    catalog,
    execution: ExecutionConfigV6,
    excerpts: dict[str, tuple[bytes, int]] | None = None,
    repair_diagnosis: str | None = None,
    descriptor: CapabilityDescriptor | None = None,
    is_repair: bool = False,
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
    if descriptor is not None:
        lines.append(
            f"Capability: {descriptor.id} (risk: {descriptor.risk_tier}, verification: {descriptor.verification_mode})"
        )
        if descriptor.prompt_hints.strip():
            lines.append(f"Capability hints: {descriptor.prompt_hints.strip()}")
        lines.append(
            f"Capability input schema: {json.dumps(descriptor.input_schema, sort_keys=True, separators=(',', ':'))}"
        )
    if step.intent:
        lines.append(f"Intent: {step.intent}")
    capability_id = (
        step.capability.id
        if getattr(step, "capability", None) is not None
        else (descriptor.id if descriptor is not None else "")
    )
    runtime_params = _effective_runtime_params(
        step,
        capability_id=capability_id,
        is_repair=is_repair or bool(repair_diagnosis),
    )
    if runtime_params:
        lines.append(
            f"Pre-bound runtime parameters (fixed constraints): {json.dumps(runtime_params, sort_keys=True, separators=(',', ':'))}"
        )
    if step.profile_id:
        lines.append(f"Sandbox profile: {step.profile_id}")
    if repair_diagnosis:
        lines.append(f"Prior attempt diagnosis: {repair_diagnosis}")
    lines.append(f"Declared inputs: {', '.join(declared_inputs) or 'none'}")
    if step.output_aliases:
        lines.append(f"Output aliases: {', '.join(step.output_aliases)}")
    elif descriptor is None or descriptor.io_traits.produces_artifact:
        lines.append("Output aliases: none")
    lines.extend(_criterion_contract_lines(step))
    connectors = ", ".join(f"{ref.kind}:{ref.id}" for ref in execution.connector_refs) or "none"
    lines.append(f"Available connectors: {connectors}")
    if descriptor is None or descriptor.profile_requirement.required or step.profile_id:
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


def _parse_jsonpath(path: str) -> list[tuple[str, str | int]]:
    """Parse a restricted JSONPath subset (``$[*]``, ``$.items[*]``, ``$.results[*].url``)."""
    if not isinstance(path, str) or not path.startswith("$"):
        raise ValueError(f"unsupported items_path: {path!r}")
    tokens: list[tuple[str, str | int]] = []
    idx = 1
    total = len(path)
    while idx < total:
        ch = path[idx]
        if ch == ".":
            idx += 1
            start = idx
            while idx < total and path[idx] not in ".[":
                idx += 1
            key = path[start:idx]
            if not key:
                raise ValueError(f"empty segment in items_path: {path!r}")
            tokens.append(("key", key))
        elif ch == "[":
            end = path.find("]", idx + 1)
            if end == -1:
                raise ValueError(f"unclosed bracket in items_path: {path!r}")
            inner = path[idx + 1 : end]
            if inner == "*":
                tokens.append(("wildcard", "*"))
            elif inner.isdigit():
                tokens.append(("index", int(inner)))
            else:
                raise ValueError(f"unsupported bracket selector in items_path: {path!r}")
            idx = end + 1
        else:
            raise ValueError(f"unexpected character in items_path: {path!r}")
    return tokens


def _extract_jsonpath(payload: Any, path: str) -> list[Any]:
    """Safely extract a list of items using restricted JSONPath expressions."""
    tokens = _parse_jsonpath(path)
    if not tokens:
        return (
            [item for item in payload if item is not None]
            if isinstance(payload, list)
            else []
        )
    current: list[Any] = [payload]
    for kind, arg in tokens:
        next_values: list[Any] = []
        for node in current:
            if kind == "key":
                if isinstance(node, dict) and arg in node and node[arg] is not None:
                    next_values.append(node[arg])
            elif kind == "wildcard":
                if isinstance(node, list):
                    next_values.extend(item for item in node if item is not None)
            elif (
                kind == "index"
                and isinstance(node, list)
                and isinstance(arg, int)
                and 0 <= arg < len(node)
                and node[arg] is not None
            ):
                next_values.append(node[arg])
        current = next_values
    if len(current) == 1 and isinstance(current[0], list) and tokens[-1][0] == "key":
        return [item for item in current[0] if item is not None]
    return current


def _resolve_binding_expr(expr: str, item: Any) -> Any:
    if expr == "$item":
        return item
    if expr.startswith("$item."):
        cur = item
        for part in expr[len("$item.") :].split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur
    return expr


def _bind_for_each_item(
    item_binding: dict[str, str],
    runtime_params: dict[str, Any],
    item: Any,
    *,
    on_item_error: str,
) -> dict[str, Any]:
    bound = dict(runtime_params)
    for key, expr in item_binding.items():
        resolved = _resolve_binding_expr(expr, item)
        if resolved is None and on_item_error == "fail":
            raise ProviderError(
                "invalid_request",
                safe_message=f"for_each item_binding {key}={expr!r} resolved to null.",
            )
        bound[key] = resolved
    return bound


def _remaining_tool_calls_budget(db, *, task_id: UUID, run: Run) -> int:
    snap = allowance_snapshot(db, task_id=task_id, run=run)
    task_limit = snap.base.tool_calls * snap.count + snap.granted.get("tool_calls", 0)
    task_used = snap.consumed.get("tool_calls", 0) + snap.reserved.get("tool_calls", 0)
    remaining = max(0, task_limit - task_used)
    episode_limit = snap.episode_limits.get("tool_calls")
    if episode_limit is not None:
        episode_used = snap.episode_used.get("tool_calls", 0) + snap.episode_reserved.get(
            "tool_calls", 0
        )
        remaining = min(remaining, max(0, episode_limit - episode_used))
    hard_cap = snap.hard_caps.get("tool_calls")
    if hard_cap is not None:
        remaining = min(remaining, hard_cap)
    return remaining


def _load_source_step_operation(
    db, *, task_id: UUID, source_step_id: str
) -> tuple[ToolOperation | None, Any]:
    attempts = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task_id, step_id=source_step_id)
        .order_by(TaskStepAttempt.ordinal.desc())
        .all()
    )
    for attempt_row in attempts:
        if attempt_row.status != "succeeded":
            continue
        op = db.get(ToolOperation, attempt_row.operation_id)
        if op is not None and op.status == "succeeded" and op.result_json is not None:
            try:
                return op, json.loads(op.result_json)
            except (ValueError, TypeError):
                return op, None
    return None, None


def _for_each_stage_key(
    *,
    runtime: SessionRuntime,
    plan: TaskPlanV2 | TaskPlanV3,
    step: TaskStepV2,
    attempt: int,
    iteration: int,
    item_arguments: dict[str, Any],
    source_operation_id: str | None,
    source_result_digest: str | None,
) -> StageKey:
    return StageKey(
        session_id=runtime.execution.session_id,
        epoch=runtime.execution.session_epoch,
        run_id=runtime.run_id,
        purpose="for_each_item",
        plan_revision=plan.revision,
        step_id=step.id,
        attempt=attempt,
        iteration=iteration,
        input_digest=_digest(
            {
                "step_id": step.id,
                "capability_id": step.capability.id if step.capability else None,
                "iteration": iteration,
                "arguments": item_arguments,
                "source_step_id": step.for_each.source_step_id if step.for_each else None,
                "items_path": step.for_each.items_path if step.for_each else None,
            }
        ),
        evidence_digest=_digest(
            {
                "plan": json.loads(canonical_plan_bytes(plan).decode("utf-8")),
                "artifacts": [
                    item.model_dump(mode="json")
                    for item in runtime.execution.selected_artifacts
                ],
                "source_operation_id": source_operation_id,
                "source_result_digest": source_result_digest,
            }
        ),
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def _extract_source_url(arguments: dict[str, Any], result_data: Any) -> str | None:
    for candidate in (
        arguments.get("url"),
        result_data.get("url") if isinstance(result_data, dict) else None,
        arguments.get("target"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _build_for_each_success_delta(
    *,
    step_id: str,
    attempt: int,
    iteration: int,
    capability_id: str,
    descriptor: CapabilityDescriptor | None,
    arguments: dict[str, Any],
    result_data: Any,
    operation_id: UUID | None,
) -> WorkingMemoryDeltaV1:
    source_url = _extract_source_url(arguments, result_data)
    untrusted = bool(
        descriptor is None
        or descriptor.risk_tier.endswith("_external")
        or source_url is not None
    )
    metadata: dict[str, Any] = {"capability_id": capability_id}
    if operation_id is not None:
        metadata["operation_id"] = str(operation_id)
    if isinstance(result_data, dict):
        for meta_key in ("status_code", "title", "truncated"):
            if meta_key in result_data:
                metadata[meta_key] = result_data[meta_key]
        snippet = result_data.get("text_snippet")
        if isinstance(snippet, str):
            title = str(result_data.get("title") or "").strip()
            parts = []
            if title:
                parts.append(f"Title: {title}")
            if source_url:
                parts.append(f"URL: {source_url}")
            parts.append(snippet)
            raw_content = "\n".join(parts)
        else:
            raw_content = json.dumps(
                result_data, sort_keys=True, ensure_ascii=False, default=str
            )
    else:
        raw_content = str(result_data or "")
    finding = MemoryFindingV1(
        id=f"{step_id}:{attempt}:{iteration}",
        step_id=step_id,
        iteration=iteration,
        source_url=source_url,
        untrusted=untrusted,
        content=raw_content[:8192],
        metadata=metadata,
    )
    examined = (source_url,) if source_url is not None else (f"{step_id}:{iteration}",)
    return WorkingMemoryDeltaV1(findings=(finding,), examined_items=examined)


def _extract_failure_detail(
    published: Any,
    operation: ToolOperation | None,
    result_data: Any,
) -> tuple[str, str]:
    error_code = operation.error_code if operation is not None else None
    summary = None
    err = (
        published.get("error")
        if isinstance(published, dict)
        else getattr(published, "error", None)
    )
    if isinstance(err, dict):
        error_code = error_code or err.get("code")
        summary = err.get("message")
    elif err is not None:
        error_code = error_code or getattr(err, "code", None)
        summary = getattr(err, "message", None)
    if isinstance(result_data, dict):
        failure = result_data.get("failure")
        if isinstance(failure, dict):
            error_code = error_code or failure.get("code")
            summary = summary or failure.get("message")
        error_code = error_code or result_data.get("error_code")
        summary = summary or result_data.get("message") or result_data.get("summary")
    final_code = str(error_code or "execution_failed").strip()[:128] or "execution_failed"
    final_summary = str(summary or final_code).strip()[:500] or final_code
    return final_code, final_summary


def _format_argument_validation_error(invalid: Exception) -> str:
    if isinstance(invalid, ValidationError):
        return describe_validation(invalid)
    return str(invalid).strip() or invalid.__class__.__name__


def _runtime_params_caused_validation_error(
    runtime_params: dict[str, Any], invalid: Exception
) -> bool:
    if not runtime_params or not isinstance(invalid, ValidationError):
        return False
    errors = invalid.errors()
    return bool(errors) and all(
        bool(err.get("loc")) and str(err["loc"][0]) in runtime_params
        for err in errors
    )


def _tool_argument_correction_prompt(tool_name: str, detail: str) -> str:
    return (
        f"Your previous tool call for {tool_name} was rejected because its arguments "
        f"failed schema validation: {detail} Call {tool_name} again with valid arguments "
        "matching the schema."
    )


def build_nodes(
    *,
    runtime_factory: Callable[[], SessionRuntime],
    corrections: int = 0,
) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""
    if not isinstance(corrections, int) or isinstance(corrections, bool) or corrections < 0:
        raise ValueError("corrections must not be negative")

    def task_step(state: dict) -> dict:
        runtime = runtime_factory()
        raw_plan = state.get("plan")
        cursor = dict(state.get("task_cursor") or {})
        if not raw_plan:
            raise ProviderError("configuration_error")
        try:
            plan = parse_canonical_plan(raw_plan)
        except (ValueError, TypeError) as invalid:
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
        archived_ids = (
            {
                archived_id
                for milestone in plan.milestones
                for archived_id in milestone.archived_step_ids
            }
            if isinstance(plan, TaskPlanV3)
            else set()
        )
        satisfied_ids = set(verified) | archived_ids
        for step in plan.steps:
            if step.id in verified:
                continue
            if repair_step_id is not None and step.id != repair_step_id:
                continue
            if not set(step.dependencies) <= satisfied_ids:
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
        descriptor = definition.to_descriptor()
        if step_now.execution_mode == "for_each" and step_now.for_each is not None:
            spec = step_now.for_each
            with session_factory() as db:
                run = db.get(Run, runtime.run_id)
                source_op, source_payload = _load_source_step_operation(
                    db,
                    task_id=context.task_id,
                    source_step_id=spec.source_step_id,
                )
                source_op_id = str(source_op.id) if source_op is not None else None
                source_result_digest = (
                    source_op.result_digest if source_op is not None else None
                )
                try:
                    raw_items = (
                        _extract_jsonpath(source_payload, spec.items_path)
                        if source_payload is not None
                        else []
                    )
                except ValueError as invalid:
                    raise ProviderError(
                        "invalid_request",
                        safe_message=f"Invalid for_each items_path: {invalid}",
                        cause=invalid,
                    ) from invalid
                capped_items = raw_items[: spec.max_items]
                remaining_budget = (
                    _remaining_tool_calls_budget(db, task_id=context.task_id, run=run)
                    if run is not None
                    else spec.max_items
                )
                runtime_params = dict(getattr(step_now, "runtime_params", None) or {})
                planned_items: list[dict[str, Any]] = []
                uncommitted_count = 0
                for idx, raw_item in enumerate(capped_items):
                    item_args = _bind_for_each_item(
                        spec.item_binding,
                        runtime_params,
                        raw_item,
                        on_item_error=spec.on_item_error,
                    )
                    iter_key = _for_each_stage_key(
                        runtime=runtime,
                        plan=plan,
                        step=step_now,
                        attempt=attempt,
                        iteration=idx,
                        item_arguments=item_args,
                        source_operation_id=source_op_id,
                        source_result_digest=source_result_digest,
                    )
                    already_committed = load_committed_stage(db, iter_key) is not None
                    if not already_committed:
                        if uncommitted_count >= remaining_budget:
                            break
                        uncommitted_count += 1
                    planned_items.append(
                        {
                            "iteration": idx,
                            "logical_call_id": f"foreach:{step_now.id}:{attempt}:{idx}",
                            "arguments": item_args,
                        }
                    )
                db.commit()
            if planned_items:
                with session_factory() as db:
                    for item_entry in planned_items:
                        record_task_call(
                            db,
                            runtime.claim,
                            binding=TaskCallBinding(
                                schema_version=1,
                                run_id=runtime.run_id,
                                plan_revision=plan.revision,
                                step_id=step_now.id,
                                attempt=attempt,
                                logical_call_id=item_entry["logical_call_id"],
                                iteration=item_entry["iteration"],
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
                    "execution_mode": "for_each",
                    "for_each_items": planned_items,
                    "for_each_item_count": len(planned_items),
                    "source_operation_id": source_op_id,
                    "source_result_digest": source_result_digest,
                },
                "cursor": {"stage": "dispatch", "run_id": str(runtime.run_id)},
            }
        tool_definition = _build_step_tool_definition(
            manifest, definition, descriptor, runtime.execution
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
        instruction_content = _step_instruction(
            plan,
            step_now,
            catalog=catalog,
            execution=runtime.execution,
            excerpts=excerpts,
            repair_diagnosis=repair_diagnosis,
            descriptor=descriptor,
            is_repair=attempt > 1 or bool(repair_diagnosis),
        )
        runtime_params = _effective_runtime_params(
            step_now,
            capability_id=ref.id,
            is_repair=attempt > 1 or bool(repair_diagnosis),
        )
        correction_messages: list[ChatMessage] = []

        def build_request() -> ModelRequest:
            return ModelRequest(
                messages=base.messages
                + (ChatMessage(role="user", content=instruction_content),)
                + tuple(correction_messages),
                tools=(tool_definition,),
                tool_choice="auto",
                max_output_tokens=runtime.model_config.limits.max_output_tokens,
            )

        request = build_request()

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

        class _InvalidToolArguments(Exception):
            def __init__(self, detail: str, cause: Exception) -> None:
                self.detail = detail
                self.cause = cause
                super().__init__(detail)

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
            if serialized_calls:
                raw_args = serialized_calls[0]["arguments"]
                if not isinstance(raw_args, dict):
                    raise _InvalidToolArguments(
                        "tool call arguments must be a JSON object.",
                        ValueError("expected JSON object"),
                    )
                merged_args = (
                    {**raw_args, **runtime_params}
                    if runtime_params
                    else dict(raw_args)
                )
                try:
                    definition.validate_arguments(merged_args)
                except (ValidationError, TypeError, ValueError) as invalid:
                    detail = _format_argument_validation_error(invalid)
                    if _runtime_params_caused_validation_error(runtime_params, invalid):
                        raise ProviderError(
                            "invalid_request",
                            safe_message=(
                                "tool call arguments failed validation against the "
                                f"capability schema: {detail}"
                            ),
                            cause=invalid,
                        ) from invalid
                    raise _InvalidToolArguments(detail, invalid) from invalid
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
            generated = None
            for correction_attempt in range(corrections + 1):
                try:
                    generated = runtime.run_stage(
                        "step_turn",
                        build_request,
                        key=stage_key,
                        parse=parse,
                        before=admit,
                    )
                    break
                except _InvalidToolArguments as invalid:
                    if correction_attempt >= corrections:
                        raise ProviderError(
                            "invalid_request",
                            safe_message=(
                                "tool call arguments failed validation against the "
                                f"capability schema: {invalid.detail}"
                            ),
                            cause=invalid.cause,
                        ) from invalid.cause
                    correction_messages.append(
                        ChatMessage(
                            role="user",
                            content=_tool_argument_correction_prompt(ref.id, invalid.detail),
                        )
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
            raw_arguments = call["arguments"]
            if not isinstance(raw_arguments, dict):
                raise ProviderError(
                    "invalid_request",
                    safe_message="tool call arguments must be a JSON object.",
                )
            arguments = (
                {**raw_arguments, **runtime_params}
                if runtime_params
                else dict(raw_arguments)
            )
            try:
                definition.validate_arguments(arguments)
            except (ValidationError, TypeError, ValueError) as invalid:
                detail = _format_argument_validation_error(invalid)
                raise ProviderError(
                    "invalid_request",
                    safe_message=(
                        "tool call arguments failed validation against the "
                        f"capability schema: {detail}"
                    ),
                    cause=invalid,
                ) from invalid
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

    def _run_for_each_dispatch(
        *,
        runtime: SessionRuntime,
        cursor: dict[str, Any],
        plan: TaskPlanV2,
        step: TaskStepV2,
        ref,
        session_factory,
    ) -> dict:
        step_id = step.id
        capability_id = ref.id
        spec = step.for_each
        if spec is None:
            raise ProviderError("configuration_error")
        attempt = int(cursor.get("attempt") or 1)
        for_each_items = list(cursor.get("for_each_items") or ())
        source_op_id = cursor.get("source_operation_id")
        source_result_digest = cursor.get("source_result_digest")
        runtime_params = dict(getattr(step, "runtime_params", None) or {})
        by_id = {item.id: item for item in runtime.execution.selected_artifacts}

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
                skipped=set(json.loads(task.skipped_steps_json or "[]")),
                verified={str(item) for item in verified_now},
                pool={},
            )
            base_inputs: list[ArtifactRef] = []
            for binding in step.input_bindings:
                artifact_id = None
                if binding.kind == "artifact" and binding.ref is not None:
                    artifact_id = binding.ref
                elif binding.kind == "step_output" and binding.selector is not None:
                    artifact_id = resolved["selectors"].get(
                        (binding.selector.step_id, binding.selector.alias)
                    )
                if artifact_id is None:
                    continue
                artifact = by_id.get(artifact_id) or db.get(Artifact, artifact_id)
                if artifact is None:
                    continue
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
                base_inputs.append(reference)
            try:
                definition = get_tool_definition_by_id(capability_id)
                descriptor = definition.to_descriptor()
            except LookupError:
                definition = None
                descriptor = None
            db.commit()

        dispatch_call = getattr(runtime.clients, "dispatch", None)
        if dispatch_call is None and for_each_items:
            raise ProviderError("configuration_error")

        with session_factory() as db:
            try:
                open_active_interval(
                    db,
                    claim=runtime.claim,
                    task_id=plan.task_id,
                    now=datetime.now(UTC),
                )
            except ValueError as blocked:
                db.rollback()
                raise _allowance_refusal(blocked) from blocked
            db.commit()

        active_iter_charge_step_id: str | None = None
        active_provider_started = False

        def _cleanup_active_iteration() -> None:
            if active_iter_charge_step_id is not None:
                try:
                    with session_factory() as db:
                        if active_provider_started:
                            settle_dispatch_reservations(
                                db,
                                claim=runtime.claim,
                                task_id=plan.task_id,
                                step_id=active_iter_charge_step_id,
                                attempt_ordinal=attempt,
                            )
                        else:
                            release_dispatch_reservations(
                                db,
                                claim=runtime.claim,
                                task_id=plan.task_id,
                                step_id=active_iter_charge_step_id,
                                attempt_ordinal=attempt,
                            )
                        db.commit()
                except (HTTPException, ValueError):
                    pass
            try:
                _close_attempt_interval(session_factory, runtime.claim, plan.task_id)
            except (HTTPException, ValueError):
                pass

        last_succeeded_op_id: UUID | None = None
        last_op_id: UUID | None = None
        try:
            for item_entry in for_each_items:
                iteration = int(item_entry["iteration"])
                logical_call_id = str(item_entry["logical_call_id"])
                raw_item_args = dict(item_entry.get("arguments") or {})
                item_arguments = (
                    {**runtime_params, **raw_item_args}
                    if runtime_params
                    else raw_item_args
                )
                iter_key = _for_each_stage_key(
                    runtime=runtime,
                    plan=plan,
                    step=step,
                    attempt=attempt,
                    iteration=iteration,
                    item_arguments=item_arguments,
                    source_operation_id=source_op_id,
                    source_result_digest=source_result_digest,
                )
                with session_factory() as db:
                    committed = load_committed_stage(db, iter_key)
                if committed is not None:
                    delta_raw = committed.payload.get("delta")
                    if delta_raw is not None:
                        delta = (
                            delta_raw
                            if isinstance(delta_raw, WorkingMemoryDeltaV1)
                            else WorkingMemoryDeltaV1.model_validate_json(
                                json.dumps(delta_raw)
                            )
                        )
                        with session_factory() as db:
                            task_row = db.get(TaskRecord, plan.task_id)
                            if task_row is not None:
                                memory = fold_working_memory(
                                    read_working_memory(task_row), delta
                                )
                                write_working_memory(task_row, memory)
                                db.commit()
                    op_id_val = committed.references.get(
                        "operation_id"
                    ) or committed.payload.get("operation_id")
                    if op_id_val:
                        op_uuid = UUID(str(op_id_val))
                        last_op_id = op_uuid
                        if committed.payload.get("status") == "succeeded":
                            last_succeeded_op_id = op_uuid
                    continue

                item_inputs = list(base_inputs)
                already_bound = {item.id for item in item_inputs}
                call_selected = (
                    tuple(
                        item
                        for item in _selected_task_input_ids(
                            item_arguments, entry=definition
                        )
                        if item not in already_bound
                    )
                    if _should_bind_selected_task_inputs(capability_id, definition)
                    else ()
                )
                if call_selected:
                    with session_factory() as db:
                        for bound in _bind_step_task_inputs(
                            db,
                            claim=runtime.claim,
                            task_id=plan.task_id,
                            plan_revision=plan.revision,
                            step_id=step_id,
                            selected_artifact_ids=call_selected,
                        ):
                            if bound.artifact is not None and bound.artifact.id not in {
                                r.id for r in item_inputs
                            }:
                                item_inputs.append(bound.artifact)
                        db.commit()

                iter_charge_step_id = f"{step_id}:iter:{iteration}"
                with session_factory() as db:
                    try:
                        charge_dispatch_reservation(
                            db,
                            claim=runtime.claim,
                            task_id=plan.task_id,
                            step_id=iter_charge_step_id,
                            attempt_ordinal=attempt,
                            phase="tool_call",
                            charge=WorkCharge(tool_calls=1),
                        )
                    except ValueError as blocked:
                        db.rollback()
                        raise _allowance_refusal(blocked) from blocked
                    db.commit()

                active_iter_charge_step_id = iter_charge_step_id
                active_provider_started = False
                op_uuid: UUID | None = None
                op_status = "failed"
                result_data: Any = None
                error_code = "execution_failed"
                error_summary = ""
                published: Any = None

                try:
                    if definition is not None:
                        definition.validate_arguments(item_arguments)
                    active_provider_started = True
                    published = dispatch_call(
                        logical_call_id=logical_call_id,
                        ref=ref,
                        arguments=item_arguments,
                        inputs=tuple(item_inputs),
                        task_step_context={
                            "task_id": str(plan.task_id),
                            "plan_revision": plan.revision,
                            "step_id": step_id,
                            "iteration": iteration,
                        },
                    )
                    raw_op_id = (
                        published.get("operation_id")
                        if isinstance(published, dict)
                        else getattr(published, "operation_id", None)
                    )
                    if not raw_op_id:
                        raise ProviderError("execution_interrupted")
                    op_uuid = UUID(str(raw_op_id))
                    with session_factory() as db:
                        operation = db.get(ToolOperation, op_uuid)
                        if operation is not None:
                            op_status = operation.status
                            if operation.result_json:
                                try:
                                    result_data = json.loads(operation.result_json)
                                except (ValueError, TypeError):
                                    result_data = operation.result_json
                        else:
                            op_status = str(
                                published.get("status")
                                if isinstance(published, dict)
                                else getattr(published, "status", "succeeded")
                            )
                            result_data = (
                                published.get("result")
                                if isinstance(published, dict)
                                else getattr(published, "result", None)
                            )
                        if op_status != "succeeded":
                            error_code, error_summary = _extract_failure_detail(
                                published, operation, result_data
                            )
                except HTTPException as refused:
                    projected = _project_gateway_refusal(refused)
                    if projected.code in ("lease_lost", "cancelled"):
                        raise projected from None
                    error_code = projected.code
                    error_summary = projected.safe_message or str(refused)
                except ProviderError as err:
                    if err.code in ("lease_lost", "cancelled"):
                        raise
                    error_code = err.code
                    error_summary = err.safe_message or str(err)
                except (ValidationError, TypeError, ValueError) as exc:
                    error_code = "invalid_request"
                    error_summary = str(exc)
                except Exception as exc:  # noqa: BLE001 - captured as per-item failure when skip
                    error_code = "provider_unavailable"
                    error_summary = str(exc) or type(exc).__name__

                with session_factory() as db:
                    settle_dispatch_reservations(
                        db,
                        claim=runtime.claim,
                        task_id=plan.task_id,
                        step_id=iter_charge_step_id,
                        attempt_ordinal=attempt,
                    )
                    db.commit()
                active_iter_charge_step_id = None
                active_provider_started = False

                if op_status == "succeeded":
                    delta = _build_for_each_success_delta(
                        step_id=step_id,
                        attempt=attempt,
                        iteration=iteration,
                        capability_id=capability_id,
                        descriptor=descriptor,
                        arguments=item_arguments,
                        result_data=result_data,
                        operation_id=op_uuid,
                    )
                    if op_uuid is not None:
                        last_op_id = op_uuid
                        last_succeeded_op_id = op_uuid
                else:
                    target_url = _extract_source_url(item_arguments, result_data)
                    delta = WorkingMemoryDeltaV1(
                        errors=(
                            MemoryErrorV1(
                                step_id=step_id,
                                iteration=iteration,
                                target=target_url,
                                error_code=error_code[:128],
                                summary=(error_summary or error_code)[:500],
                            ),
                        ),
                        examined_items=(target_url,) if target_url is not None else (),
                    )
                    if op_uuid is not None:
                        last_op_id = op_uuid

                if op_status != "succeeded" and spec.on_item_error == "fail":
                    with session_factory() as db:
                        task_row = db.get(TaskRecord, plan.task_id)
                        if task_row is not None:
                            memory = fold_working_memory(
                                read_working_memory(task_row), delta
                            )
                            write_working_memory(task_row, memory)
                            db.commit()
                    if op_uuid is not None:
                        with session_factory() as db:
                            record_attempt_result(
                                db,
                                runtime.claim,
                                step_id=step_id,
                                attempt=attempt,
                                operation_id=op_uuid,
                                context=context,
                            )
                            db.commit()
                    if op_uuid is not None:
                        return {
                            "task_cursor": {
                                **cursor,
                                "operation_id": str(op_uuid),
                                "for_each_outcome": "failed",
                            },
                            "cursor": {"stage": "verify", "run_id": str(runtime.run_id)},
                        }
                    raise ProviderError(
                        error_code or "execution_interrupted",
                        safe_message=error_summary or "for_each item failed.",
                    )

                with session_factory() as db:
                    task_row = db.get(TaskRecord, plan.task_id)
                    if task_row is None:
                        raise ProviderError("configuration_error")
                    memory = fold_working_memory(read_working_memory(task_row), delta)
                    write_working_memory(task_row, memory)
                    commit_stage_result(
                        db,
                        key=iter_key,
                        result=StageResult(
                            payload={
                                "delta": delta.model_dump(mode="json"),
                                "status": op_status,
                                "operation_id": (
                                    str(op_uuid) if op_uuid is not None else None
                                ),
                            },
                            references=(
                                {"operation_id": str(op_uuid)}
                                if op_uuid is not None
                                else {}
                            ),
                        ),
                    )
                    db.commit()

            chosen_op_id = last_succeeded_op_id or last_op_id
            if chosen_op_id is not None:
                with session_factory() as db:
                    record_attempt_result(
                        db,
                        runtime.claim,
                        step_id=step_id,
                        attempt=attempt,
                        operation_id=chosen_op_id,
                        context=context,
                    )
                    db.commit()
            return {
                "task_cursor": {
                    **cursor,
                    "operation_id": str(chosen_op_id) if chosen_op_id is not None else None,
                    "for_each_outcome": "completed",
                    "for_each_item_count": len(for_each_items),
                },
                "cursor": {"stage": "verify", "run_id": str(runtime.run_id)},
            }
        finally:
            _cleanup_active_iteration()

    def dispatch(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        step_id = cursor.get("step_id")
        capability_id = cursor.get("step_capability")
        logical_call_id = cursor.get("logical_call_id")
        if not step_id or not capability_id:
            raise ProviderError(
                "configuration_error",
                safe_message="the dispatched step is not readable.",
            )
        try:
            plan = parse_canonical_plan(state.get("plan") or {})
        except (ValueError, TypeError) as invalid:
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
        if step.execution_mode == "for_each" and step.for_each is not None:
            return _run_for_each_dispatch(
                runtime=runtime,
                cursor=cursor,
                plan=plan,
                step=step,
                ref=ref,
                session_factory=session_factory,
            )
        if not logical_call_id:
            raise ProviderError(
                "configuration_error",
                safe_message="the dispatched step is not readable.",
            )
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
            try:
                definition = get_tool_definition_by_id(capability_id)
            except LookupError:
                definition = None
            raw_arguments = json.loads(cursor.get("arguments_json") or "{}")
            if not isinstance(raw_arguments, dict):
                raise ProviderError(
                    "invalid_request",
                    safe_message="tool call arguments must be a JSON object.",
                )
            runtime_params = _effective_runtime_params(
                step,
                capability_id=capability_id,
                is_repair=int(cursor.get("attempt") or 1) > 1
                or bool(cursor.get("repair_diagnosis")),
            )
            call_arguments = (
                {**raw_arguments, **runtime_params}
                if runtime_params
                else raw_arguments
            )
            already_bound = {item.id for item in inputs}
            call_selected = (
                tuple(
                    item
                    for item in _selected_task_input_ids(call_arguments, entry=definition)
                    if item not in already_bound
                )
                if _should_bind_selected_task_inputs(capability_id, definition)
                else ()
            )
            for bound in _bind_step_task_inputs(
                db,
                claim=runtime.claim,
                task_id=plan.task_id,
                plan_revision=plan.revision,
                step_id=step_id,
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
                arguments=call_arguments,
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
        plan = parse_canonical_plan(state.get("plan") or {})
        step = next((item for item in plan.steps if item.id == step_id), None)
        is_for_each_completed = (
            step is not None
            and step.execution_mode == "for_each"
            and step.for_each is not None
            and cursor.get("for_each_outcome") == "completed"
            and not step.completion_criteria
            and (
                step.for_each.on_item_error == "skip"
                or cursor.get("for_each_item_count", 0) == 0
            )
        )
        descriptor = None
        if step is not None and step.capability is not None:
            try:
                descriptor = get_tool_definition_by_id(step.capability.id).to_descriptor()
            except LookupError:
                descriptor = None
        with session_factory() as db:
            report = verify_step_v6(
                db,
                claim=runtime.claim,
                task_id=UUID(str(state["task_id"])),
                step_id=step_id,
            )
            if (
                report.status != "passed"
                and is_for_each_completed
                and (
                    descriptor is None
                    or descriptor.verification_mode == "execution_outcome"
                )
            ):
                explanation = (
                    f"Step {step_id} bounded for_each completed under "
                    "execution_outcome verification."
                )
                report = VerificationReportV2(
                    task_id=UUID(str(state["task_id"])),
                    step_id=step_id,
                    plan_revision=plan.revision,
                    status="passed",
                    outcomes=(
                        CriterionOutcomeV2(
                            criterion_id="execution_outcome",
                            status="passed",
                            explanation=explanation,
                            evidence_refs=(),
                        ),
                    ),
                    evidence_refs=(),
                    explanation=explanation,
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
        plan = parse_canonical_plan(state.get("plan") or {})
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
