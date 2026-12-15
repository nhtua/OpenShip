"""Post-failure diagnosis, same-step repair preparation, and structured stops."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from ...artifacts.maintenance import configured_store
from ...artifacts.models import Artifact
from ...capabilities.contracts import ToolFailureReportV1, canonical_digest
from ...capabilities.definitions import get_tool_definition_by_id
from ...execution.models import ToolOperation
from ...execution.python_publication import decode_python_report
from ...providers.contracts import ChatMessage, ModelRequest
from ...providers.errors import ProviderError
from ...sandboxes.reports import PythonExecutionReportV1
from ...sandboxes.source_versions import SourceVersion
from ..budget import RunBudget
from ..models import ProviderAttempt
from ..sessions.context import build_stage_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.evidence import (
    EvidenceReferenceError,
    cited_tokens,
    read_projected_bytes,
    render_stage_prompt,
    require_citations,
    resolve_inspected_projection,
)
from ..sessions.stages import StageKey, commit_stage_input
from ..sessions.state import ConversationState
from ..tasks.allowances import (
    WorkCharge,
    assess_work_admission,
    charge_dispatch_reservation,
    release_dispatch_reservations,
    settle_dispatch_reservations,
)
from ..tasks.inference import _correction_prompt, _envelope, _unwrap
from ..tasks.models import TaskPlanRecord, TaskRecord, TaskStepAttempt
from ..tasks.repair import (
    RepairAssessmentKey,
    failure_fingerprint,
    repair_assessment_is_current,
)
from ..tasks.v6_contracts import (
    TaskPlanV2,
    TaskPlanV3,
    VerificationReportV2,
    completion_stop_v6,
    parse_canonical_plan,
    read_canonical_plan,
)
from .execution import _allowance_refusal, entries_of


def validate_optional_citations(catalog, text: str) -> None:
    """Validate any catalog tokens present in a model stage output."""

    tokens = cited_tokens(text)
    if not tokens:
        return
    try:
        require_citations(catalog, tokens)
    except EvidenceReferenceError as invalid:
        raise ProviderError(
            "invalid_response",
            safe_message=str(invalid),
            cause=invalid,
        ) from invalid


def build_conversation_state(runtime, state: dict) -> ConversationState:
    """Build the canonical ConversationState projection for a stage context."""

    return ConversationState(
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


def remaining_inference_budget(db, runtime, task_id: UUID) -> str | None:
    """Return the first exhausted inference dimension without mutating state."""

    budget = RunBudget(
        runtime.session_factory,
        runtime.claim,
        runtime.model_config.limits,
        runtime.execution,
    )
    loop = budget._effective_limits()
    attempts = (
        db.query(ProviderAttempt)
        .filter(
            ProviderAttempt.run_id == runtime.claim.run_id,
            ProviderAttempt.fence == runtime.claim.fence,
        )
        .all()
    )
    attempt_limit = min(runtime.model_config.limits.max_attempts, loop.max_generation_attempts)
    if len(attempts) >= attempt_limit:
        return "max_attempts"
    if len(attempts) >= loop.max_model_turns:
        return "max_model_turns"
    output_reserved = sum(
        row.reserved_output_tokens
        if row.reserved_output_tokens is not None
        else loop.max_output_tokens_per_request
        for row in attempts
    )
    request_cap = min(
        runtime.model_config.limits.max_output_tokens,
        loop.max_output_tokens_per_request,
    )
    if output_reserved + request_cap > loop.max_total_output_tokens:
        return "max_output_tokens"
    admission = assess_work_admission(
        db,
        claim=runtime.claim,
        task_id=task_id,
        charge=WorkCharge(model_turns=1),
    )
    if not admission.allowed:
        return admission.dimension or "model_turns"
    return None


def decode_report_from_artifact(
    artifact: Artifact | None, store
) -> PythonExecutionReportV1 | None:
    """Read and decode a published diagnostic artifact outside any DB transaction."""

    if artifact is None or store is None:
        return None
    try:
        with store.open_verified(artifact) as handle:
            raw = handle.read()
        return decode_python_report(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - treat unreadable diagnostics as absent.
        return None


@dataclass(frozen=True)
class StepSnapshot:
    """Detached-safe scalar snapshot of the latest step attempt and evidence."""

    task_status: str | None
    plan: TaskPlanV2 | TaskPlanV3 | None
    plan_digest: str | None
    attempt_id: UUID | None
    attempt_ordinal: int | None
    attempt_status: str | None
    diagnostic_digest: str | None
    operation_id: UUID | None
    op_status: str | None
    op_result_json: str | None
    op_error_code: str | None
    op_output_artifact_ids: tuple[str, ...]
    diag_artifact: SimpleNamespace | None
    source_id: UUID | None
    source_sha256: str | None


def load_latest_step_context(
    db,
    *,
    task_id: UUID,
    step_id: str,
    operation_id: str | None = None,
) -> StepSnapshot:
    """Read durable task, plan, attempt, operation, diagnostic, and source fields safely."""

    task = db.get(TaskRecord, task_id)
    plan: TaskPlanV2 | TaskPlanV3 | None = None
    plan_digest: str | None = None
    if task is not None:
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one_or_none()
        )
        if plan_row is not None:
            plan = read_canonical_plan(plan_row)
            plan_digest = plan_row.digest
    attempt = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task_id, step_id=step_id)
        .order_by(TaskStepAttempt.ordinal.desc())
        .first()
        if step_id
        else None
    )
    op_uuid = None
    if operation_id:
        op_uuid = UUID(str(operation_id))
    elif attempt is not None and attempt.operation_id is not None:
        op_uuid = attempt.operation_id
    op = db.get(ToolOperation, op_uuid) if op_uuid is not None else None
    diag_row = (
        db.get(Artifact, attempt.diagnostic_artifact_id)
        if attempt is not None and attempt.diagnostic_artifact_id is not None
        else None
    )
    diag_artifact = (
        SimpleNamespace(
            id=diag_row.id,
            relative_storage_key=diag_row.relative_storage_key,
            sha256=diag_row.sha256,
            size_bytes=diag_row.size_bytes,
            media_type=diag_row.media_type,
        )
        if diag_row is not None
        else None
    )
    latest_source = (
        db.query(SourceVersion)
        .filter_by(task_id=task_id, step_id=step_id)
        .order_by(SourceVersion.version.desc())
        .first()
        if step_id
        else None
    )
    output_ids = (
        tuple(str(x) for x in json.loads(op.output_artifact_ids or "[]"))
        if op is not None
        else ()
    )
    return StepSnapshot(
        task_status=task.status if task is not None else None,
        plan=plan,
        plan_digest=plan_digest,
        attempt_id=attempt.id if attempt is not None else None,
        attempt_ordinal=attempt.ordinal if attempt is not None else None,
        attempt_status=attempt.status if attempt is not None else None,
        diagnostic_digest=attempt.diagnostic_digest if attempt is not None else None,
        operation_id=op.id if op is not None else None,
        op_status=op.status if op is not None else None,
        op_result_json=op.result_json if op is not None else None,
        op_error_code=op.error_code if op is not None else None,
        op_output_artifact_ids=output_ids,
        diag_artifact=diag_artifact,
        source_id=latest_source.id if latest_source is not None else None,
        source_sha256=latest_source.source_sha256 if latest_source is not None else None,
    )


def _project_non_python_failure(
    snap: StepSnapshot, *, step_id: str
) -> ToolFailureReportV1 | None:
    """Project a ToolFailureReportV1 from settled operation fields for non-Python steps."""
    if snap.plan is None:
        return None
    step = next((item for item in snap.plan.steps if item.id == step_id), None)
    capability_id = (
        step.capability.id
        if step is not None and step.capability is not None
        else None
    )
    if capability_id is None or capability_id == "python_execute":
        return None
    if snap.op_error_code is None and not snap.op_result_json:
        return None
    try:
        entry = get_tool_definition_by_id(capability_id)
    except LookupError:
        return None

    detail: dict[str, Any] = {}
    if snap.op_result_json:
        try:
            parsed = json.loads(snap.op_result_json)
            if isinstance(parsed, dict):
                detail.update(parsed)
            else:
                detail["result"] = str(parsed)
        except (ValueError, TypeError):
            detail["raw_result"] = snap.op_result_json[:500]
    if snap.op_error_code:
        detail["error_code"] = snap.op_error_code
    return entry.project_failure(detail, capability_id=capability_id)


def _format_retained_diagnostic_stop(
    *,
    plan: TaskPlanV2 | TaskPlanV3 | None,
    step_id: str,
    verified: tuple[str, ...],
    snap: StepSnapshot | None,
    report: PythonExecutionReportV1 | None,
    verification_report: VerificationReportV2 | None,
    reason_code: str,
    dimension: str | None = None,
    awaiting: dict | None = None,
) -> str:
    parts: list[str] = []
    if reason_code == "uncertain":
        parts.append(
            f"Stopped on step {step_id or 'unknown'} because dispatch completion is "
            "uncertain and cannot enter automatic repair."
        )
    elif reason_code == "repeated_failure_pair":
        parts.append(
            f"Stopped after repeated matching failure on step {step_id} "
            "(repeated_failure_pair) without additional retries."
        )
    elif reason_code == "repair_exhausted":
        parts.append(
            f"Stopped after repair attempts were exhausted on step {step_id} "
            "(repair_exhausted)."
        )
    elif reason_code in ("budget_exceeded", "allowance_exhausted"):
        dim_label = dimension or "budget"
        parts.append(
            f"Stopped on step {step_id or 'unknown'} because remaining budget or "
            f"allowance is exhausted (limiting dimension: {dim_label})."
        )
    elif reason_code in ("needs_input", "wait"):
        parts.append(
            f"Cannot complete step {step_id or 'unknown'} automatically without further input."
        )

    if plan is not None and step_id:
        stop_v6 = completion_stop_v6(
            plan=plan,
            step_id=step_id,
            report=verification_report,
            verified_step_ids=verified,
        )
        if stop_v6 is not None:
            parts.append(stop_v6.message)

    if report is not None:
        detail = report.outcome
        if report.diagnostics.exception_type:
            exc_msg = report.diagnostics.exception_message or ""
            detail = (
                f"{report.diagnostics.exception_type}: {exc_msg}".strip(": ")
                or detail
            )
        elif report.diagnostics.stderr:
            detail = report.diagnostics.stderr[:240].strip()
        elif report.findings:
            detail = ", ".join(report.findings)[:240]
        parts.append(
            f"Retained report for step {step_id} (attempt {report.attempt}, "
            f"outcome={report.outcome}, exit_code={report.exit_code}): {detail}."
        )
    elif snap is not None and snap.op_error_code:
        parts.append(f"Operation {snap.operation_id} ended with {snap.op_error_code}.")
    elif snap is not None and snap.attempt_ordinal is not None:
        parts.append(
            f"Attempt {snap.attempt_ordinal} for step {step_id} settled as {snap.attempt_status}."
        )

    if not parts:
        return f"Task stopped cleanly at step {step_id or 'unknown'} ({reason_code})."
    return " ".join(parts)


def build_nodes(*, runtime_factory, corrections: int = 1) -> dict:
    """Build v6-native repair nodes backed by persisted diagnostic artifacts."""

    def diagnose_failure(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        task_id = UUID(str(state["task_id"]))
        step_id = str(cursor.get("step_id") or "")
        attempt_num = int(cursor.get("attempt") or 1)
        operation_id = cursor.get("operation_id")
        model_ref = runtime.model_config.primary
        model_binding = f"{model_ref.id}:{model_ref.profile_revision}"

        conv_state = build_conversation_state(runtime, state)
        with runtime.session_factory() as db:
            budget_dim = remaining_inference_budget(db, runtime, task_id)
            if budget_dim is not None:
                return {
                    "task_cursor": {
                        **cursor,
                        "stopped": "budget_exceeded",
                        "limiting_dimension": budget_dim,
                    },
                    "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
                }
            snap = load_latest_step_context(
                db,
                task_id=task_id,
                step_id=step_id,
                operation_id=str(operation_id) if operation_id else None,
            )
            if snap.plan is None or snap.attempt_id is None or snap.attempt_status not in ("failed", "interrupted"):
                return {
                    "task_cursor": {**cursor, "stopped": "stale_assessment"},
                    "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
                }
            stage_context = build_stage_context(
                db,
                state=conv_state,
                runtime=runtime,
                purpose="assess",
            )
            projection = resolve_inspected_projection(db, stage_context.catalog)

        plan = snap.plan
        attempt_ordinal = int(snap.attempt_ordinal or attempt_num)

        # Session closed before reading artifact store bytes.
        report: PythonExecutionReportV1 | None = None
        if snap.diag_artifact is not None:
            store = getattr(runtime, "artifact_store", None) or configured_store()
            report = decode_report_from_artifact(snap.diag_artifact, store)
        tool_report: ToolFailureReportV1 | None = None
        if report is None or snap.diagnostic_digest is None:
            tool_report = _project_non_python_failure(snap, step_id=step_id)
            if tool_report is None:
                return {
                    "task_cursor": {**cursor, "stopped": "missing_diagnostic_report"},
                    "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
                }

        inspected = read_projected_bytes(projection)
        stamped = stage_context.catalog.stamp_inspection(frozenset(inspected))

        def _sha256(label: str) -> str:
            return hashlib.sha256(label.encode("utf-8")).hexdigest()

        if report is not None and snap.diagnostic_digest is not None:
            fp = failure_fingerprint(report, ())
            effective_report_digest = snap.diagnostic_digest
        else:
            assert tool_report is not None
            effective_report_digest = canonical_digest(
                tool_report.model_dump(mode="json")
            )
            fp = canonical_digest(
                {
                    "task_id": str(task_id),
                    "step_id": step_id,
                    "report": tool_report.model_dump(mode="json"),
                }
            )
        check_digest = hashlib.sha256(
            json.dumps(
                [c.model_dump(mode="json") for s in plan.steps if s.id == step_id for c in s.completion_criteria],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        source_digest = (
            snap.source_sha256
            if snap.source_sha256 is not None
            else _sha256(f"source:{step_id}:{attempt_ordinal}")
        )
        effective_plan_digest = snap.plan_digest or _sha256(f"plan:{plan.revision}")
        assessment_key = RepairAssessmentKey(
            schema_version=1,
            stage="assess",
            task_digest=_sha256(f"task:{task_id}"),
            plan_digest=effective_plan_digest,
            attempt_digest=_sha256(f"attempt:{snap.attempt_id}"),
            source_digest=source_digest,
            input_digest=stage_context.input_digest,
            report_digest=effective_report_digest,
            check_digest=check_digest,
            evidence_digest=stage_context.evidence_digest,
        )
        if not repair_assessment_is_current(
            assessment_key,
            latest_report_digest=effective_report_digest,
            latest_check_digest=check_digest,
            latest_plan_digest=effective_plan_digest,
            latest_source_digest=source_digest,
            latest_evidence_digest=stage_context.evidence_digest,
        ):
            return {
                "task_cursor": {**cursor, "stopped": "stale_assessment"},
                "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
            }

        input_key = StageKey(
            session_id=runtime.execution.session_id,
            epoch=runtime.execution.session_epoch,
            run_id=runtime.run_id,
            purpose="stage-input",
            plan_revision=plan.revision,
            step_id=f"diagnose:{step_id}",
            attempt=attempt_ordinal,
            input_digest=stage_context.input_digest,
            evidence_digest=stage_context.evidence_digest,
            model_binding=model_binding,
        )
        stage_key = StageKey(
            session_id=runtime.execution.session_id,
            epoch=runtime.execution.session_epoch,
            run_id=runtime.run_id,
            purpose="assess",
            plan_revision=plan.revision,
            step_id=f"diagnose:{step_id}",
            attempt=attempt_ordinal,
            input_digest=stage_context.input_digest,
            evidence_digest=stage_context.evidence_digest,
            model_binding=model_binding,
        )
        with runtime.session_factory() as db:
            commit_stage_input(db, key=input_key, context=stage_context)
            db.commit()

        if report is not None:
            citations = render_stage_prompt(
                stamped,
                purpose="diagnose the settled step failure over the published diagnostic report",
                excerpts=inspected,
            ).prompt
            findings_line = (
                f"Findings: {', '.join(report.findings)}\n"
                if report.findings
                else ""
            )
            stdout_line = (
                f"Stdout: {report.diagnostics.stdout[:1000]}\n"
                if report.diagnostics.stdout
                else ""
            )
            failure_summary = (
                f"Stage: diagnose settled failure on step {step_id} (attempt {attempt_ordinal}).\n"
                f"Outcome: {report.outcome}; exit_code={report.exit_code}; "
                f"fingerprint={fp}.\n"
                f"{findings_line}"
                f"Exception: {report.diagnostics.exception_type}: "
                f"{report.diagnostics.exception_message}\n"
                f"{stdout_line}"
                f"Stderr: {report.diagnostics.stderr[:2000]}\n"
                f"{citations}\n"
                "Respond with JSON containing keys `diagnosis`, `corrected_approach`, and "
                "optional `evidence_tokens` citing admitted evidence tokens."
            )
        else:
            assert tool_report is not None
            citations = render_stage_prompt(
                stamped,
                purpose="diagnose the settled step failure over the projected tool failure report",
                excerpts=inspected,
            ).prompt
            detail_json = (
                json.dumps(tool_report.detail, sort_keys=True)
                if tool_report.detail
                else "{}"
            )
            failure_summary = (
                f"Stage: diagnose settled failure on step {step_id} (attempt {attempt_ordinal}).\n"
                f"Capability: {tool_report.capability_id}; error_code={tool_report.error_code}; "
                f"retryable={tool_report.retryable}; fingerprint={fp}.\n"
                f"Summary: {tool_report.summary}\n"
                f"Detail: {detail_json[:2000]}\n"
                f"{citations}\n"
                "Respond with JSON containing keys `diagnosis`, `corrected_approach`, and "
                "optional `evidence_tokens` citing admitted evidence tokens."
            )
        messages: list[ChatMessage] = [
            ChatMessage(
                role="system",
                content=(
                    "Diagnose the root cause of the settled tool failure using only "
                    "the admitted diagnostic report and evidence."
                ),
            ),
            ChatMessage(role="user", content=failure_summary),
        ]

        diagnose_scope = f"diagnose:{step_id}"

        def admit(_request) -> None:
            with runtime.session_factory() as db:
                try:
                    charge_dispatch_reservation(
                        db,
                        claim=runtime.claim,
                        task_id=task_id,
                        step_id=diagnose_scope,
                        attempt_ordinal=attempt_ordinal,
                        phase="model_turn",
                        charge=WorkCharge(model_turns=1),
                    )
                    db.commit()
                except ValueError as blocked:
                    db.rollback()
                    raise _allowance_refusal(blocked) from blocked

        def parse(generated) -> dict:
            data = _unwrap(_envelope(generated.text).get("diagnosis"), "diagnosis")
            if data is None:
                data = _envelope(generated.text)
            diagnosis_text = str(data.get("diagnosis") or "").strip()
            corrected = str(data.get("corrected_approach") or "").strip()
            if not diagnosis_text:
                raise ProviderError(
                    "invalid_response",
                    safe_message="diagnosis JSON must include a non-empty `diagnosis` field",
                )
            validate_optional_citations(stamped, generated.text)
            return {
                "diagnosis": diagnosis_text,
                "corrected_approach": corrected,
                "fingerprint": fp,
            }

        def build_request() -> ModelRequest:
            return ModelRequest(
                messages=tuple(messages),
                tools=(),
                tool_choice="none",
                max_output_tokens=runtime.model_config.limits.max_output_tokens,
            )

        remaining = corrections
        while True:
            try:
                parsed = runtime.run_stage(
                    "diagnose_failure",
                    build_request,
                    key=stage_key,
                    parse=parse,
                    before=admit,
                )
                with runtime.session_factory() as db:
                    settle_dispatch_reservations(
                        db,
                        claim=runtime.claim,
                        task_id=task_id,
                        step_id=diagnose_scope,
                        attempt_ordinal=attempt_ordinal,
                    )
                    db.commit()
                break
            except ProviderError as err:
                with runtime.session_factory() as db:
                    release_dispatch_reservations(
                        db,
                        claim=runtime.claim,
                        task_id=task_id,
                        step_id=diagnose_scope,
                        attempt_ordinal=attempt_ordinal,
                    )
                    db.commit()
                if err.code in ("lease_lost", "cancelled"):
                    raise
                if err.code == "budget_exceeded":
                    return {
                        "task_cursor": {
                            **cursor,
                            "stopped": "budget_exceeded",
                            "limiting_dimension": "budget",
                        },
                        "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
                    }
                if err.code in ("invalid_response", "evidence_reference_invalid") and remaining > 0:
                    remaining -= 1
                    messages.append(ChatMessage(role="user", content=_correction_prompt(err)))
                    continue
                return {
                    "task_cursor": {**cursor, "stopped": err.code},
                    "cursor": {"stage": "repair_stop", "run_id": str(runtime.run_id)},
                }

        diagnosis_summary = parsed["diagnosis"]
        if parsed["corrected_approach"]:
            diagnosis_summary = f"{diagnosis_summary} Fix: {parsed['corrected_approach']}"
        return {
            "task_cursor": {
                **cursor,
                "repair_step_id": step_id,
                "repair_diagnosis": diagnosis_summary,
                "failure_fingerprint": fp,
                "source_parent_id": str(snap.source_id) if snap.source_id is not None else None,
            },
            "cursor": {"stage": "prepare_repair", "run_id": str(runtime.run_id)},
        }

    def prepare_repair(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        step_id = str(cursor.get("repair_step_id") or cursor.get("step_id") or "")
        cleaned = {
            k: v
            for k, v in cursor.items()
            if k not in ("stopped", "verification_passed", "verification_report", "limiting_dimension")
        }
        cleaned["repair_step_id"] = step_id
        return {
            "task_cursor": cleaned,
            "cursor": {"stage": "task_step", "run_id": str(runtime.run_id)},
        }

    def repair_stop(state: dict) -> dict:
        runtime = runtime_factory()
        cursor = dict(state.get("task_cursor") or {})
        step_id = str(cursor.get("step_id") or "")
        verified = tuple(str(item) for item in (cursor.get("verified") or ()))
        stopped_code = str(cursor.get("stopped") or "repair_stopped")
        dimension = cursor.get("limiting_dimension")
        operation_id = cursor.get("operation_id")
        raw_ver_report = cursor.get("verification_report")
        verification_report = (
            VerificationReportV2.model_validate_json(json.dumps(raw_ver_report))
            if isinstance(raw_ver_report, dict)
            else None
        )
        task_id_raw = state.get("task_id")
        plan: TaskPlanV2 | TaskPlanV3 | None = None
        if state.get("plan"):
            plan = parse_canonical_plan(state["plan"])
        snap: StepSnapshot | None = None
        if task_id_raw is not None:
            task_id = UUID(str(task_id_raw))
            with runtime.session_factory() as db:
                snap = load_latest_step_context(
                    db,
                    task_id=task_id,
                    step_id=step_id,
                    operation_id=str(operation_id) if operation_id else None,
                )
                if plan is None:
                    plan = snap.plan
                task_row = db.get(TaskRecord, task_id)
                if task_row is not None and task_row.status in ("planned", "running", "unknown"):
                    task_row.status = "blocked"
                    task_row.updated_at = datetime.now(UTC)
                    db.commit()
        report: PythonExecutionReportV1 | None = None
        if snap is not None and snap.diag_artifact is not None:
            store = getattr(runtime, "artifact_store", None) or configured_store()
            report = decode_report_from_artifact(snap.diag_artifact, store)
        summary = _format_retained_diagnostic_stop(
            plan=plan,
            step_id=step_id,
            verified=verified,
            snap=snap,
            report=report,
            verification_report=verification_report,
            reason_code=stopped_code,
            dimension=str(dimension) if dimension else None,
            awaiting=cursor.get("awaiting") if isinstance(cursor.get("awaiting"), dict) else None,
        )
        refusal_code = (
            stopped_code
            if stopped_code in ("budget_exceeded", "allowance_exhausted")
            else None
        )
        finish_reason = (
            "blocked"
            if stopped_code in ("uncertain", "repeated_failure_pair", "repair_exhausted", "unverified_stop")
            else "stopped"
        )
        return {
            "task_cursor": {**cursor, "stopped": stopped_code},
            "cursor": None,
            "refusal_code": refusal_code,
            "assistant_response": summary,
            "finish_reason": finish_reason,
            "usage": None,
        }

    return {
        "diagnose_failure": diagnose_failure,
        "prepare_repair": prepare_repair,
        "repair_stop": repair_stop,
    }
