from __future__ import annotations

import os
import re
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import NullPool, QueuePool

from src.openship.runs.tasks.inputs import _independent_session
from tests.integration.postgres import bounded_postgres_url


class Base(DeclarativeBase):
    pass


class Pending(Base):
    __tablename__ = "pending"

    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[str]


@pytest.fixture(params=("sqlite", "postgres"))
def database_engine(request, tmp_path):
    backend = request.param
    schema = None
    admin = None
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
    else:
        endpoint = os.environ.get("TEST_POSTGRES_URL")
        if not endpoint:
            pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL coverage")
        bounded = bounded_postgres_url(endpoint)
        parsed = make_url(bounded)
        schema = f"openship_task_input_pool_{uuid.uuid4().hex}"
        admin = create_engine(bounded)
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        options = parsed.query.get("options", "")
        scoped = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        engine = create_engine(scoped, pool_size=1, max_overflow=0, pool_timeout=0.25)
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        if admin is not None:
            if schema and re.fullmatch(
                r"openship_task_input_pool_[0-9a-f]{32}", schema
            ):
                with admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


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
        with pytest.raises(HTTPException) as refused, _independent_session(caller):
            pytest.fail("capacity unexpectedly available")
        assert refused.value.detail["error"]["code"] == (
            "task_input_committed_read_unavailable"
        )
        assert "pool capacity" in refused.value.detail["error"]["message"]
        assert caller.is_active
        assert caller.dirty
        assert caller.execute(text("SELECT 1")).scalar_one() == 1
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


@pytest.mark.parametrize("poolclass", [QueuePool, NullPool])
def test_file_sqlite_real_connections_provide_committed_only_view(tmp_path, poolclass):
    engine = create_engine(
        f"sqlite:///{tmp_path / f'{poolclass.__name__}.db'}",
        poolclass=poolclass,
        connect_args={"check_same_thread": False},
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
            caller.add(Pending(value="uncommitted"))
            caller_connection = caller.connection().connection.driver_connection
            with _independent_session(caller) as evidence:
                evidence_connection = evidence.connection().connection.driver_connection
                assert evidence_connection is not caller_connection
                assert evidence.query(Pending.value).all() == [("committed",)]
            assert caller.is_active and len(caller.new) == 1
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
