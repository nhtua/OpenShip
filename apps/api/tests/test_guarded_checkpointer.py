import inspect
import uuid
from contextlib import contextmanager

import pytest


def test_serializer_remains_strict():
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    serializer = JsonPlusSerializer()
    with pytest.raises(TypeError):
        serializer.dumps_typed({"runtime": object()})
    with pytest.raises(TypeError):
        serializer.dumps_typed({"callable": lambda: None})


def test_guarded_saver_preserves_locked_upstream_signatures():
    from langgraph.checkpoint.postgres import PostgresSaver

    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver

    for method in ("put", "put_writes", "get_tuple"):
        assert inspect.signature(getattr(GuardedPostgresSaver, method)) == inspect.signature(
            getattr(PostgresSaver, method)
        )


def test_installed_saver_contract_is_accepted():
    from src.openship.runs.checkpoints import assert_locked_saver_contract

    assert_locked_saver_contract()


def test_checkpointer_enters_and_closes_upstream_context_once(monkeypatch):
    from src.openship.runs import checkpoints

    events = []

    class Saver:
        def setup(self):
            pass

    @contextmanager
    def factory(url):
        events.append(("enter", url))
        saver = Saver()
        try:
            yield saver
        finally:
            events.append(("exit", url))

    monkeypatch.setattr(
        "langgraph.checkpoint.postgres.PostgresSaver.from_conn_string", factory
    )
    monkeypatch.setattr(checkpoints, "_assert_required_tables", lambda _: None)
    with checkpoints.get_checkpointer("postgresql://unused") as saver:
        assert isinstance(saver, Saver)
    assert events == [("enter", "postgresql://unused"), ("exit", "postgresql://unused")]


def test_session_owner_is_runtime_only():
    from src.openship.runs.sessions.ownership import SessionOwner

    owner = SessionOwner(uuid.uuid4(), 1, uuid.uuid4(), 2)
    assert owner.epoch == 1
    assert not hasattr(owner, "model_dump")


def test_unguarded_pipeline_cursor_is_rejected():
    from src.openship.runs.sessions.checkpointer import (
        GuardedPostgresSaver,
        OwnershipError,
    )

    saver = GuardedPostgresSaver.__new__(GuardedPostgresSaver)
    saver._write_intent = False
    with pytest.raises(OwnershipError, match="guarded write"), saver._cursor(
        pipeline=True
    ):
        pass


def test_non_autocommit_connection_is_rejected():
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver
    from src.openship.runs.sessions.ownership import SessionOwner

    class NonAutocommitConnection:
        autocommit = False

    with pytest.raises(ValueError, match="autocommit=True"):
        GuardedPostgresSaver(
            NonAutocommitConnection(),  # type: ignore[arg-type]
            owner=SessionOwner(uuid.uuid4(), 1, uuid.uuid4(), 1),
        )
