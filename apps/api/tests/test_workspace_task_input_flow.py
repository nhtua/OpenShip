from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import Integer, String, create_engine, event, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.auth.models import Base
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, ExecutionConfig
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.execution.publication import validate_workspace_result
from src.openship.providers.errors import SAFE_MESSAGES, ProviderError
from src.openship.runs.models import RunJob
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import (
    _bind_step_task_inputs,
    _selected_task_input_ids,
)
from src.openship.runs.tasks import inputs as task_inputs
from src.openship.runs.tasks.contracts import TaskAssessment, TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import (
    bind_task_inputs_for_step,
)
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
)
from src.openship.runs.tasks.state import record_verification, save_plan
from src.openship.runs.tasks.verification import verify_step, verify_task
from src.openship.workspace.factory import build_workspace_store


class _PendingBase(DeclarativeBase):
    pass


class _Pending(_PendingBase):
    __tablename__ = "pending"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    value: Mapped[str] = mapped_column(String(64), nullable=False)


@pytest.mark.parametrize(
    ("cache_mode", "read_uncommitted"),
    [("shared", 0), ("private", 1)],
)
def test_unsafe_sqlite_visibility_refused_with_actual_pending_rows(
    tmp_path, cache_mode, read_uncommitted
):
    from sqlalchemy.pool import QueuePool

    url = (
        f"sqlite:///file:{tmp_path}/shared.db?cache=shared&uri=true"
        if cache_mode == "shared"
        else f"sqlite:///{tmp_path}/private-read-uncommitted.db"
    )
    engine = create_engine(
        url,
        poolclass=QueuePool,
        connect_args={"check_same_thread": False},
    )
    if read_uncommitted:
        event.listen(
            engine,
            "connect",
            lambda connection, record: connection.execute("PRAGMA read_uncommitted=1"),
        )
    _Pending.metadata.create_all(engine)
    db = Session(engine, autoflush=False)
    try:
        committed = _Pending(value="committed")
        db.add(committed)
        db.commit()
        db.add(_Pending(value="uncommitted"))
        db.flush()
        committed.value = "pending edit"
        connection = db.connection()
        assert (
            connection.exec_driver_sql("PRAGMA read_uncommitted").scalar_one()
            == read_uncommitted
        )
        with (
            pytest.raises(HTTPException) as refused,
            task_inputs._independent_session(db),
        ):
            pytest.fail("unsafe visibility was accepted")
        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        if cache_mode == "shared":
            assert "private-cache" in refused.value.detail["error"]["message"]
        else:
            assert "read_uncommitted" in refused.value.detail["error"]["message"]
        assert db.is_active
        assert committed.value == "pending edit"
        assert db.query(_Pending.value).order_by(_Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert (
            db.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": committed.id},
            ).scalar_one()
            == "committed"
        )
        assert db.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        db.rollback()
        db.close()
        engine.dispose()


def test_custom_shared_cache_sqlite_creator_is_refused(tmp_path):
    import sqlite3

    from sqlalchemy.pool import QueuePool

    path = f"file:task8c-{uuid.uuid4()}?mode=memory&cache=shared"
    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        creator=lambda: sqlite3.connect(path, uri=True, check_same_thread=False),
    )
    _Pending.metadata.create_all(engine)
    db = Session(engine, autoflush=False)
    try:
        committed = _Pending(value="committed")
        db.add(committed)
        db.commit()
        db.add(_Pending(value="uncommitted"))
        db.flush()
        committed.value = "pending edit"
        with pytest.raises(HTTPException) as refused:
            from src.openship.runs.tasks.inputs import _independent_session

            with _independent_session(db):
                pass
        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert "private-cache" in refused.value.detail["error"]["message"]
        assert db.is_active
        assert committed.value == "pending edit"
        assert db.query(_Pending.value).order_by(_Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert (
            db.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": committed.id},
            ).scalar_one()
            == "committed"
        )
        assert db.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        db.close()
        engine.dispose()


from src.openship.sandboxes.python_tool import PythonArguments
from tests.conftest import TestSessionLocal
from tests.integration.postgres import bounded_postgres_url
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _prior_run, _v6_task
from tests.test_task_state import _identity
from tests.test_task_verification import _attempt, _publish, _store


@pytest.fixture
def flow_session_factory(request, tmp_path):
    backend = request.param
    if backend == "sqlite":
        yield TestSessionLocal
        return
    endpoint = os.environ.get("TEST_POSTGRES_URL")
    if not endpoint:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL behavior coverage")
    bounded = bounded_postgres_url(endpoint)
    parsed = make_url(bounded)
    schema = f"openship_task_input_flow_{uuid.uuid4().hex}"
    admin = create_engine(bounded)
    engine = None
    created = False
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        schema_url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        ini_path = tmp_path / "workspace-input-alembic.ini"
        api_root = Path(__file__).parents[1]
        ini_path.write_text(
            f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
            f"sqlalchemy.url = {schema_url.replace('%', '%%')}\n"
            "[loggers]\nkeys = root,sqlalchemy,alembic\n"
            "[handlers]\nkeys = console\n"
            "[formatters]\nkeys = generic\n"
            "[logger_root]\nlevel = WARN\nhandlers = console\n"
            "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
            "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
            "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
            "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
        )
        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini_path), "upgrade", "head"],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert migrated.returncode == 0, migrated.stderr
        engine = create_engine(schema_url, pool_size=4)
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        if engine is not None:
            engine.dispose()
        if created and re.fullmatch(r"openship_task_input_flow_[0-9a-f]{32}", schema):
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
def test_direct_step_input_binding_authorizes_owned_ready_artifacts_and_reloads(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        content = b"exact earlier conversation bytes"
        artifact = lane.store_artifact(content)
        artifact.originating_run_id = producer.id
        lane.db.commit()

        bindings = bind_task_inputs_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            selected_artifact_ids=(artifact.id,),
        )
        assert len(bindings) == 1
        assert bindings[0].artifact == ArtifactRef(
            id=artifact.id,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type="text/plain",
        )
        with lane.context().session_factory() as fresh:
            loaded = fresh.get(TaskInputBinding, bindings[0].id)
            assert loaded.artifact == bindings[0].artifact
    finally:
        lane.db.close()


def test_python_execute_input_ids_mapping_selects_exact_artifact():
    artifact_id = uuid.uuid4()
    arguments = PythonArguments(
        source="print('consumer')",
        input_ids={"source_alias": artifact_id},
    )
    assert _selected_task_input_ids(arguments.model_dump(mode="json")) == (artifact_id,)


def test_invalid_selected_input_id_is_a_controlled_refusal():
    with pytest.raises(ProviderError) as caught:
        _selected_task_input_ids({"input_ids": {"source_alias": "not-a-uuid"}})
    assert caught.value.code == "unsupported_capability"
    assert "task_input_selection_invalid" in caught.value.safe_message


def test_shared_connection_engine_refuses_before_owned_binding_session(
    tmp_path, monkeypatch
):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    _Pending.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"shared connection must not authorize")
        committed = _Pending(value="committed")
        lane.db.add(committed)
        lane.db.commit()
        lane.db.add(_Pending(value="uncommitted"))
        lane.db.flush()
        committed.value = "pending edit"
        with pytest.raises(HTTPException) as caught:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(artifact.id,),
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert lane.db.is_active
        assert committed.value == "pending edit"
        assert lane.db.query(_Pending.value).order_by(_Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()
        engine.dispose()


def test_direct_step_input_refusals(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        ready = lane.store_artifact(b"ready owned bytes")

        staging = lane.store_artifact(b"staging bytes")
        staging.status = "staging"
        lane.db.commit()
        with pytest.raises(HTTPException) as not_ready:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(staging.id,),
            )
        assert not_ready.value.detail["error"]["code"] == "task_input_unavailable"

        no_producer = lane.store_artifact(b"missing producer")
        no_producer.originating_run_id = None
        lane.db.commit()
        with pytest.raises(HTTPException) as missing_producer:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(no_producer.id,),
            )
        assert (
            missing_producer.value.detail["error"]["code"]
            == "task_input_producer_missing"
        )

        other_conversation = Conversation(
            user_id=lane.user.id, project_id=lane.project.id, title="foreign"
        )
        lane.db.add(other_conversation)
        lane.db.commit()
        foreign = lane.store_artifact(
            b"foreign bytes", conversation_id=other_conversation.id
        )
        with pytest.raises(HTTPException) as foreign_scope:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(foreign.id,),
            )
        assert (
            foreign_scope.value.detail["error"]["code"] == "task_input_scope_mismatch"
        )

        with pytest.raises(HTTPException) as duplicate_ids:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(ready.id, ready.id),
            )
        assert (
            duplicate_ids.value.detail["error"]["code"]
            == "task_input_selection_invalid"
        )

        for revision, selected_step in ((1, "absent-step"), (2, "analyze")):
            with pytest.raises(HTTPException) as unapproved:
                bind_task_inputs_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task.id,
                    plan_revision=revision,
                    step_id=selected_step,
                    selected_artifact_ids=(ready.id,),
                )
            assert (
                unapproved.value.detail["error"]["code"] == "task_input_step_unapproved"
            )

        uncommitted = lane.store_artifact(b"uncommitted artifact")
        uncommitted.status = "ready"
        lane.db.flush()
        # Simulate an uncommitted artifact by creating a new row in caller session
        from src.openship.artifacts.models import Artifact

        uncommitted_row = Artifact(
            id=uuid.uuid4(),
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            kind="upload",
            media_type="text/plain",
            display_name="uncommitted.txt",
            size_bytes=5,
            sha256=hashlib.sha256(b"hello").hexdigest(),
            relative_storage_key="unused",
            status="ready",
            mutability="immutable",
            source="upload",
            originating_run_id=lane.run.id,
        )
        lane.db.add(uncommitted_row)
        lane.db.flush()
        with pytest.raises(HTTPException) as invisible:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(uncommitted_row.id,),
            )
        assert invisible.value.detail["error"]["code"] == "task_input_scope_mismatch"
        lane.db.rollback()
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
def test_python_execute_admits_input_ids_directly_without_prior_workspace_read(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    try:
        task = _v6_task(lane, monkeypatch)
        task_id = task.id
        conversation_id = lane.conversation.id
        python_manifest = next(
            item for item in list_capability_manifests() if item.id == "python_execute"
        )
        python_ref = CapabilityRef(
            id=python_manifest.id,
            version=python_manifest.version,
            manifest_digest=python_manifest.manifest_digest,
        )
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan = TaskPlan.model_validate_json(plan_row.plan_json).model_copy(
            update={
                "steps": (
                    TaskStep(
                        id="consume",
                        intent="Consume the prior artifact directly",
                        capability=python_ref,
                        completion_checks=("the artifact is consumed",),
                    ),
                    TaskStep(
                        id="consume-atomic",
                        intent="Exercise atomic batch input binding",
                        capability=python_ref,
                        completion_checks=("the binding set is atomic",),
                    ),
                    TaskStep(
                        id="consume-expiry",
                        intent="Exercise lease refusal after batch flush",
                        capability=python_ref,
                        completion_checks=("expired authority is refused",),
                    ),
                    TaskStep(
                        id="consume-mixed",
                        intent="Replay and extend an existing input batch",
                        capability=python_ref,
                        completion_checks=("the exact batch is persisted",),
                    ),
                    TaskStep(
                        id="consume-deleted-task",
                        intent="Refuse a task deleted after preparation",
                        capability=python_ref,
                        completion_checks=("task deletion is a controlled refusal",),
                    ),
                    TaskStep(
                        id="consume-snapshot",
                        intent="Preserve pre-I/O task ownership",
                        capability=python_ref,
                        completion_checks=("changed task ownership is refused",),
                    ),
                    TaskStep(
                        id="consume-plan-identity",
                        intent="Reject plan identity mutation during byte I/O",
                        capability=python_ref,
                        completion_checks=("changed plan identity is refused",),
                    ),
                    TaskStep(
                        id="consume-session-epoch",
                        intent="Reject session authority mutation during byte I/O",
                        capability=python_ref,
                        completion_checks=("changed session authority is refused",),
                    ),
                ),
                "available_capabilities": (python_ref,),
            }
        )
        plan_row.plan_json = plan.model_dump_json()
        plan_row.digest = plan.digest
        task.digest = plan.digest
        lane.db.commit()

        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")

        artifact = lane.store_artifact(b"real workspace capability bytes")
        same_name_artifact = lane.store_artifact(b"different bytes, same filename")
        unrelated_artifact = lane.store_artifact(b"foreign scope or unready test")
        selected_batch_ids = (artifact.id, same_name_artifact.id)
        producer = _prior_run(lane)
        artifact.originating_run_id = producer.id
        same_name_artifact.originating_run_id = producer.id
        unrelated_artifact.originating_run_id = producer.id
        producer.execution_configuration = ExecutionConfig(
            graph_kind="tool",
            graph_version=1,
            credential_binding_refs=("producer-only-profile-pin",),
        ).model_dump_json()
        lane.db.commit()

        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(python_ref,),
            selected_artifacts=(
                ArtifactRef(
                    id=artifact.id,
                    sha256=artifact.sha256,
                    size_bytes=artifact.size_bytes,
                    media_type=artifact.media_type,
                ),
            ),
            credential_binding_refs=("consumer-only-profile-pin",),
        )
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = execution.model_dump_json()
        lane.db.commit()
        context = lane.context()
        context.execution = execution

        invocation = SimpleNamespace(
            claim=lane.claim,
            session_factory=lane.session_factory,
        )
        current_task = SimpleNamespace(task_id=task_id)

        # No prior workspace_read_file operation exists, yet python_execute binds
        # owned ready artifacts directly via _bind_step_task_inputs.
        assert lane.db.query(ToolOperation).filter_by(run_id=lane.run.id).count() == 0
        _bind_step_task_inputs(
            invocation,
            current_task,
            plan_revision=1,
            step_id="consume",
            selected_artifact_ids=_selected_task_input_ids(
                {"input_ids": {"selected_data": str(artifact.id)}}
            ),
        )
        bindings = (
            lane.db.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="consume")
            .all()
        )
        assert len(bindings) == 1
        assert bindings[0].artifact_id == artifact.id
        assert bindings[0].producer_run_id == producer.id

        # Unowned/foreign IDs project cleanly through SAFE_MESSAGES.
        with pytest.raises(ProviderError) as refused_foreign:
            _bind_step_task_inputs(
                invocation,
                current_task,
                plan_revision=1,
                step_id="consume",
                selected_artifact_ids=_selected_task_input_ids(
                    {"input_ids": {"missing": str(uuid.uuid4())}}
                ),
            )
        assert refused_foreign.value.code == "task_input_scope_mismatch"
        assert (
            refused_foreign.value.safe_message
            == SAFE_MESSAGES["task_input_scope_mismatch"]
        )

        # ToolGateway admits python_execute directly with input_ids and no workspace read.
        gateway = ToolGateway(lane.session_factory)
        operation_id, admitted_status = gateway._admit(
            lane.claim,
            context,
            "consumer:dispatch-bound-input",
            python_ref,
            {
                "source": "pass",
                "input_ids": {"consumer_data": str(artifact.id)},
            },
            (),
            {"task_id": str(task_id), "plan_revision": 1, "step_id": "consume"},
        )
        assert admitted_status == "admitted"
        admitted = lane.db.get(ToolOperation, operation_id)
        persisted_inputs = json.loads(admitted.input_artifact_refs or "[]")
        assert len(persisted_inputs) == 1
        assert persisted_inputs[0]["artifact"]["id"] == str(artifact.id)
        assert persisted_inputs[0]["pin"]["binding_id"] == str(bindings[0].id)
        assert "producer-only-profile-pin" not in (admitted.input_artifact_refs or "")
        resolved_config, resolved_manifest, _ = gateway._resolve_dispatch(
            lane.claim, context, operation_id, python_ref
        )
        assert resolved_manifest.id == "python_execute"
        assert resolved_config.credential_binding_refs == ("consumer-only-profile-pin",)

        # Atomic batch binding & replay idempotency.
        batch_bindings = bind_task_inputs_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-atomic",
            selected_artifact_ids=(same_name_artifact.id, artifact.id),
        )
        assert {b.artifact_id for b in batch_bindings} == {
            artifact.id,
            same_name_artifact.id,
        }
        replayed = bind_task_inputs_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-atomic",
            selected_artifact_ids=(same_name_artifact.id, artifact.id),
        )
        assert {b.id for b in replayed} == {b.id for b in batch_bindings}

        # Mixed replay/new batch preserves existing row and commits only new row.
        mixed_existing = bind_task_inputs_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-mixed",
            selected_artifact_ids=(artifact.id,),
        )[0]
        mixed_inserts = []

        def record_mixed_insert(_connection, _cursor, statement, *_args):
            if statement.lstrip().lower().startswith("insert into task_input_bindings"):
                mixed_inserts.append(statement)

        event.listen(lane.db.get_bind(), "before_cursor_execute", record_mixed_insert)
        try:
            mixed = bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume-mixed",
                selected_artifact_ids=(artifact.id, same_name_artifact.id),
            )
        finally:
            event.remove(
                lane.db.get_bind(), "before_cursor_execute", record_mixed_insert
            )
        assert len(mixed_inserts) == 1
        assert mixed[0].id == mixed_existing.id

        # Lease expiry before final commit rolls back the whole batch.
        expiry_inserts = []

        def expire_after_second_insert(connection, _cursor, statement, *_args):
            if (
                not statement.lstrip()
                .lower()
                .startswith("insert into task_input_bindings")
            ):
                return
            expiry_inserts.append(statement)
            if len(expiry_inserts) == 2:
                connection.execute(
                    update(RunJob)
                    .where(
                        RunJob.run_id == lane.run.id,
                        RunJob.fence == lane.claim.fence,
                    )
                    .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
                )

        event.listen(
            lane.db.get_bind(), "after_cursor_execute", expire_after_second_insert
        )
        try:
            with pytest.raises(HTTPException) as expired_batch:
                bind_task_inputs_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume-expiry",
                    selected_artifact_ids=(artifact.id, same_name_artifact.id),
                )
        finally:
            event.remove(
                lane.db.get_bind(), "after_cursor_execute", expire_after_second_insert
            )
        assert expired_batch.value.detail["error"]["code"] == "lease_lost"
        with lane.session_factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-expiry")
                .count()
                == 0
            )
        # Restore lease for subsequent checks.
        with lane.session_factory.begin() as restore_db:
            restore_db.execute(
                update(RunJob)
                .where(RunJob.run_id == lane.run.id, RunJob.fence == lane.claim.fence)
                .values(lease_until=datetime.now(UTC) + timedelta(minutes=5))
            )

        # Ownership mutation during byte verification is refused.
        original_verify = task_inputs._verify_artifact_bytes
        ownership_mutated = []

        def change_task_owner_during_read(row, reference):
            original_verify(row, reference)
            if ownership_mutated:
                return
            read_session = row._sa_instance_state.session
            with lane.session_factory.begin() as concurrent:
                concurrent.execute(
                    update(TaskRecord)
                    .where(TaskRecord.id == task_id)
                    .values(run_id=producer.id)
                )
                concurrent.execute(
                    update(TaskPlanRecord)
                    .where(TaskPlanRecord.task_id == task_id)
                    .values(run_id=producer.id)
                )
                concurrent.execute(
                    update(type(lane.run))
                    .where(type(lane.run).id == producer.id)
                    .values(session_id=lane.run.session_id)
                )
                concurrent.add(TaskRunBinding(task_id=task_id, run_id=lane.run.id))
            read_session.expire_all()
            ownership_mutated.append(True)

        monkeypatch.setattr(
            task_inputs, "_verify_artifact_bytes", change_task_owner_during_read
        )
        try:
            with pytest.raises(HTTPException) as ownership_change:
                bind_task_inputs_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume-snapshot",
                    selected_artifact_ids=(artifact.id,),
                )
        finally:
            monkeypatch.setattr(task_inputs, "_verify_artifact_bytes", original_verify)
            with lane.session_factory.begin() as concurrent:
                concurrent.query(TaskRunBinding).filter_by(
                    task_id=task_id, run_id=lane.run.id
                ).delete(synchronize_session=False)
                concurrent.execute(
                    update(TaskRecord)
                    .where(TaskRecord.id == task_id)
                    .values(run_id=lane.run.id)
                )
                concurrent.execute(
                    update(TaskPlanRecord)
                    .where(TaskPlanRecord.task_id == task_id)
                    .values(run_id=lane.run.id)
                )
                concurrent.execute(
                    update(type(lane.run))
                    .where(type(lane.run).id == producer.id)
                    .values(session_id=None)
                )
        assert ownership_change.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )

        # Stale session epoch is refused.
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .one()
        )
        session.epoch += 1
        lane.db.commit()
        with pytest.raises(HTTPException) as stale_epoch:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                selected_artifact_ids=(artifact.id,),
            )
        assert stale_epoch.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )

        # Task deleted after preparation refuses cleanly.
        session.epoch -= 1
        lane.db.commit()
        original_prepare_binding = task_inputs._bind_task_input
        prepared_count = []

        def delete_task_after_preparation(db, **kwargs):
            snapshot = original_prepare_binding(db, **kwargs)
            if kwargs.get("prepare_only"):
                prepared_count.append(True)
                if len(prepared_count) == 2:
                    with lane.session_factory.begin() as concurrent:
                        concurrent.query(type(task)).filter_by(id=task_id).delete(
                            synchronize_session=False
                        )
            return snapshot

        monkeypatch.setattr(
            task_inputs, "_bind_task_input", delete_task_after_preparation
        )
        with pytest.raises(HTTPException) as missing_task:
            bind_task_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume-deleted-task",
                selected_artifact_ids=selected_batch_ids,
            )
        assert missing_task.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )
        with lane.session_factory() as fresh:
            assert fresh.get(type(task), task_id) is None
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-deleted-task")
                .count()
                == 0
            )
    finally:
        lane.db.close()


def _seed_workspace_bytes_outside_the_quota_door(
    tmp_path, monkeypatch, lane, *, max_bytes, content_size
):
    """Put raw bytes into the conversation workspace and return their content.

    The write lands on disk without passing the store's quota door, exactly
    what a sandbox does to its bind-mounted /workspace (review C4), and the
    only way usage can cross the quota without a worker write refusing.
    """
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    monkeypatch.setattr(settings, "workspace_root", workspace_root)
    # The unbound tree (the documented ARTIFACT_ROOT-override layout) keeps
    # this test independent of any host storage identity.
    monkeypatch.setattr(settings, "artifact_root", None)
    monkeypatch.setattr(settings, "artifact_storage_id", None)
    monkeypatch.setattr(settings, "workspace_max_bytes", max_bytes)
    store = build_workspace_store()
    conv_dir = store.ensure_conversation_dir(lane.conversation.id)
    content = b"x" * content_size
    (conv_dir / "sandbox-output.bin").write_bytes(content)
    return content


def _publish_workspace_write_result(lane, content):
    operation = SimpleNamespace(
        capability_id="workspace_write_file",
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
    )
    return validate_workspace_result(
        lane.db,
        operation,
        {
            "path": "sandbox-output.bin",
            "bytes_written": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "created": True,
        },
    )


def test_over_quota_workspace_write_after_a_tool_is_logged(
    tmp_path, monkeypatch, caplog
):
    lane = Lane(tmp_path)
    try:
        content = _seed_workspace_bytes_outside_the_quota_door(
            tmp_path, monkeypatch, lane, max_bytes=256, content_size=300
        )
        with caplog.at_level(logging.WARNING):
            validated = _publish_workspace_write_result(lane, content)
        assert validated["path"] == "sandbox-output.bin"
        over_quota = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "workspace quota exceeded" in record.getMessage()
        ]
        assert len(over_quota) == 1
        message = over_quota[0].getMessage()
        assert "after tool workspace_write_file" in message
        assert f"conversation {lane.conversation.id}" in message
        assert "used 300B/1 of 256B/" in message
    finally:
        lane.db.close()


def test_workspace_write_within_quota_stays_silent_at_publication(
    tmp_path, monkeypatch, caplog
):
    lane = Lane(tmp_path)
    try:
        content = _seed_workspace_bytes_outside_the_quota_door(
            tmp_path, monkeypatch, lane, max_bytes=4096, content_size=100
        )
        with caplog.at_level(logging.WARNING):
            validated = _publish_workspace_write_result(lane, content)
        assert validated["path"] == "sandbox-output.bin"
        assert not [
            record
            for record in caplog.records
            if "workspace quota exceeded" in record.getMessage()
        ]
    finally:
        lane.db.close()


def _committed_tool_operation(db, run, user_id, manifest, *, arguments, result):
    """One committed, succeeded tool operation, seeded directly (v5 template).

    The row carries the identities verification reads - the run, the scope and
    a request/result digest pair - without replaying the gateway, so the case
    tests the verification semantics rather than the dispatch machinery.
    """
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=user_id,
        logical_call_id=f"model:0:{manifest.id}",
        capability_id=manifest.id,
        capability_version=manifest.version,
        manifest_digest=manifest.manifest_digest,
        arguments_json=json.dumps(arguments),
        arguments_digest="a" * 64,
        request_digest="e" * 64,
        input_artifact_refs="[]",
        configuration_revision="1",
        execution_bundle_digest="f" * 64,
        status="succeeded",
        result_json=json.dumps(result),
        result_digest="c" * 64,
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    return operation


def test_a_workspace_step_is_verified_only_by_the_registered_artifact(
    monkeypatch, tmp_path
):
    """Review C5: a step naming a workspace file passes only on its artifact.

    Step A seeds the full chain the register capability produces: a committed
    register operation, the published artifact bytes really stored, the bound
    attempt and the recorded verification - the task then verifies on the
    registered artifact alone. Step B is the control: the same write ran and
    committed, but the file was never registered, so the declared deliverable
    stays missing and the task stays failed. A write without a registration
    can never declare a deliverable.
    """
    store = _store(monkeypatch, tmp_path)
    register_manifest = next(
        item
        for item in list_capability_manifests()
        if item.id == "workspace_register_artifact"
    )
    write_manifest = next(
        item
        for item in list_capability_manifests()
        if item.id == "workspace_write_file"
    )
    register_ref = CapabilityRef(
        id=register_manifest.id,
        version=register_manifest.version,
        manifest_digest=register_manifest.manifest_digest,
    )
    write_ref = CapabilityRef(
        id=write_manifest.id,
        version=write_manifest.version,
        manifest_digest=write_manifest.manifest_digest,
    )
    report_bytes = b"quarter,revenue\nq1,10\n"

    def report_plan(capability):
        return TaskPlan(
            revision=1,
            intent="Write the report file and register it as the deliverable.",
            steps=(
                TaskStep(
                    id="report",
                    intent="Write out/report.csv and register it",
                    capability=capability,
                    expected_outputs=("report.csv",),
                    completion_checks=("report.csv is registered",),
                ),
            ),
            available_capabilities=(capability,),
            status="validated",
        )

    # Step A: the write ran, the file was registered, the artifact proves it.
    with TestSessionLocal() as db:
        user, _project, _conversation, run, claim = _identity(db)
        save_plan(db, claim, report_plan(register_ref), expected_revision=0)
        operation = _committed_tool_operation(
            db,
            run,
            user.id,
            register_manifest,
            arguments={"path": "out/report.csv", "display_name": "report.csv"},
            result={"status": "ready"},
        )
        artifact = _publish(
            db,
            store,
            run,
            operation,
            name="report.csv",
            media_type="text/csv",
            data=report_bytes,
        )
        operation.result_json = json.dumps(
            {
                "path": "out/report.csv",
                "artifact_id": str(artifact.id),
                "name": "report.csv",
                "media_type": "text/csv",
                "size_bytes": len(report_bytes),
                "sha256": artifact.sha256,
                "kind": "analysis_output",
                "source": "tool",
                "status": "ready",
            }
        )
        _attempt(db, claim, "report", operation)
        run_id = run.id
        artifact_sha = artifact.sha256
        db.commit()

    with TestSessionLocal() as db:
        report = verify_step(
            db,
            run_id=run_id,
            step_id="report",
            assessment=TaskAssessment(
                classification="task",
                explanation="The step registered the report file.",
                evidence_refs=(
                    "operation:" + "e" * 64,
                    f"artifact:{artifact_sha}",
                ),
                missing_information=(),
                failure="none",
            ),
        )
        assert report.passed is True, report.explanation
        assert report.missing == ()
        progress = record_verification(db, claim, step_id="report", report=report)
        assert progress.verified_steps == ("report",)
        db.commit()

    with TestSessionLocal() as db:
        task_report = verify_task(
            db,
            run_id=run_id,
            assessment=TaskAssessment(
                classification="task",
                explanation="The report file is registered.",
                evidence_refs=(f"artifact:{artifact_sha}",),
                missing_information=(),
                failure="none",
            ),
        )
        assert task_report.passed is True, task_report.explanation
        assert task_report.missing == ()
        assert task_report.evidence_refs
        assert all(
            ref.startswith(("artifact:", "operation:"))
            for ref in task_report.evidence_refs
        )

    # Step B (control): the same write committed, but nothing was registered.
    with TestSessionLocal() as db:
        user, _project, _conversation, run, claim = _identity(db)
        save_plan(db, claim, report_plan(write_ref), expected_revision=0)
        operation = _committed_tool_operation(
            db,
            run,
            user.id,
            write_manifest,
            arguments={"path": "out/report.csv", "content": report_bytes.decode()},
            result={"path": "out/report.csv", "bytes_written": len(report_bytes)},
        )
        _attempt(db, claim, "report", operation)
        run_id = run.id
        db.commit()

    with TestSessionLocal() as db:
        task_report = verify_task(
            db,
            run_id=run_id,
            assessment=TaskAssessment(
                classification="task",
                explanation="The step wrote the report file.",
                evidence_refs=(),
                missing_information=(),
                failure="none",
            ),
        )
        assert task_report.passed is False
        assert "report.csv" in task_report.missing
