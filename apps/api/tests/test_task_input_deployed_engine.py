"""Classify committed-evidence reads using the application's SQLite engine setup."""

import ast
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, QueuePool

from src.openship.providers.errors import (
    RETRYABLE_ERROR_CODES,
    SAFE_MESSAGES,
    ProviderError,
)
from src.openship.runs.tasks import inputs
from src.openship.runs.tasks.inputs import _independent_session


@contextmanager
def deployed_sqlite_engine(url: str, **engine_options):
    """Mirror database/session.py's deployed engine and sessionmaker shape."""
    engine = create_engine(url, **engine_options)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

    deployed_session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    try:
        yield engine, deployed_session
    finally:
        engine.dispose()


def _guard_messages():
    tree = ast.parse(Path(inputs.__file__).read_text())
    messages = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_refused"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "task_input_committed_read_unavailable"
            and isinstance(node.args[1], ast.Constant)
        ):
            messages.add(node.args[1].value)
    return messages


def _assert_refused(session):
    with pytest.raises(HTTPException) as raised, _independent_session(session):
        pytest.fail("unsafe engine unexpectedly yielded an evidence session")
    detail = raised.value.detail["error"]
    assert detail["code"] == "task_input_committed_read_unavailable"
    assert detail["message"] in _guard_messages()
    public_failure = ProviderError(detail["code"])
    assert public_failure.safe_message == SAFE_MESSAGES[detail["code"]]
    assert public_failure.public["message"] == SAFE_MESSAGES[detail["code"]]
    assert detail["code"] not in RETRYABLE_ERROR_CODES


def test_deployed_file_engine_reads_committed_evidence(tmp_path: Path):
    with deployed_sqlite_engine(f"sqlite:///{tmp_path / 'evidence.db'}") as (
        engine,
        deployed_session,
    ):
        assert type(engine.pool) is QueuePool
        with deployed_session() as writer:
            writer.execute(text("CREATE TABLE task_state (value TEXT)"))
            writer.execute(text("INSERT INTO task_state VALUES ('committed')"))
            writer.commit()

        with deployed_session() as caller, _independent_session(caller) as evidence:
            assert (
                evidence.execute(text("SELECT value FROM task_state")).scalar_one()
                == "committed"
            )


def test_deployed_shared_cache_read_uncommitted_is_refused():
    url = "sqlite:///file::memory:?cache=shared&uri=true"
    with deployed_sqlite_engine(url) as (engine, deployed_session):
        with deployed_session() as setup:
            setup.execute(text("CREATE TABLE task_state (value TEXT)"))
            setup.commit()
        caller = deployed_session()
        try:
            caller.execute(text("PRAGMA read_uncommitted=1"))
            caller.execute(text("INSERT INTO task_state VALUES ('uncommitted')"))
            _assert_refused(caller)
            with (
                engine.connect() as evidence_connection,
                pytest.raises(OperationalError),
            ):
                evidence_connection.execute(text("SELECT value FROM task_state"))
            assert (
                caller.execute(text("SELECT value FROM task_state")).scalar_one()
                == "uncommitted"
            )
        finally:
            caller.rollback()
            caller.close()
        with deployed_session() as reader:
            assert (
                reader.execute(text("SELECT count(*) FROM task_state")).scalar_one()
                == 0
            )


@pytest.mark.parametrize(
    ("poolclass", "url", "options"),
    [
        (
            NullPool,
            "shared",
            {},
        ),
        (
            QueuePool,
            None,
            {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.05},
        ),
    ],
)
def test_deployed_pool_variants_refuse_without_persisting_task_state(
    tmp_path: Path, poolclass, url, options
):
    kwargs = {"poolclass": poolclass, **options}
    if url == "shared":
        url = f"sqlite:///file:{tmp_path / uuid4().hex}?cache=shared&uri=true"
    with deployed_sqlite_engine(
        url or f"sqlite:///{tmp_path / f'{poolclass.__name__}.db'}", **kwargs
    ) as (_engine, deployed_session):
        with deployed_session() as setup:
            setup.execute(text("CREATE TABLE task_state (value TEXT)"))
            setup.commit()
        caller = deployed_session()
        try:
            caller.execute(text("INSERT INTO task_state VALUES ('pending')"))
            _assert_refused(caller)
        finally:
            caller.rollback()
            caller.close()
        with deployed_session() as reader:
            assert (
                reader.execute(text("SELECT count(*) FROM task_state")).scalar_one()
                == 0
            )
