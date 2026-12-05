from __future__ import annotations

import runpy
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import Base, User
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    consume_repair_cycle_grant,
)
from src.openship.runs.tasks.v6_state import (
    TaskCycleError,
    bind_task_run,
    task_for_run,
    validate_attempt_cycle,
)
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal


@contextmanager
def _foreign_key_session():
    import src.openship.database.models  # noqa: F401

    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    try:
        with sessionmaker(bind=engine)() as db:
            yield db
    finally:
        engine.dispose()


def _identity(db, *, graph_version: int = 6):
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"bindings_{suffix}",
        email=f"bindings_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"bindings {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="bindings"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="running",
        kind="chat",
        graph_version=graph_version,
    )
    db.add(run)
    db.flush()
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=graph_version,
    )
    db.add(task)
    db.commit()
    return user, project, conversation, run, task


def _operation(db, run: Run, user: User):
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=user.id,
        logical_call_id=f"model:0:call:{uuid.uuid4().hex[:12]}",
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        arguments_json="{}",
        arguments_digest="d" * 64,
        request_digest="e" * 64,
        input_artifact_refs="[]",
        configuration_revision="1",
        execution_bundle_digest="f" * 64,
        status="succeeded",
        result_json='{"ok":true}',
        result_digest="c" * 64,
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    return operation


def test_successor_resolves_same_task():
    with TestSessionLocal() as db:
        _, project, conversation, origin, task = _identity(db)
        origin.status = "completed"
        db.flush()
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
        )
        db.add(successor)
        db.flush()

        binding = bind_task_run(db, task_id=task.id, run_id=successor.id)
        db.commit()

        assert binding.task_id == task.id
        assert task_for_run(db, origin.id).id == task.id
        assert task_for_run(db, successor.id).id == task.id
        assert db.get(TaskRecord, task.id).run_id == origin.id


def test_binding_is_idempotent_and_run_is_unique():
    with TestSessionLocal() as db:
        _, project, conversation, origin, task = _identity(db)
        origin.status = "completed"
        _, _, _, other_origin, other_task = _identity(db)
        other_origin.status = "completed"
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
        )
        db.add(successor)
        db.flush()

        first = bind_task_run(db, task_id=task.id, run_id=successor.id)
        duplicate = bind_task_run(db, task_id=task.id, run_id=successor.id)
        assert duplicate.id == first.id

        with pytest.raises(ValueError, match="already bound"):
            bind_task_run(db, task_id=other_task.id, run_id=successor.id)
        db.rollback()
        _, _, _, v5_run, v5_task = _identity(db, graph_version=5)
        with pytest.raises(ValueError, match="v6 task"):
            bind_task_run(db, task_id=v5_task.id, run_id=v5_run.id)


def test_v6_attempt_four_requires_new_cycle():
    with pytest.raises(TaskCycleError, match="pinned total"):
        validate_attempt_cycle(
            attempt_ordinal=4, cycle_ordinal=1, total_attempts=3, grant_id=None
        )

    with pytest.raises(TaskCycleError, match="grant"):
        validate_attempt_cycle(
            attempt_ordinal=4, cycle_ordinal=2, total_attempts=3, grant_id=None
        )
    # Task 15C closes this seam: naming a grant is what the cycle authority
    # admits (spec P3), so the "grant authority is not implemented" refusal for
    # an ungranted non-initial cycle moves to the durable ledger door below.
    with TestSessionLocal() as db:
        user, _, _, run, task = _identity(db)
        operation = _operation(db, run, user)
        grant_id = uuid.uuid4()
        initial_cycle = TaskRepairCycle(
            task_id=task.id, ordinal=1, total_attempts=3, status="exhausted"
        )
        repaired_cycle = TaskRepairCycle(
            task_id=task.id,
            ordinal=2,
            total_attempts=3,
            grant_id=grant_id,
            status="active",
        )
        db.add_all((initial_cycle, repaired_cycle))
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=run.id,
                plan_revision=1,
                step_id="inspect",
                ordinal=4,
                graph_version=6,
                cycle_id=repaired_cycle.id,
                cycle_ordinal=2,
                status="succeeded",
                operation_id=operation.id,
            )
        )
        db.commit()

        # The moved pin: the authority admits the grant-bearing shape (15C P3),
        # and the durable ledger door keeps the refusal for a cycle no grant
        # names, so an attempt still cannot open an ungranted repair cycle.
        validate_attempt_cycle(
            attempt_ordinal=4, cycle_ordinal=2, total_attempts=3, grant_id=uuid.uuid4()
        )
        with pytest.raises(TaskDecisionError, match="no unconsumed repair-cycle grant") as ungranted:
            consume_repair_cycle_grant(
                db,
                task_id=task.id,
                cycle_ordinal=2,
                grant_id=uuid.uuid4(),
                attempt_ordinal=4,
                now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            )
        assert ungranted.value.code == "cycle_grant_unavailable"


def test_multiple_attempts_per_cycle_use_task_step_global_ordinal():
    with TestSessionLocal() as db:
        user, _, _, run, task = _identity(db)
        first_operation = _operation(db, run, user)
        second_operation = _operation(db, run, user)
        cycle = TaskRepairCycle(
            task_id=task.id, ordinal=1, total_attempts=3, status="active"
        )
        db.add(cycle)
        db.flush()
        for ordinal, operation in ((1, first_operation), (2, second_operation)):
            db.add(
                TaskStepAttempt(
                    task_id=task.id,
                    run_id=run.id,
                    plan_revision=1,
                    step_id="inspect",
                    ordinal=ordinal,
                    graph_version=6,
                    cycle_id=cycle.id,
                    cycle_ordinal=1,
                    status="succeeded",
                    operation_id=operation.id,
                )
            )
        db.commit()
        assert (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id, step_id="inspect")
            .count()
            == 2
        )

        duplicate_operation = _operation(db, run, user)
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=run.id,
                plan_revision=1,
                step_id="inspect",
                ordinal=2,
                graph_version=6,
                cycle_id=cycle.id,
                cycle_ordinal=1,
                status="succeeded",
                operation_id=duplicate_operation.id,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_v5_attempt_limit_still_holds():
    """The still-registered v5 constraint rejects ordinals above its bound."""
    with TestSessionLocal() as db:
        user, _, _, run, task = _identity(db, graph_version=5)
        operation = _operation(db, run, user)
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=run.id,
                plan_revision=1,
                step_id="inspect",
                ordinal=4,
                status="succeeded",
                operation_id=operation.id,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_v6_plan_revision_is_unique_per_task():
    with TestSessionLocal() as db:
        _, project, conversation, origin, task = _identity(db)
        origin.status = "completed"
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
        )
        db.add(successor)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=origin.id,
                revision=1,
                digest="a" * 64,
                plan_json="{}",
            )
        )
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=successor.id,
                revision=1,
                digest="b" * 64,
                plan_json="{}",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_input_binding_binds_exact_artifact_digest_and_rejects_duplicate_identity():
    with _foreign_key_session() as db:
        assert db.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        artifact_fk = db.connection().exec_driver_sql(
            "PRAGMA foreign_key_list(task_input_bindings)"
        ).all()
        assert {
            (row[2], row[3], row[4]) for row in artifact_fk
        } >= {
            ("artifacts", "artifact_id", "id"),
            ("artifacts", "artifact_sha256", "sha256"),
        }
        _, project, conversation, run, task = _identity(db)
        operation = _operation(db, run, db.get(User, task.initiator_id))
        artifact = Artifact(
            project_id=project.id,
            conversation_id=conversation.id,
            originating_run_id=run.id,
            originating_operation_id=operation.id,
            kind="analysis_output",
            media_type="text/plain",
            display_name="source.txt",
            size_bytes=1,
            sha256="1" * 64,
            relative_storage_key=f"bindings/{uuid.uuid4().hex}",
            status="ready",
            source="tool",
        )
        db.add(artifact)
        db.flush()
        binding = TaskInputBinding(
            task_id=task.id,
            plan_revision=1,
            step_id="inspect",
            artifact_id=artifact.id,
            producer_run_id=run.id,
            purpose="source",
            artifact_sha256=artifact.sha256,
        )
        db.add(binding)
        db.commit()
        assert binding.artifact_sha256 == artifact.sha256

        db.add(
            TaskInputBinding(
                task_id=task.id,
                plan_revision=1,
                step_id="inspect",
                artifact_id=artifact.id,
                producer_run_id=run.id,
                purpose="source",
                artifact_sha256=artifact.sha256,
            )
        )
        with pytest.raises(IntegrityError, match="UNIQUE"):
            db.commit()

        db.rollback()
        db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
        assert db.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        db.add(
            TaskInputBinding(
                task_id=task.id,
                plan_revision=1,
                step_id="other",
                artifact_id=artifact.id,
                producer_run_id=run.id,
                purpose="source",
                artifact_sha256="2" * 64,
            )
        )
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            db.commit()
        db.rollback()


def test_repair_cycle_requires_grant_after_initial():
    with TestSessionLocal() as db:
        _, _, _, _, task = _identity(db)
        db.add(
            TaskRepairCycle(
                task_id=task.id, ordinal=1, total_attempts=3, status="active"
            )
        )
        db.commit()

        db.add(
            TaskRepairCycle(
                task_id=task.id, ordinal=2, total_attempts=3, status="active"
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


class _LegacyBase(DeclarativeBase):
    pass


class _LegacyTask(_LegacyBase):
    __tablename__ = "task_records"
    id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column()
    project_id: Mapped[str] = mapped_column()
    conversation_id: Mapped[str] = mapped_column()
    initiator_id: Mapped[str] = mapped_column()


class _LegacyAttempt(_LegacyBase):
    __tablename__ = "task_step_attempts"
    id: Mapped[str] = mapped_column(primary_key=True)
    task_id: Mapped[str] = mapped_column()
    run_id: Mapped[str] = mapped_column()
    plan_revision: Mapped[int] = mapped_column()
    step_id: Mapped[str] = mapped_column()
    ordinal: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column()
    operation_id: Mapped[str] = mapped_column()


def test_migration_preserves_v5_rows(tmp_path):
    api_root = Path(__file__).parents[1]
    db_path = tmp_path / "v5-preservation.db"
    ini_path = tmp_path / "alembic.ini"
    ini_path.write_text(
        f"""[alembic]
script_location = {api_root / "alembic"}
sqlalchemy.url = sqlite:///{db_path}
[loggers]
keys = root,sqlalchemy,alembic
[handlers]
keys = console
[formatters]
keys = generic
[logger_root]
level = WARN
handlers =
[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine
[logger_alembic]
level = WARN
handlers =
qualname = alembic
[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
[formatter_generic]
format = %(message)s
"""
    )

    def alembic(*args: str):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini_path), *args],
            cwd=api_root,
            env={
                "PYTHONPATH": str(api_root / "src"),
                "ALEMBIC_CONFIG": str(ini_path),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    assert alembic("upgrade", "planning039").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    task_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    conversation_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    operation_id = str(uuid.uuid4())
    # Seed the required parent rows and legacy task records using SQLAlchemy ORM.
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, username, email, password_hash) "
                "VALUES (:id, 'preserve-v5', 'preserve-v5@example.test', 'hash')"
            ),
            {"id": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO projects (id, owner_user_id, name) "
                "VALUES (:id, :owner, 'preserve-v5')"
            ),
            {"id": project_id, "owner": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO conversations (id, user_id, project_id, title) "
                "VALUES (:id, :user, :project, 'preserve-v5')"
            ),
            {"id": conversation_id, "user": user_id, "project": project_id},
        )
        connection.execute(
            text(
                "INSERT INTO runs (id, conversation_id, project_id, status) "
                "VALUES (:id, :conversation, :project, 'completed')"
            ),
            {"id": run_id, "conversation": conversation_id, "project": project_id},
        )
        connection.execute(
            text(
                "INSERT INTO tool_operations (id, run_id, project_id, conversation_id, "
                "principal_id, logical_call_id, capability_id, capability_version, "
                "manifest_digest, arguments_json, arguments_digest, request_digest, "
                "input_artifact_refs, configuration_revision, execution_bundle_digest, "
                "status, output_artifact_ids) VALUES (:id, :run, :project, :conversation, "
                ":user, 'legacy-call', 'python_execute', '1.0.0', :manifest, '{}', :args, "
                ":request, '[]', '1', :bundle, 'succeeded', '[]')"
            ),
            {
                "id": operation_id,
                "run": run_id,
                "project": project_id,
                "conversation": conversation_id,
                "user": user_id,
                "manifest": "b" * 64,
                "args": "d" * 64,
                "request": "e" * 64,
                "bundle": "f" * 64,
            },
        )
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        task = _LegacyTask(
            id=task_id,
            run_id=run_id,
            project_id=project_id,
            conversation_id=conversation_id,
            initiator_id=user_id,
        )
        db.add(task)
        db.flush()
        db.add(
            _LegacyAttempt(
                id=str(uuid.uuid4()),
                task_id=task_id,
                run_id=run_id,
                plan_revision=1,
                step_id="inspect",
                ordinal=3,
                status="succeeded",
                operation_id=operation_id,
            )
        )
        db.commit()

    artifact_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    series_id = str(uuid.uuid4())
    source_digest = "a" * 64
    at_040 = alembic("upgrade", "planning040")
    assert at_040.returncode == 0, at_040.stderr
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO artifacts (id, project_id, conversation_id, originating_run_id, "
                "originating_operation_id, kind, media_type, display_name, size_bytes, sha256, "
                "relative_storage_key, status, mutability, source, reserved_bytes) "
                "VALUES (:id, :project, :conversation, :run, :operation, 'upload', "
                "'text/plain', 'legacy-input.txt', 8, :digest, 'migration/source/legacy', "
                "'ready', 'immutable', 'generated', 0)"
            ),
            {
                "id": artifact_id,
                "project": project_id,
                "conversation": conversation_id,
                "run": run_id,
                "operation": operation_id,
                "digest": source_digest,
            },
        )
        connection.execute(
            text(
                "INSERT INTO task_input_bindings "
                "(id, task_id, plan_revision, step_id, artifact_id, producer_run_id, purpose, "
                "artifact_sha256) "
                "VALUES (:id, :task, 1, 'inspect', :artifact, :run, 'data', :digest)"
            ),
            {
                "id": str(uuid.uuid4()),
                "task": task_id,
                "artifact": artifact_id,
                "run": run_id,
                "digest": source_digest,
            },
        )

    at_041 = alembic("upgrade", "planning041")
    assert at_041.returncode == 0, at_041.stderr
    parent_id, child_id, parent_series_id, child_operation_id = (
        str(uuid.uuid4()) for _ in range(4)
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO tool_operations "
                "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                "capability_id, capability_version, manifest_digest, arguments_json, "
                "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                "execution_bundle_digest, status, output_artifact_ids) "
                "SELECT :id, run_id, project_id, conversation_id, principal_id, :call, "
                "capability_id, capability_version, manifest_digest, arguments_json, "
                "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                "execution_bundle_digest, status, output_artifact_ids FROM tool_operations "
                "WHERE id=:existing"
            ),
            {
                "id": child_operation_id,
                "call": "migration-child",
                "existing": operation_id,
            },
        )
        for row_id, row_series, row_operation, parent in (
            (parent_id, parent_series_id, operation_id, None),
            (child_id, parent_series_id, child_operation_id, parent_id),
        ):
            connection.execute(
                text(
                    "INSERT INTO python_source_versions "
                    "(id, series_id, task_id, step_id, version, source_sha256, "
                    "capture_state, parent_source_id, originating_operation_id, reason_digest) "
                    "VALUES (:id, :series, :task, 'legacy-chain', :version, :digest, "
                    "'capturing', :parent, :operation, :reason)"
                ),
                {
                    "id": row_id,
                    "series": row_series,
                    "task": task_id,
                    "version": 1 if parent is None else 2,
                    "digest": "a" * 64,
                    "parent": parent,
                    "operation": row_operation,
                    "reason": "b" * 64,
                },
            )
    rejected_parent = alembic("upgrade", "planning042")
    assert rejected_parent.returncode != 0
    assert "existing rows violate" in rejected_parent.stderr
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT COUNT(*) FROM python_source_versions WHERE id IN (:parent, :child)"),
            {"parent": parent_id, "child": child_id},
        ).scalar_one() == 2
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM python_source_versions WHERE id=:id"), {"id": child_id}
        )
        connection.execute(
            text("DELETE FROM python_source_versions WHERE id=:id"), {"id": parent_id}
        )
    upgraded = alembic("upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.connect() as connection:
        task = connection.execute(
            text("SELECT graph_version FROM task_records WHERE id=:id"),
            {"id": task_id},
        ).scalar_one()
        attempt = connection.execute(
            text("SELECT graph_version, ordinal FROM task_step_attempts WHERE task_id=:id"),
            {"id": task_id},
        ).one()
    assert task == 5
    assert attempt.graph_version == 5
    assert attempt.ordinal == 3
    with engine.begin() as connection:
        assert connection.execute(
            text(
                "SELECT artifact_size_bytes, artifact_media_type "
                "FROM task_input_bindings LIMIT 1"
            )
        ).one() == (None, None)
        assert connection.execute(
            text(
                "SELECT source_version_id, diagnostic_artifact_id, diagnostic_digest "
                "FROM task_step_attempts WHERE task_id=:id"
            ),
            {"id": task_id},
        ).one() == (None, None, None)
        connection.execute(
            text(
                "INSERT INTO python_source_series (series_id, task_id, step_id) "
                "VALUES (:series, :task, 'inspect')"
            ),
            {"series": series_id, "task": task_id},
        )
        connection.execute(
            text(
                "INSERT INTO python_source_versions "
                "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                "originating_operation_id, reason_digest) "
                "VALUES (:id, :series, :task, 'inspect', 1, :digest, 'ready', :artifact, "
                ":digest, 8, 'text/plain', :operation, :reason)"
            ),
            {
                "id": source_id,
                "series": series_id,
                "task": task_id,
                "digest": source_digest,
                "artifact": artifact_id,
                "operation": operation_id,
                "reason": "b" * 64,
            },
        )
        connection.execute(
            text(
                "UPDATE task_step_attempts SET source_version_id=:source, "
                "diagnostic_artifact_id=:artifact, diagnostic_digest=:digest WHERE task_id=:task"
            ),
            {
                "source": source_id,
                "artifact": artifact_id,
                "digest": source_digest,
                "task": task_id,
            },
        )
        with (
            pytest.raises(
                SQLAlchemyError,
                match="task input authority pins are immutable",
            ),
            connection.begin_nested(),
        ):
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET artifact_size_bytes=8, "
                    "artifact_media_type='text/plain' WHERE artifact_id=:artifact"
                ),
                {"artifact": artifact_id},
            )

    def insert_source_candidate(
        *,
        source_task=task_id,
        step="inspect",
        version=2,
        series=series_id,
        source_hash=source_digest,
        artifact_hash=source_digest,
        artifact_size=8,
        parent=None,
    ):
        candidate_id = str(uuid.uuid4())
        candidate_operation = str(uuid.uuid4())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO tool_operations "
                    "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                    "capability_id, capability_version, manifest_digest, arguments_json, "
                    "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                    "execution_bundle_digest, status, output_artifact_ids) "
                    "VALUES (:id, :run, :project, :conversation, :user, :call, 'python_execute', "
                    "'1.0.0', :digest, '{}', :digest, :digest, '[]', '1', :digest, "
                    "'running', '[]')"
                ),
                {
                    "id": candidate_operation,
                    "run": run_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "user": user_id,
                    "call": f"sqlite-source-{candidate_id}",
                    "digest": "c" * 64,
                },
            )
            if connection.execute(
                text("SELECT 1 FROM python_source_series WHERE series_id=:series"),
                {"series": series},
            ).first() is None:
                connection.execute(
                    text(
                        "INSERT INTO python_source_series "
                        "(series_id, task_id, step_id) VALUES (:series, :task, :step)"
                    ),
                    {"series": series, "task": source_task, "step": step},
                )
            connection.execute(
                text(
                    "INSERT INTO python_source_versions "
                    "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                    "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                    "parent_source_id, originating_operation_id, reason_digest) "
                    "VALUES (:id, :series, :task, :step, :version, :source_hash, 'ready', "
                    ":artifact, :artifact_hash, :size, 'text/plain', :parent, :operation, :reason)"
                ),
                {
                    "id": candidate_id,
                    "series": series,
                    "task": source_task,
                    "step": step,
                    "version": version,
                    "source_hash": source_hash,
                    "artifact": artifact_id,
                    "artifact_hash": artifact_hash,
                    "size": artifact_size,
                    "parent": parent,
                    "operation": candidate_operation,
                    "reason": "c" * 64,
                },
            )

    with pytest.raises(IntegrityError):
        insert_source_candidate(artifact_size=None)
    with pytest.raises(IntegrityError):
        insert_source_candidate(source_hash="f" * 64)
    with pytest.raises(IntegrityError):
        insert_source_candidate(series=str(uuid.uuid4()))
    with pytest.raises(IntegrityError):
        insert_source_candidate(step="other-step", version=2)
    other_run_id, other_task_id = str(uuid.uuid4()), str(uuid.uuid4())
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO runs (id, conversation_id, project_id, status) "
                "VALUES (:id, :conversation, :project, 'completed')"
            ),
            {
                "id": other_run_id,
                "conversation": conversation_id,
                "project": project_id,
            },
        )
        connection.execute(
            text(
                "INSERT INTO task_records "
                "(id, run_id, project_id, conversation_id, initiator_id) "
                "VALUES (:id, :run, :project, :conversation, :user)"
            ),
            {
                "id": other_task_id,
                "run": other_run_id,
                "project": project_id,
                "conversation": conversation_id,
                "user": user_id,
            },
        )
    with pytest.raises(IntegrityError):
        insert_source_candidate(
            source_task=other_task_id,
            step="other-step",
            version=1,
            series=str(uuid.uuid4()),
            parent=source_id,
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text("UPDATE python_source_versions SET reason_digest=:reason WHERE id=:id"),
            {"reason": "d" * 64, "id": source_id},
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text("DELETE FROM python_source_versions WHERE id=:id"),
            {"id": source_id},
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text("UPDATE python_source_series SET step_id='changed' WHERE series_id=:id"),
            {"id": series_id},
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text("DELETE FROM python_source_series WHERE series_id=:id"),
            {"id": series_id},
        )

    hardened_downgrade = alembic("downgrade", "planning041")
    assert hardened_downgrade.returncode == 0, hardened_downgrade.stderr
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT id, series_id, task_id, step_id, artifact_size_bytes "
                "FROM python_source_versions WHERE id=:id"
            ),
            {"id": source_id},
        ).one() == (
            source_id,
            series_id,
            task_id,
            "inspect",
            8,
        )
    refused = alembic("downgrade", "planning040")
    assert refused.returncode != 0
    assert "refusing to downgrade" in refused.stderr.lower()
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT source_version_id FROM task_step_attempts WHERE task_id=:task"),
            {"task": task_id},
        ).scalar_one() == source_id
        assert connection.execute(
            text(
                "SELECT artifact_size_bytes, artifact_media_type "
                "FROM task_input_bindings LIMIT 1"
            )
        ).one() == (None, None)
    reupgraded = alembic("upgrade", "planning042")
    assert reupgraded.returncode == 0
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT task_id, step_id FROM python_source_series "
                "WHERE series_id=:series"
            ),
            {"series": series_id},
        ).one() == (task_id, "inspect")
    standalone_series_id = str(uuid.uuid4())
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO python_source_series (series_id, task_id, step_id) "
                "VALUES (:series, :task, 'standalone')"
            ),
            {"series": standalone_series_id, "task": task_id},
        )
    migration_downgrade = runpy.run_path(
        str(api_root / "alembic/versions/042_harden_python_source_lineage.py")
    )["downgrade"]
    preflight_entered = Event()
    release_preflight = Event()
    insert_reached_sql = Event()
    allow_insert_sql = Event()

    @event.listens_for(engine, "before_cursor_execute")
    def pause_preflight(_connection, _cursor, statement, _parameters, _context, _many):
        if "SELECT COUNT(*) FROM python_source_series series" in statement:
            preflight_entered.set()
            assert release_preflight.wait(timeout=10)
        if "INSERT INTO python_source_series" in statement:
            insert_reached_sql.set()
            assert allow_insert_sql.wait(timeout=10)

    def downgrade():
        try:
            with (
                engine.connect() as connection,
                connection.begin(),
                Operations.context(MigrationContext.configure(connection)),
            ):
                migration_downgrade()
        except RuntimeError as exc:
            return str(exc)
        return None

    concurrent_series_id = str(uuid.uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        downgrade_result = pool.submit(downgrade)
        assert preflight_entered.wait(timeout=10)

        def insert_mapping():
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO python_source_series (series_id, task_id, step_id) "
                        "VALUES (:series, :task, 'concurrent')"
                    ),
                    {"series": concurrent_series_id, "task": task_id},
                )

        insert_result = pool.submit(insert_mapping)
        assert insert_reached_sql.wait(timeout=10)
        allow_insert_sql.set()
        with pytest.raises(TimeoutError):
            insert_result.result(timeout=0.2)
        release_preflight.set()
        assert "source series mappings" in downgrade_result.result(timeout=10)
        insert_result.result(timeout=10)

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == "planning042"
        assert connection.execute(
            text("SELECT COUNT(*) FROM python_source_series WHERE series_id IN (:one, :two)"),
            {"one": standalone_series_id, "two": concurrent_series_id},
        ).scalar_one() == 2
        assert connection.execute(
            text(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' "
                "AND name IN ('ck_python_source_series_immutable_delete', "
                "'ck_python_source_immutable_delete')"
            )
        ).scalar_one() == 2
    engine.dispose()
