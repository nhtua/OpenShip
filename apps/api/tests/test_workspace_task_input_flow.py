from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.auth.models import Base
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, ExecutionConfig
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.execution.publication import ToolPublicationError
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import SAFE_MESSAGES, ProviderError
from src.openship.runs.models import RunJob
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import (
    _bind_workspace_inputs_for_step,
    _selected_task_input_ids,
)
from src.openship.runs.tasks import inputs as task_inputs
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import (
    bind_task_input,
    bind_workspace_read_input,
    bind_workspace_reads_for_step,
)
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)


@pytest.mark.parametrize(
    ("cache_mode", "read_uncommitted"),
    [("shared", 0), ("private", 1)],
)
def test_unsafe_sqlite_visibility_refused_with_actual_pending_rows(
    tmp_path, cache_mode, read_uncommitted
):
    from sqlalchemy.pool import QueuePool

    from tests.test_task_input_committed_read_pool import Pending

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
    Pending.metadata.create_all(engine)
    db = Session(engine, autoflush=False)
    try:
        committed = Pending(value="committed")
        db.add(committed)
        db.commit()
        db.add(Pending(value="uncommitted"))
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
        assert db.query(Pending.value).order_by(Pending.id).all() == [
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

    from tests.test_task_input_committed_read_pool import Pending

    path = f"file:task8c-{uuid.uuid4()}?mode=memory&cache=shared"
    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        creator=lambda: sqlite3.connect(path, uri=True, check_same_thread=False),
    )
    Pending.metadata.create_all(engine)
    db = Session(engine, autoflush=False)
    try:
        committed = Pending(value="committed")
        db.add(committed)
        db.commit()
        db.add(Pending(value="uncommitted"))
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
        assert db.query(Pending.value).order_by(Pending.id).all() == [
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


async def _publish_read_with_attempt(
    lane, task, artifact, monkeypatch, *, step_id="read", ordinal=1
):
    read_manifest = next(
        item for item in list_capability_manifests() if item.id == "workspace_read_file"
    )
    read_ref = CapabilityRef(
        id=read_manifest.id,
        version=read_manifest.version,
        manifest_digest=read_manifest.manifest_digest,
    )
    execution = ExecutionConfig(
        graph_kind="chat", graph_version=6, allowed_capabilities=(read_ref,)
    )
    lane.run.kind = "chat"
    lane.run.graph_version = 6
    lane.run.execution_configuration = execution.model_dump_json()
    lane.db.commit()
    monkeypatch.setattr(
        settings,
        "tool_enabled_ids",
        "workspace_read_file",
    )
    context = lane.context()
    context.execution = execution
    published = await ToolGateway(lane.session_factory).execute_tool(
        claim=lane.claim,
        context=context,
        logical_call_id=f"test:{step_id}:{ordinal}",
        ref=read_ref,
        arguments={"artifact_id": str(artifact.id), "offset": 0, "max_bytes": 4096},
        control=InvocationControl(),
    )
    assert published.status == "succeeded"
    lane.db.add(
        TaskStepAttempt(
            task_id=task.id,
            run_id=lane.run.id,
            plan_revision=1,
            step_id=step_id,
            ordinal=ordinal,
            graph_version=6,
            status="succeeded",
            operation_id=published.operation_id,
        )
    )
    lane.db.commit()
    operation = lane.db.get(ToolOperation, published.operation_id)
    return operation, read_ref


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_committed_workspace_read_binds_exact_artifact_and_reloads(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        content = b"exact earlier conversation bytes"
        artifact = lane.store_artifact(content)
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _read_ref = await _publish_read_with_attempt(
            lane, task, artifact, monkeypatch
        )

        binding = bind_workspace_read_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            operation_id=operation.id,
        )
        assert binding.artifact == ArtifactRef(
            id=artifact.id,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type="text/plain",
        )
        lane.db.commit()
        with lane.context().session_factory() as fresh:
            loaded = fresh.get(TaskInputBinding, binding.id)
            assert loaded.artifact == binding.artifact
    finally:
        lane.db.close()


def test_single_operation_binding_requires_succeeded_step_attempt(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        artifact = lane.store_artifact(b"unlinked evidence")
        content_digest = hashlib.sha256(b"unlinked evidence").hexdigest()
        result = {
            "workspace_id": str(uuid.uuid4()),
            "artifact_id": str(artifact.id),
            "version_id": str(artifact.id),
            "sha256": content_digest,
            "media_type": "text/plain",
            "size_bytes": len(b"unlinked evidence"),
            "offset": 0,
            "content": "unlinked evidence",
            "next_offset": None,
        }
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="unlinked-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json=json.dumps({"artifact_id": str(artifact.id), "offset": 0}),
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=json.dumps(result),
            result_digest=hashlib.sha256(json.dumps(result).encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )

        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        assert lane.db.get(ToolOperation, operation.id).status == "succeeded"
        assert lane.db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_single_operation_refuses_if_unlinked_read_succeeds_after_selection(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    selection_decided = threading.Event()
    transition_committed = threading.Event()
    thread_errors = []
    writer = None
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"pending publication result")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _ = await _publish_read_with_attempt(
            lane, task, artifact, monkeypatch
        )
        lane.db.query(TaskStepAttempt).filter_by(
            task_id=task.id, operation_id=operation.id
        ).delete()
        operation.status = "running"
        lane.db.commit()

        def mark_operation_succeeded():
            try:
                if not selection_decided.wait(5):
                    raise TimeoutError("selection did not finish")
                with lane.session_factory.begin() as concurrent:
                    current = concurrent.get(ToolOperation, operation.id)
                    current.status = "succeeded"
                transition_committed.set()
            except (TimeoutError, SQLAlchemyError) as exc:
                thread_errors.append(exc)
                transition_committed.set()

        writer = threading.Thread(target=mark_operation_succeeded, daemon=True)
        writer.start()
        original_require = task_inputs._require_selected_workspace_read_origin

        def synchronize_after_selection(db, **kwargs):
            try:
                return original_require(db, **kwargs)
            finally:
                selection_decided.set()
                if not transition_committed.wait(5):
                    raise TimeoutError("committed status transition did not finish")

        monkeypatch.setattr(
            task_inputs,
            "_require_selected_workspace_read_origin",
            synchronize_after_selection,
        )
        binder_calls = []
        original_binder = task_inputs._bind_workspace_read_input

        def record_binder(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_binder(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", record_binder)
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_incomplete"
        )
        assert binder_calls == []
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        assert lane.db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        with lane.session_factory() as committed:
            assert committed.get(ToolOperation, operation.id).status == "succeeded"
        assert not thread_errors
    finally:
        selection_decided.set()
        if writer is not None:
            writer.join(timeout=5)
            assert not writer.is_alive()
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_single_operation_pins_reference_across_selection_and_bind(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    selection_complete = threading.Event()
    replacement_committed = threading.Event()
    thread_errors = []
    writer = None
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        selected_content = b"selected result"
        replacement_content = b"replacement result"
        selected_artifact = lane.store_artifact(selected_content)
        replacement_artifact = lane.store_artifact(replacement_content)
        selected_artifact.originating_run_id = producer.id
        replacement_artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _ = await _publish_read_with_attempt(
            lane, task, selected_artifact, monkeypatch
        )
        replacement_result = json.loads(operation.result_json)
        replacement_result.update(
            artifact_id=str(replacement_artifact.id),
            version_id=str(replacement_artifact.id),
            sha256=replacement_artifact.sha256,
            media_type=replacement_artifact.media_type,
            size_bytes=replacement_artifact.size_bytes,
            content=replacement_content.decode(),
        )
        replacement_result_json = json.dumps(replacement_result)

        def replace_committed_result():
            try:
                if not selection_complete.wait(5):
                    raise TimeoutError("selection did not finish")
                with lane.session_factory.begin() as concurrent:
                    current = concurrent.get(ToolOperation, operation.id)
                    current.result_json = replacement_result_json
                    current.result_digest = hashlib.sha256(
                        replacement_result_json.encode()
                    ).hexdigest()
                    current.arguments_json = json.dumps(
                        {"artifact_id": str(replacement_artifact.id), "offset": 0}
                    )
                replacement_committed.set()
            except (TimeoutError, SQLAlchemyError) as exc:
                thread_errors.append(exc)
                replacement_committed.set()

        writer = threading.Thread(target=replace_committed_result, daemon=True)
        writer.start()
        original_require = task_inputs._require_selected_workspace_read_origin

        def synchronize_after_selection(db, **kwargs):
            selected_reference = original_require(db, **kwargs)
            selection_complete.set()
            if not replacement_committed.wait(5):
                raise TimeoutError("committed reference replacement did not finish")
            return selected_reference

        monkeypatch.setattr(
            task_inputs,
            "_require_selected_workspace_read_origin",
            synchronize_after_selection,
        )
        binder_calls = []
        original_binder = task_inputs._bind_workspace_read_input

        def record_binder(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_binder(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", record_binder)
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_changed"
        )
        assert binder_calls == [operation.id]
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        with lane.session_factory() as committed:
            persisted = committed.get(ToolOperation, operation.id)
            assert persisted.status == "succeeded"
            assert persisted.result_json == replacement_result_json
            assert (
                persisted.result_digest
                == hashlib.sha256(replacement_result_json.encode()).hexdigest()
            )
            assert persisted.arguments_json == json.dumps(
                {"artifact_id": str(replacement_artifact.id), "offset": 0}
            )
            assert (
                committed.query(TaskStepAttempt)
                .filter_by(task_id=task.id, operation_id=operation.id)
                .count()
                == 1
            )
        assert not thread_errors
    finally:
        selection_complete.set()
        if writer is not None:
            writer.join(timeout=5)
            assert not writer.is_alive()
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_single_operation_absent_read_published_after_selection_refuses(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    selection_complete = threading.Event()
    publication_committed = threading.Event()
    thread_errors = []
    writer = None
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"publish after absent selection")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _ = await _publish_read_with_attempt(
            lane, task, artifact, monkeypatch
        )
        operation_values = {
            column.name: getattr(operation, column.name)
            for column in ToolOperation.__table__.columns
        }
        lane.db.query(TaskStepAttempt).filter_by(
            task_id=task.id, operation_id=operation.id
        ).delete()
        lane.db.delete(operation)
        lane.db.commit()

        def publish_after_selection():
            try:
                if not selection_complete.wait(5):
                    raise TimeoutError("selection did not finish")
                with lane.session_factory.begin() as concurrent:
                    concurrent.add(ToolOperation(**operation_values))
                publication_committed.set()
            except (TimeoutError, SQLAlchemyError) as exc:
                thread_errors.append(exc)
                publication_committed.set()

        writer = threading.Thread(target=publish_after_selection, daemon=True)
        writer.start()
        original_require = task_inputs._require_selected_workspace_read_origin

        def synchronize_after_selection(db, **kwargs):
            try:
                return original_require(db, **kwargs)
            finally:
                selection_complete.set()
                if not publication_committed.wait(5):
                    raise TimeoutError("operation publication did not finish")

        monkeypatch.setattr(
            task_inputs,
            "_require_selected_workspace_read_origin",
            synchronize_after_selection,
        )
        binder_calls = []
        original_binder = task_inputs._bind_workspace_read_input

        def record_binder(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_binder(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", record_binder)
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert binder_calls == []
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        with lane.session_factory() as committed:
            published = committed.get(ToolOperation, operation.id)
            assert published.status == "succeeded"
            assert published.result_json == operation_values["result_json"]
            assert (
                committed.query(TaskStepAttempt)
                .filter_by(task_id=task.id, operation_id=operation.id)
                .count()
                == 0
            )
        assert not thread_errors
    finally:
        selection_complete.set()
        if writer is not None:
            writer.join(timeout=5)
            assert not writer.is_alive()
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_kind", ("capability", "scope"))
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_single_operation_corrected_after_invalid_selection_refuses(
    tmp_path, monkeypatch, invalid_kind, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    selection_complete = threading.Event()
    correction_committed = threading.Event()
    thread_errors = []
    writer = None
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"correct after invalid selection")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _ = await _publish_read_with_attempt(
            lane, task, artifact, monkeypatch
        )
        lane.db.query(TaskStepAttempt).filter_by(
            task_id=task.id, operation_id=operation.id
        ).delete()
        if invalid_kind == "capability":
            operation.capability_id = "python_execute"
        else:
            operation.project_id = producer.project_id
            operation.conversation_id = producer.conversation_id
            operation.run_id = producer.id
        lane.db.commit()

        def correct_after_selection():
            try:
                if not selection_complete.wait(5):
                    raise TimeoutError("selection did not finish")
                with lane.session_factory.begin() as concurrent:
                    current = concurrent.get(ToolOperation, operation.id)
                    current.capability_id = "workspace_read_file"
                    current.project_id = lane.project.id
                    current.conversation_id = lane.conversation.id
                    current.run_id = lane.run.id
                correction_committed.set()
            except (TimeoutError, SQLAlchemyError) as exc:
                thread_errors.append(exc)
                correction_committed.set()

        writer = threading.Thread(target=correct_after_selection, daemon=True)
        writer.start()
        original_require = task_inputs._require_selected_workspace_read_origin

        def synchronize_after_selection(db, **kwargs):
            try:
                return original_require(db, **kwargs)
            finally:
                selection_complete.set()
                if not correction_committed.wait(5):
                    raise TimeoutError("operation correction did not finish")

        monkeypatch.setattr(
            task_inputs,
            "_require_selected_workspace_read_origin",
            synchronize_after_selection,
        )
        binder_calls = []
        original_binder = task_inputs._bind_workspace_read_input

        def record_binder(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_binder(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", record_binder)
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert binder_calls == []
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        with lane.session_factory() as committed:
            corrected = committed.get(ToolOperation, operation.id)
            assert corrected.capability_id == "workspace_read_file"
            assert corrected.project_id == lane.project.id
            assert corrected.conversation_id == lane.conversation.id
            assert corrected.run_id == lane.run.id
            assert (
                committed.query(TaskStepAttempt)
                .filter_by(task_id=task.id, operation_id=operation.id)
                .count()
                == 0
            )
        assert not thread_errors
    finally:
        selection_complete.set()
        if writer is not None:
            writer.join(timeout=5)
            assert not writer.is_alive()
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_single_operation_no_result_attached_after_selection_refuses(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    selection_complete = threading.Event()
    result_committed = threading.Event()
    thread_errors = []
    writer = None
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"result attached after selection")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation, _ = await _publish_read_with_attempt(
            lane, task, artifact, monkeypatch
        )
        original_result = operation.result_json
        original_digest = operation.result_digest
        lane.db.query(TaskStepAttempt).filter_by(
            task_id=task.id, operation_id=operation.id
        ).delete()
        operation.result_json = None
        operation.result_digest = None
        lane.db.commit()

        def attach_result_after_selection():
            try:
                if not selection_complete.wait(5):
                    raise TimeoutError("selection did not finish")
                with lane.session_factory.begin() as concurrent:
                    current = concurrent.get(ToolOperation, operation.id)
                    current.result_json = original_result
                    current.result_digest = original_digest
                result_committed.set()
            except (TimeoutError, SQLAlchemyError) as exc:
                thread_errors.append(exc)
                result_committed.set()

        writer = threading.Thread(target=attach_result_after_selection, daemon=True)
        writer.start()
        original_require = task_inputs._require_selected_workspace_read_origin

        def synchronize_after_selection(db, **kwargs):
            try:
                return original_require(db, **kwargs)
            finally:
                selection_complete.set()
                if not result_committed.wait(5):
                    raise TimeoutError("result attachment did not finish")

        monkeypatch.setattr(
            task_inputs,
            "_require_selected_workspace_read_origin",
            synchronize_after_selection,
        )
        binder_calls = []
        original_binder = task_inputs._bind_workspace_read_input

        def record_binder(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_binder(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", record_binder)
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert binder_calls == []
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        with lane.session_factory() as committed:
            published = committed.get(ToolOperation, operation.id)
            assert published.status == "succeeded"
            assert published.result_json == original_result
            assert published.result_digest == original_digest
            assert (
                committed.query(TaskStepAttempt)
                .filter_by(task_id=task.id, operation_id=operation.id)
                .count()
                == 0
            )
        assert not thread_errors
    finally:
        selection_complete.set()
        if writer is not None:
            writer.join(timeout=5)
            assert not writer.is_alive()
        lane.db.close()


def test_plan_change_during_artifact_io_refuses_without_binding(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"plan identity must remain pinned")
        artifact.originating_run_id = producer.id
        lane.db.commit()

        from src.openship.runs.tasks import inputs

        def change_plan_during_io(_row, _reference):
            changed = TaskPlan(
                revision=1,
                intent="A different plan was validated during artifact I/O.",
                steps=(
                    TaskStep(
                        id="analyze",
                        intent="Analyze the selected data.",
                        completion_checks=("Produce a verified analysis.",),
                    ),
                ),
                status="validated",
            )
            persisted_task = lane.db.get(type(task), task.id)
            plan_row = (
                lane.db.query(TaskPlanRecord)
                .filter_by(task_id=task.id, revision=1)
                .one()
            )
            persisted_task.digest = changed.digest
            plan_row.digest = changed.digest
            plan_row.plan_json = changed.model_dump_json()
            lane.db.commit()

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", change_plan_during_io)
        with pytest.raises(HTTPException) as caught:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ArtifactRef(
                    id=artifact.id,
                    sha256=artifact.sha256,
                    size_bytes=artifact.size_bytes,
                    media_type=artifact.media_type,
                ),
                purpose="data",
            )

        assert caught.value.detail["error"]["code"] == ("task_input_authority_changed")
        assert "plan changed" in caught.value.detail["error"]["message"]
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_workspace_input_refuses_non_read_operation(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="committed-not-a-read",
            capability_id="python_execute",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json="{}",
            result_digest=hashlib.sha256(b"{}").hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
    finally:
        lane.db.close()


def test_missing_workspace_read_operation_has_required_origin_refusal(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=uuid.uuid4(),
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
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


def test_connection_bound_session_refuses_without_independent_commit_boundary(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        engine = lane.db.get_bind()
        from tests.test_task_input_committed_read_pool import Pending

        Pending.__table__.create(engine, checkfirst=True)
        committed = Pending(value="committed")
        lane.db.add(committed)
        lane.db.commit()
        with (
            engine.connect() as connection,
            Session(bind=connection, autoflush=False) as bound_db,
        ):
            bound_db.add(Pending(value="uncommitted"))
            bound_db.flush()
            committed_in_session = bound_db.get(Pending, committed.id)
            committed_in_session.value = "pending edit"
            with pytest.raises(HTTPException) as caught:
                bind_workspace_read_input(
                    bound_db,
                    claim=lane.claim,
                    task_id=task.id,
                    plan_revision=1,
                    step_id="analyze",
                    operation_id=uuid.uuid4(),
                )
            assert bound_db.is_active
            assert committed_in_session.value == "pending edit"
            assert bound_db.query(Pending.value).order_by(Pending.id).all() == [
                ("committed",),
                ("uncommitted",),
            ]
            assert (
                bound_db.execute(
                    text("SELECT value FROM pending WHERE id = :id"),
                    {"id": committed.id},
                ).scalar_one()
                == "committed"
            )
            assert bound_db.execute(text("SELECT 1")).scalar_one() == 1
        assert caught.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_shared_connection_engine_refuses_before_owned_binding_session(
    tmp_path, monkeypatch
):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    from tests.test_task_input_committed_read_pool import Pending

    Pending.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"shared connection must not authorize")
        committed = Pending(value="committed")
        lane.db.add(committed)
        lane.db.commit()
        lane.db.add(Pending(value="uncommitted"))
        lane.db.flush()
        committed.value = "pending edit"
        with pytest.raises(HTTPException) as caught:
            bind_workspace_reads_for_step(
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
        assert lane.db.query(Pending.value).order_by(Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert (
            lane.db.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": committed.id},
            ).scalar_one()
            == "committed"
        )
        assert lane.db.execute(text("SELECT 1")).scalar_one() == 1
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_uncommitted_workspace_read_operation_is_not_publication_evidence(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"valid unpublished result bytes")
        result = json.dumps(
            {
                "workspace_id": str(uuid.uuid4()),
                "artifact_id": str(artifact.id),
                "version_id": str(artifact.id),
                "sha256": artifact.sha256,
                "media_type": artifact.media_type,
                "size_bytes": artifact.size_bytes,
                "offset": 0,
                "content": "valid unpublished result bytes",
                "next_offset": None,
            }
        )
        arguments = json.dumps({"artifact_id": str(artifact.id), "offset": 0})
        pending = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="pending-workspace-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json=arguments,
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=result,
            result_digest=hashlib.sha256(result.encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(pending)
        lane.db.flush()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=pending.id,
            )

        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_uncommitted"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.rollback()
        lane.db.close()


def test_shared_connection_pool_refuses_uncommitted_valid_workspace_read(
    tmp_path, monkeypatch
):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"valid shared-pool publication bytes")
        result = json.dumps(
            {
                "workspace_id": str(uuid.uuid4()),
                "artifact_id": str(artifact.id),
                "version_id": str(artifact.id),
                "sha256": artifact.sha256,
                "media_type": artifact.media_type,
                "size_bytes": artifact.size_bytes,
                "offset": 0,
                "content": "valid shared-pool publication bytes",
                "next_offset": None,
            }
        )
        pending = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="shared-pool-uncommitted-valid-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json=json.dumps({"artifact_id": str(artifact.id), "offset": 0}),
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=result,
            result_digest=hashlib.sha256(result.encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(pending)
        lane.db.flush()
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=pending.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        assert lane.db.query(ToolOperation).filter_by(id=pending.id).one() is not None
    finally:
        lane.db.rollback()
        lane.db.close()
        engine.dispose()


def test_non_object_workspace_read_arguments_are_a_controlled_refusal(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        result = json.dumps(
            {
                "workspace_id": str(uuid.uuid4()),
                "artifact_id": str(uuid.uuid4()),
                "version_id": str(uuid.uuid4()),
                "sha256": "e" * 64,
                "media_type": "text/plain",
                "size_bytes": 1,
                "offset": 0,
                "content": "x",
                "next_offset": None,
            }
        )
        # Keep the identity pair aligned so the malformed non-object arguments
        # are the actual reason for refusal.
        result_payload = json.loads(result)
        result_payload["version_id"] = result_payload["artifact_id"]
        result = json.dumps(result_payload)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="list-workspace-arguments",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="[]",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=result,
            result_digest=hashlib.sha256(result.encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.flush()
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="read",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=operation.id,
            )
        )
        lane.db.commit()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
        operation.arguments_json = json.dumps(
            {"artifact_id": result_payload["artifact_id"], "offset": 0}
        )
        operation.result_json = "[]"
        operation.result_digest = hashlib.sha256(b"[]").hexdigest()
        lane.db.commit()
        with pytest.raises(HTTPException) as non_object_result:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert non_object_result.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_foreign_scope_workspace_read_operation_is_refused(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    foreign = Lane(tmp_path / "foreign")
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=foreign.run.id,
            project_id=foreign.project.id,
            conversation_id=foreign.conversation.id,
            principal_id=foreign.user.id,
            logical_call_id="foreign-workspace-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json="{}",
            result_digest=hashlib.sha256(b"{}").hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()
        foreign.db.close()


def test_filename_only_workspace_selection_is_refused(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id="same-name.txt",
            )
        assert caught.value.detail["error"]["code"] == ("task_input_reference_required")
    finally:
        lane.db.close()


def test_absent_committed_workspace_result_is_a_controlled_refusal(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="workspace-read-without-result",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=None,
            result_digest=None,
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.flush()
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="read",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=operation.id,
            )
        )
        lane.db.commit()
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
    finally:
        lane.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_session_factory",
    [
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres", marks=pytest.mark.postgres),
    ],
    indirect=True,
)
async def test_real_workspace_read_publication_binds_for_consuming_step(
    tmp_path, monkeypatch, flow_session_factory
):
    lane = Lane(tmp_path, session_factory=flow_session_factory)
    operation_level_calls = []
    original_operation_binder = task_inputs.bind_workspace_read_input

    def record_operation_binding(*args, **kwargs):
        operation_level_calls.append(kwargs["operation_id"])
        return original_operation_binder(*args, **kwargs)

    monkeypatch.setattr(
        task_inputs, "bind_workspace_read_input", record_operation_binding
    )
    try:
        task = _v6_task(lane, monkeypatch)
        task_id = task.id
        conversation_id = lane.conversation.id
        read_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_read_file"
        )
        list_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_list_files"
        )
        ref = CapabilityRef(
            id=read_manifest.id,
            version=read_manifest.version,
            manifest_digest=read_manifest.manifest_digest,
        )
        list_ref = CapabilityRef(
            id=list_manifest.id,
            version=list_manifest.version,
            manifest_digest=list_manifest.manifest_digest,
        )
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
                        id="read",
                        intent="Read the prior artifact",
                        capability=ref,
                        completion_checks=("the read completes",),
                    ),
                    TaskStep(
                        id="consume",
                        intent="Consume the prior artifact",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the artifact is consumed",),
                    ),
                    TaskStep(
                        id="consume-atomic",
                        intent="Exercise atomic input binding",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the binding set is atomic",),
                    ),
                    TaskStep(
                        id="consume-expiry",
                        intent="Exercise lease refusal after batch flush",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("expired authority is refused",),
                    ),
                    TaskStep(
                        id="consume-substitution",
                        intent="Reject changed committed read evidence",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the selected reference is preserved",),
                    ),
                    TaskStep(
                        id="consume-mixed",
                        intent="Replay and extend an existing input batch",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the exact batch is persisted",),
                    ),
                    TaskStep(
                        id="consume-deleted-task",
                        intent="Refuse a task deleted after preparation",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("task deletion is a controlled refusal",),
                    ),
                    TaskStep(
                        id="consume-snapshot",
                        intent="Preserve pre-I/O task ownership",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("changed task ownership is refused",),
                    ),
                    TaskStep(
                        id="consume-plan-identity",
                        intent="Reject plan identity mutation during byte I/O",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("changed plan identity is refused",),
                    ),
                    TaskStep(
                        id="consume-session-epoch",
                        intent="Reject session authority mutation during byte I/O",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("changed session authority is refused",),
                    ),
                    TaskStep(
                        id="consume-valid-existing-rollback",
                        intent="Rollback a mixed batch with a valid replay row",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the existing row survives atomically",),
                    ),
                ),
                "available_capabilities": (ref, list_ref),
            }
        )
        plan_row.plan_json = plan.model_dump_json()
        plan_row.digest = plan.digest
        task.digest = plan.digest
        lane.db.commit()
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        monkeypatch.setattr(
            settings,
            "tool_enabled_ids",
            "workspace_read_file,workspace_list_files,python_execute",
        )
        artifact = lane.store_artifact(b"real workspace capability bytes")
        same_name_artifact = lane.store_artifact(b"different bytes, same filename")
        unrelated_artifact = lane.store_artifact(b"not selected by any task attempt")
        selected_batch_ids = (artifact.id, same_name_artifact.id)
        assert same_name_artifact.display_name == artifact.display_name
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
            allowed_capabilities=(ref, list_ref, python_ref),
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
        assert "producer-only-profile-pin" in producer.execution_configuration
        assert "consumer-only-profile-pin" in execution.model_dump_json()
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = execution.model_dump_json()
        lane.db.commit()
        context = lane.context()
        context.execution = execution

        gateway = ToolGateway(lane.session_factory)
        read_operation_ids = []
        for ordinal, read_artifact in enumerate(
            (artifact, same_name_artifact), start=1
        ):
            result = await gateway.execute_tool(
                claim=lane.claim,
                context=context,
                logical_call_id=f"model:{ordinal}:read",
                ref=ref,
                arguments={
                    "artifact_id": str(read_artifact.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
            assert result.status == "succeeded"
            read_operation_ids.append(result.operation_id)
            published_operation = lane.db.get(ToolOperation, result.operation_id)
            assert published_operation.credential_binding_ref is None
            lane.db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=lane.run.id,
                    plan_revision=1,
                    step_id="read",
                    ordinal=ordinal,
                    graph_version=6,
                    status="succeeded",
                    operation_id=result.operation_id,
                )
            )
            lane.db.commit()
        ambiguous_source = lane.db.get(ToolOperation, read_operation_ids[0])
        ambiguous_values = {
            column.name: getattr(ambiguous_source, column.name)
            for column in ToolOperation.__table__.columns
        }
        ambiguous_values.update(id=uuid.uuid4(), logical_call_id="ambiguous-read")
        ambiguous_operation = ToolOperation(**ambiguous_values)
        lane.db.add(ambiguous_operation)
        lane.db.commit()
        with pytest.raises(HTTPException) as operation_ambiguity:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id=ambiguous_operation.id,
            )
        assert operation_ambiguity.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        lane.db.delete(ambiguous_operation)
        lane.db.commit()
        producer_only_manifest = next(
            item for item in list_capability_manifests() if item.id == "python_execute"
        )
        producer_only_ref = CapabilityRef(
            id=producer_only_manifest.id,
            version=producer_only_manifest.version,
            manifest_digest=producer_only_manifest.manifest_digest,
        )
        with pytest.raises(ToolPublicationError, match="changed"):
            gateway._resolve_dispatch(
                lane.claim,
                context,
                result.operation_id,
                producer_only_ref,
            )
        unrelated_result = await gateway.execute_tool(
            claim=lane.claim,
            context=context,
            logical_call_id="model:3:non-task-read",
            ref=ref,
            arguments={
                "artifact_id": str(unrelated_artifact.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
        assert unrelated_result.status == "succeeded"
        assert lane.db.query(ToolOperation).filter_by(run_id=lane.run.id).count() == 3
        committed_read = lane.db.get(ToolOperation, unrelated_result.operation_id)
        pending_values = {
            column.name: getattr(committed_read, column.name)
            for column in ToolOperation.__table__.columns
        }
        pending_values["id"] = uuid.uuid4()
        pending_values["logical_call_id"] = "model:4:uncommitted-valid-result"
        pending = ToolOperation(**pending_values)
        lane.db.add(pending)
        lane.db.flush()
        with pytest.raises(HTTPException) as uncommitted_valid:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id=pending.id,
            )
        assert uncommitted_valid.value.detail["error"]["code"] == (
            "task_input_workspace_read_uncommitted"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        lane.db.rollback()

        def clone_operation(logical_call_id, **changes):
            values = {
                column.name: getattr(committed_read, column.name)
                for column in ToolOperation.__table__.columns
            }
            values.update(id=uuid.uuid4(), logical_call_id=logical_call_id, **changes)
            operation = ToolOperation(**values)
            lane.db.add(operation)
            lane.db.commit()
            return operation

        refusal_cases = [
            (
                clone_operation(
                    "committed-not-workspace-read", capability_id="python_execute"
                ),
                "task_input_workspace_read_required",
            ),
            (
                clone_operation(
                    "committed-malformed-result",
                    result_json="[]",
                    result_digest=hashlib.sha256(b"[]").hexdigest(),
                ),
                "task_input_workspace_read_invalid",
            ),
            (
                clone_operation(
                    "committed-malformed-arguments",
                    arguments_json="[]",
                ),
                "task_input_workspace_read_invalid",
            ),
            (
                clone_operation(
                    "committed-absent-result",
                    result_json=None,
                    result_digest=None,
                ),
                "task_input_workspace_read_invalid",
            ),
        ]
        for ordinal, (refused_operation, reason) in enumerate(refusal_cases, start=10):
            if reason == "task_input_workspace_read_invalid":
                lane.db.add(
                    TaskStepAttempt(
                        task_id=task_id,
                        run_id=lane.run.id,
                        plan_revision=1,
                        step_id="read",
                        ordinal=ordinal,
                        graph_version=6,
                        status="succeeded",
                        operation_id=refused_operation.id,
                    )
                )
                lane.db.commit()
            with pytest.raises(HTTPException) as refused:
                bind_workspace_read_input(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume",
                    operation_id=refused_operation.id,
                )
            assert refused.value.detail["error"]["code"] == reason
            if reason == "task_input_workspace_read_invalid":
                lane.db.query(TaskStepAttempt).filter_by(
                    task_id=task_id,
                    operation_id=refused_operation.id,
                ).delete()
                lane.db.commit()
        with pytest.raises(HTTPException) as absent_operation:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id=uuid.uuid4(),
            )
        assert absent_operation.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        with pytest.raises(HTTPException) as filename:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id="lane-input.txt",
            )
        assert filename.value.detail["error"]["code"] == "task_input_reference_required"

        foreign_lane = Lane(tmp_path / "foreign", session_factory=lane.session_factory)
        foreign_operation = clone_operation(
            "foreign-workspace-read",
            run_id=foreign_lane.run.id,
            project_id=foreign_lane.project.id,
            conversation_id=foreign_lane.conversation.id,
            principal_id=foreign_lane.user.id,
        )
        with pytest.raises(HTTPException) as foreign_scope:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id=foreign_operation.id,
            )
        assert (
            foreign_scope.value.detail["error"]["code"]
            == "task_input_workspace_read_required"
        )

        with (
            lane.db.get_bind().connect() as connection,
            Session(bind=connection) as bound_db,
            pytest.raises(HTTPException) as shared_transaction,
        ):
            bind_workspace_read_input(
                bound_db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                operation_id=committed_read.id,
            )
        assert shared_transaction.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        invocation = SimpleNamespace(
            claim=lane.claim,
            session_factory=lane.session_factory,
        )
        current_task = SimpleNamespace(task_id=task_id)
        _bind_workspace_inputs_for_step(
            invocation,
            current_task,
            plan_revision=1,
            step_id="read",
            capability_id="workspace_read_file",
            selected_artifact_ids=(),
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        for revision, selected_step in ((1, "absent-step"), (2, "consume")):
            with pytest.raises(HTTPException) as caught:
                bind_workspace_reads_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=revision,
                    step_id=selected_step,
                    selected_artifact_ids=(artifact.id,),
                )
            assert caught.value.detail["error"]["code"] == (
                "task_input_step_unapproved"
            ), caught.value.detail
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        with pytest.raises(HTTPException) as unresolved:
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                selected_artifact_ids=(artifact.id, unrelated_artifact.id),
            )
        assert unresolved.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        with pytest.raises(ProviderError) as precise_refusal:
            _bind_workspace_inputs_for_step(
                invocation,
                current_task,
                plan_revision=1,
                step_id="consume",
                capability_id="workspace_list_files",
                selected_artifact_ids=_selected_task_input_ids(
                    {"input_ids": {"unread_file": str(unrelated_artifact.id)}}
                ),
            )
        assert precise_refusal.value.code == "task_input_workspace_read_required"
        assert (
            precise_refusal.value.safe_message
            == SAFE_MESSAGES["task_input_workspace_read_required"]
        )
        atomic_plan = lane.db.query(TaskPlanRecord).filter_by(task_id=task_id).one()
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .one()
        )
        conflict_artifact = max(
            (artifact, same_name_artifact), key=lambda item: item.id.int
        )
        conflict = TaskInputBinding(
            task_id=task_id,
            plan_revision=1,
            plan_id=atomic_plan.id,
            plan_digest=atomic_plan.digest,
            session_id=session.id,
            session_epoch=session.epoch + 1,
            step_id="consume-atomic",
            artifact_id=conflict_artifact.id,
            producer_run_id=producer.id,
            purpose="data",
            artifact_sha256=conflict_artifact.sha256,
            artifact_size_bytes=conflict_artifact.size_bytes,
            artifact_media_type=conflict_artifact.media_type,
        )
        conflict.artifact = ArtifactRef(
            id=conflict_artifact.id,
            sha256=conflict_artifact.sha256,
            size_bytes=conflict_artifact.size_bytes,
            media_type=conflict_artifact.media_type,
        )
        lane.db.add(conflict)
        lane.db.commit()
        binding_inserts = []
        transaction_commits = []

        def record_binding_insert(_connection, _cursor, statement, *_args):
            if statement.lstrip().lower().startswith("insert into task_input_bindings"):
                binding_inserts.append(statement)

        def record_transaction_commit(_connection):
            transaction_commits.append(True)

        event.listen(lane.db.get_bind(), "before_cursor_execute", record_binding_insert)
        event.listen(lane.db.get_bind(), "commit", record_transaction_commit)
        original_context = task.context_json
        task.context_json = '{"caller_pending":"late-refusal"}'
        try:
            with pytest.raises(HTTPException) as late_refusal:
                bind_workspace_reads_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume-atomic",
                    selected_artifact_ids=(artifact.id, same_name_artifact.id),
                )
        finally:
            event.remove(
                lane.db.get_bind(), "before_cursor_execute", record_binding_insert
            )
            event.remove(lane.db.get_bind(), "commit", record_transaction_commit)
        assert len(binding_inserts) == 1
        assert not transaction_commits, (
            "refused batch must not commit its owned transaction"
        )
        assert late_refusal.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )
        assert (
            lane.db.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="consume-atomic")
            .count()
            == 1
        )
        assert (
            lane.db.query(TaskInputBinding)
            .filter_by(
                task_id=task_id,
                step_id="consume-atomic",
                artifact_id=min(
                    (artifact, same_name_artifact), key=lambda item: item.id.int
                ).id,
            )
            .count()
            == 0
        )
        assert task.context_json == '{"caller_pending":"late-refusal"}'
        with lane.session_factory() as fresh:
            assert fresh.get(type(task), task_id).context_json == original_context
        lane.db.rollback()
        task = lane.db.get(type(task), task_id)
        lane.db.delete(conflict)
        lane.db.commit()
        batch_inserts = []
        batch_commits = []

        def record_batch_insert(_connection, _cursor, statement, *_args):
            if statement.lstrip().lower().startswith("insert into task_input_bindings"):
                batch_inserts.append(statement)

        def record_batch_commit(_connection):
            batch_commits.append(True)

        from src.openship.runs.sessions import admission as session_admission

        phase_events = []
        verify_bytes = task_inputs._verify_artifact_bytes
        lock_session = session_admission.lock_session_claim

        def record_verification(row, reference):
            phase_events.append("read")
            verify_bytes(row, reference)

        def record_authority_lock(*args, **kwargs):
            phase_events.append("lock")
            return lock_session(*args, **kwargs)

        monkeypatch.setattr(task_inputs, "_verify_artifact_bytes", record_verification)
        monkeypatch.setattr(
            session_admission, "lock_session_claim", record_authority_lock
        )
        event.listen(lane.db.get_bind(), "before_cursor_execute", record_batch_insert)
        event.listen(lane.db.get_bind(), "commit", record_batch_commit)
        try:
            batch_bindings = bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume-atomic",
                selected_artifact_ids=(same_name_artifact.id, artifact.id),
            )
        finally:
            event.remove(
                lane.db.get_bind(), "before_cursor_execute", record_batch_insert
            )
            event.remove(lane.db.get_bind(), "commit", record_batch_commit)
        assert len(batch_inserts) == 2
        assert len(batch_commits) == 1
        assert phase_events[:2] == ["read", "read"]
        assert phase_events[2:] == ["lock", "lock"]
        assert {binding.artifact_id for binding in batch_bindings} == {
            artifact.id,
            same_name_artifact.id,
        }
        with lane.session_factory() as fresh:
            reloaded_batch = (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-atomic")
                .all()
            )
        assert {binding.artifact_id for binding in reloaded_batch} == {
            artifact.id,
            same_name_artifact.id,
        }

        # Replay returns the exact committed rows without inserting duplicates.
        replayed = bind_workspace_reads_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-atomic",
            selected_artifact_ids=(same_name_artifact.id, artifact.id),
        )
        assert {binding.id for binding in replayed} == {
            binding.id for binding in reloaded_batch
        }
        with lane.session_factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-atomic")
                .count()
                == 2
            )

        # A mixed replay/new batch preserves the old row and commits only the
        # missing row; unrelated pending caller state remains uncommitted.
        mixed_existing = bind_workspace_reads_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-mixed",
            selected_artifact_ids=(artifact.id,),
        )[0]
        task.context_json = '{"caller_pending":"preserve"}'
        mixed_inserts = []

        def record_mixed_insert(_connection, _cursor, statement, *_args):
            if statement.lstrip().lower().startswith("insert into task_input_bindings"):
                mixed_inserts.append(statement)

        event.listen(lane.db.get_bind(), "before_cursor_execute", record_mixed_insert)
        try:
            mixed = bind_workspace_reads_for_step(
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
        assert {binding.artifact_id for binding in mixed} == {
            artifact.id,
            same_name_artifact.id,
        }
        assert task.context_json == '{"caller_pending":"preserve"}'
        with lane.session_factory() as fresh:
            assert fresh.get(type(task), task_id).context_json != (
                '{"caller_pending":"preserve"}'
            )
            persisted_mixed = (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-mixed")
                .all()
            )
        assert {binding.artifact_id: binding.id for binding in persisted_mixed} == {
            binding.artifact_id: binding.id for binding in mixed
        }

        def binding_history_snapshot():
            with lane.session_factory() as fresh:
                rows = (
                    fresh.query(TaskInputBinding)
                    .filter_by(task_id=task_id)
                    .order_by(TaskInputBinding.id)
                    .all()
                )
                return tuple(
                    tuple(
                        (column.name, getattr(binding, column.name))
                        for column in TaskInputBinding.__table__.columns
                    )
                    for binding in rows
                )

        # Production orders artifact IDs before binding. Choose the first ID as
        # a valid committed replay and the second as the new row that will fail.
        rollback_existing_artifact, rollback_new_artifact = sorted(
            (artifact, same_name_artifact), key=lambda item: item.id.int
        )
        rollback_existing = bind_workspace_reads_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-valid-existing-rollback",
            selected_artifact_ids=(rollback_existing_artifact.id,),
        )[0]
        replay_control = bind_workspace_reads_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume-valid-existing-rollback",
            selected_artifact_ids=(rollback_existing_artifact.id,),
        )
        assert len(replay_control) == 1
        assert replay_control[0].id == rollback_existing.id
        assert replay_control[0].artifact_id == rollback_existing_artifact.id
        rollback_history_before = binding_history_snapshot()
        caller_context_pending_before = task.context_json
        with lane.session_factory() as fresh:
            persisted_context_before = fresh.get(type(task), task_id).context_json
        task.context_json = '{"caller_pending":"valid-replay-rollback"}'
        rollback_inserts = []
        rollback_events = []
        original_private_binder = task_inputs._bind_task_input

        def record_owned_replay(db, **kwargs):
            binding = original_private_binder(db, **kwargs)
            if (
                kwargs.get("step_id") == "consume-valid-existing-rollback"
                and kwargs.get("bytes_verified")
                and kwargs.get("snapshot") is not None
                and kwargs["artifact"].id == rollback_existing_artifact.id
            ):
                rollback_events.append(("existing-replay-return", binding.id))
            return binding

        def fail_after_new_binding_insert(_connection, _cursor, statement, *_args):
            if statement.lstrip().lower().startswith("insert into task_input_bindings"):
                rollback_inserts.append(statement)
                rollback_events.append(("new-insert", None))
                raise RuntimeError("injected after real binding INSERT")

        monkeypatch.setattr(task_inputs, "_bind_task_input", record_owned_replay)
        event.listen(
            lane.db.get_bind(),
            "after_cursor_execute",
            fail_after_new_binding_insert,
        )
        try:
            with pytest.raises(RuntimeError, match="after real binding INSERT"):
                bind_workspace_reads_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume-valid-existing-rollback",
                    selected_artifact_ids=(
                        rollback_existing_artifact.id,
                        rollback_new_artifact.id,
                    ),
                )
        finally:
            monkeypatch.setattr(
                task_inputs, "_bind_task_input", original_private_binder
            )
            event.remove(
                lane.db.get_bind(),
                "after_cursor_execute",
                fail_after_new_binding_insert,
            )
        assert len(rollback_inserts) == 1
        assert rollback_events == [
            ("existing-replay-return", rollback_existing.id),
            ("new-insert", None),
        ]
        assert task.context_json == '{"caller_pending":"valid-replay-rollback"}'
        assert lane.db.is_active
        with lane.session_factory() as fresh:
            persisted_existing = fresh.get(TaskInputBinding, rollback_existing.id)
            assert persisted_existing is not None
            persisted_existing_snapshot = tuple(
                (column.name, getattr(persisted_existing, column.name))
                for column in TaskInputBinding.__table__.columns
            )
            assert persisted_existing_snapshot == next(
                row
                for row in rollback_history_before
                if dict(row)["id"] == rollback_existing.id
            )
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(
                    task_id=task_id,
                    step_id="consume-valid-existing-rollback",
                    artifact_id=rollback_new_artifact.id,
                )
                .count()
                == 0
            )
            assert (
                fresh.get(type(task), task_id).context_json == persisted_context_before
            )
            persisted_rollback = (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-valid-existing-rollback")
                .all()
            )
            assert len(persisted_rollback) == 1
            assert fresh.get(type(task), task_id).context_json != (
                '{"caller_pending":"valid-replay-rollback"}'
            )
        assert binding_history_snapshot() == rollback_history_before
        assert caller_context_pending_before == '{"caller_pending":"preserve"}'

        expiry_inserts = []
        expired_once = []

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
                expired_once.append(True)

        event.listen(
            lane.db.get_bind(), "after_cursor_execute", expire_after_second_insert
        )
        try:
            with pytest.raises(HTTPException) as expired_batch:
                bind_workspace_reads_for_step(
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
        assert len(expiry_inserts) == 2
        assert expired_once == [True]
        assert expired_batch.value.detail["error"]["code"] == "lease_lost"
        with lane.session_factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-expiry")
                .count()
                == 0
            )

        # Selection records A, then the committed operation is validly changed
        # to B before preparation reloads it. B must never be byte-verified or
        # bound as though it had been selected.
        selected_operation_id = read_operation_ids[0]
        replacement_operation_id = read_operation_ids[1]
        with lane.session_factory() as evidence:
            selected_operation = evidence.get(ToolOperation, selected_operation_id)
            previous_result = (
                selected_operation.result_json,
                selected_operation.result_digest,
                selected_operation.arguments_json,
            )
            replacement_operation = evidence.get(
                ToolOperation, replacement_operation_id
            )
            replacement_values = (
                replacement_operation.result_json,
                replacement_operation.result_digest,
                replacement_operation.arguments_json,
            )
        original_prepare = task_inputs._bind_workspace_read_input
        original_verify = task_inputs._verify_artifact_bytes
        substitution_done = []
        substitution_reads = []

        def replace_committed_result(db, **kwargs):
            if kwargs.get("prepare_only") and not substitution_done:
                with lane.session_factory.begin() as evidence:
                    operation = evidence.get(ToolOperation, selected_operation_id)
                    (
                        operation.result_json,
                        operation.result_digest,
                        operation.arguments_json,
                    ) = replacement_values
                substitution_done.append(True)
            return original_prepare(db, **kwargs)

        def record_substitution_read(row, reference):
            substitution_reads.append(row.id)
            return original_verify(row, reference)

        monkeypatch.setattr(
            task_inputs, "_bind_workspace_read_input", replace_committed_result
        )
        monkeypatch.setattr(
            task_inputs, "_verify_artifact_bytes", record_substitution_read
        )
        try:
            with pytest.raises(HTTPException) as substitution:
                bind_workspace_reads_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=1,
                    step_id="consume-substitution",
                    selected_artifact_ids=(artifact.id,),
                )
        finally:
            with lane.session_factory.begin() as evidence:
                operation = evidence.get(ToolOperation, selected_operation_id)
                (
                    operation.result_json,
                    operation.result_digest,
                    operation.arguments_json,
                ) = previous_result
        assert substitution_done == [True]
        assert substitution.value.detail["error"]["code"] == (
            "task_input_workspace_read_changed"
        )
        assert same_name_artifact.id not in substitution_reads
        with lane.session_factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-substitution")
                .count()
                == 0
            )
        monkeypatch.setattr(task_inputs, "_bind_workspace_read_input", original_prepare)
        monkeypatch.setattr(task_inputs, "_verify_artifact_bytes", original_verify)

        # Exercise the production selector while its actual byte read is in
        # progress. Reparent the task and validated plan to a same-scope run,
        # bind the consumer run as a continuation, and expire the read-session
        # identity map. The frozen pre-I/O task.run_id must still win.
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
                bind_workspace_reads_for_step(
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
        assert ownership_mutated == [True]
        assert ownership_change.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )
        with lane.session_factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task_id, step_id="consume-snapshot")
                .count()
                == 0
            )

        original_open_verified = LocalArtifactStore.open_verified

        def exercise_mutation_during_stream(
            *, step_id, mutate_authority, restore_authority, expected_code
        ):
            events = []
            mutation_committed = []
            history_before = binding_history_snapshot()

            class ObservedVerifiedStream:
                def __init__(self, stream):
                    self.stream = stream
                    self.mutated = False

                def __enter__(self):
                    self.stream.__enter__()
                    events.append("stream-enter")
                    return self

                def read(self, size=-1):
                    events.append("read-start")
                    chunk = self.stream.read(5 if size < 0 else min(size, 5))
                    if chunk:
                        events.append("partial-data")
                        if not self.mutated:
                            mutate_authority()
                            mutation_committed.append(True)
                            events.append("mutation-committed")
                            self.mutated = True
                    else:
                        events.append("eof")
                    return chunk

                def __exit__(self, exc_type, exc, traceback):
                    events.append("close-start")
                    result = self.stream.__exit__(exc_type, exc, traceback)
                    events.append("stream-closed")
                    return result

            def observe_verified_stream(store, row):
                return ObservedVerifiedStream(original_open_verified(store, row))

            monkeypatch.setattr(
                LocalArtifactStore, "open_verified", observe_verified_stream
            )
            try:
                with pytest.raises(HTTPException) as refused:
                    bind_workspace_reads_for_step(
                        lane.db,
                        claim=lane.claim,
                        task_id=task_id,
                        plan_revision=1,
                        step_id=step_id,
                        selected_artifact_ids=(artifact.id,),
                    )
                assert mutation_committed == [True]
                assert events.index("partial-data") < events.index("mutation-committed")
                assert events.index("mutation-committed") < max(
                    index
                    for index, event_name in enumerate(events)
                    if event_name == "read-start"
                )
                assert events.index("mutation-committed") < events.index("eof")
                assert events.index("eof") < events.index("stream-closed")
                assert refused.value.detail["error"]["code"] == expected_code
                # Compare every persisted binding/pin before restoring authority,
                # so cleanup cannot conceal an accepted row.
                assert binding_history_snapshot() == history_before
                return events
            finally:
                monkeypatch.setattr(
                    LocalArtifactStore, "open_verified", original_open_verified
                )
                restore_authority()

        plan_identity_before = plan.digest

        def mutate_plan_identity():
            with lane.session_factory.begin() as concurrent:
                concurrent.execute(
                    update(TaskPlanRecord)
                    .where(TaskPlanRecord.task_id == task_id)
                    .values(digest="e" * 64)
                )

        def restore_plan_identity():
            with lane.session_factory.begin() as concurrent:
                concurrent.execute(
                    update(TaskPlanRecord)
                    .where(TaskPlanRecord.task_id == task_id)
                    .values(digest=plan_identity_before)
                )

        plan_stream_events = exercise_mutation_during_stream(
            step_id="consume-plan-identity",
            mutate_authority=mutate_plan_identity,
            restore_authority=restore_plan_identity,
            expected_code="task_input_step_unapproved",
        )
        assert plan_stream_events.index(
            "mutation-committed"
        ) < plan_stream_events.index("eof")

        session_epoch_before = session.epoch

        def mutate_session_epoch():
            with lane.session_factory.begin() as concurrent:
                concurrent.execute(
                    update(ConversationSession)
                    .where(ConversationSession.id == session.id)
                    .values(epoch=session_epoch_before + 1)
                )

        def restore_session_epoch():
            with lane.session_factory.begin() as concurrent:
                concurrent.execute(
                    update(ConversationSession)
                    .where(ConversationSession.id == session.id)
                    .values(epoch=session_epoch_before)
                )

        session_stream_events = exercise_mutation_during_stream(
            step_id="consume-session-epoch",
            mutate_authority=mutate_session_epoch,
            restore_authority=restore_session_epoch,
            expected_code="task_input_authority_changed",
        )
        assert session_stream_events.index(
            "mutation-committed"
        ) < session_stream_events.index("eof")

        _bind_workspace_inputs_for_step(
            invocation,
            current_task,
            plan_revision=1,
            step_id="consume",
            capability_id="workspace_list_files",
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
        assert operation_level_calls == []
        same_origin_binding = original_operation_binder(
            lane.db,
            claim=lane.claim,
            task_id=task_id,
            plan_revision=1,
            step_id="consume",
            operation_id=read_operation_ids[0],
        )
        assert same_origin_binding.artifact == bindings[0].artifact
        # Two committed operations claiming the same exact artifact are
        # ambiguous provenance, even though the bytes themselves are identical.
        duplicate_result = await gateway.execute_tool(
            claim=lane.claim,
            context=context,
            logical_call_id="model:duplicate:read",
            ref=ref,
            arguments={
                "artifact_id": str(artifact.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
        assert duplicate_result.status == "succeeded"
        lane.db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="read",
                ordinal=3,
                graph_version=6,
                status="succeeded",
                operation_id=duplicate_result.operation_id,
            )
        )
        lane.db.commit()
        with pytest.raises(HTTPException) as ambiguous_origin:
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume-atomic",
                selected_artifact_ids=(artifact.id,),
            )
        assert ambiguous_origin.value.detail["error"]["code"] == (
            "task_input_workspace_read_ambiguous"
        )
        assert (
            lane.db.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="consume-atomic")
            .count()
            == 2
        )
        lane.db.query(TaskStepAttempt).filter_by(
            operation_id=duplicate_result.operation_id
        ).delete()
        lane.db.query(ToolOperation).filter_by(
            id=duplicate_result.operation_id
        ).delete()
        lane.db.commit()
        expected = {
            artifact.id: ArtifactRef(
                id=artifact.id,
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                media_type=artifact.media_type,
            ),
            same_name_artifact.id: ArtifactRef(
                id=same_name_artifact.id,
                sha256=same_name_artifact.sha256,
                size_bytes=same_name_artifact.size_bytes,
                media_type=same_name_artifact.media_type,
            ),
        }
        selected_id = artifact.id
        with pytest.raises(HTTPException) as source_approval:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                artifact=expected[artifact.id],
                purpose="source",
            )
        assert source_approval.value.detail["error"]["code"] == (
            "task_source_approval_required"
        )
        assert {binding.artifact_id for binding in bindings} == {artifact.id}
        assert {binding.artifact_id: binding.artifact for binding in bindings} == {
            artifact.id: expected[artifact.id]
        }
        assert {binding.step_id for binding in bindings} == {"consume"}
        assert {binding.purpose for binding in bindings} == {"data"}
        assert {binding.producer_run_id for binding in bindings} == {producer.id}
        # A data reference grants no executable-source, connector, or profile
        # authority from the producer.
        assert all(not hasattr(binding, "connector_id") for binding in bindings)
        assert all(not hasattr(binding, "profile_id") for binding in bindings)
        durable_binding = {
            column.name: getattr(bindings[0], column.name)
            for column in TaskInputBinding.__table__.columns
        }
        durable_payload = json.dumps(durable_binding, default=str).lower()
        assert "producer-only-profile-pin" not in durable_payload
        assert "consumer-only-profile-pin" not in durable_payload
        assert not any(
            token in column.name.lower()
            for column in TaskInputBinding.__table__.columns
            for token in ("connector", "credential", "profile")
        )
        consumer_dispatch_config = ExecutionConfig.model_validate_json(
            lane.run.execution_configuration
        )
        assert consumer_dispatch_config.credential_binding_refs == (
            "consumer-only-profile-pin",
        )
        assert (
            "producer-only-profile-pin"
            not in consumer_dispatch_config.model_dump_json()
        )
        operation_id, admitted_status = gateway._admit(
            lane.claim,
            context,
            "consumer:dispatch-bound-input",
            python_ref,
            {
                "source": "pass",
                "input_ids": {"consumer_data": str(selected_id)},
            },
            (),
            {"task_id": str(task_id), "plan_revision": 1, "step_id": "consume"},
        )
        assert admitted_status == "admitted"
        admitted = lane.db.get(ToolOperation, operation_id)
        admitted_payload = admitted.input_artifact_refs or "[]"
        assert str(artifact.id) in admitted_payload
        persisted_inputs = json.loads(admitted_payload)
        assert len(persisted_inputs) == 1
        persisted_artifact = persisted_inputs[0]["artifact"]
        assert persisted_artifact == {
            "id": str(artifact.id),
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
            "media_type": artifact.media_type,
        }
        persisted_pin = persisted_inputs[0]["pin"]
        assert persisted_pin["binding_id"] == str(bindings[0].id)
        assert persisted_pin["task_id"] == str(task_id)
        assert persisted_pin["plan_id"] == str(bindings[0].plan_id)
        assert persisted_pin["plan_digest"] == bindings[0].plan_digest
        assert persisted_pin["plan_revision"] == 1
        assert persisted_pin["step_id"] == "consume"
        assert persisted_pin["session_id"] == str(bindings[0].session_id)
        assert persisted_pin["session_epoch"] == bindings[0].session_epoch
        assert "producer-only-profile-pin" not in admitted_payload
        assert "consumer-only-profile-pin" not in admitted_payload
        resolved_config, resolved_manifest, _ = gateway._resolve_dispatch(
            lane.claim, context, operation_id, python_ref
        )
        assert resolved_manifest.id == "python_execute"
        assert resolved_config == consumer_dispatch_config
        resolved_payload = resolved_config.model_dump_json()
        assert "consumer-only-profile-pin" in resolved_payload
        assert "producer-only-profile-pin" not in resolved_payload
        lane.db.commit()
        lane.db.expunge_all()
        reloaded = (
            lane.db.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="consume")
            .all()
        )
        assert {binding.artifact_id: binding.artifact for binding in reloaded} == {
            selected_id: expected[selected_id]
        }
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .one()
        )
        session.epoch += 1
        lane.db.commit()
        with pytest.raises(HTTPException) as stale_epoch:
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                selected_artifact_ids=(selected_id,),
            )
        assert stale_epoch.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )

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
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume-deleted-task",
                selected_artifact_ids=selected_batch_ids,
            )
        assert len(prepared_count) == 2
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
