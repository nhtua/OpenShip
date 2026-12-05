from __future__ import annotations

import os
import re
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import NullPool, QueuePool

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.auth.models import Base as AppBase
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.tasks.inputs import (
    _independent_session,
    bind_workspace_read_input,
)
from src.openship.runs.tasks.models import TaskInputBinding, TaskStepAttempt
from tests.integration.postgres import bounded_postgres_url
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _v6_task


class Base(DeclarativeBase):
    pass


class Pending(Base):
    __tablename__ = "pending"

    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[str]


def _persist_workspace_read(lane, artifact, operation_id):
    import hashlib
    import json

    from src.openship.artifacts.contracts import ArtifactRef

    content = b"qualified public saturated binding"
    result = {
        "workspace_id": str(uuid.uuid4()),
        "artifact_id": str(artifact.id),
        "version_id": str(artifact.id),
        "sha256": hashlib.sha256(content).hexdigest(),
        "media_type": "text/plain",
        "size_bytes": len(content),
        "offset": 0,
        "content": content.decode(),
        "next_offset": None,
    }
    operation = ToolOperation(
        id=operation_id,
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        principal_id=lane.user.id,
        logical_call_id="q2-workspace-read",
        capability_id="workspace_read_file",
        capability_version="1",
        manifest_digest="a" * 64,
        arguments_json=json.dumps({"artifact_id": str(artifact.id), "offset": 0}),
        arguments_digest="b" * 64,
        request_digest="c" * 64,
        configuration_revision="q2",
        execution_bundle_digest="d" * 64,
        status="succeeded",
        result_json=json.dumps(result),
        result_digest=hashlib.sha256(json.dumps(result).encode()).hexdigest(),
        output_artifact_ids="[]",
    )
    lane.db.add(operation)
    lane.db.commit()
    return ArtifactRef(
        id=artifact.id,
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        media_type="text/plain",
    )


@pytest.fixture(params=("sqlite", "postgres"))
def database_engine(request, tmp_path):
    backend = request.param
    schema = None
    admin = None
    engine = None
    created = False
    if backend == "sqlite":
        engine = create_engine(
            f"sqlite:///{tmp_path / 'committed-read.db'}",
            pool_size=1,
            max_overflow=0,
            pool_timeout=0.25,
        )
        event.listen(
            engine,
            "connect",
            lambda connection, record: connection.execute("PRAGMA foreign_keys=ON"),
        )
    try:
        if backend == "postgres":
            endpoint = os.environ.get("TEST_POSTGRES_URL")
            if not endpoint:
                pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL coverage")
            bounded = bounded_postgres_url(endpoint)
            parsed = make_url(bounded)
            schema = f"openship_task_input_pool_{uuid.uuid4().hex}"
            admin = create_engine(bounded)
            with admin.begin() as connection:
                connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
            options = parsed.query.get("options", "")
            scoped = parsed.update_query_dict(
                {"options": f"{options} -c search_path={schema}".strip()},
                append=False,
            ).render_as_string(hide_password=False)
            engine = create_engine(
                scoped, pool_size=1, max_overflow=0, pool_timeout=0.25
            )
        Base.metadata.create_all(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if admin is not None:
            if (
                created
                and schema
                and re.fullmatch(r"openship_task_input_pool_[0-9a-f]{32}", schema)
            ):
                with admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


@pytest.mark.postgres
def test_owned_postgres_schema_is_cleaned_when_setup_fails(tmp_path, monkeypatch):
    endpoint = os.environ.get("TEST_POSTGRES_URL")
    if not endpoint:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL cleanup coverage")

    import sys

    module = sys.modules[__name__]
    real_create_engine = create_engine
    created_engines = []

    def record_engine(*args, **kwargs):
        engine = real_create_engine(*args, **kwargs)
        created_engines.append(engine)
        return engine

    monkeypatch.setattr(module, "create_engine", record_engine)

    def fail_table_setup(*args, **kwargs):
        raise RuntimeError("controlled schema setup failure")

    monkeypatch.setattr(Base.metadata, "create_all", fail_table_setup)
    request = SimpleNamespace(param="postgres")
    generator = database_engine.__wrapped__(request, tmp_path)
    with pytest.raises(RuntimeError, match="controlled schema setup failure"):
        next(generator)
    assert len(created_engines) == 2
    options = make_url(created_engines[-1].url).query["options"]
    owned_schema = re.search(
        r"search_path=(openship_task_input_pool_[0-9a-f]{32})", options
    ).group(1)
    verifier = real_create_engine(endpoint)
    try:
        with verifier.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT to_regnamespace(:schema)"),
                    {
                        "schema": owned_schema,
                    },
                ).scalar_one()
                is None
            )
    finally:
        verifier.dispose()


def _assert_committed_reader(engine):
    caller = Session(engine, autoflush=False)
    try:
        committed = caller.query(Pending).filter_by(value="committed").first()
        if committed is None:
            committed = Pending(value="committed")
            caller.add(committed)
            caller.commit()
        caller.add(Pending(value="uncommitted"))
        caller.flush()
        committed.value = "pending edit"
        caller_connection = caller.connection()
        started = time.monotonic()
        with pytest.raises(HTTPException) as refused, _independent_session(caller):
            pytest.fail("capacity unexpectedly available")
        assert time.monotonic() - started < 10
        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert "pool capacity" in refused.value.detail["error"]["message"]
        assert caller.is_active
        assert committed.value == "pending edit"
        assert caller.query(Pending.value).order_by(Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert (
            caller.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": committed.id},
            ).scalar_one()
            == "committed"
        )
        assert caller.execute(text("SELECT 1")).scalar_one() == 1
        assert caller.connection() is caller_connection
        assert engine.pool.checkedout() == 1
    finally:
        caller.rollback()
        caller.close()
    assert engine.pool.checkedout() == 0
    with Session(engine) as independent:
        assert independent.query(Pending.value).all() == [("committed",)]
    assert engine.pool.checkedout() == 0


def test_saturated_queuepool_refuses_without_disturbing_caller(database_engine):
    engine = database_engine
    checkouts = []
    checkins = []
    event.listen(engine, "checkout", lambda *args: checkouts.append(args[0]))
    event.listen(engine, "checkin", lambda *args: checkins.append(args[0]))
    for _ in range(3):
        _assert_committed_reader(engine)
        assert len(checkouts) == len(checkins)
        assert engine.pool.checkedout() == 0


def test_public_binding_refuses_saturation_before_storage_or_owned_transaction(
    tmp_path, monkeypatch
):

    engine = create_engine(
        f"sqlite:///{tmp_path / 'public-binding-saturated.db'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.25,
    )
    event.listen(
        engine,
        "connect",
        lambda connection, record: connection.execute("PRAGMA foreign_keys=ON"),
    )
    AppBase.metadata.create_all(engine)
    Pending.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        task_id = task.id
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = lane.run
        content = b"qualified public saturated binding"
        artifact = lane.store_artifact(content)
        artifact.originating_run_id = producer.id
        lane.db.commit()
        operation_id = uuid.uuid4()
        expected_reference = _persist_workspace_read(lane, artifact, operation_id)
        artifact.originating_operation_id = operation_id
        lane.db.commit()
        committed_row = Pending(value="committed")
        lane.db.add(committed_row)
        lane.db.commit()
        lane.db.add(Pending(value="uncommitted"))
        lane.db.flush()
        committed_row.value = "pending edit"
        connection = lane.db.connection()
        caller_driver = connection.connection.driver_connection
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA read_uncommitted").scalar_one() == 0

        store_reads = []
        original_open = LocalArtifactStore.open_verified
        monkeypatch.setattr(
            LocalArtifactStore,
            "open_verified",
            lambda self, row: (store_reads.append(row.id), original_open(self, row))[1],
        )
        owned_transactions = []
        original_commit = Session.commit
        original_rollback = Session.rollback

        def observe_commit(session):
            if session is not lane.db:
                owned_transactions.append("commit")
            return original_commit(session)

        def observe_rollback(session):
            if session is not lane.db:
                owned_transactions.append("rollback")
            return original_rollback(session)

        monkeypatch.setattr(Session, "commit", observe_commit)
        monkeypatch.setattr(Session, "rollback", observe_rollback)
        with (
            pytest.raises(HTTPException) as source_refusal,
            _independent_session(lane.db),
        ):
            pytest.fail("the saturated pool unexpectedly supplied a connection")
        started = time.monotonic()
        with pytest.raises(HTTPException) as refused:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation_id,
            )
        assert time.monotonic() - started < 10
        assert refused.value.detail == source_refusal.value.detail
        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert (
            "pool capacity" in refused.value.detail["error"]["message"]
        )  # inputs.py:104
        assert not store_reads
        assert not owned_transactions
        assert lane.db.is_active
        assert lane.db.connection().connection.driver_connection is caller_driver
        assert committed_row.value == "pending edit"
        assert lane.db.query(Pending.value).order_by(Pending.id).all() == [
            ("committed",),
            ("uncommitted",),
        ]
        assert (
            lane.db.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": committed_row.id},
            ).scalar_one()
            == "committed"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        assert lane.db.query(TaskStepAttempt).filter_by(task_id=task_id).count() == 0
        assert engine.pool.checkedout() == 1
        lane.db.rollback()
        assert engine.pool.checkedout() == 0
        with factory() as fresh:
            assert fresh.query(Pending.value).all() == [("committed",)]
            assert fresh.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
            assert fresh.query(TaskStepAttempt).filter_by(task_id=task_id).count() == 0
        assert expected_reference.id == artifact.id
    finally:
        lane.db.close()
        engine.dispose()


@pytest.mark.parametrize("poolclass", [QueuePool, NullPool])
def test_file_sqlite_real_connections_provide_committed_only_view(tmp_path, poolclass):
    engine = (
        create_engine(
            f"sqlite:///{tmp_path / f'{poolclass.__name__}.db'}",
            connect_args={"check_same_thread": False},
        )
        if poolclass is QueuePool
        else create_engine(
            f"sqlite:///{tmp_path / f'{poolclass.__name__}.db'}",
            poolclass=NullPool,
            connect_args={"check_same_thread": False},
        )
    )
    event.listen(
        engine,
        "connect",
        lambda connection, record: connection.execute("PRAGMA foreign_keys=ON"),
    )
    try:
        if poolclass is QueuePool:
            assert type(engine.pool) is QueuePool
            assert engine.pool.size() == 5
            assert engine.pool._max_overflow == 10
        Base.metadata.create_all(engine)
        with Session(engine) as seed:
            seed.add(Pending(value="committed"))
            seed.commit()
        caller = Session(engine, autoflush=False)
        try:
            committed = caller.query(Pending).one()
            caller.add(Pending(value="uncommitted"))
            caller.flush()
            committed.value = "pending edit"
            caller_connection = caller.connection()
            caller_driver = caller_connection.connection.driver_connection
            assert (
                caller_connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
                == 1
            )
            assert (
                caller_connection.exec_driver_sql(
                    "PRAGMA read_uncommitted"
                ).scalar_one()
                == 0
            )
            with _independent_session(caller) as evidence:
                evidence_connection = evidence.connection()
                evidence_driver = evidence_connection.connection.driver_connection
                assert evidence_driver is not caller_driver
                assert (
                    evidence_connection.exec_driver_sql(
                        "PRAGMA foreign_keys"
                    ).scalar_one()
                    == 1
                )
                assert (
                    evidence_connection.exec_driver_sql(
                        "PRAGMA read_uncommitted"
                    ).scalar_one()
                    == 0
                )
                assert evidence.query(Pending.value).all() == [("committed",)]
            assert caller.is_active
            assert committed.value == "pending edit"
            assert caller.query(Pending.value).all() == [
                ("committed",),
                ("uncommitted",),
            ]
            assert (
                caller.execute(
                    text("SELECT value FROM pending WHERE id = :id"),
                    {"id": committed.id},
                ).scalar_one()
                == "committed"
            )
            assert caller.execute(text("SELECT 1")).scalar_one() == 1
        finally:
            caller.rollback()
            caller.close()
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert (
                connection.exec_driver_sql("PRAGMA read_uncommitted").scalar_one() == 0
            )
        if isinstance(engine.pool, QueuePool):
            assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("poolclass", [QueuePool, NullPool])
def test_memory_sqlite_supported_pool_refuses_after_real_private_cache_classification(
    poolclass, monkeypatch
):
    engine = create_engine("sqlite:///:memory:", poolclass=poolclass)
    caller = Session(engine, autoflush=False)
    evidence_connections = []
    caller_connection = None
    try:
        assert type(engine.pool) is poolclass
        creator = engine.pool._creator
        assert getattr(creator, "__name__", None) == "connect"
        assert "sqlalchemy" in getattr(creator, "__module__", "")

        caller_connection = caller.connection()
        Pending.__table__.create(caller_connection)
        sentinel = Pending(value="flushed sentinel")
        caller.add(sentinel)
        caller.flush()
        edited = Pending(value="uncommitted base")
        caller.add(edited)
        caller.flush()
        edited.value = "pending ORM edit"
        caller_driver = caller_connection.connection.driver_connection

        def inspect_real_evidence_connection(dbapi_connection, *_args):
            evidence_connections.append(
                {
                    "driver": dbapi_connection,
                    "read_uncommitted": dbapi_connection.execute(
                        "PRAGMA read_uncommitted"
                    ).fetchone()[0],
                    "database_list": dbapi_connection.execute(
                        "PRAGMA database_list"
                    ).fetchall(),
                }
            )

        event.listen(engine, "checkout", inspect_real_evidence_connection)
        owned_transaction_calls = []
        original_commit = Session.commit
        original_rollback = Session.rollback

        def observe_commit(session):
            if session is not caller:
                owned_transaction_calls.append("commit")
            return original_commit(session)

        def observe_rollback(session):
            if session is not caller:
                owned_transaction_calls.append("rollback")
            return original_rollback(session)

        monkeypatch.setattr(Session, "commit", observe_commit)
        monkeypatch.setattr(Session, "rollback", observe_rollback)
        started = time.monotonic()
        with pytest.raises(HTTPException) as refused, _independent_session(caller):
            pytest.fail("in-memory SQLite was accepted")
        assert time.monotonic() - started < 10

        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert "private-cache file" in refused.value.detail["error"]["message"]
        assert len(evidence_connections) == 1
        evidence = evidence_connections[0]
        assert evidence["driver"] is not caller_driver
        assert evidence["read_uncommitted"] == 0
        assert (
            next(row[2] for row in evidence["database_list"] if row[1] == "main") == ""
        )
        assert not owned_transaction_calls
        assert caller.is_active
        assert caller.connection() is caller_connection
        assert edited.value == "pending ORM edit"
        assert caller.query(Pending.value).order_by(Pending.id).all() == [
            ("flushed sentinel",),
            ("uncommitted base",),
        ]
        assert (
            caller.execute(
                text("SELECT value FROM pending WHERE id = :id"),
                {"id": edited.id},
            ).scalar_one()
            == "uncommitted base"
        )
        assert caller.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        caller.rollback()
        caller.close()
        engine.dispose()
