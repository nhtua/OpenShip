"""Sandbox-backed analysis tool: capture, execute and hand validated data off.

OpenShip prepares the source program and selected input files from current
artifact bytes and validates what the run returns; OpenSandbox owns the
lifecycle, expiration and cleanup of its sandbox. Nothing here waits for a
sandbox to be deleted, and provider round-trips never share a database
transaction with admission or publication.
"""

import hashlib
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, PublishedToolResult
from src.openship.config import settings
from src.openship.database.session import SessionLocal
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.publication import ToolPublicationError
from src.openship.runs.models import Run
from src.openship.sandboxes.client import (
    OpenSandboxClient,
    SandboxUnavailable,
)
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    InputFile,
    OutputSpec,
    PreparedFiles,
    ReviewDecision,
    RuntimeRequirements,
    _alias,
)
from src.openship.sandboxes.sessions import (
    clear_command_uncertain,
    get_or_create_sandbox,
    mark_command_uncertain,
)

from .outputs import OutputValidationFailed, review_source_output, validate_outputs

ANALYSIS_ID = "sandbox_analysis"
_TEXT_MEDIA = "text/plain"
_JSON_MEDIA = "application/json"
_MEDIA_TYPES = (_TEXT_MEDIA, _JSON_MEDIA)


class AnalysisArguments(BaseModel):
    """Declared source, selected inputs, data outputs and trusted source expectations."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_id: UUID | None = None
    source_prompt: str | None = None
    input_ids: dict[str, UUID] = {}
    parameters: dict[str, Any] = {}
    output_media: dict[str, str]
    output_expectations: dict[str, str] = {}

    @field_validator("source_prompt")
    @classmethod
    def _bounded_source_prompt(cls, value):
        if value is not None and not value.strip():
            raise ValueError("source prompt must not be blank")
        if value is not None and len(value.encode()) > 16 * 1024:
            raise ValueError("source prompt exceeds limit")
        return value

    @model_validator(mode="after")
    def _one_source_origin(self):
        if (self.source_id is None) == (self.source_prompt is None):
            raise ValueError("exactly one of source_id or source_prompt is required")
        for alias, expectation in self.output_expectations.items():
            if self.output_media.get(alias) != _TEXT_MEDIA or not expectation.strip():
                raise ValueError("source expectation requires a declared text output")
            if len(expectation.encode()) > 16 * 1024:
                raise ValueError("source expectation exceeds limit")
        return self

    @field_validator("source_id", mode="before")
    def _parse_source_id(cls, value):
        if isinstance(value, str):
            return UUID(value)
        return value

    @field_validator("input_ids", mode="before")
    def _parse_input_ids(cls, value):
        if not isinstance(value, dict):
            return value
        return {
            alias: UUID(artifact_id) if isinstance(artifact_id, str) else artifact_id
            for alias, artifact_id in value.items()
        }

    @field_validator("input_ids")
    def _valid_input_aliases(cls, value: dict[str, UUID]) -> dict[str, UUID]:
        if len(value) > 8:
            raise ValueError("too many selected inputs")
        for alias in value:
            _alias(alias)
        return value

    @field_validator("output_media")
    def _valid_output_specs(cls, value: dict[str, str]) -> dict[str, str]:
        if not value or len(value) > 8:
            raise ValueError("outputs must be between one and eight declared files")
        for alias, media in value.items():
            _alias(alias)
            if media not in _MEDIA_TYPES:
                raise ValueError("output media type is not a declared data type")
        return value


class AnalysisObservation(BaseModel):
    """Validated output bytes handed to the gateway's publication transaction."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outputs: dict[str, bytes]
    reviews: dict[str, ReviewDecision] = {}


class AnalysisResult(BaseModel):
    """Public result: one published artifact reference per declared output."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    outputs: dict[str, ArtifactRef]
    reviews: dict[str, ReviewDecision] = {}


def validate_analysis_observation(operation, value) -> AnalysisObservation:
    """Bind review evidence to declared aliases and the exact publication bytes."""
    observation = AnalysisObservation.model_validate(value)
    arguments = AnalysisArguments.model_validate_json(operation.arguments_json)
    if (
        set(observation.outputs) != set(arguments.output_media)
        or set(observation.reviews) != set(arguments.output_expectations)
    ):
        raise OutputValidationFailed("output/review set does not match declarations")
    for alias, decision in observation.reviews.items():
        if decision.output_sha256 != hashlib.sha256(observation.outputs[alias]).hexdigest():
            raise OutputValidationFailed("review digest does not match publication bytes")
    return observation


def analysis_evidence(observation: AnalysisObservation) -> dict[str, dict[str, Any]]:
    """Digest-and-size evidence per alias; the bytes themselves stay unstored."""
    return {
        alias: {
            "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data),
            **({"review": observation.reviews[alias].model_dump()} if alias in observation.reviews else {}),
        }
        for alias, data in observation.outputs.items()
    }


def analysis_error(error: Exception) -> str | None:
    """Map private failures onto the closed publication vocabulary."""
    if isinstance(error, OutputValidationFailed):
        return "invalid_tool_output"
    return None


def runtime_requirements(
    *, workspace_conversation_id: UUID | None = None
) -> RuntimeRequirements:
    """Derive the legacy sandbox runtime identity from installation settings.

    Only execution versions 1-4 use this operator-selected single profile.
    Task-v5 execution resolves an exact pinned profile instead.
    """
    if not settings.sandbox_image or not settings.sandbox_endpoint.strip():
        raise SandboxUnavailable("sandbox runtime image is not configured")
    from src.openship.sandboxes.profiles import TaskProfileError, sandbox_provider_id

    try:
        provider_id = sandbox_provider_id()
    except TaskProfileError as refused:
        raise SandboxUnavailable(str(refused)) from None
    return RuntimeRequirements(
        provider_id=provider_id,
        profile_id=settings.sandbox_profile_id,
        image=settings.sandbox_image,
        dependency_identity=settings.sandbox_dependency_identity,
        workspace_conversation_id=workspace_conversation_id,
    )


def workspace_conversation_id_for_invocation(invocation) -> UUID | None:
    """Return conversation ID for /workspace mounting when host root is configured."""
    if not settings.workspace_host_root.strip():
        return None
    authorization = getattr(invocation, "authorization", None)
    return getattr(authorization, "conversation_id", None)


def sandbox_client_factory() -> OpenSandboxClient:
    """Build one client from the opt-in profile; refuse an empty key.

    A mounted sandbox is a product guarantee, not an optimization: a degraded
    mount silently changes what ``python_execute`` can do, so the deployment
    must fail loudly here when no workspace host root is configured — before
    any credential is read.
    """
    if not settings.workspace_host_root.strip():
        raise SandboxUnavailable("sandbox workspace host root is not configured")
    if not settings.sandbox_enabled or not settings.sandbox_endpoint:
        raise SandboxUnavailable("sandbox profile is not configured")
    key_file = settings.sandbox_key_file
    try:
        key = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        raise SandboxUnavailable("sandbox credential is not available") from None
    if not key:
        raise SandboxUnavailable("sandbox credential manager refuses an empty key")
    return OpenSandboxClient(
        settings.sandbox_endpoint,
        key,
        http=httpx.AsyncClient(trust_env=False, follow_redirects=False),
        owns_http=True,
    )


def analysis_capability_ref() -> CapabilityRef:
    """Pin the installed analysis capability identity."""
    manifest = next(item for item in list_capability_manifests() if item.id == ANALYSIS_ID)
    return CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )


def _execution_request(
    db,
    claim,
    operation_id: UUID,
    arguments: AnalysisArguments,
    *,
    workspace_conversation_id: UUID | None = None,
) -> ExecutionRequest:
    """Resolve one execution request against current, scope-checked artifact rows."""
    run = db.query(Run).filter(Run.id == claim.run_id).first()
    if run is None:
        raise ToolPublicationError("execution_interrupted")

    def current(artifact_id: UUID) -> ArtifactRef:
        row = db.query(Artifact).filter(Artifact.id == artifact_id).first()
        if (
            row is None
            or row.conversation_id != run.conversation_id
            or row.project_id != run.project_id
            or row.status != "ready"
        ):
            raise ToolPublicationError("artifact_not_found")
        return ArtifactRef(
            id=row.id,
            sha256=row.sha256,
            size_bytes=row.size_bytes,
            media_type=row.media_type,
        )

    return ExecutionRequest(
        root_run_id=claim.run_id,
        operation_id=operation_id,
        requirements=runtime_requirements(
            workspace_conversation_id=workspace_conversation_id
        ),
        source=current(arguments.source_id),
        inputs=tuple(
            InputFile(alias=alias, artifact=current(artifact_id))
            for alias, artifact_id in sorted(arguments.input_ids.items())
        ),
        parameters=dict(arguments.parameters),
        outputs=tuple(
            OutputSpec(
                alias=alias, media_type=media,
                kind="source" if alias in arguments.output_expectations else "data",
                expectation=arguments.output_expectations.get(alias),
            )
            for alias, media in sorted(arguments.output_media.items())
        ),
    )


def _unpinned_step_inputs(db, *, run, request: ExecutionRequest, pins) -> bool:
    """True when the step this operation runs declares durable inputs the call never pinned.

    A v6 python stage carries one pin per admitted input, but the request
    naming none of them proves nothing about its step: the durable
    :class:`TaskInputBinding` rows for the step this logical call is bound to
    decide whether the step declared anything. Zero-input staging stays legal
    exactly when the step declared nothing.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.contracts import task_call_bindings_from_json
    from src.openship.runs.tasks.models import TaskInputBinding
    from src.openship.runs.tasks.v6_state import task_for_run

    task = task_for_run(db, run.id)
    if task is None or task.graph_version != 6:
        return False
    operation = (
        db.query(ToolOperation)
        .filter_by(id=getattr(request, "operation_id", None), run_id=run.id)
        .populate_existing()
        .first()
    )
    steps = []
    if operation is not None:
        try:
            call_bindings = list(task_call_bindings_from_json(task.call_bindings_json))
        except (TypeError, ValueError):
            call_bindings = []
        steps = [
            item
            for item in call_bindings
            if item.logical_call_id == operation.logical_call_id
            and item.plan_revision == task.current_revision
        ]
    if len(steps) != 1:
        # The task never bound this call to a step, so no step's rows can be
        # named to it: the call carries only the authority it claims, and a
        # call that pinned nothing while the task's current plan revision
        # declares durable input content reaches no pinned bytes at all.
        if pins:
            return False
        return bool(
            db.query(TaskInputBinding)
            .filter_by(
                task_id=task.id,
                plan_revision=task.current_revision,
                purpose="data",
            )
            .populate_existing()
            .all()
        )
    rows = (
        db.query(TaskInputBinding)
        .filter_by(
            task_id=task.id,
            plan_revision=steps[0].plan_revision,
            step_id=steps[0].step_id,
            purpose="data",
        )
        .populate_existing()
        .all()
    )
    return {str(row.id) for row in rows} != {str(pin.binding_id) for pin in pins}


def prepare_execution(db, *, claim, request: ExecutionRequest, store) -> PreparedFiles:
    """Read current bytes only for the live claim that owns this request."""
    from fastapi import HTTPException

    from src.openship.execution.admission import (
        require_live_claim,
        require_live_claim_at_db_clock,
    )

    if claim is None or request.root_run_id != claim.run_id:
        raise ToolPublicationError("execution_interrupted")
    run = (
        db.query(Run)
        .filter(Run.id == claim.run_id)
        .populate_existing()
        .first()
    )
    if run is None:
        raise ToolPublicationError("execution_interrupted")
    try:
        require_live_claim(db, claim, lock=False)
    except HTTPException:
        raise ToolPublicationError("execution_interrupted") from None
    run_identity = (
        run.id,
        run.status,
        run.kind,
        run.graph_version,
        run.project_id,
        run.conversation_id,
        run.session_id,
        run.fence,
    )
    if run.graph_version == 6:
        if not settings.planning_v2_enabled:
            raise ToolPublicationError("planning_v2_disabled")
        pins = tuple(getattr(request, "task_input_pins", ()))
        if len(pins) != len(request.inputs):
            # A v6 python stage runs on the inputs its task step declared:
            # admission resolved every admitted input to that step's durable
            # TaskInputBinding row, so the stage must carry one pin per
            # admitted input.
            raise ToolPublicationError("task_input_authority_unavailable")
        if _unpinned_step_inputs(db, run=run, request=request, pins=pins):
            # The step this call is bound to has durable TaskInputBinding rows
            # this request never pinned: a call that names its inputs only by
            # name reaches no pinned content. Zero-input staging is legal only
            # for a step that declared no inputs at all, which pins as the
            # empty set.
            raise ToolPublicationError("task_input_authority_unavailable")
    else:
        pins = ()
    pin_by_id = {pin.artifact.id: pin for pin in pins}
    if run.graph_version == 6 and (
        len(pin_by_id) != len(pins) or request.source.id in pin_by_id
        or any(pin_by_id.get(item.artifact.id) is None for item in request.inputs)
    ):
        raise ToolPublicationError("task_input_authority_unavailable")

    def validate_task_pins(*, lock: bool) -> None:
        if run.graph_version != 6:
            return
        from src.openship.artifacts.models import Artifact
        from src.openship.runs.sessions.admission import (
            SessionAdmissionError,
            lock_session_claim,
        )
        from src.openship.runs.tasks.inputs import require_current_plan_step
        from src.openship.runs.tasks.models import TaskInputBinding, TaskRecord

        try:
            session, current_run, _ = lock_session_claim(db, claim=claim) if lock else (None, run, None)
        except SessionAdmissionError:
            raise ToolPublicationError("execution_interrupted") from None
        for pin in pins:
            task_query = db.query(TaskRecord).filter_by(id=pin.task_id).populate_existing()
            if lock:
                task_query = task_query.with_for_update()
            task = task_query.one_or_none()
            if (task is None or task.project_id != run.project_id
                    or task.conversation_id != run.conversation_id
                    or task.graph_version != 6):
                raise ToolPublicationError("task_input_binding_revoked")
            try:
                require_current_plan_step(
                    db, task=task, plan_revision=pin.plan_revision,
                    step_id=pin.step_id, lock=lock,
                )
            except HTTPException:
                raise ToolPublicationError("task_input_plan_changed") from None
            binding_query = db.query(TaskInputBinding).filter_by(
                id=pin.binding_id, task_id=pin.task_id,
                plan_revision=pin.plan_revision, step_id=pin.step_id,
                artifact_id=pin.artifact.id, purpose="data",
            ).populate_existing()
            if lock:
                binding_query = binding_query.with_for_update()
            binding = binding_query.one_or_none()
            if binding is None:
                raise ToolPublicationError("task_input_binding_revoked")
            if (binding.plan_id != pin.plan_id or binding.plan_digest != pin.plan_digest
                    or binding.session_id != pin.session_id
                    or binding.session_epoch != pin.session_epoch
                    or binding.artifact != pin.artifact):
                raise ToolPublicationError("task_input_authority_changed")
            artifact_query = db.query(Artifact).filter_by(id=pin.artifact.id).populate_existing()
            if lock:
                artifact_query = artifact_query.with_for_update()
            artifact = artifact_query.one_or_none()
            if (artifact is None or artifact.status != "ready"
                    or artifact.project_id != current_run.project_id
                    or artifact.conversation_id != current_run.conversation_id
                    or artifact.sha256 != pin.artifact.sha256
                    or artifact.size_bytes != pin.artifact.size_bytes
                    or artifact.media_type != pin.artifact.media_type):
                raise ToolPublicationError("task_input_digest_changed")
            if lock and (
                session.id != pin.session_id or session.epoch != pin.session_epoch
                or current_run.id != claim.run_id
                or current_run.session_id != pin.session_id
            ):
                raise ToolPublicationError("task_input_session_changed")

    validate_task_pins(lock=False)
    task_input_errors = bool(pins)

    def load(ref: ArtifactRef, *, task_input: bool = False) -> bytes:
        row = (
            db.query(Artifact)
            .filter(Artifact.id == ref.id)
            .populate_existing()
            .first()
        )
        if (
            row is None
            or row.conversation_id != run.conversation_id
            or row.project_id != run.project_id
            or row.status != "ready"
            or row.sha256 != ref.sha256
            or row.size_bytes != ref.size_bytes
            or row.media_type != ref.media_type
        ):
            if task_input:
                code = (
                    "task_input_unavailable"
                    if row is None or row.status != "ready"
                    else "task_input_digest_changed"
                )
                raise ToolPublicationError(code)
            raise ToolPublicationError("artifact_not_found")
        try:
            with store.open_verified(row) as handle:
                data = handle.read()
        except ArtifactStorageError as exc:
            if task_input and (
                "changed" in str(exc)
                or "digest" in str(exc)
                or "size does not match" in str(exc)
            ):
                raise ToolPublicationError("task_input_digest_changed") from None
            if task_input:
                raise ToolPublicationError("task_input_bytes_unavailable") from None
            raise ToolPublicationError("artifact_unavailable") from None
        if (
            len(data) != row.size_bytes
            or hashlib.sha256(data).hexdigest() != row.sha256
        ):
            if task_input:
                raise ToolPublicationError("task_input_digest_changed")
            raise ToolPublicationError("artifact_unavailable")
        return data

    prepared = PreparedFiles(
        source=load(request.source),
        inputs={
            item.alias: load(item.artifact, task_input=task_input_errors)
            for item in request.inputs
        },
    )
    validate_task_pins(lock=True)
    current = (
        db.query(Run)
        .filter(Run.id == claim.run_id)
        .populate_existing()
        .first()
    )
    if current is None or (
        current.id,
        current.status,
        current.kind,
        current.graph_version,
        current.project_id,
        current.conversation_id,
        current.session_id,
        current.fence,
    ) != run_identity:
        raise ToolPublicationError("execution_interrupted")
    try:
        # This path is legacy-only: graph 6 returned above before storage I/O.
        # Acquire run/job locks in canonical order only after I/O, then perform
        # the database-clock lease check while those locks remain held.
        locked_run = require_live_claim(db, claim, lock=True)
        locked_identity = (
            locked_run.id,
            locked_run.status,
            locked_run.kind,
            locked_run.graph_version,
            locked_run.project_id,
            locked_run.conversation_id,
            locked_run.session_id,
            locked_run.fence,
        )
        if locked_run.graph_version == 6 and not settings.planning_v2_enabled:
            raise ToolPublicationError("planning_v2_disabled")
        if locked_identity != run_identity:
            raise ToolPublicationError("execution_interrupted")
        require_live_claim_at_db_clock(db, claim)
    except HTTPException:
        raise ToolPublicationError("execution_interrupted") from None
    return prepared


async def analysis_execute(arguments, invocation, control):
    """Run once, then validate bytes and review declared source before publication."""
    claim = getattr(invocation, "claim", None)
    if claim is None:
        raise ToolPublicationError("execution_interrupted")
    if invocation.artifact_store is None:
        raise ToolPublicationError("artifact_storage_unavailable")
    if arguments.source_id is None:
        raise ToolPublicationError("invalid_tool_arguments")
    with invocation.session_factory() as db:
        request = _execution_request(
            db,
            claim,
            invocation.operation_id,
            arguments,
            workspace_conversation_id=workspace_conversation_id_for_invocation(
                invocation
            ),
        )
        files = prepare_execution(
            db, claim=claim, request=request, store=invocation.artifact_store
        )
        run = db.get(Run, claim.run_id)
        model_configuration = run.model_configuration

    client = sandbox_client_factory()
    handle = None
    try:
        handle = await get_or_create_sandbox(
            invocation.session_factory,
            client,
            claim=claim,
            root_run_id=claim.run_id,
            requirements=request.requirements,
            workspace_store=getattr(invocation, "workspace_store", None),
        )
        # Reserve the shared handle before the single command request. A worker
        # crash after dispatch is then fail-closed even if its exception handler
        # never gets a chance to mark ambiguity.
        mark_command_uncertain(
            invocation.session_factory,
            claim=claim,
            sandbox_id=handle.sandbox_id,
            operation_id=invocation.operation_id,
        )
        try:
            result = await client.execute(handle, request, files, control)
        except BaseException:
            if not client.command_uncertain:
                clear_command_uncertain(
                    invocation.session_factory,
                    claim=claim,
                    sandbox_id=handle.sandbox_id,
                    operation_id=invocation.operation_id,
                )
            raise
        clear_command_uncertain(
            invocation.session_factory,
            claim=claim,
            sandbox_id=handle.sandbox_id,
            operation_id=invocation.operation_id,
        )
        if any(item.startswith("invalid:") for item in result.output_findings):
            raise OutputValidationFailed("declared sandbox output failed validation")
        # The legacy analysis capability has no typed failed-report replay
        # contract. Keep its historical failure vocabulary until v6 is enabled.
        if (
            result.exit_code != 0 or result.infrastructure_error is not None
            or result.output_findings
        ):
            raise SandboxUnavailable("sandbox execution did not produce legacy outputs")
        outputs = validate_outputs(request, result)
        model_context = None
        if any(spec.kind == "source" for spec in request.outputs) and model_configuration:
            from src.openship.providers.attempts import DatabaseAttemptRecorder
            from src.openship.providers.runner import authorize_current_profile
            from src.openship.runs.service import parse_run_model_config

            model_context = SimpleNamespace(
                config=parse_run_model_config(model_configuration, claim.run_id),
                recorder=DatabaseAttemptRecorder(
                    invocation.session_factory, claim.run_id, claim.fence, commit_each=True,
                ),
                authorize_profile=authorize_current_profile,
                max_output_tokens=invocation.execution.loop_limits.max_output_tokens_per_request,
            )
        reviews = {}
        for spec in request.outputs:
            if spec.kind == "source":
                reviews[spec.alias] = await review_source_output(
                    output=outputs[spec.alias], spec=spec,
                    model_context=model_context, control=control,
                )
        return AnalysisObservation(outputs=outputs, reviews=reviews)
    finally:
        await client.aclose()


async def execute_analysis(
    context, request: ExecutionRequest, control
) -> PublishedToolResult:
    """Submit one authorized analysis through the normal gateway transaction."""
    if any(output.kind == "data" and output.expectation is not None for output in request.outputs):
        raise ToolPublicationError("invalid_tool_output")
    arguments = {
        "source_id": str(request.source.id),
        "input_ids": {item.alias: str(item.artifact.id) for item in request.inputs},
        "parameters": request.parameters,
        "output_media": {item.alias: item.media_type for item in request.outputs},
    }
    expectations = {item.alias: item.expectation for item in request.outputs if item.kind == "source"}
    if expectations:
        arguments["output_expectations"] = expectations
    gateway = ToolGateway(context.session_factory or SessionLocal)
    return await gateway.execute_tool(
        claim=context.claim,
        context=context,
        logical_call_id=f"sandbox:{request.operation_id}",
        ref=analysis_capability_ref(),
        arguments=arguments,
        inputs=(request.source, *(item.artifact for item in request.inputs)),
        control=control,
    )
