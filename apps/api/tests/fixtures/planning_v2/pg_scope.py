"""Owned-schema PostgreSQL scope for the automated planning-v2 lanes (Task 19A).

Safety contract (P17/P18 of the Task 19 spec):

* automated connections target ONLY the dedicated ``openship_test`` database;
  the manual-QA ``openship`` database and every other target is rejected
  before any connect, DDL or process call,
* each fixture scope owns exactly one fresh schema
  ``planning_v2_test_<32 lowercase hex>``; teardown drops only a schema whose
  creation THIS context recorded - a name collision or a rolled-back create
  never hands cleanup ownership to this context, and cleanup is never keyed
  by name prefix alone,
* credentials travel through the process environment only: they never appear
  in argv, generated ini files, exception messages or object reprs,
* the Alembic child keeps its ``Config`` in memory (no credential-bearing ini
  exists at all, ignored or otherwise), and the scoped search path carries
  only the owned schema - ``public`` is omitted, so migrations and savers
  cannot fall through to shared tables.

Fixtures use :func:`open_pg_scope` for the whole scope lifecycle and
:func:`migrate_scope` for extra legs (historical revisions, downgrades).
``get_checkpointer`` and ``setup_checkpointer`` consume
:attr:`PgTestScope.database_url` (the psycopg form) unchanged.
"""

from __future__ import annotations

import secrets
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from subprocess import run
from typing import Literal

import psycopg
from psycopg import connect
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

TEST_DATABASE = "openship_test"
PG_LANE_SELECTOR = "OPENSHIP_TEST_PLANNING_V2_POSTGRES"
SCHEMA_PREFIX = "planning_v2_test_"
ACCEPTED_DRIVERS = ("postgres", "postgresql", "postgres+psycopg", "postgresql+psycopg")
SQL_DRIVER = "postgresql+psycopg"
#: Query parameters that cannot reroute a connection. Everything else - a
#: ``database``/``dbname`` override, a host re-point, an unknown keyword - is
#: refused. SSL/driver parameters and bounded waits stay available.
SAFE_QUERY_KEYS = frozenset(
    {
        "connect_timeout",
        "request_timeout",
        "prepare_threshold",
        "row_buffering_size",
        "ssl",
        "options",
    }
)
#: Session SET entries a lane may carry in psycopg's options string. Startup
#: SQL (``-s``), prepend directives (``!``) and any other name can reroute or
#: destroy, so they are refused.
SAFE_SET_OPTIONS = frozenset({"search_path", "lock_timeout", "statement_timeout", "connect_timeout"})


def require_lane(environ, selector: str) -> bool:
    """Selector gate: absent or non-``"1"`` means the lane is NOT selected.

    Calling this touches nothing: unselected lanes skip before credential
    resolution, connections, subprocesses or sandbox access.
    """
    return environ.get(selector, "") == "1"


def _validate_options(options: str) -> None:
    """Refuse startup SQL, prepend directives and non-session-safe SET names."""
    tokens = options.split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-c":
            index += 1
            if index >= len(tokens):
                raise ValueError("rejected unsafe connection option")
            entry = tokens[index]
        elif token.startswith("-c"):
            entry = token[2:]
        else:
            raise ValueError("rejected unsafe connection option")
        name, _sep, value = entry.partition("=")
        if name not in SAFE_SET_OPTIONS:
            raise ValueError("rejected unsafe connection option")
        if name == "search_path" and any(
            part.lower() == "public" for part in value.split(",")
        ):
            raise ValueError("public may not be part of a test-lane search path")
        index += 1


def test_database_url(raw_url: str) -> str:
    """Validate an automated-lane URL; return the canonical SQLAlchemy form.

    The database component must be exactly ``openship_test``; database-routing
    query overrides and unsafe connection options are refused, while SSL/driver
    parameters and bounded waits are preserved. Exception messages never
    contain the input URL.
    """
    parsed = make_url(raw_url)
    if parsed.drivername not in ACCEPTED_DRIVERS:
        raise ValueError("test lanes use the supported PostgreSQL psycopg driver only")
    if parsed.database != TEST_DATABASE:
        raise ValueError("automated lanes may only target the dedicated test database")
    for key, _value in parsed.query:
        if key not in SAFE_QUERY_KEYS:
            raise ValueError("test lanes reject connection-rerouting query parameters")
    _validate_options(dict(parsed.query).get("options", ""))
    return parsed.set(drivername=SQL_DRIVER).render_as_string(hide_password=False)


def _translate_for_psycopg(sql_url: str) -> str:
    """Same URL with only the SQLAlchemy driver suffix translated away."""
    return make_url(sql_url).set(drivername="postgresql").render_as_string(hide_password=False)


def _admin_url(url: str) -> str:
    """Drop the search_path option for teardown DDL; keep the bounded waits.

    The schema itself is named explicitly in the ``DROP SCHEMA`` statement, so
    cleanup never relies on the search path or a name-prefix sweep.
    """
    parsed = make_url(url)
    pairs = [(key, value) for key, value in parsed.query if key != "options"]
    return parsed.set(query=pairs or None).render_as_string(hide_password=False)


class PgTestScope:
    """One fixture's view of an owned schema inside ``openship_test``.

    ``schema`` and the scoped psycopg connection URL (:attr:`database_url`,
    consumed unchanged by ``get_checkpointer``/``setup_checkpointer``) are
    public; the engine and session factory are this scope's; creation
    ownership is private and only set once this context has successfully
    created its schema.
    """

    def __init__(
        self,
        schema: str,
        *,
        database_url: str = "",
        engine=None,
        sessions=None,
        created: bool = False,
    ) -> None:
        self.schema = schema
        self.database_url = database_url
        self.engine = engine
        self.sessions = sessions
        self.sql_url = ""
        self._owned_schema = created
        self._dropped = False

    def __repr__(self) -> str:
        # The URL (and therefore any credential) never appears in a repr.
        return f"<PgTestScope schema={self.schema!r} database={TEST_DATABASE}>"

    def verify_connections(self) -> None:
        """Prove SQLAlchemy and psycopg agree: test DB, this scope's schema."""
        if self.engine is None:
            raise ValueError("the scope has no application engine to verify")
        with self.engine.connect() as connection:
            database = connection.execute(text("SELECT current_database()")).scalar_one()
            schemas = connection.execute(text("SELECT current_schemas(false)")).scalar_one()
        if database != TEST_DATABASE:
            raise ValueError("the application connection left the test database")
        if list(schemas) != [self.schema]:
            raise ValueError("the application schema is not the owned schema")
        with connect(self.database_url) as connection:
            database = connection.execute("SELECT current_database()").fetchone()[0]
            schemas = connection.execute("SELECT current_schemas(false)").fetchone()[0]
        if database != TEST_DATABASE or list(schemas) != [self.schema]:
            raise ValueError("the psycopg connection does not see the owned schema")

    def close(self) -> None:
        """Dispose this scope and drop ONLY the schema it recorded as owned."""
        if self.engine is not None:
            self.engine.dispose()
        if self._dropped:
            return
        if not self._owned_schema:
            raise ValueError(
                f"refusing to drop schema {self.schema!r}: this context never created it"
            )
        self._dropped = True
        with connect(_admin_url(self.database_url)) as connection:
            connection.execute("DROP SCHEMA %%(name)s CASCADE", {"name": self.schema})

    def __enter__(self):
        raise TypeError("PgTestScope is not a context manager; use open_pg_scope")

    def __exit__(self, *exc):
        return False


def migrate_scope(
    scoped_url: str,
    *,
    workdir: Path,
    revision: str | None = "head",
    command: Literal["upgrade", "downgrade"] = "upgrade",
    timeout: int = 300,
) -> subprocess.CompletedProcess:
    """Run one maintained Alembic leg; the secret URL stays in the child env.

    The child builds its Alembic ``Config`` in memory - no generated ini file
    exists at all - and the maintained migration command is invoked
    programmatically. The return code and sanitized stdout/stderr remain
    available for refusal tests; the URL and its password are scrubbed from
    both streams.
    """
    api_root = Path(__file__).resolve().parents[3]
    script = (
        "import os, sys\n"
        "from alembic import command\n"
        "from alembic.config import Config\n"
        "cfg = Config()\n"
        "cfg.set_main_option('script_location', os.environ['OPENSHIP_ALEMBIC_SCRIPT_LOCATION'])\n"
        "cfg.set_main_option('sqlalchemy.url', os.environ['OPENSHIP_PG_MIGRATION_URL'].replace('%', '%%'))\n"
        "getattr(command, sys.argv[1])(cfg, *sys.argv[2:])\n"
    )
    arguments = [sys.executable, "-c", script, command]
    if revision is not None:
        arguments.append(revision)
    result = run(
        arguments,
        cwd=workdir,
        env={
            "PYTHONPATH": f"{api_root / 'src'}:{api_root}",
            "OPENSHIP_ALEMBIC_SCRIPT_LOCATION": str(api_root / "alembic"),
            "OPENSHIP_PG_MIGRATION_URL": scoped_url,
        },
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return subprocess.CompletedProcess(
        ["alembic", command, revision],
        result.returncode,
        _sanitize(result.stdout, scoped_url),
        _sanitize(result.stderr, scoped_url),
    )


def _sanitize(stream: str, secret_url: str) -> str:
    if secret_url and secret_url in stream:
        stream = stream.replace(secret_url, "[redacted-url]")
    parsed = make_url(secret_url) if secret_url else None
    credential = parsed.password if parsed else None
    user_and_password = (
        parsed.render_as_string(hide_password=False).partition("://")[2].partition("@")[0]
        if parsed
        else None
    )
    for token in (user_and_password, credential):
        if token and token in stream:
            stream = stream.replace(token, "[redacted]")
    return stream


@contextmanager
def open_pg_scope(raw_url: str, *, workdir: Path, revision: str = "head"):
    """Open one owned scope: validate, create, migrate and verify, then yield.

    Validation happens BEFORE any service access. The schema is created with a
    plain ``CREATE SCHEMA`` (no ``IF NOT EXISTS``): a name collision never
    hands cleanup ownership to this context. The scoped search path carries
    only the owned schema; the migration child sees the URL in its process
    environment only.
    """
    sql_url = test_database_url(raw_url)  # before any connection
    parsed = make_url(sql_url)
    schema = SCHEMA_PREFIX + secrets.token_hex(16)
    prior_options = dict(parsed.query).get("options", "")
    scoped_options = f"{prior_options} -c search_path={schema}".strip()
    query = [(key, value) for key, value in parsed.query if key != "options"]
    query.append(("options", scoped_options))
    scoped_sql = parsed.set(drivername=SQL_DRIVER).set(query=query).render_as_string(
        hide_password=False
    )
    admin = connect(
        _translate_for_psycopg(
            parsed.set(
                query=[(key, value) for key, value in parsed.query if key != "options"] or None
            ).render_as_string(hide_password=False)
        ),
        autocommit=True,
    )
    scope = PgTestScope(schema=schema)
    try:
        admin.execute("CREATE SCHEMA %%(name)s", {"name": schema})
        scope._owned_schema = True
        scope.database_url = _translate_for_psycopg(scoped_sql)
        scope.sql_url = scoped_sql
        scope.engine = create_engine(scoped_sql, pool_size=8, max_overflow=4)
        scope.sessions = sessionmaker(
            bind=scope.engine, autocommit=False, autoflush=False, expire_on_commit=False
        )
        migrated = migrate_scope(scoped_sql, workdir=workdir, revision=revision)
        assert migrated.returncode == 0, migrated.stderr
        with scope.engine.connect() as connection:
            database = connection.execute(text("SELECT current_database()")).scalar_one()
            schemas = connection.execute(text("SELECT current_schemas(false)")).scalar_one()
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if database != TEST_DATABASE:
            raise AssertionError(f"migration landed outside the test database: {database}")
        if list(schemas) != [schema] or "public" in schemas:
            raise AssertionError(f"migration schema identity broken: {schemas}")
    except BaseException:
        if scope._owned_schema:
            try:  # the create succeeded and this leg failed: drop our own schema
                admin.execute("DROP SCHEMA %%(name)s CASCADE", {"name": schema})
            except psycopg.Error as exc:
                print(f"cleanup of this scope's own create failed: {exc}")
        admin.close()
        raise
    admin.close()
    try:
        yield scope
    finally:
        if scope._dropped or scope._owned_schema:
            scope.close()  # cleanup is owned exactly by this context
