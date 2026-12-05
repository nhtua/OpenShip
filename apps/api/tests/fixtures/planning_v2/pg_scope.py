"""Owned-schema PostgreSQL scope for the automated planning-v2 lanes (Task 19A).

Safety contract (P17/P18 of the Task 19 spec):

* automated connections target ONLY the dedicated ``openship_test`` database;
  the manual-QA ``openship`` database and every other target is rejected
  before any connect, DDL or process call,
* each fixture scope owns exactly one fresh schema
  ``planning_v2_test_<32 lowercase hex>``; teardown drops only a schema whose
  creation THIS context recorded - a name collision or a rolled-back create
  never hands cleanup ownership to this context, and cleanup is never keyed
  by name prefix alone. The owned identifier is captured privately and is
  immutable through normal construction, so mutating the public ``schema``
  name cannot redirect cleanup to a foreign schema;
* credentials travel through the process environment only: they never appear
  in argv, generated ini files, exception messages or object reprs;
* the Alembic child keeps its ``Config`` in memory (no credential-bearing ini
  exists at all, ignored or otherwise), and the scoped search path carries
  only the owned schema - ``public`` is omitted, so migrations and savers
  cannot fall through to shared tables.

Fixtures use :func:`open_pg_scope` for the whole scope lifecycle (with
``revision=None`` for an owned-but-unmigrated scope, so a test can reproduce
its original historical migration sequence) and
:func:`migrate_scope` for extra legs (historical revisions, downgrades).
``get_checkpointer`` and ``setup_checkpointer`` consume
:attr:`PgTestScope.database_url` (the psycopg form) unchanged.
"""

from __future__ import annotations

import secrets
import subprocess
import sys
import warnings
from contextlib import contextmanager
from pathlib import Path
from subprocess import run

import psycopg
from psycopg import connect, sql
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
#: refused. SSL/driver parameters and bounded waits stay available: libpq
#: SSL settings (``sslmode``, ``sslrootcert``) are preserved on request.
SAFE_QUERY_KEYS = frozenset(
    {
        "connect_timeout",
        "request_timeout",
        "prepare_threshold",
        "row_buffering_size",
        "ssl",
        "sslmode",
        "sslrootcert",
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
    for key in parsed.query:
        if key not in SAFE_QUERY_KEYS:
            raise ValueError("test lanes reject connection-rerouting query parameters")
    _validate_options(dict(parsed.query.items()).get("options", ""))
    return parsed.set(drivername=SQL_DRIVER).render_as_string(hide_password=False)


def _render_psycopg_url(parsed) -> str:
    """psycopg-compatible rendering of a parsed SQLAlchemy URL.

    psycopg decodes URI query values with percent escapes only: an options
    string whose spaces were rendered as ``+`` (SQLAlchemy's form encoding)
    would become a bogus ``+name`` connection option. Spaces are re-encoded as
    ``%20`` so the session-level SET directives survive.
    """
    rendered = parsed.render_as_string(hide_password=False)
    head, sep, tail = rendered.partition("?")
    if not sep:
        return rendered
    return head + "?" + tail.replace("+", "%20")


def _translate_for_psycopg(sql_url: str) -> str:
    """Same URL with only the SQLAlchemy driver suffix translated away."""
    return _render_psycopg_url(make_url(sql_url).set(drivername="postgresql"))


def _query_without_options(url: str) -> list:
    return [
        (key, value)
        for key, value in make_url(url).query.items()
        if key != "options"
    ]


def _admin_url(url: str) -> str:
    """Drop the search_path option for teardown DDL; keep the bounded waits.

    The schema itself is named explicitly in the ``DROP SCHEMA`` statement, so
    cleanup never relies on the search path or a name-prefix sweep.
    """
    parsed = make_url(url)
    return _render_psycopg_url(parsed.set(query=_query_without_options(url) or []))


def scoped_search_path(sql_url: str, schema: str) -> str:
    """Return the scoped SQLAlchemy URL whose search path is only ``schema``.

    Prior SET options are preserved and the session-level ``search_path`` is
    (re-)set to the owned schema alone; because :func:`test_database_url`
    refuses any supplied ``public`` entry, the scoped path can never fall
    through to shared tables.
    """
    parsed = make_url(sql_url)
    prior = dict(parsed.query.items()).get("options", "")
    query = _query_without_options(sql_url)
    query.append(("options", f"{prior} -c search_path={schema}".strip()))
    return _render_psycopg_url(parsed.set(query=query))


class PgTestScope:
    """One fixture's view of an owned schema inside ``openship_test``.

    ``schema`` and the scoped psycopg connection URL (:attr:`database_url`,
    consumed unchanged by ``get_checkpointer``/``setup_checkpointer``) are
    public; the engine and session factory are this scope's. Creation
    ownership is private: normal construction can NOT claim it, only
    :func:`open_pg_scope` records the exact identifier once its own ``CREATE
    SCHEMA`` has succeeded, and cleanup uses that recorded identifier - never
    a public (and mutable) name.
    """

    def __init__(self, schema: str) -> None:
        self.schema = schema
        self.database_url = ""
        self.sql_url = ""
        self.engine = None
        self.sessions = None
        self._owned_schema: str | None = None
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
        if self._dropped:
            return
        if self._owned_schema is None:
            raise ValueError(
                f"refusing to drop schema {self.schema!r}: this context never created it"
            )
        if self.engine is not None:
            self.engine.dispose()
        with connect(_admin_url(self.database_url)) as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self._owned_schema))
            )
        self._dropped = True  # only after the cleanup actually succeeded

    def __enter__(self):
        raise TypeError("PgTestScope is not a context manager; use open_pg_scope")

    def __exit__(self, *exc):
        return False


def migrate_scope(
    scoped_url: str,
    *,
    workdir: Path,
    revision: str | None = "head",
    command: str = "upgrade",
    timeout: int = 300,
) -> subprocess.CompletedProcess:
    """Run one maintained Alembic leg; the secret URL stays in the child env.

    The child builds its Alembic ``Config`` in memory - no generated ini file
    exists at all - and the maintained migration command is invoked
    programmatically. The return code and sanitized stdout/stderr remain
    available for refusal tests; the URL and its password are scrubbed from
    both streams.
    """
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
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
        ["alembic", command] + ([revision] if revision is not None else []),
        result.returncode,
        _sanitize(result.stdout, scoped_url),
        _sanitize(result.stderr, scoped_url),
    )


def _sanitize(stream: str, secret_url: str) -> str:
    if secret_url and secret_url in stream:
        stream = stream.replace(secret_url, "[redacted-url]")
    parsed = make_url(secret_url) if secret_url else None
    user_and_password = (
        parsed.render_as_string(hide_password=False).partition("://")[2].partition("@")[0]
        if parsed
        else None
    )
    credential = parsed.password if parsed else None
    for token in (user_and_password, credential):
        if token and token in stream:
            stream = stream.replace(token, "[redacted]")
    return stream


def _drop_owned(scope: PgTestScope, admin) -> None:
    """Drop the schema THIS context recorded creating - exactly once per leg."""
    if scope._owned_schema is None:
        return
    admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(scope._owned_schema)))


@contextmanager
def open_pg_scope(raw_url: str, *, workdir: Path, revision: str | None = "head"):
    """Open one owned scope: validate, create, migrate and verify, then yield.

    Validation happens BEFORE any service access. The schema is created with a
    plain ``CREATE SCHEMA`` (no ``IF NOT EXISTS``): a name collision never
    hands cleanup ownership to this context. The scoped search path carries
    only the owned schema; the migration child sees the URL in its process
    environment only. ``revision=None`` keeps the scope owned but UNMIGRATED,
    so a test reproduces its original historical migration sequence itself.
    """
    sql_url = test_database_url(raw_url)  # before any connection
    schema = SCHEMA_PREFIX + secrets.token_hex(16)
    scoped_sql = scoped_search_path(sql_url, schema)
    admin = connect(_translate_for_psycopg(_admin_url(sql_url)), autocommit=True)
    scope = PgTestScope(schema=schema)
    try:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        scope._owned_schema = schema  # ownership recorded only after a successful create
        scope.database_url = _translate_for_psycopg(scoped_sql)
        scope.sql_url = scoped_sql
        scope.engine = create_engine(scoped_sql, pool_size=8, max_overflow=4)
        scope.sessions = sessionmaker(
            bind=scope.engine, autocommit=False, autoflush=False, expire_on_commit=False
        )
        if revision is not None:
            migrated = migrate_scope(scoped_sql, workdir=workdir, revision=revision)
            assert migrated.returncode == 0, migrated.stderr
        with scope.engine.connect() as connection:
            database = connection.execute(text("SELECT current_database()")).scalar_one()
            schemas = connection.execute(text("SELECT current_schemas(false)")).scalar_one()
            if revision is not None:
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if database != TEST_DATABASE:
            raise AssertionError(f"migration landed outside the test database: {database}")
        if list(schemas) != [schema] or "public" in schemas:
            raise AssertionError(f"migration schema identity broken: {schemas}")
    except BaseException:
        if scope.engine is not None:
            scope.engine.dispose()  # a created engine never leaks past failed setup
        if scope._owned_schema is not None:
            try:  # the create succeeded and this leg failed: drop our own schema
                _drop_owned(scope, admin)
            except psycopg.Error as exc:
                warnings.warn(
                    f"cleanup of this scope's own create failed: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
        admin.close()
        raise
    admin.close()
    try:
        yield scope
    finally:
        if scope._owned_schema is not None:
            scope.close()  # cleanup is owned exactly by this context
