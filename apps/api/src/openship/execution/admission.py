"""Caller-owned transactions for fenced tool admission and shared slots."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, or_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..artifacts.contracts import ArtifactRef
from ..artifacts.models import Artifact
from ..capabilities.catalog import resolve_capability
from ..capabilities.contracts import (
    AuthorizationContext,
    CapabilityRef,
    canonical_digest,
    decode_execution_config,
)
from ..capabilities.definitions import (
    get_tool_definition,
    get_tool_definition_by_id,
)
from ..capabilities.policy import ToolPolicyError, require_current_tool_policy
from ..chat.models import Conversation
from ..config import settings
from ..runs.models import Run, RunJob
from ..runs.queue import Claim
from ..runs.sessions.eligibility import RUNTIME_GENERATION
from ..runs.tasks.models import TaskPlanRecord
from ..runs.tasks.v6_state import task_for_run
from .errors import CapabilityError
from .models import ExecutionSlot, ToolOperation


def _refused(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"error": {"code": code, "message": message}},
    )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def require_live_claim(db: Session, claim: Claim, *, lock: bool = True) -> Run:
    """Return the running record only while its worker, fence and lease match."""
    run_query = db.query(Run).filter(Run.id == claim.run_id)
    job_query = db.query(RunJob).filter(RunJob.run_id == claim.run_id)
    if lock:
        run_query = run_query.with_for_update().populate_existing()
    run = run_query.first()
    if lock:
        job_query = job_query.with_for_update().populate_existing()
    job = job_query.order_by(RunJob.id).first()
    now = datetime.now(UTC)
    if (
        job is None
        or run is None
        or run.status != "running"
        or run.fence != claim.fence
        or job.fence != claim.fence
        or job.owner_id != claim.worker_id
        or job.lease_until is None
        or _utc(job.lease_until) <= now
    ):
        raise _refused(409, "lease_lost", "This worker no longer owns the active run")
    if run.conversation_id is not None:
        conversation = db.get(Conversation, run.conversation_id)
        if conversation is not None and conversation.agent_runtime != RUNTIME_GENERATION:
            # A request or job bound to an older conversation is refused here
            # rather than becoming a back door into modifying it.
            raise _refused(
                409,
                "conversation_runtime_unavailable",
                "That conversation belongs to an earlier runtime",
            )
    return run


def require_live_claim_at_db_clock(db: Session, claim: Claim) -> None:
    """Recheck claim authority with database wall time after caller lock waits.

    Call only after locking run, job, and any resource rows in that order. The
    run/job locks prevent a concurrent cancel or takeover until this caller's
    transaction ends; this final predicate closes the lease-expiry gap after a
    later resource lock blocked.
    """
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        lease_live = RunJob.lease_until > func.clock_timestamp()
    elif dialect == "sqlite":
        lease_live = func.julianday(RunJob.lease_until) > func.julianday("now")
    else:
        raise RuntimeError(f"database-clock claim checks are unsupported on {dialect}")
    live = (
        db.query(Run.id)
        .join(RunJob, RunJob.run_id == Run.id)
        .filter(
            Run.id == claim.run_id,
            Run.status == "running",
            Run.fence == claim.fence,
            RunJob.fence == claim.fence,
            RunJob.owner_id == claim.worker_id,
            lease_live,
        )
        .first()
    )
    if live is None:
        raise _refused(409, "lease_lost", "This worker no longer owns the active run")


def _input_refs(inputs: tuple[ArtifactRef, ...], *, pins=()) -> tuple[dict, ...]:
    try:
        by_artifact = {pin.artifact.id: pin for pin in pins}
        if len(by_artifact) != len(tuple(pins)):
            raise ValueError("duplicate task input pin")
        return tuple(
            (
                {
                    "artifact": item.model_dump(mode="json"),
                    "pin": by_artifact[item.id].model_dump(mode="json"),
                }
                if item.id in by_artifact
                else item.model_dump(mode="json")
            )
            for item in inputs
        )
    except AttributeError as exc:
        raise _refused(422, "invalid_tool_inputs", "Tool inputs are invalid") from exc


def resolve_chat_inputs(
    db: Session, *, claim: Claim, requested_ids: tuple[uuid.UUID, ...],
    selected: tuple[ArtifactRef, ...], step_id: str | None = None,
    task_id: uuid.UUID | None = None,
) -> tuple[ArtifactRef, ...]:
    """Authorize submission-pinned inputs or committed outputs of this exact run."""
    run = require_live_claim(db, claim, lock=True)
    selected_by_id = {item.id: item for item in selected}
    result = []
    for artifact_id in requested_ids:
        pinned = selected_by_id.get(artifact_id)
        if pinned is None and run.graph_version == 6:
            if not settings.planning_v2_enabled:
                raise _refused(
                    409,
                    "planning_v2_disabled",
                    "Planning v2 task inputs are disabled",
                )
            if step_id is None:
                raise _refused(409, "task_input_authority_unavailable",
                               "Task input admission requires a current task step")
            if task_id is None:
                raise _refused(409, "task_input_authority_unavailable",
                               "Task input admission requires a current task")
        query = db.query(Artifact).filter(
            Artifact.id == artifact_id,
            Artifact.project_id == run.project_id,
            Artifact.conversation_id == run.conversation_id,
        )
        if run.graph_version != 6:
            query = query.filter(Artifact.status == "ready").with_for_update()
        row = query.first()
        if row is None:
            raise _refused(409, "tool_input_unavailable", "A selected tool input is no longer available")
        actual = ArtifactRef(id=row.id, sha256=row.sha256, size_bytes=row.size_bytes,
                             media_type=row.media_type)
        if pinned is not None:
            authorized = pinned == actual and row.status == "ready"
            if authorized and run.graph_version == 6:
                authorized = (
                    row.mutability == "immutable"
                    and row.sha256 != "0" * 64
                    and len(row.sha256) == 64
                )
        elif run.graph_version == 6:
            authorized = (
                row.status == "ready"
                and row.mutability == "immutable"
                and row.sha256 != "0" * 64
                and len(row.sha256) == 64
            )
            if authorized and row.originating_run_id is not None:
                originating_run = db.get(Run, row.originating_run_id)
                authorized = (
                    originating_run is not None
                    and originating_run.project_id == run.project_id
                    and originating_run.conversation_id == run.conversation_id
                )
        else:
            producer = db.query(ToolOperation).filter(
                ToolOperation.id == row.originating_operation_id,
                ToolOperation.run_id == run.id, ToolOperation.status == "succeeded",
                ToolOperation.project_id == run.project_id,
                ToolOperation.conversation_id == run.conversation_id,
            ).first()
            try:
                output_ids = json.loads(producer.output_artifact_ids) if producer else []
                result_data = json.loads(producer.result_json) if producer else {}
                candidates = []
                if isinstance(result_data, dict):
                    candidates.append(result_data.get("artifact"))
                    outputs = result_data.get("outputs")
                    if isinstance(outputs, dict):
                        candidates.extend(outputs.values())
                authorized = (
                    row.originating_run_id == run.id and isinstance(output_ids, list)
                    and str(artifact_id) in output_ids
                    and hashlib.sha256(producer.result_json.encode("utf-8")).hexdigest()
                    == producer.result_digest
                    and actual.model_dump(mode="json") in candidates
                )
            except (TypeError, ValueError):
                authorized = False
        if not authorized:
            raise _refused(409, "tool_input_unavailable", "A selected tool input is no longer available")
        result.append(actual)
    return tuple(result)


def resolve_operation_input_pins(
    db: Session, *, claim: Claim, task_id: uuid.UUID, step_id: str,
    artifacts: tuple[ArtifactRef, ...],
):
    """Resolve each admitted artifact to its unique durable task binding."""
    from ..capabilities.contracts import OperationInputPin
    from ..runs.sessions.models import ConversationSession
    from ..runs.tasks.inputs import require_current_plan_step
    from ..runs.tasks.models import TaskInputBinding, TaskPlanRecord, TaskRecord

    run = require_live_claim(db, claim, lock=False)
    task = db.query(TaskRecord).filter_by(id=task_id).populate_existing().one_or_none()
    if task is None or task.graph_version != 6 or task.project_id != run.project_id:
        raise _refused(409, "task_input_scope_mismatch", "Task input is outside current scope")
    session_id = run.session_id
    if session_id is None:
        raise _refused(409, "task_input_authority_changed", "Task session authority is unavailable") from None
    plan = db.query(TaskPlanRecord).filter_by(
        task_id=task.id, revision=task.current_revision
    ).populate_existing().one_or_none()
    session = db.query(ConversationSession).filter_by(id=session_id).populate_existing().one_or_none()
    try:
        require_current_plan_step(
            db, task=task, plan_revision=task.current_revision, step_id=step_id
        )
    except HTTPException:
        raise _refused(409, "task_input_plan_changed",
                       "The consuming step is not in the current validated plan") from None
    if (plan is None or plan.status != "validated" or plan.digest != task.digest
            or task.current_revision < 1 or session is None
            or session.status != "active" or session.owner_run_id != run.id
            or session.owner_fence != claim.fence
            or task.conversation_id != run.conversation_id):
        raise _refused(409, "task_input_authority_changed", "Current task plan or session changed")
    pins = []
    for artifact in artifacts:
        rows = (db.query(TaskInputBinding).filter_by(
            task_id=task.id, plan_revision=task.current_revision, step_id=step_id,
            artifact_id=artifact.id, purpose="data",
        ).populate_existing().all())
        if not rows:
            raise _refused(409, "task_input_binding_missing", "No binding authorizes this task input")
        if len(rows) != 1:
            raise _refused(409, "task_input_binding_ambiguous", "More than one binding authorizes this task input")
        binding = rows[0]
        if binding.artifact is None:
            raise _refused(409, "task_input_binding_incomplete", "The task input binding is incomplete")
        if (binding.plan_id != plan.id or binding.plan_digest != plan.digest
                or binding.session_id != session.id or binding.session_epoch != session.epoch
                or binding.artifact != artifact):
            raise _refused(409, "task_input_authority_changed", "Task input binding authority changed")
        pins.append(OperationInputPin(
            binding_id=binding.id, task_id=task.id, plan_id=plan.id,
            plan_digest=plan.digest, plan_revision=plan.revision, step_id=step_id,
            session_id=session.id, session_epoch=session.epoch, artifact=artifact,
        ))
    return tuple(pins)


def _require_declared_step_inputs(
    db: Session, *, task_id: uuid.UUID, plan_revision: int, step_id: str,
    pins: tuple,
) -> None:
    """Close the door between the plan step's declared inputs and the call's pins.

    Authority comes from the durable rows, never from the request: every pin
    must be one of the step's committed :class:`TaskInputBinding` rows, so an
    artifact the call bound but the step never declared still carries that
    row - it was written under the live claim for this very step. Every artifact the
    canonical plan step declares as an input must carry a pin, so a call
    cannot run on a subset of what its step was planned over; and when the
    step declares artifact inputs at all, the pin set must equal them
    exactly, so a call cannot smuggle an extra input through a step that
    named its inputs. A step whose backend-derived ``input_names`` are empty
    declares nothing, and there call-side selection stays the authority:
    that gap is deliberate, not a door left half-tightened. A ``step_output``
    binding demands no pin here: it resolves only through a verified
    producer step, which binds it at execution, not through an admitted
    artifact. The extra-pin refusal reuses 409
    ``task_input_authority_changed`` because an input the step never named
    is an authority mismatch on the admitted call, not a malformed binding
    identity (``task_input_binding_invalid`` stays reserved for an invalid
    row identity).
    """
    from ..runs.tasks.models import TaskInputBinding

    plan = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task_id, revision=plan_revision)
        .populate_existing()
        .one_or_none()
    )
    if plan is None:
        raise _refused(
            409,
            "task_input_plan_changed",
            "The admitted call's plan revision is no longer durable",
        )
    try:
        document = json.loads(plan.plan_json)
        steps = document["steps"]
    except (TypeError, ValueError, LookupError):
        raise _refused(
            409, "task_input_plan_changed", "The plan step cannot be read durably"
        ) from None
    step = next(
        (item for item in steps if isinstance(item, dict) and item.get("id") == step_id),
        None,
    )
    if step is None:
        raise _refused(
            409,
            "task_input_plan_changed",
            "The admitted call's step is not in the current validated plan",
        )

    rows = (
        db.query(TaskInputBinding)
        .filter_by(
            task_id=task_id, plan_revision=plan_revision, step_id=step_id,
            purpose="data",
        )
        .populate_existing()
        .all()
    )
    row_by_id = {row.id: row for row in rows}
    declared = [
        item
        for item in step.get("input_bindings") or ()
        if isinstance(item, dict)
        and item.get("kind") == "artifact"
        and item.get("ref") is not None
    ]
    declared_refs = {str(item["ref"]) for item in declared}
    for pin in pins:
        row = row_by_id.get(pin.binding_id)
        if (
            row is None
            or str(row.artifact_id) != str(pin.artifact.id)
            or row.artifact_sha256 != pin.artifact.sha256
        ):
            raise _refused(
                409,
                "task_input_authority_changed",
                "No durable task binding authorizes this admitted input",
            )
        if declared and str(pin.artifact.id) not in declared_refs:
            raise _refused(
                409,
                "task_input_authority_changed",
                "The admitted input is not an artifact the step declared",
            )
    pinned_ids = {str(pin.artifact.id) for pin in pins}
    for binding in declared:
        artifact_id = str(binding["ref"])
        if artifact_id not in pinned_ids:
            raise _refused(
                409,
                "task_input_binding_missing",
                "A declared task step input carries no admitted pin",
            )
        expected = binding.get("expected_sha256")
        if expected and not any(
            str(pin.artifact.id) == artifact_id and pin.artifact.sha256 == expected
            for pin in pins
        ):
            raise _refused(
                409,
                "task_input_authority_changed",
                "A declared task step input is pinned to different bytes",
            )


def _planned_profile_id(db: Session, task_step_context: dict | None) -> str | None:
    """The sandbox profile the current canonical plan names for this step."""
    if task_step_context is None:
        return None
    try:
        task_id = uuid.UUID(str(task_step_context["task_id"]))
        revision = int(task_step_context["plan_revision"])
        step_id = str(task_step_context["step_id"])
    except (KeyError, TypeError, ValueError):
        return None
    plan = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task_id, revision=revision)
        .one_or_none()
    )
    if plan is None:
        return None
    try:
        steps = json.loads(plan.plan_json)["steps"]
    except (TypeError, ValueError, LookupError):
        return None
    step = next((item for item in steps if item.get("id") == step_id), None)
    if step is None:
        return None
    profile_id = step.get("profile_id")
    return profile_id if isinstance(profile_id, str) else None


def _require_task_profile_selection(
    db: Session, execution, capability_id: str, arguments: dict, task_step_context: dict | None
) -> None:
    """Fail closed before admitting a task Python profile selection.

    Task-v5 requires a profile on every Python call. v6 may plan one: when the
    plan step names a ``profile_id``, the admitted call must match it (stamping
    it when omitted and refusing any override); when the plan step names none,
    a run whose pinned snapshot carries profiles accepts any eligible profile
    (defaulting to ``standard``) and a run that pinned no snapshot keeps the
    ``python_execute`` fallback. The pinned snapshot is authoritative: an
    installation-wide mount never decides what an unpinned run may admit.
    """
    if capability_id != "python_execute":
        return
    version = getattr(execution, "schema_version", None)
    if version not in (5, 6):
        return
    from ..sandboxes.profiles import (
        TaskProfileError,
        resolve_task_requirements,
        runtime_catalog,
    )

    profile_id = arguments.get("profile_id")
    pinned_catalog = getattr(execution, "profile_catalog", None)
    catalog = runtime_catalog()
    if version == 6:
        planned = _planned_profile_id(db, task_step_context)
        if planned is not None:
            if profile_id is None:
                arguments["profile_id"] = planned
                profile_id = planned
            elif profile_id != planned:
                raise _refused(
                    422,
                    "invalid_tool_arguments",
                    "The selected sandbox profile does not match the planned step profile",
                )
        elif not (pinned_catalog and pinned_catalog.profiles):
            if profile_id in (None, "standard", settings.sandbox_profile_id):
                arguments["profile_id"] = None
                return
        elif profile_id is None:
            profile_id = arguments["profile_id"] = "standard"
    elif profile_id is None:
        raise _refused(
            422,
            "invalid_tool_arguments",
            "A sandbox profile is required for this task",
        )

    try:
        resolve_task_requirements(execution, profile_id, catalog)
    except TaskProfileError as refused:
        if refused.code in ("changed", "disabled"):
            raise _refused(409, refused.code, "The selected sandbox profile is unavailable") from None
        raise _refused(
            422, "invalid_tool_arguments", "The selected sandbox profile is not available"
        ) from None


def admit_operation(
    db: Session,
    claim: Claim,
    context: AuthorizationContext,
    logical_call_id: str,
    ref: CapabilityRef,
    arguments: dict,
    inputs: tuple[ArtifactRef, ...],
    task_step_context: dict | None = None,
) -> ToolOperation:
    """Admit or replay one logical operation without committing the caller's transaction."""
    if not logical_call_id or len(logical_call_id) > 128:
        raise _refused(422, "invalid_logical_call_id", "Logical tool call ID is invalid")
    run_identity = db.query(Run.conversation_id).filter(Run.id == claim.run_id).first()
    if run_identity is None:
        raise _refused(409, "lease_lost", "This worker no longer owns the active run")
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == run_identity.conversation_id)
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise _refused(409, "lease_lost", "This worker no longer owns the active run")
    run = require_live_claim(db, claim, lock=True)
    is_manual_tool = run.kind == "tool" and run.graph_version in (1, 2, 3)
    is_chat_tool = run.kind == "chat" and run.graph_version in (2, 3, 4, 5, 6)
    if not (is_manual_tool or is_chat_tool):
        raise _refused(
            409,
            "unsupported_execution",
            "This run does not support maintained tool execution",
        )
    try:
        pinned = decode_execution_config(run.execution_configuration or "{}")
    except (TypeError, ValueError):
        raise _refused(409, "changed", "The pinned tool execution settings are unavailable") from None
    if (
        pinned.graph_kind != run.kind
        or pinned.graph_version != run.graph_version
        or ref not in pinned.allowed_capabilities
    ):
        raise _refused(403, "unsupported_capability", "This tool is not authorized for this run")
    if (
        conversation is None
        or context.principal_id != conversation.user_id
        or context.project_id != run.project_id
        or conversation.project_id != run.project_id
        or context.conversation_id != run.conversation_id
        or context.action != "execute_tool"
        or context.target_id != str(run.id)
    ):
        raise _refused(404, "operation_not_found", "The requested operation is not available")

    # Chat tool calls take authority from the artifacts they reference, not
    # from the whole pinned selection, so a resumed run's re-pinned committed
    # outputs cannot change the digest of a recorded step.
    effective_inputs = list(inputs) if not is_chat_tool else []
    candidate_arguments = None
    try:
        candidate_definition = get_tool_definition_by_id(ref.id)
        candidate_arguments = candidate_definition.validate_arguments(arguments)
        referenced_artifacts = candidate_definition.input_artifact_ids(candidate_arguments)
    except (LookupError, TypeError, ValueError):
        referenced_artifacts = ()
    if is_chat_tool and ref.id == "python_execute":
        if run.graph_version == 6 and not settings.planning_v2_enabled:
            raise _refused(409, "planning_v2_disabled",
                           "Planning v2 task execution is disabled")
        # Only the pinned submission refs and committed earlier same-run
        # outputs carry authority; never trust caller-supplied ``inputs``.
        source_id = getattr(candidate_arguments, "source_id", None)
        data_input_ids = tuple(
            getattr(candidate_arguments, "input_ids", {}).values()
        )
        if source_id is not None and source_id not in {item.id for item in pinned.selected_artifacts}:
            # Unreviewed tool output is data, not executable authority. The
            # user must explicitly select a source in a new run.
            raise _refused(409, "tool_input_unavailable", "Select the source file explicitly before execution")
        task = task_for_run(db, run.id) if run.graph_version == 6 else None
        current_step_id = None
        if task is not None and settings.planning_v2_enabled:
            try:
                call_bindings = json.loads(task.call_bindings_json)
                matches = [
                    item
                    for item in call_bindings
                    if isinstance(item, dict)
                    and item.get("logical_call_id") == logical_call_id
                    and item.get("plan_revision") == task.current_revision
                ]
                if len(matches) == 1:
                    current_step_id = matches[0].get("step_id")
            except (TypeError, ValueError):
                current_step_id = None
        task_id = None
        if task_step_context is not None:
            try:
                task_id = uuid.UUID(str(task_step_context["task_id"]))
                supplied_step_id = str(task_step_context["step_id"])
                supplied_revision = int(task_step_context["plan_revision"])
            except (KeyError, TypeError, ValueError):
                raise _refused(409, "task_input_authority_changed",
                               "Task step context is invalid") from None
            if (task is None or task_id != task.id
                    or supplied_revision != task.current_revision):
                raise _refused(409, "task_input_plan_changed",
                               "The consuming task plan changed before admission")
            if current_step_id is not None and current_step_id != supplied_step_id:
                raise _refused(409, "task_input_authority_changed",
                               "Task step context does not match admitted call")
            current_step_id = supplied_step_id
        effective_inputs = list(resolve_chat_inputs(
            db, claim=claim, requested_ids=data_input_ids,
            selected=tuple(pinned.selected_artifacts),
            step_id=current_step_id,
            task_id=task_id,
        ))
    for referenced_artifact_id in referenced_artifacts:
        try:
            already_selected = any(
                item.id == referenced_artifact_id for item in effective_inputs
            )
        except AttributeError:
            already_selected = False
        if not already_selected:
            target = (
                db.query(Artifact)
                .filter(
                    Artifact.id == referenced_artifact_id,
                    Artifact.conversation_id == run.conversation_id,
                    Artifact.project_id == run.project_id,
                )
                .first()
            )
            if target is not None:
                effective_inputs.append(
                    ArtifactRef(
                        id=target.id,
                        sha256=target.sha256,
                        size_bytes=target.size_bytes,
                        media_type=target.media_type,
                    )
                )
    input_pins = ()
    if run.graph_version == 6 and ref.id == "python_execute" and effective_inputs:
        if task_step_context is None or task_step_context.get("step_id") != current_step_id:
            raise _refused(409, "task_input_authority_changed",
                           "Task step context does not match admitted task step")
        if task_step_context.get("plan_revision") != task.current_revision:
            raise _refused(409, "task_input_plan_changed",
                           "The consuming task plan changed before admission")
        task_input_artifacts = tuple(
            item for item in effective_inputs
            if item.id in set(data_input_ids)
        )
        input_pins = resolve_operation_input_pins(
            db, claim=claim, task_id=task_id, step_id=current_step_id,
            artifacts=task_input_artifacts,
        )
        _require_declared_step_inputs(
            db, task_id=task_id, plan_revision=task.current_revision,
            step_id=current_step_id, pins=input_pins,
        )
    input_refs = _input_refs(tuple(effective_inputs), pins=input_pins)
    try:
        raw_digest = canonical_digest(
            {
                "capability": ref.model_dump(mode="json"),
                "arguments": arguments,
                "inputs": input_refs,
            }
        )
    except (TypeError, ValueError) as exc:
        raise _refused(422, "invalid_tool_arguments", "Tool arguments are invalid") from exc

    existing = (
        db.query(ToolOperation)
        .filter(
            ToolOperation.run_id == run.id,
            ToolOperation.logical_call_id == logical_call_id,
        )
        .with_for_update()
        .first()
    )
    if existing is not None:
        if existing.request_digest != raw_digest:
            raise _refused(409, "tool_operation_conflict", "Logical tool call already has different input")
        return existing

    try:
        policy = require_current_tool_policy(
            db,
            frozenset({ref.id}),
            pinned_revision=run.tool_policy_revision,
            lock=True,
        )
        manifest = resolve_capability(ref, policy.effective_ids)
        definition = get_tool_definition(manifest)
        normalized = definition.validate_arguments(arguments).model_dump(mode="json")
        _require_task_profile_selection(db, pinned, ref.id, normalized, task_step_context)
    except ToolPolicyError as refused:
        if refused.code == "tool_policy_unavailable":
            raise _refused(
                503, refused.code, "Managed tool availability is unavailable"
            ) from None
        raise _refused(
            422, "disabled", "The requested tool is disabled for this installation"
        ) from None
    except CapabilityError as refused:
        raise _refused(422, refused.code, str(refused)) from refused
    except LookupError as refused:
        raise _refused(422, "unsupported_tool", "This tool is not supported by this execution version") from refused
    except ValueError as invalid:
        raise _refused(422, "invalid_tool_arguments", "Tool arguments are invalid") from invalid

    for item in effective_inputs:
        artifact = db.query(Artifact).filter(Artifact.id == item.id).first()
        if (
            artifact is None
            or artifact.conversation_id != run.conversation_id
            or artifact.project_id != run.project_id
            or artifact.status != "ready"
            or (
                run.graph_version == 6
                and (artifact.mutability != "immutable" or artifact.sha256 == "0" * 64)
            )
            or artifact.sha256 != item.sha256
            or artifact.size_bytes != item.size_bytes
            or artifact.media_type != item.media_type
        ):
            raise _refused(409, "tool_input_unavailable", "A selected tool input is no longer available")

    arguments_json = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    bundle_digest = canonical_digest(
        {
            "run_id": str(run.id),
            "graph_version": run.graph_version,
            "capability": ref.model_dump(mode="json"),
            "arguments": normalized,
            "inputs": input_refs,
            "tool_policy_revision": policy.revision,
            "execution_configuration_digest": canonical_digest(
                json.loads(run.execution_configuration) if run.execution_configuration else {}
            ),
        }
    )
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=context.principal_id,
        logical_call_id=logical_call_id,
        capability_id=manifest.id,
        capability_version=manifest.version,
        manifest_digest=manifest.manifest_digest,
        arguments_json=arguments_json,
        arguments_digest=canonical_digest(normalized),
        request_digest=raw_digest,
        input_artifact_refs=json.dumps(input_refs, sort_keys=True, separators=(",", ":")),
        credential_binding_ref=getattr(manifest, "credential_binding_ref", None),
        configuration_revision=manifest.manifest_digest,
        execution_bundle_digest=bundle_digest,
        tool_policy_revision=policy.revision,
        status="admitted",
    )
    db.add(operation)
    db.flush()
    return operation


def _seed_slot_rows(db: Session, capacity: int) -> None:
    rows = [{"id": uuid.uuid4(), "slot_number": number} for number in range(capacity)]
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        db.execute(
            pg_insert(ExecutionSlot)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["slot_number"])
        )
    elif dialect == "sqlite":
        db.execute(
            sqlite_insert(ExecutionSlot)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["slot_number"])
        )
    else:
        for row in rows:
            if not db.query(ExecutionSlot.id).filter(ExecutionSlot.slot_number == row["slot_number"]).first():
                db.add(ExecutionSlot(**row))
        db.flush()


def acquire_execution_slot(
    db: Session,
    claim: Claim,
    operation_id: uuid.UUID,
) -> ExecutionSlot | None:
    """Acquire a shared slot or return ``None`` when all configured slots are leased."""
    run = require_live_claim(db, claim, lock=True)
    operation = db.query(ToolOperation).filter(ToolOperation.id == operation_id).with_for_update().first()
    if operation is None or operation.run_id != run.id or operation.status not in ("admitted", "dispatching"):
        raise _refused(409, "tool_operation_unavailable", "The tool operation is not available for dispatch")
    now = datetime.now(UTC)
    existing = db.query(ExecutionSlot).filter(
        ExecutionSlot.operation_id == operation.id,
        ExecutionSlot.run_id == run.id,
        ExecutionSlot.fence == claim.fence,
        ExecutionSlot.owner_id == claim.worker_id,
        ExecutionSlot.lease_until > now,
    ).with_for_update().first()
    if existing is not None:
        return existing

    capacity = max(1, min(int(settings.tool_concurrency), 128))
    _seed_slot_rows(db, capacity)
    slot = (
        db.query(ExecutionSlot)
        .filter(
            ExecutionSlot.slot_number < capacity,
            or_(
                ExecutionSlot.operation_id.is_(None),
                ExecutionSlot.lease_until <= now,
            ),
        )
        .order_by(ExecutionSlot.slot_number)
        .with_for_update(skip_locked=True)
        .first()
    )
    if slot is None:
        return None
    job = db.query(RunJob).filter(RunJob.run_id == run.id).first()
    if job is None or job.lease_until is None:
        raise _refused(409, "lease_lost", "This worker no longer owns the active run")
    slot.operation_id = operation.id
    slot.run_id = run.id
    slot.fence = claim.fence
    slot.owner_id = claim.worker_id
    slot.lease_until = job.lease_until
    slot.updated_at = now
    db.flush()
    return slot


def release_execution_slot(
    db: Session,
    claim: Claim,
    slot_id: uuid.UUID,
) -> bool:
    """Release only the exact lease still held by this run fence and worker."""
    try:
        require_live_claim(db, claim, lock=False)
    except HTTPException:
        return False
    result = db.execute(
        update(ExecutionSlot)
        .where(
            ExecutionSlot.id == slot_id,
            ExecutionSlot.run_id == claim.run_id,
            ExecutionSlot.fence == claim.fence,
            ExecutionSlot.owner_id == claim.worker_id,
        )
        .values(
            operation_id=None,
            run_id=None,
            fence=None,
            owner_id=None,
            lease_until=None,
            updated_at=datetime.now(UTC),
        )
        .returning(ExecutionSlot.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


def renew_execution_slot(
    db: Session,
    claim: Claim,
    slot_id: uuid.UUID,
) -> bool:
    """Extend one active slot only to the current live job lease."""
    try:
        require_live_claim(db, claim, lock=False)
    except HTTPException:
        return False
    job = db.query(RunJob).filter(RunJob.run_id == claim.run_id).first()
    if job is None or job.lease_until is None:
        return False
    now = datetime.now(UTC)
    result = db.execute(
        update(ExecutionSlot)
        .where(
            ExecutionSlot.id == slot_id,
            ExecutionSlot.run_id == claim.run_id,
            ExecutionSlot.fence == claim.fence,
            ExecutionSlot.owner_id == claim.worker_id,
            ExecutionSlot.lease_until > now,
        )
        .values(lease_until=job.lease_until, updated_at=now)
        .returning(ExecutionSlot.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None
