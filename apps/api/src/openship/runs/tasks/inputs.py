"""Exact, task-scoped bindings for artifacts used by v6 plan steps.

Owned binding entry points check lease validity after their writes and
immediately before their controlled commit. This establishes validity at that
check, not mathematically at the commit instant.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool, QueuePool

from ...artifacts.contracts import ArtifactRef
from ...artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from ...artifacts.models import Artifact
from ...config import settings
from ...execution.admission import require_live_claim
from ...runs.models import Run
from ...runs.queue import Claim
from ...runs.sessions.models import ConversationSession
from .contracts import TaskPlan
from .models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
)
from .v6_contracts import read_canonical_plan


def _refused(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"error": {"code": code, "message": message}},
    )


def _task_input_binding_id(
    db: Session, *, task_id, plan_revision, step_id, artifact_id, purpose
):
    return (
        db.query(TaskInputBinding.id)
        .filter_by(
            task_id=task_id,
            plan_revision=plan_revision,
            step_id=step_id,
            artifact_id=artifact_id,
            purpose=purpose,
        )
        .scalar()
    )


@dataclass(frozen=True)
class _BindingSnapshot:
    run_id: uuid.UUID
    run_project_id: uuid.UUID
    run_conversation_id: uuid.UUID
    run_session_id: uuid.UUID
    task_run_id: uuid.UUID
    task_id: uuid.UUID
    task_project_id: uuid.UUID
    task_conversation_id: uuid.UUID
    session_identity: tuple[uuid.UUID, int]
    plan_identity: tuple[int, str]
    producer_run_id: uuid.UUID | None
    binding_id: uuid.UUID | None
    artifact: ArtifactRef


@contextmanager
def _independent_session(db: Session):
    """Open a read session on a physically distinct DBAPI connection."""
    engine = db.get_bind()
    if not isinstance(engine, Engine):
        raise _refused(
            "task_input_committed_read_unavailable",
            "Independent committed-evidence reads require an engine-bound session",
        )
    if type(engine.pool) not in {QueuePool, NullPool}:
        raise _refused(
            "task_input_committed_read_unavailable",
            "The configured database pool cannot guarantee distinct connections",
        )
    try:
        caller_connection = db.connection()
        evidence_connection = engine.connect()
    except SQLAlchemyTimeoutError:
        raise _refused(
            "task_input_committed_read_unavailable",
            "Timed out acquiring an independent committed-evidence connection; check pool capacity and retry",
        ) from None
    except SQLAlchemyError:
        raise _refused(
            "task_input_committed_read_unavailable",
            "Database connection acquisition failed before committed evidence could be checked; verify database availability and retry",
        ) from None
    try:
        caller_driver = caller_connection.connection.driver_connection
        evidence_driver = evidence_connection.connection.driver_connection
        if caller_driver is evidence_driver:
            raise _refused(
                "task_input_committed_read_unavailable",
                "The database pool reused the caller's uncommitted connection",
            )
        if engine.dialect.name == "sqlite":
            try:
                mode = evidence_connection.exec_driver_sql(
                    "PRAGMA read_uncommitted"
                ).scalar_one()
                database_list = (
                    evidence_connection.exec_driver_sql("PRAGMA database_list")
                    .mappings()
                    .all()
                )
                main_database = next(
                    (
                        entry["file"]
                        for entry in database_list
                        if entry["name"] == "main"
                    ),
                    None,
                )
                creator = getattr(engine.pool, "_creator", None)
                creator_known = (
                    creator is not None
                    and getattr(creator, "__name__", None) == "connect"
                    and "sqlalchemy" in getattr(creator, "__module__", "")
                )
                if (
                    mode
                    or not creator_known
                    or not main_database
                    or (engine.url.query.get("cache") == "shared")
                ):
                    raise _refused(
                        "task_input_committed_read_unavailable",
                        "SQLite committed-evidence reads require a verified private-cache file connection and PRAGMA read_uncommitted=0",
                    )
            except HTTPException:
                raise
            except SQLAlchemyError:
                raise _refused(
                    "task_input_committed_read_unavailable",
                    "Could not establish SQLite committed-read visibility guarantees",
                ) from None
        elif engine.dialect.name == "postgresql":
            try:
                isolation = evidence_connection.exec_driver_sql(
                    "SHOW transaction_isolation"
                ).scalar_one()
                if isolation not in {
                    "read committed",
                    "repeatable read",
                    "serializable",
                }:
                    raise _refused(
                        "task_input_committed_read_unavailable",
                        "PostgreSQL evidence reads require READ COMMITTED or stronger isolation",
                    )
            except HTTPException:
                raise
            except SQLAlchemyError:
                raise _refused(
                    "task_input_committed_read_unavailable",
                    "Could not establish PostgreSQL committed-read isolation",
                ) from None
        else:
            raise _refused(
                "task_input_committed_read_unavailable",
                "Committed-evidence visibility is not verified for this database dialect",
            )
        with Session(bind=evidence_connection, autoflush=False) as evidence_db:
            yield evidence_db
    finally:
        evidence_connection.close()


def _verify_artifact_bytes(row: Artifact, reference: ArtifactRef) -> None:
    """Verify stored bytes outside a database lock/transactional row lock."""
    store = LocalArtifactStore(settings.artifact_root, settings.artifact_storage_id)
    try:
        with store.open_verified(row) as stream:
            digest = hashlib.sha256()
            size = 0
            while chunk := stream.read(64 * 1024):
                digest.update(chunk)
                size += len(chunk)
    except ArtifactStorageError as exc:
        message = str(exc)
        if (
            "changed" in message
            or "digest" in message
            or "size does not match" in message
        ):
            raise _refused(
                "task_input_digest_changed",
                "The stored task input no longer matches its approved digest",
            ) from None
        raise _refused(
            "task_input_bytes_unavailable",
            "The exact task input bytes are unavailable",
        ) from None
    except OSError:
        raise _refused(
            "task_input_bytes_unavailable",
            "The exact task input bytes are unavailable",
        ) from None
    if digest.hexdigest() != reference.sha256 or size != reference.size_bytes:
        raise _refused(
            "task_input_digest_changed",
            "The stored task input no longer matches its approved digest",
        )


def require_current_plan_step(
    db: Session,
    *,
    task: TaskRecord,
    plan_revision: int,
    step_id: str,
    lock: bool = False,
) -> TaskRecord:
    """Require an exact step from the task's current, persisted validated plan."""
    task_query = (
        db.query(TaskRecord).filter(TaskRecord.id == task.id).populate_existing()
    )
    if lock:
        task_query = task_query.with_for_update()
    task = task_query.one_or_none()
    if task is None:
        raise _refused("task_input_step_unapproved", "The task is unavailable")
    if task.graph_version != 6 or task.status not in {
        "planned",
        "running",
        "waiting",
        "verification_pending",
    }:
        raise _refused(
            "task_input_authority_changed",
            "The task is no longer eligible to receive inputs",
        )
    if plan_revision != task.current_revision:
        raise _refused(
            "task_input_step_unapproved",
            "Task inputs must target a step in the current validated plan",
        )
    plan_query = (
        db.query(TaskPlanRecord)
        .filter(
            TaskPlanRecord.task_id == task.id,
            TaskPlanRecord.revision == task.current_revision,
        )
        .populate_existing()
    )
    if lock:
        plan_query = plan_query.with_for_update()
    row = plan_query.one_or_none()
    # D10 successor admission: a successor run re-publishing the current plan
    # revision carries that revision on ITS OWN run_id, not the task's root
    # ``run_id``. Authorize it through the maintained ``TaskRunBinding`` lineage
    # instead of rejecting any ``run_id`` that is not the root: an unbound run
    # (a foreign plan row) still refuses.
    plan_run_bound = row is not None and (
        row.run_id == task.run_id
        or db.query(TaskRunBinding)
        .filter_by(task_id=task.id, run_id=row.run_id)
        .one_or_none()
        is not None
    )
    if (
        row is None
        or not plan_run_bound
        or row.status != "validated"
        or row.digest != task.digest
    ):
        raise _refused(
            "task_input_step_unapproved",
            "The current task plan is not validated",
        )
    # The one canonical executable plan: a v6 row is read through the
    # integrity-checked canonical reader, so the row's ``digest`` must be the
    # SHA-256 of exactly the bytes its ``plan_json`` carries - matching the row
    # digest to the task digest alone would not establish that either names the
    # stored bytes. A row from the maintained v5 era keeps its own checks
    # (``status``/``digest`` on the plan object) for the manual callers that
    # still use that contract.
    plan = read_canonical_plan(row)
    if plan is not None:
        era_checks = True
    else:
        try:
            legacy = TaskPlan.model_validate_json(row.plan_json)
        except ValueError:
            legacy = None
        era_checks = (
            legacy is not None
            and legacy.status == "validated"
            and legacy.digest == row.digest
        )
        plan = legacy
    if plan is None or not era_checks or plan.revision != row.revision or step_id not in {
        step.id for step in plan.steps
    }:
        raise _refused(
            "task_input_step_unapproved",
            "Task input step is not in the current validated plan",
        )
    return task


def bind_task_input(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    plan_revision: int,
    step_id: str,
    artifact: ArtifactRef,
    purpose: str,
) -> TaskInputBinding:
    """Bind one exact, verified artifact in an owned transaction.

    The caller's transaction boundary is preserved: nothing is committed or
    rolled back on ``db``. The row is written and committed on a physically
    distinct connection so the durable binding is evidence for the
    verification door even when the caller's transaction later fails.
    """
    engine = db.get_bind()
    with Session(bind=engine, expire_on_commit=False) as owned_db:
        try:
            binding = _bind_task_input(
                owned_db,
                claim=claim,
                task_id=task_id,
                plan_revision=plan_revision,
                step_id=step_id,
                artifact=artifact,
                purpose=purpose,
                bytes_verified=False,
            )
            from ...execution.admission import require_live_claim_at_db_clock

            require_live_claim_at_db_clock(owned_db, claim)
            owned_db.commit()
        except Exception:
            owned_db.rollback()
            raise
    return binding


def _bind_task_input(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    plan_revision: int,
    step_id: str,
    artifact: ArtifactRef,
    purpose: str,
    bytes_verified: bool,
    prepare_only: bool = False,
    snapshot: _BindingSnapshot | None = None,
) -> TaskInputBinding | _BindingSnapshot:
    """Bind an exact, verified artifact to one v6 task step."""
    if not isinstance(artifact, ArtifactRef):
        raise _refused(
            "task_input_reference_required",
            "Bind an exact artifact reference, not a filename",
        )
    if purpose != "data":
        raise _refused(
            "task_source_approval_required",
            "Source use requires a separate current approval",
        )
    if plan_revision < 1 or not step_id or len(step_id) > 64:
        raise _refused(
            "task_input_binding_invalid", "Task input binding identity is invalid"
        )
    if not settings.planning_v2_enabled:
        raise _refused("planning_v2_disabled", "Planning v2 task inputs are disabled")
    if snapshot is None:
        from ...execution.admission import require_live_claim

        run = require_live_claim(db, claim, lock=False)
        initial_session = db.get(ConversationSession, run.session_id)
        if initial_session is None:
            raise _refused(
                "task_input_authority_changed",
                "The active conversation session no longer authorizes this task input",
            )
        pre_io_session_identity = (initial_session.id, initial_session.epoch)
        task = db.get(TaskRecord, task_id)
        if (
            task is None
            or run.kind != "chat"
            or task.graph_version != 6
            or task.project_id != run.project_id
            or task.conversation_id != run.conversation_id
        ):
            raise _refused(
                "task_input_scope_mismatch",
                "Task input is outside the current task scope",
            )
        require_current_plan_step(
            db, task=task, plan_revision=plan_revision, step_id=step_id
        )
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=plan_revision)
            .one()
        )
        pre_io_plan_identity = (plan_row.revision, plan_row.digest)
        run_project_id = run.project_id
        run_conversation_id = run.conversation_id
        run_session_id = run.session_id
        expected_run_id = run.id
        expected_task_run_id = task.run_id
        task_project_id = task.project_id
        task_conversation_id = task.conversation_id
        run_binding = (
            db.query(TaskRunBinding).filter_by(run_id=run.id, task_id=task.id).first()
        )
        if task.run_id != run.id and run_binding is None:
            raise _refused("task_input_scope_mismatch", "Run is not bound to this task")

        row = (
            db.query(Artifact)
            .filter(Artifact.id == artifact.id)
            .populate_existing()
            .first()
        )
        if (
            row is None
            or row.project_id != run.project_id
            or row.conversation_id != run.conversation_id
        ):
            raise _refused(
                "task_input_scope_mismatch",
                "Artifact is outside the current conversation",
            )
        actual = ArtifactRef(
            id=row.id,
            sha256=row.sha256,
            size_bytes=row.size_bytes,
            media_type=row.media_type,
        )
        if row.status != "ready" or row.mutability != "immutable":
            raise _refused(
                "task_input_unavailable", "The exact task input is not ready"
            )
        if row.sha256 == "0" * 64:
            raise _refused(
                "task_input_digest_changed",
                "The task input digest is unverified",
            )
        if actual != artifact:
            raise _refused(
                "task_input_digest_changed",
                "Artifact metadata changed since it was read",
            )
        producer_run_id = row.originating_run_id
        if producer_run_id is None:
            raise _refused(
                "task_input_producer_missing",
                "The task input has no producer run and is incomplete",
            )
        producer = db.get(Run, producer_run_id)
        if producer is None:
            # The pinned producer Run row is gone: a deleted producer is a
            # missing authority, not an artifact whose reference changed.
            raise _refused(
                "task_input_producer_missing",
                "The task input has no producer run and is incomplete",
            )
        if (
            producer.project_id != run.project_id
            or producer.conversation_id != run.conversation_id
        ):
            raise _refused(
                "task_input_scope_mismatch",
                "Artifact producer is outside the current conversation",
            )
        pre_io_binding_id = _task_input_binding_id(
            db,
            task_id=task.id,
            plan_revision=plan_revision,
            step_id=step_id,
            artifact_id=artifact.id,
            purpose=purpose,
        )
        if not bytes_verified:
            before_read_binding_id = _task_input_binding_id(
                db,
                task_id=task_id,
                plan_revision=plan_revision,
                step_id=step_id,
                artifact_id=artifact.id,
                purpose=purpose,
            )
            if (
                pre_io_binding_id is not None
                and before_read_binding_id != pre_io_binding_id
            ):
                raise _refused(
                    "task_input_authority_changed",
                    "The task input binding was revoked before its bytes were verified",
                )
            _verify_artifact_bytes(row, artifact)
        if prepare_only:
            return _BindingSnapshot(
                run_id=expected_run_id,
                run_project_id=run_project_id,
                run_conversation_id=run_conversation_id,
                run_session_id=run_session_id,
                task_run_id=expected_task_run_id,
                task_id=task_id,
                task_project_id=task_project_id,
                task_conversation_id=task_conversation_id,
                session_identity=pre_io_session_identity,
                plan_identity=pre_io_plan_identity,
                producer_run_id=producer_run_id,
                binding_id=pre_io_binding_id,
                artifact=artifact,
            )
    else:
        run_project_id = snapshot.run_project_id
        run_conversation_id = snapshot.run_conversation_id
        expected_run_id = snapshot.run_id
        expected_task_run_id = snapshot.task_run_id
        run_session_id = snapshot.run_session_id
        task_project_id = snapshot.task_project_id
        task_conversation_id = snapshot.task_conversation_id
        pre_io_session_identity = snapshot.session_identity
        pre_io_plan_identity = snapshot.plan_identity
        producer_run_id = snapshot.producer_run_id
        pre_io_binding_id = snapshot.binding_id
        artifact = snapshot.artifact

    # Recheck mutable authority after byte I/O; no database lock spans storage I/O.
    from ...runs.sessions.admission import SessionAdmissionError, lock_session_claim

    # The scope/session locks can be acquired incrementally. Even if admission
    # fails partway through, this transaction must not perform more storage I/O.
    try:
        current_session, current_run, _ = lock_session_claim(db, claim=claim)
    except SessionAdmissionError as exc:
        if str(exc) == "claim lease is expired":
            raise _refused(
                "lease_lost", "The worker lease expired before task input binding"
            ) from None
        raise _refused(
            "task_input_authority_changed",
            "The active conversation session no longer authorizes this task input",
        ) from None
    if (current_session.id, current_session.epoch) != pre_io_session_identity:
        raise _refused(
            "task_input_authority_changed",
            "The active conversation session changed while the input was being verified",
        )
    current_task_record = db.get(TaskRecord, task_id)
    if current_task_record is None:
        raise _refused(
            "task_input_authority_changed",
            "The task is unavailable while task input authority is being revalidated",
        )
    current_task = require_current_plan_step(
        db,
        task=current_task_record,
        plan_revision=plan_revision,
        step_id=step_id,
        lock=True,
    )
    if (
        current_run.id != expected_run_id
        or current_run.project_id != run_project_id
        or current_run.conversation_id != run_conversation_id
        or current_run.session_id != run_session_id
    ):
        raise _refused(
            "task_input_authority_changed",
            "The active run changed while the input was being verified",
        )
    current_plan = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=current_task.id, revision=plan_revision)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    current_binding = (
        db.query(TaskRunBinding)
        .filter_by(run_id=current_run.id, task_id=task_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if current_task.run_id != current_run.id and current_binding is None:
        raise _refused(
            "task_input_authority_changed",
            "The active run is no longer bound to this task",
        )
    origin = (
        db.query(Run).filter(Run.id == current_task.run_id).populate_existing().first()
    )
    if (
        origin is None
        or current_task.run_id != expected_task_run_id
        or origin.session_id != current_run.session_id
        or current_session.id != current_run.session_id
        or current_task.project_id != current_run.project_id
        or current_task.conversation_id != current_run.conversation_id
        or current_task.project_id != task_project_id
        or current_task.conversation_id != task_conversation_id
    ):
        raise _refused(
            "task_input_authority_changed",
            "The task no longer belongs to the active conversation session",
        )
    if (
        current_plan is None
        or (current_plan.revision, current_plan.digest) != pre_io_plan_identity
    ):
        raise _refused(
            "task_input_authority_changed",
            "The validated task plan changed while the input was being bound",
        )
    # Lock the binding before the artifact consistently with staging, which
    # revalidates binding pins before locking their artifact rows.
    existing = (
        db.query(TaskInputBinding)
        .filter_by(
            task_id=task_id,
            plan_revision=plan_revision,
            step_id=step_id,
            artifact_id=artifact.id,
            purpose=purpose,
        )
        .populate_existing()
        .with_for_update()
        .first()
    )
    if pre_io_binding_id is not None and (
        existing is None or existing.id != pre_io_binding_id
    ):
        raise _refused(
            "task_input_authority_changed",
            "The task input binding was revoked while its bytes were being verified",
        )
    current = (
        db.query(Artifact)
        .filter(Artifact.id == artifact.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if (
        current_run.project_id != run_project_id
        or current_run.conversation_id != run_conversation_id
        or current is None
        or current.status != "ready"
        or current.mutability != "immutable"
        or current.sha256 == "0" * 64
        or current.project_id != run_project_id
        or current.conversation_id != run_conversation_id
        or current.sha256 != artifact.sha256
        or current.size_bytes != artifact.size_bytes
        or current.media_type != artifact.media_type
        or current.originating_run_id != producer_run_id
    ):
        raise _refused(
            "task_input_changed", "Task input changed while it was being bound"
        )

    from ...execution.admission import require_live_claim_at_db_clock

    if existing is not None:
        if existing.producer_run_id is None or producer_run_id is None:
            raise _refused(
                "task_input_producer_missing",
                "The task input binding has no producer run and is incomplete",
            )
        if (
            existing.artifact_sha256 != artifact.sha256
            or existing.plan_id != current_plan.id
            or existing.plan_digest != current_plan.digest
            or existing.session_id != current_session.id
            or existing.session_epoch != current_session.epoch
            or existing.producer_run_id != producer_run_id
        ):
            raise _refused(
                "task_input_authority_changed",
                "The task input binding pins different current authority",
            )
        if (
            existing.artifact_size_bytes != artifact.size_bytes
            or existing.artifact_media_type != artifact.media_type
            or existing.artifact is None
        ):
            raise _refused(
                "task_input_reference_changed", "Bound artifact reference changed"
            )
        # This establishes validity at the replay decision, not at an
        # arbitrary later caller commit or dispatch.
        require_live_claim_at_db_clock(db, claim)
        existing.artifact = artifact
        return existing
    # The lease query must precede constructing/attaching the row because
    # assigning its artifact relationship can cascade it into the session.
    require_live_claim_at_db_clock(db, claim)
    binding = TaskInputBinding(
        task_id=task_id,
        plan_revision=plan_revision,
        plan_id=current_plan.id,
        plan_digest=current_plan.digest,
        session_id=current_session.id,
        session_epoch=current_session.epoch,
        step_id=step_id,
        artifact_id=artifact.id,
        producer_run_id=producer_run_id,
        purpose=purpose,
        artifact_sha256=artifact.sha256,
        artifact_size_bytes=artifact.size_bytes,
        artifact_media_type=artifact.media_type,
    )
    binding.artifact = artifact
    db.add(binding)
    db.flush()
    return binding


def _select_owned_artifacts(
    committed_db: Session,
    run: Run,
    selected_artifact_ids: tuple[uuid.UUID, ...],
) -> tuple[ArtifactRef, ...]:
    """Resolve committed ready artifact references owned by the current scope."""
    rows = {
        row.id: row
        for row in committed_db.query(Artifact)
        .filter(Artifact.id.in_(selected_artifact_ids))
        .all()
    }
    selected: list[ArtifactRef] = []
    for artifact_id in selected_artifact_ids:
        row = rows.get(artifact_id)
        if (
            row is None
            or row.project_id != run.project_id
            or row.conversation_id != run.conversation_id
        ):
            raise _refused(
                "task_input_scope_mismatch",
                "Artifact is outside the current conversation",
            )
        if row.status != "ready" or row.mutability != "immutable":
            raise _refused(
                "task_input_unavailable", "The exact task input is not ready"
            )
        if row.sha256 == "0" * 64:
            raise _refused(
                "task_input_digest_changed",
                "The task input digest is unverified",
            )
        selected.append(
            ArtifactRef(
                id=row.id,
                sha256=row.sha256,
                size_bytes=row.size_bytes,
                media_type=row.media_type,
            )
        )
    return tuple(selected)


def bind_task_inputs_for_step(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    plan_revision: int,
    step_id: str,
    selected_artifact_ids: tuple[uuid.UUID, ...],
) -> tuple[TaskInputBinding, ...]:
    """Select and bind owned ready step artifact inputs in one transaction."""
    if not selected_artifact_ids:
        return ()
    if len(set(selected_artifact_ids)) != len(selected_artifact_ids):
        raise _refused(
            "task_input_selection_invalid", "Selected task input IDs must be unique"
        )
    with _independent_session(db) as committed_db:
        run = require_live_claim(committed_db, claim, lock=False)
        selected = _select_owned_artifacts(committed_db, run, selected_artifact_ids)
    engine = db.get_bind()
    prepared = []
    for reference in sorted(selected, key=lambda item: item.id.int):
        with Session(bind=engine, expire_on_commit=False) as prepare_db:
            snapshot = _bind_task_input(
                prepare_db,
                claim=claim,
                task_id=task_id,
                plan_revision=plan_revision,
                step_id=step_id,
                artifact=reference,
                purpose="data",
                bytes_verified=False,
                prepare_only=True,
            )
            prepared.append((reference, snapshot))
    prepared_by_id = {reference.id: snapshot for reference, snapshot in prepared}
    with Session(bind=engine, expire_on_commit=False) as owned_db:
        try:
            bound_by_artifact = {}
            for reference in sorted(selected, key=lambda item: item.id.int):
                bound_by_artifact[reference.id] = _bind_task_input(
                    owned_db,
                    claim=claim,
                    task_id=task_id,
                    plan_revision=plan_revision,
                    step_id=step_id,
                    artifact=reference,
                    purpose="data",
                    bytes_verified=True,
                    snapshot=prepared_by_id[reference.id],
                )
            bindings = tuple(
                bound_by_artifact[reference.id] for reference in selected
            )
            from ...execution.admission import require_live_claim_at_db_clock

            require_live_claim_at_db_clock(owned_db, claim)
            owned_db.commit()
            return bindings
        except Exception:
            owned_db.rollback()
            raise
