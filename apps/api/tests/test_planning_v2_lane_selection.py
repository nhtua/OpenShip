"""Task 19A - lane selection guards and the owned-schema isolation proof.

Credential-free cases run in every default lane and prove:

* an unselected selector means no service access at all: even a bad target
  ``openship`` URL and poison connections/process spies stay untouched,
* a supplied unsafe URL is rejected before any connect/DDL/process call,
* cleanup never drops a schema this context did not create, and ``public``
  is never a usable search path for a test lane.

The ``postgres`` marked case runs only when the lane is explicitly
selected and proves real isolation: application (SQLAlchemy), Alembic and
saver (psycopg) connections all share one owned schema inside
``openship_test``, and closing one scope cannot disturb the other's
survivors.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.fixtures.planning_v2 import pg_scope as pg_scope_module
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    PgTestScope,
    open_pg_scope,
    require_lane,
)
from tests.fixtures.planning_v2.pg_scope import (
    # the helper's name starts with ``test_``: alias it so pytest does not
    # collect it as a test case in this module
    test_database_url as reject_database_url,
)

SELECTED = PG_LANE_SELECTOR
QA_DATABASE = "openship"  # the manual-QA database an automated lane must never target

#: An unsafe target URL used only to prove the guard fires first. The path is
#: a credential-free sentinel: no real endpoint appears in this file.
BAD_TARGET = "postgresql://sentinel-no-secret@127.0.0.1:1/openship"


class _ServiceSpy:
    """Records service-access attempts; a credential-free lane must make none."""

    def __init__(self, label: str, calls: list):
        self.label = label
        self.calls = calls

    def __call__(self, *args, **kwargs):
        self.calls.append(self.label)
        raise AssertionError(f"service access {self.label} was attempted")


def _poison(monkeypatch, calls: list) -> None:
    """Install spies inside the helper module: any service access is caught."""
    monkeypatch.setattr(pg_scope_module, "connect", _ServiceSpy("connect", calls))
    monkeypatch.setattr(pg_scope_module, "create_engine", _ServiceSpy("create_engine", calls))
    monkeypatch.setattr(pg_scope_module, "run", _ServiceSpy("run", calls))


def test_pg_scope_rejects_manual_qa_database_before_connect(monkeypatch):
    calls: list = []
    _poison(monkeypatch, calls)
    with pytest.raises(ValueError) as refused, open_pg_scope(
        BAD_TARGET,
        workdir=Path(tempfile.mkdtemp(prefix="openship-19a-refused-")),
    ):
        pass
    assert calls == []  # rejected openship target, before any connection
    message = str(refused.value)
    for secret in (QA_DATABASE, "sentinel-no-secret", BAD_TARGET):
        assert secret not in message


def test_pg_scope_rejects_public_or_foreign_schema_cleanup(monkeypatch):
    calls: list = []
    _poison(monkeypatch, calls)
    # 1. public-fallback search paths, database-routing query overrides and
    #    unsafe connection options are refused at validation time.
    for unsafe in (
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20search_path%3Dpublic",
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20search_path%3Dother%2Cpublic",
        "postgresql://x@127.0.0.1:1/openship_test?database=openship",
        "postgresql://x@127.0.0.1:1/openship_test?dbname=openship",
        "postgresql://x@127.0.0.1:1/openship_test?options=-s%20DROP%20TABLE%20x",
        "postgresql://x@127.0.0.1:1/openship_test?options=-c%20target%3Delsewhere",
    ):
        with pytest.raises(ValueError):
            reject_database_url(unsafe)
    assert calls == []
    # 2. a scope whose schema it never created refuses cleanup.
    unowned = PgTestScope(schema="planning_v2_test_deadbeefdeadbeefdeadbeefdeadbeef")
    with pytest.raises(ValueError) as refused:
        unowned.close()
    assert calls == []
    assert unowned.schema in str(refused.value)
    assert "public" not in str(refused.value)


def test_unselected_lanes_have_no_service_side_effects(monkeypatch):
    calls: list = []
    _poison(monkeypatch, calls)
    environ_without_selector = {"TEST_POSTGRES_URL": BAD_TARGET}
    for environ in (
        environ_without_selector,  # a URL alone selects nothing
        {**environ_without_selector, SELECTED: "0"},
        {**environ_without_selector, SELECTED: "true"},
        {SELECTED: "", "TEST_POSTGRES_URL": BAD_TARGET},
        {},
    ):
        assert require_lane(environ, SELECTED) is False
    assert pg_scope_module.require_lane(os.environ, SELECTED) is (
        os.environ.get(SELECTED, "") == "1"
    )
    assert calls == []


@pytest.fixture
def two_pg_scopes(tmp_path):
    """Two owned scopes for the isolation proof, only when the lane is selected."""
    if not require_lane(os.environ, SELECTED):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    url = os.environ.get("TEST_POSTGRES_URL", "")
    stack = ExitStack()
    scopes = []
    try:
        for index in range(2):
            scopes.append(stack.enter_context(open_pg_scope(url, workdir=tmp_path / f"scope-{index}")))
    except BaseException:
        stack.close()
        raise
    yield scopes
    stack.close()


@pytest.mark.postgres
def test_application_migration_and_saver_share_owned_test_schema(two_pg_scopes):
    """Application, Alembic and saver connections share one owned schema."""
    first, second = two_pg_scopes
    first.verify_connections()
    second.verify_connections()
    assert first.schema != second.schema
    for scope in (first, second):
        with scope.engine.connect() as connection:
            assert connection.execute(text("SELECT current_database()")).scalar_one() == "openship_test"
            observed = connection.execute(text("SELECT current_schemas(false)")).scalar_one()
            assert observed == (scope.schema,)
            assert "public" not in observed
            stamp = connection.execute(
                text(f'SELECT version_num FROM "{scope.schema}".alembic_version')
            ).scalar_one()
            assert stamp == "planning046"  # current head: 46 revisions applied
            for table in ("conversation_sessions", "session_entries", "checkpoints"):
                assert connection.execute(
                    text(f'SELECT to_regclass("{scope.schema}".{table})')
                ).scalar_one() is not None
                assert connection.execute(
                    text(f'SELECT to_regclass("public".{table})')
                ).scalar_one() is None  # no canary in shared/public tables
    # application rows and saver tables both live in the owned schema
    sentinel = "sentinel-thread-for-19a"
    with psycopg.connect(first.database_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id,"
            " parent_checkpoint_id, checkpoint, metadata)"
            " VALUES (%s, '', %s, NULL, %s, %s)",
            (
                sentinel,
                "sentinel-ckpt",
                psycopg.types.json.Jsonb({}),
                psycopg.types.json.Jsonb({}),
            ),
        )
    with psycopg.connect(first.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 1
    with psycopg.connect(second.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 0  # the other scope never sees this canary
    with PostgresSaver.from_conn_string(first.database_url) as saver:
        with saver.conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_schema()")
            seen_database, seen_schema = cur.fetchone()
        assert (seen_database, seen_schema) == ("openship_test", first.schema)
    second.close()
    with psycopg.connect(first.database_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (sentinel,)
        ).fetchone()[0] == 1  # survivor_sentinel == original_sentinel
    with Session(first.sessions) as db:
        assert db.execute(
            text("SELECT count(*) FROM conversation_sessions")
        ).scalar_one() == 0  # the application session factory shares the schema
    first.close()
