"""Contracts for general, operator-provisioned Python sandbox execution."""

import hashlib
import json
import uuid
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import SQLAlchemyError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import (
    mark_artifact_ready,
    release_artifact_reservation,
    reserve_artifact,
)
from src.openship.capabilities.contracts import (
    OperationInputPin,
    canonical_digest,
    canonical_json,
)
from src.openship.execution.admission import require_live_claim
from src.openship.execution.models import ToolOperation
from src.openship.providers.errors import ProviderError
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    ExecutionResult,
    InputFile,
    OutputSpec,
    _alias,
)
from src.openship.sandboxes.outputs import OutputValidationFailed, validate_outputs
from src.openship.sandboxes.profile_schema import ProfileId
from src.openship.sandboxes.reports import (
    PythonExecutionReportV1,
    PythonToolFailure,
    bind_python_execution_report,
    observe_python_process,
)
from src.openship.sandboxes.source_versions import (
    SourceVersion,
    SourceVersionRef,
    capture_source_version,
)


class PythonArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_id: ProfileId | None = Field(
        default=None,
        description=(
            "Purpose-selected sandbox profile. Task-v5 execution requires one "
            "of the profiles offered in this tool description."
        ),
    )
    source: str | None = Field(
        default=None,
        description=(
            "Python 3 source to run in the sandbox. Write each declared output to "
            "the file named exactly <alias> inside the directory given by the "
            "OPENSHIP_OUTPUT_DIR environment variable; files written anywhere "
            "else (for example /tmp) are never collected or published. Read "
            "staged inputs from the directory given by the OPENSHIP_INPUT_DIR "
            "environment variable (for example os.path.join(os.environ['OPENSHIP_INPUT_DIR'], "
            "'<alias>')), never as a literal 'OPENSHIP_INPUT_DIR/<alias>' path."
        ),
    )
    source_id: UUID | None = Field(
        default=None,
        description="Artifact reference whose text body is the Python source "
        "(use instead of inline source).",
    )
    input_ids: dict[str, UUID] = Field(
        default_factory=dict,
        description="Alias -> conversation artifact reference; each input is "
        "staged at os.path.join(os.environ['OPENSHIP_INPUT_DIR'], '<alias>') "
        "(use os.environ['OPENSHIP_INPUT_DIR'], not a literal folder name).",
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON parameters available to the program at the file path "
        "named by the OPENSHIP_PARAMETERS environment variable.",
    )
    output_media: dict[str, str] = Field(
        default_factory=dict,
        description="Alias -> media type for every file this run must return "
        "(text/plain, text/csv, application/json, image/png, image/jpeg). To return a "
        "chart or image, declare it here AND write the file to "
        "OPENSHIP_OUTPUT_DIR/<alias>; undeclared files stay inside the sandbox "
        "and expire.",
    )

    @field_validator("source_id", mode="before")
    @classmethod
    def parse_source_id(cls, value):
        return UUID(value) if isinstance(value, str) else value

    @field_validator("input_ids", mode="before")
    @classmethod
    def parse_input_ids(cls, value):
        if not isinstance(value, dict):
            return value
        return {
            key: UUID(item) if isinstance(item, str) else item
            for key, item in value.items()
        }

    @model_validator(mode="after")
    def validate_request(self):
        if (self.source is None) == (self.source_id is None):
            raise ValueError("exactly one source is required")
        if self.source is not None and (
            not self.source.strip() or len(self.source.encode()) > 256 * 1024
        ):
            raise ValueError("source is empty or too large")
        if len(self.input_ids) > 8 or len(self.output_media) > 8:
            raise ValueError("too many files")
        for alias in (*self.input_ids, *self.output_media):
            _alias(alias)
        if any(
            media not in ("text/plain", "text/csv", "application/json", "image/png", "image/jpeg")
            for media in self.output_media.values()
        ):
            raise ValueError("unsupported output media")
        if len(canonical_json(self.parameters)) > 16 * 1024:
            raise ValueError("parameters exceed limit")
        return self


class PythonResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: ArtifactRef
    outputs: dict[str, ArtifactRef]
    exit_code: int
    stdout: str
    stderr: str


class PythonObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: ArtifactRef
    outputs: dict[str, bytes]
    exit_code: int
    stdout: str
    stderr: str


def validate_python_observation(operation, value) -> PythonObservation:
    observation = PythonObservation.model_validate(value)
    arguments = PythonArguments.model_validate_json(operation.arguments_json)
    if (
        set(observation.outputs) != set(arguments.output_media)
        or observation.exit_code != 0
        or len(observation.stdout.encode()) + len(observation.stderr.encode())
        > 256 * 1024
    ):
        raise OutputValidationFailed("invalid Python result")
    return observation


def consume_python_process_result(
    request: ExecutionRequest,
    result: ExecutionResult,
    *,
    task_id: UUID | None = None,
    plan_revision_id: UUID | None = None,
    step_id: str | None = None,
    attempt: int | None = None,
) -> None:
    """Consume one client result at the v6 boundary, surfacing typed failures.

    Infrastructure errors and uncertain dispatch keep the availability
    contract (``provider_unavailable``) while carrying the client-bound
    report on the raised error, so completion certainty already observed
    survives for later publication; a known process/output failure raises
    ``PythonToolFailure`` carrying the backend-bound report, and successful
    completions fall through to output publication.
    """
    if result.infrastructure_error is not None or not result.completion_observed:
        error = ProviderError("provider_unavailable")
        if result.execution_report is not None:
            error.execution_report = PythonExecutionReportV1.model_validate_json(
                json.dumps(result.execution_report)
            )
        raise error
    observation = observe_python_process(result)
    if result.exit_code != 0 or observation.output_findings:
        raise PythonToolFailure(
            bind_python_execution_report(
                request,
                observation,
                task_id=task_id,
                plan_revision_id=plan_revision_id,
                step_id=step_id,
                attempt=attempt,
            ),
            observation,
        )


def python_task_identity(invocation, claim) -> dict:
    """Backend-bound task/step/attempt identity for one running operation.

    Reads the committed call binding for this operation's logical call inside
    a short read-only transaction; returns no identity when the operation is
    not task-owned or its binding cannot be read unambiguously.
    """
    from src.openship.runs.tasks.contracts import task_call_bindings_from_json
    from src.openship.runs.tasks.models import TaskPlanRecord
    from src.openship.runs.tasks.v6_state import task_for_run

    with invocation.session_factory() as db:
        operation = (
            db.query(ToolOperation)
            .filter(
                ToolOperation.id == invocation.operation_id,
                ToolOperation.run_id == claim.run_id,
                ToolOperation.capability_id == "python_execute",
                ToolOperation.status == "running",
            )
            .first()
        )
        task = task_for_run(db, claim.run_id)
        if operation is None or task is None or task.graph_version != 6:
            return {}
        try:
            bindings = list(task_call_bindings_from_json(task.call_bindings_json))
        except (TypeError, ValueError):
            return {}
        matches = [
            item
            for item in bindings
            if item.logical_call_id == operation.logical_call_id
            and item.plan_revision == task.current_revision
        ]
        if len(matches) != 1:
            return {}
        plan_row = (
            db.query(TaskPlanRecord)
            .filter(
                TaskPlanRecord.task_id == task.id,
                TaskPlanRecord.revision == matches[0].plan_revision,
            )
            .first()
        )
        if plan_row is None:
            return {}
        return {
            "task_id": task.id,
            "plan_revision_id": plan_row.id,
            "step_id": matches[0].step_id,
            "attempt": matches[0].attempt,
        }


_SOURCE_NAMESPACE = uuid.UUID("b16569c2-80c8-43ae-ab92-f1e8d29ca43a")


def capture_python_source(
    context, claim, operation_id: UUID, source: bytes
) -> ArtifactRef:
    """Capture exact source once per authorized operation, before sandbox dispatch."""
    from ..capabilities.contracts import canonical_digest

    if not source or len(source) > 256 * 1024:
        raise ProviderError(
            "invalid_response", safe_message="Python source is empty or too large."
        )
    digest = hashlib.sha256(source).hexdigest()
    request_key = str(uuid.uuid5(_SOURCE_NAMESPACE, str(operation_id)))
    store = context.artifact_store
    existing_row = None
    with context.session_factory() as db:
        run = require_live_claim(db, claim, lock=True)
        operation = (
            db.query(ToolOperation)
            .filter(
                ToolOperation.id == operation_id,
                ToolOperation.run_id == run.id,
                ToolOperation.project_id == run.project_id,
                ToolOperation.conversation_id == run.conversation_id,
                ToolOperation.status == "running",
                ToolOperation.capability_id == "python_execute",
            )
            .with_for_update()
            .first()
        )
        if operation is None:
            raise ProviderError("lease_lost")
        try:
            arguments = PythonArguments.model_validate_json(operation.arguments_json)
        except ValueError:
            raise ProviderError(
                "invalid_response",
                safe_message="Python source does not match its admitted operation.",
            ) from None
        if (
            arguments.source is None
            or arguments.source.encode("utf-8") != source
            or operation.arguments_digest
            != canonical_digest(arguments.model_dump(mode="json"))
        ):
            raise ProviderError(
                "invalid_response",
                safe_message="Python source does not match its admitted operation.",
            )
        row = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == run.conversation_id,
                Artifact.request_key == request_key,
            )
            .with_for_update()
            .first()
        )
        if row is not None:
            if (
                row.status != "ready"
                or row.sha256 != digest
                or row.size_bytes != len(source)
                or row.originating_run_id != run.id
                or row.originating_operation_id != operation_id
            ):
                raise ProviderError(
                    "invalid_response",
                    safe_message="Saved Python source cannot be reused safely.",
                )
            existing_row = row
            ref = ArtifactRef(
                id=row.id,
                sha256=row.sha256,
                size_bytes=row.size_bytes,
                media_type=row.media_type,
            )
        else:
            row = reserve_artifact(
                db,
                conversation_id=run.conversation_id,
                project_id=run.project_id,
                max_bytes=len(source),
                kind="upload",
                request_key=request_key,
                display_name="generated-python.py",
                media_type="text/plain",
                source="generated",
                originating_run_id=run.id,
                originating_operation_id=operation_id,
            )
            db.commit()
            artifact_id, storage_key = row.id, row.relative_storage_key
            project_id, conversation_id = run.project_id, run.conversation_id
    if existing_row is not None:
        # Storage reads are outside the lease/operation/artifact row locks.
        with store.open_verified(existing_row) as existing:
            if existing.read() != source:
                raise ProviderError(
                    "invalid_response",
                    safe_message="Saved Python source cannot be verified.",
                )
        with context.session_factory() as db:
            require_live_claim(db, claim, lock=False)
            current = (
                db.query(ToolOperation)
                .filter_by(
                    id=operation_id,
                    run_id=claim.run_id,
                    status="running",
                    capability_id="python_execute",
                )
                .first()
            )
            artifact = db.query(Artifact).filter_by(id=ref.id).first()
            if (
                current is None
                or artifact is None
                or artifact.status != "ready"
                or artifact.sha256 != ref.sha256
                or artifact.size_bytes != ref.size_bytes
                or artifact.media_type != ref.media_type
            ):
                raise ProviderError("lease_lost")
        return ref
    ref = ArtifactRef(
        id=artifact_id, sha256=digest, size_bytes=len(source), media_type="text/plain"
    )
    commit_started = False
    try:
        staged = store.stage(
            artifact_id,
            (source,),
            ref,
            project_id=project_id,
            conversation_id=conversation_id,
        )
        with context.session_factory() as db:
            require_live_claim(db, claim, lock=False)
            operation = (
                db.query(ToolOperation)
                .filter(
                    ToolOperation.id == operation_id,
                    ToolOperation.run_id == claim.run_id,
                    ToolOperation.status == "running",
                    ToolOperation.capability_id == "python_execute",
                )
                .first()
            )
            reservation = (
                db.query(Artifact)
                .filter_by(
                    id=artifact_id,
                    status="staging",
                    originating_operation_id=operation_id,
                    originating_run_id=claim.run_id,
                )
                .first()
            )
            if operation is None or reservation is None:
                raise ProviderError("lease_lost")
        # Publication is external I/O. If fencing changes after this check,
        # finalization refuses readiness and cleanup/reconciliation retains the
        # existing artifact reservation protocol.
        store.publish_file(staged, storage_key)
        with context.session_factory() as db:
            require_live_claim(db, claim, lock=True)
            operation = (
                db.query(ToolOperation)
                .filter(
                    ToolOperation.id == operation_id,
                    ToolOperation.run_id == claim.run_id,
                    ToolOperation.status == "running",
                    ToolOperation.capability_id == "python_execute",
                )
                .with_for_update()
                .first()
            )
            if operation is None:
                raise ProviderError("lease_lost")
            mark_artifact_ready(db, artifact_id, ref)
            commit_started = True
            db.commit()
            commit_started = False
        return ref
    except BaseException:
        if not commit_started:
            try:
                store.remove_staging(artifact_id, project_id, conversation_id)
                store.remove_unpublished(
                    storage_key,
                    expected_size=ref.size_bytes,
                    expected_sha256=ref.sha256,
                )
            except ArtifactStorageError:
                pass
            with context.session_factory() as db:
                try:
                    release_artifact_reservation(db, artifact_id)
                    db.commit()
                except (HTTPException, ArtifactStorageError, SQLAlchemyError, OSError):
                    db.rollback()
        raise


def _source_lineage_parent(
    context, operation_id: UUID, *, task_id: UUID, step_id: str
) -> UUID | None:
    """Durable parent for one operation's source lineage, stable across replay.

    Reads the committed lineage in one short read-only transaction: an existing
    row for this operation pins its own parent so a retry reconciles
    identically, otherwise the latest same-(task, step) version is the only
    parent the reviewed capture accepts.
    """
    with context.session_factory() as db:
        existing = (
            db.query(SourceVersion)
            .filter_by(originating_operation_id=operation_id)
            .first()
        )
        if existing is not None:
            return existing.parent_source_id
        latest = (
            db.query(SourceVersion)
            .filter_by(task_id=task_id, step_id=step_id)
            .order_by(SourceVersion.version.desc())
            .first()
        )
        return latest.id if latest is not None else None


def _source_lineage_reason_digest(identity: dict) -> str:
    """Why one operation captured its source: the task call it belongs to."""
    return canonical_digest(
        {
            "task_id": str(identity["task_id"]),
            "plan_revision_id": str(identity["plan_revision_id"]),
            "step_id": identity["step_id"],
            "attempt": identity["attempt"],
        }
    )


def capture_v6_python_source(
    invocation, claim, source: bytes, identity: dict
) -> SourceVersionRef:
    """Capture one task-bound Python source before any sandbox dispatch.

    Reuses the reviewed lineage machinery (claim locks, pending-row allocation
    and artifact publication stay inside its own short transactions): the
    returned reference carries the durable series, parent and reason, and the
    program the sandbox runs is exactly the artifact that reference names.
    """
    try:
        return capture_source_version(
            invocation,
            claim,
            operation_id=invocation.operation_id,
            task_id=identity["task_id"],
            step_id=identity["step_id"],
            source=source,
            parent_source_id=_source_lineage_parent(
                invocation,
                invocation.operation_id,
                task_id=identity["task_id"],
                step_id=identity["step_id"],
            ),
            reason_digest=_source_lineage_reason_digest(identity),
        )
    except ValueError:
        raise ProviderError(
            "invalid_response",
            safe_message="Python source lineage does not match this task call.",
        ) from None


async def python_execute(
    arguments: PythonArguments, invocation, control
) -> PythonObservation:
    """Execute a single fenced request through the configured sandbox client."""
    from src.openship.sandboxes import tool as sandbox_tool
    from src.openship.sandboxes.sessions import (
        clear_command_uncertain,
        get_or_create_sandbox,
        mark_command_uncertain,
    )

    claim = invocation.claim
    if claim is None or invocation.artifact_store is None:
        raise ProviderError("execution_interrupted")
    with invocation.session_factory() as db:
        require_live_claim(db, claim, lock=True)
        operation = (
            db.query(ToolOperation)
            .filter(
                ToolOperation.id == invocation.operation_id,
                ToolOperation.run_id == claim.run_id,
                ToolOperation.status == "running",
                ToolOperation.capability_id == "python_execute",
            )
            .first()
        )
        if operation is None:
            raise ProviderError("lease_lost")
        try:
            input_rows = json.loads(operation.input_artifact_refs)
            refs = tuple(
                ArtifactRef.model_validate_json(json.dumps(item.get("artifact")))
                if isinstance(item, dict) and "artifact" in item
                else ArtifactRef.model_validate_json(json.dumps(item))
                for item in input_rows
            )
            pins = tuple(
                OperationInputPin.model_validate_json(json.dumps(item["pin"]))
                for item in input_rows
                if isinstance(item, dict) and "pin" in item
            )
        except (TypeError, ValueError):
            raise ProviderError("invalid_response") from None
    by_id = {ref.id: ref for ref in refs}
    execution = getattr(invocation, "execution", None)
    v6_boundary = getattr(execution, "schema_version", None) == 6
    task_v5 = getattr(execution, "schema_version", None) == 5
    if arguments.profile_id is not None and not (task_v5 or v6_boundary):
        raise ProviderError(
            "invalid_request",
            safe_message="This execution version does not select a sandbox profile.",
        )
    if arguments.profile_id is None and task_v5:
        raise ProviderError(
            "invalid_request",
            safe_message="Select a sandbox profile before running this task.",
        )
    if arguments.profile_id is not None:
        from src.openship.sandboxes.profiles import (
            TaskProfileError,
            resolve_task_requirements,
            runtime_catalog,
        )

        try:
            requirements = resolve_task_requirements(
                execution, arguments.profile_id, runtime_catalog()
            )
        except TaskProfileError:
            raise ProviderError(
                "invalid_response",
                safe_message="The selected sandbox profile is no longer available.",
            ) from None
    else:
        requirements = sandbox_tool.runtime_requirements()
    workspace_conversation_id = sandbox_tool.workspace_conversation_id_for_invocation(
        invocation
    )
    if workspace_conversation_id is not None:
        requirements = requirements.model_copy(
            update={"workspace_conversation_id": workspace_conversation_id}
        )
    lineage: SourceVersionRef | None = None
    if arguments.source is not None:
        source_bytes = arguments.source.encode("utf-8")
        identity = python_task_identity(invocation, claim) if v6_boundary else {}
        if identity:
            # Production capture allocates the durable source version for this
            # exact operation before the sandbox ever sees the program.
            lineage = capture_v6_python_source(invocation, claim, source_bytes, identity)
            source = lineage.artifact
        else:
            source = capture_python_source(
                invocation, claim, invocation.operation_id, source_bytes
            )
    else:
        source = by_id.get(arguments.source_id)
        if source is None:
            raise ProviderError("invalid_response")
    try:
        inputs = tuple(
            InputFile(alias=alias, artifact=by_id[artifact_id])
            for alias, artifact_id in sorted(arguments.input_ids.items())
        )
    except KeyError:
        raise ProviderError("invalid_response") from None
    request = ExecutionRequest(
        root_run_id=claim.run_id,
        operation_id=invocation.operation_id,
        requirements=requirements,
        source=source,
        inputs=inputs,
        task_input_pins=pins,
        parameters=dict(arguments.parameters),
        outputs=tuple(
            OutputSpec(alias=alias, media_type=media, kind="data")
            for alias, media in sorted(arguments.output_media.items())
        ),
    )
    with invocation.session_factory() as db:
        files = sandbox_tool.prepare_execution(
            db, claim=claim, request=request, store=invocation.artifact_store
        )
    client = sandbox_tool.sandbox_client_factory()
    try:
        handle = await get_or_create_sandbox(
            invocation.session_factory,
            client,
            claim=claim,
            root_run_id=claim.run_id,
            requirements=request.requirements,
            workspace_store=getattr(invocation, "workspace_store", None),
        )
        mark_command_uncertain(
            invocation.session_factory,
            claim=claim,
            sandbox_id=handle.sandbox_id,
            operation_id=invocation.operation_id,
        )
        try:
            result = await client.execute(
                handle,
                request,
                files,
                control,
                diagnostics_mode="typed" if v6_boundary else "legacy",
            )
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
        # Legacy Python tool versions still expose the v1-v5 provider failure
        # contract; v6 consumes the client-owned process observation and raises
        # the backend-bound typed failure report at this boundary instead of
        # collapsing every known failure to a provider-availability error.
        if v6_boundary:
            try:
                consume_python_process_result(
                    request, result, **python_task_identity(invocation, claim)
                )
            except PythonToolFailure as failure:
                failure.source = lineage
                raise
        elif (
            result.exit_code != 0
            or result.infrastructure_error is not None
            or result.output_findings
        ):
            raise ProviderError("provider_unavailable")
        return PythonObservation(
            source=source,
            outputs=validate_outputs(request, result),
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    finally:
        await client.aclose()
