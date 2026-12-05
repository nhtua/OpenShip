"""Classify committed-evidence reads using the application's SQLite setup."""

import ast
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, QueuePool, SingletonThreadPool

from src.openship.providers.errors import (
    RETRYABLE_ERROR_CODES,
    SAFE_MESSAGES,
    ProviderError,
)
from src.openship.runs.tasks import inputs
from src.openship.runs.tasks.inputs import _independent_session


@contextmanager
def deployed_sqlite_engine(url: str, **engine_options):
    """Mirror database/session.py's engine event and sessionmaker binding."""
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


class _RefusalSiteVisitor(ast.NodeVisitor):
    def __init__(self):
        self.context: tuple[tuple[str, str, str], ...] = ()
        self.sites: list[_RefusalSite] = []

    def _visit_branch(self, kind, source, arm, statements):
        previous_context = self.context
        self.context = (*previous_context, (kind, source, arm))
        try:
            for statement in statements:
                self.visit(statement)
        finally:
            self.context = previous_context

    def visit_If(self, node):
        condition = ast.unparse(node.test)
        self._visit_branch("if", condition, "body", node.body)
        self._visit_branch("if", condition, "else", node.orelse)

    def visit_ExceptHandler(self, node):
        exception_type = ast.unparse(node.type) if node.type else "bare"
        self._visit_branch("except", exception_type, "body", node.body)

    def visit_Call(self, node):
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "_refused"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "task_input_committed_read_unavailable"
            and isinstance(node.args[1], ast.Constant)
        ):
            self.sites.append(
                _RefusalSite(
                    context=self.context,
                    code=node.args[0].value,
                    message=node.args[1].value,
                )
            )
        self.generic_visit(node)


@dataclass(frozen=True)
class _RefusalSite:
    context: tuple[tuple[str, str, str], ...]
    code: str
    message: str


def _refusal_sites(source: str, function_name: str) -> list[_RefusalSite]:
    tree = ast.parse(source)
    guard = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == function_name
    )
    visitor = _RefusalSiteVisitor()
    visitor.visit(guard)
    return visitor.sites


def _matching_sites(
    sites: list[_RefusalSite],
    branch_context: tuple[tuple[str, str, str], ...],
    code: str = "task_input_committed_read_unavailable",
) -> list[_RefusalSite]:
    return [
        site for site in sites if site.context == branch_context and site.code == code
    ]


def _one_refusal_message(
    sites: list[_RefusalSite],
    branch_context: tuple[tuple[str, str, str], ...],
) -> str:
    matching = _matching_sites(sites, branch_context)
    assert len(matching) == 1, (
        f"expected exactly one refusal site for {branch_context!r}, "
        f"found {len(matching)}"
    )
    return matching[0].message


def _guard_sites() -> list[_RefusalSite]:
    return _refusal_sites(Path(inputs.__file__).read_text(), "_independent_session")


def _guard_message(
    branch_context: tuple[tuple[str, str, str], ...],
) -> str:
    return _one_refusal_message(_guard_sites(), branch_context)


def _assert_refused(session, branch_context):
    with pytest.raises(HTTPException) as raised, _independent_session(session):
        pytest.fail("refused engine unexpectedly yielded an evidence session")
    detail = raised.value.detail["error"]
    assert detail["code"] == "task_input_committed_read_unavailable"
    assert detail["message"] == _guard_message(branch_context)
    public_failure = ProviderError(detail["code"])
    assert public_failure.safe_message == SAFE_MESSAGES[detail["code"]]
    assert public_failure.public["message"] == SAFE_MESSAGES[detail["code"]]
    assert detail["code"] not in RETRYABLE_ERROR_CODES
    return detail


POOL_BRANCH = (("if", "type(engine.pool) not in {QueuePool, NullPool}", "body"),)
TIMEOUT_BRANCH = (("except", "SQLAlchemyTimeoutError", "body"),)
IDENTITY_BRANCH = (("if", "caller_driver is evidence_driver", "body"),)
SHARED_CACHE_BRANCH = (
    ("if", "engine.dialect.name == 'sqlite'", "body"),
    (
        "if",
        (
            "mode or not creator_known or (not main_database) or "
            "(engine.url.query.get('cache') == 'shared')"
        ),
        "body",
    ),
)


def test_refusal_site_matcher_preserves_duplicate_sites_and_branch_arms():
    inline_source = """
def guard_shaped(flag):
    if flag:
        _refused("task_input_committed_read_unavailable", "body-one")
        _refused("task_input_committed_read_unavailable", "body-two")
    else:
        _refused("task_input_committed_read_unavailable", "else")
"""
    sites = _refusal_sites(inline_source, "guard_shaped")
    body_key = (("if", "flag", "body"),)
    else_key = (("if", "flag", "else"),)
    absent_key = (("if", "missing_condition", "body"),)

    body_sites = _matching_sites(sites, body_key)
    else_sites = _matching_sites(sites, else_key)
    assert len(sites) == 3
    assert [site.message for site in body_sites] == ["body-one", "body-two"]
    assert [site.message for site in else_sites] == ["else"]
    assert not set(body_sites).intersection(else_sites)

    with pytest.raises(
        AssertionError,
        match="expected exactly one refusal site.*found 0",
    ):
        _one_refusal_message(sites, absent_key)
    with pytest.raises(
        AssertionError,
        match="expected exactly one refusal site.*found 2",
    ):
        _one_refusal_message(sites, body_key)


def test_each_real_guard_branch_key_resolves_to_exactly_one_site():
    sites = _guard_sites()
    for branch_key in (
        POOL_BRANCH,
        TIMEOUT_BRANCH,
        IDENTITY_BRANCH,
        SHARED_CACHE_BRANCH,
    ):
        assert len(_matching_sites(sites, branch_key)) == 1
        assert _one_refusal_message(sites, branch_key)


def test_deployed_file_engine_reads_only_committed_rows_on_independent_connection(
    tmp_path: Path,
):
    with deployed_sqlite_engine(f"sqlite:///{tmp_path / 'evidence.db'}") as (
        engine,
        deployed_session,
    ):
        assert type(engine.pool) is QueuePool
        with deployed_session() as writer:
            writer.execute(text("CREATE TABLE task_state (value TEXT)"))
            writer.execute(text("INSERT INTO task_state VALUES ('committed')"))
            writer.commit()

        with deployed_session() as caller:
            caller.execute(text("INSERT INTO task_state VALUES ('uncommitted')"))
            caller_connection = caller.connection()
            caller_driver = caller_connection.connection.driver_connection
            with _independent_session(caller) as evidence:
                evidence_connection = evidence.connection()
                evidence_driver = evidence_connection.connection.driver_connection
                assert evidence_driver is not caller_driver
                assert (
                    evidence_connection.exec_driver_sql(
                        "PRAGMA read_uncommitted"
                    ).scalar_one()
                    == 0
                )
                assert evidence.execute(
                    text("SELECT value FROM task_state")
                ).scalars().all() == ["committed"]
            caller.rollback()


def test_file_backed_nullpool_is_independent_and_committed_only(tmp_path: Path):
    with deployed_sqlite_engine(
        f"sqlite:///{tmp_path / 'nullpool.db'}", poolclass=NullPool
    ) as (engine, deployed_session):
        assert type(engine.pool) is NullPool
        with deployed_session() as writer:
            writer.execute(text("CREATE TABLE task_state (value TEXT)"))
            writer.execute(text("INSERT INTO task_state VALUES ('committed')"))
            writer.commit()
        with deployed_session() as caller:
            caller.execute(text("INSERT INTO task_state VALUES ('uncommitted')"))
            caller_driver = caller.connection().connection.driver_connection
            with _independent_session(caller) as evidence:
                evidence_connection = evidence.connection()
                assert (
                    evidence_connection.connection.driver_connection
                    is not caller_driver
                )
                assert (
                    evidence_connection.exec_driver_sql(
                        "PRAGMA read_uncommitted"
                    ).scalar_one()
                    == 0
                )
                assert evidence.execute(
                    text("SELECT value FROM task_state")
                ).scalars().all() == ["committed"]
            caller.rollback()


def test_shared_cache_dirty_reader_hazard_and_guard_refusal():
    url = f"sqlite:///file:shared-{uuid4().hex}?mode=memory&cache=shared&uri=true"
    # SQLAlchemy currently selects SingletonThreadPool for this URL by default.
    # QueuePool here gives the two raw connections distinct physical readers so
    # this test can observe SQLite's shared-cache dirty-read hazard itself.
    with deployed_sqlite_engine(url, poolclass=QueuePool) as (engine, deployed_session):
        with deployed_session() as setup:
            setup.execute(text("CREATE TABLE task_state (value TEXT)"))
            setup.commit()

        caller = deployed_session()
        try:
            caller.execute(text("INSERT INTO task_state VALUES ('uncommitted')"))
            caller_connection = caller.connection()
            caller_driver = caller_connection.connection.driver_connection

            with engine.connect() as dirty_reader:
                dirty_driver = dirty_reader.connection.driver_connection
                assert dirty_driver is not caller_driver
                dirty_reader.exec_driver_sql("PRAGMA read_uncommitted=1")
                assert (
                    dirty_reader.exec_driver_sql("PRAGMA read_uncommitted").scalar_one()
                    == 1
                )
                observed = dirty_reader.execute(
                    text("SELECT value FROM task_state")
                ).scalar_one()
                assert observed == "uncommitted"
                dirty_reader.exec_driver_sql("PRAGMA read_uncommitted=0")

            evidence_checkouts = []

            def record_guard_evidence_checkout(dbapi_connection, _record, _proxy):
                database_list = dbapi_connection.execute(
                    "PRAGMA database_list"
                ).fetchall()
                main_file = next(
                    filename for _seq, name, filename in database_list if name == "main"
                )
                evidence_checkouts.append(
                    (
                        dbapi_connection,
                        dbapi_connection.execute("PRAGMA read_uncommitted").fetchone()[
                            0
                        ],
                        main_file,
                    )
                )

            event.listen(engine, "checkout", record_guard_evidence_checkout)
            try:
                _assert_refused(caller, SHARED_CACHE_BRANCH)
            finally:
                event.remove(engine, "checkout", record_guard_evidence_checkout)

            assert len(evidence_checkouts) == 1
            (
                evidence_driver,
                evidence_read_uncommitted,
                evidence_main_file,
            ) = evidence_checkouts[0]
            assert evidence_driver is not caller_driver
            assert evidence_read_uncommitted == 0
            assert evidence_main_file == ""
            assert engine.url.query.get("cache") == "shared"
            creator = getattr(engine.pool, "_creator", None)
            creator_known = (
                creator is not None
                and getattr(creator, "__name__", None) == "connect"
                and "sqlalchemy" in getattr(creator, "__module__", "")
            )
            assert creator_known
            assert (
                caller.execute(text("SELECT value FROM task_state")).scalar_one()
                == "uncommitted"
            )
        finally:
            caller.rollback()
            caller.close()
        with deployed_session() as after_rollback:
            assert (
                after_rollback.execute(
                    text("SELECT count(*) FROM task_state")
                ).scalar_one()
                == 0
            )


def test_pool_class_refusal_uses_its_maintained_branch_message(tmp_path: Path):
    with deployed_sqlite_engine(
        f"sqlite:///{tmp_path / 'unsupported-pool.db'}",
        poolclass=SingletonThreadPool,
    ) as (_engine, deployed_session):
        with deployed_session() as setup:
            setup.execute(text("CREATE TABLE task_state (value TEXT)"))
            setup.commit()
        caller = deployed_session()
        try:
            caller.execute(text("INSERT INTO task_state VALUES ('pending')"))
            _assert_refused(caller, POOL_BRANCH)
        finally:
            caller.rollback()
            caller.close()
        with deployed_session() as reader:
            assert (
                reader.execute(text("SELECT count(*) FROM task_state")).scalar_one()
                == 0
            )


def test_exhausted_queue_pool_refusal_uses_timeout_branch_message(tmp_path: Path):
    with deployed_sqlite_engine(
        f"sqlite:///{tmp_path / 'exhausted-pool.db'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.05,
    ) as (_engine, deployed_session):
        with deployed_session() as setup:
            setup.execute(text("CREATE TABLE task_state (value TEXT)"))
            setup.commit()
        caller = deployed_session()
        try:
            caller.execute(text("INSERT INTO task_state VALUES ('pending')"))
            _assert_refused(caller, TIMEOUT_BRANCH)
        finally:
            caller.rollback()
            caller.close()
        with deployed_session() as reader:
            assert (
                reader.execute(text("SELECT count(*) FROM task_state")).scalar_one()
                == 0
            )


def test_reused_dbapi_connection_refusal_uses_identity_branch_message(
    tmp_path: Path,
):
    """Reach the identity branch using a customized, non-deployed creator."""
    database_path = tmp_path / "same-connection.db"
    shared_dbapi = sqlite3.connect(database_path)
    shared_dbapi.execute("CREATE TABLE task_state (value TEXT)")
    shared_dbapi.commit()

    def connect_same_dbapi():
        return shared_dbapi

    with deployed_sqlite_engine(
        f"sqlite:///{database_path}",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        creator=connect_same_dbapi,
    ) as (_engine, deployed_session):
        caller = deployed_session()
        try:
            caller.execute(text("INSERT INTO task_state VALUES ('pending')"))
            caller_driver = caller.connection().connection.driver_connection
            _assert_refused(caller, IDENTITY_BRANCH)
            assert caller_driver is shared_dbapi
        finally:
            caller.rollback()
            caller.close()
