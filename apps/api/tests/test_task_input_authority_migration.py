"""PostgreSQL migration safety tests using uniquely owned schemas.

Every leg pins the ``planning044 -> planning045`` transition EXPLICITLY rather
than ``head``: these schemas are hand-built at ``planning044``, so a ``head``
walk would also replay the generations after 045, whose preflights read tables
this fixture never creates. The boundary under test stays the same at any head.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres


def _run_alembic(api_root: Path, tmp_path: Path, url: str, *args: str):
    config_path = tmp_path / f"alembic-{uuid.uuid4().hex}.ini"
    config_path.write_text(
        f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
        f"sqlalchemy.url = {url.replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n"
        "[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers =\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
    )
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(config_path), *args],
        cwd=api_root,
        env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.fixture
def owned_schema(tmp_path):
    endpoint = os.environ.get("TEST_POSTGRES_URL")
    if not endpoint:
        pytest.skip(
            "TEST_POSTGRES_URL is required for PostgreSQL migration qualification"
        )
    base_url = bounded_postgres_url(endpoint)
    parsed = make_url(base_url)
    schema = f"openship_task_input_{uuid.uuid4().hex}"
    admin = create_engine(base_url)
    created = False
    engine = None
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()}, append=False
        ).render_as_string(hide_password=False)
        engine = create_engine(url)
        yield schema, url, engine
    finally:
        if engine is not None:
            engine.dispose()
        if created and re.fullmatch(r"openship_task_input_[0-9a-f]{32}", schema):
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_fresh_schema_upgrades_to_planning045(owned_schema, tmp_path):
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[1]
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert upgraded.returncode == 0, upgraded.stderr
    with create_engine(url).connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == ("planning045")
        columns = {
            item["name"]
            for item in connection.dialect.get_columns(
                connection, "task_input_bindings"
            )
        }
        assert {"plan_id", "plan_digest", "session_id", "session_epoch"} <= columns
        task_input_columns = {
            item["name"]: item
            for item in connection.dialect.get_columns(
                connection, "task_input_bindings"
            )
        }
        assert task_input_columns["producer_run_required"]["nullable"] is True
        foreign_keys = {
            item["name"]
            for item in connection.dialect.get_foreign_keys(
                connection, "task_input_bindings"
            )
        }
        assert {
            "fk_task_input_bindings_plan_id",
            "fk_task_input_bindings_session_id",
        } <= foreign_keys


@pytest.mark.parametrize(
    ("size_sql", "media_sql"),
    [("0", "NULL"), ("NULL", "'text/plain'")],
)
def test_planning044_transition_preserves_one_sided_artifact_metadata(
    owned_schema, tmp_path, size_sql, media_sql
):
    _, url, engine = owned_schema
    api_root = Path(__file__).parents[1]
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        )
        connection.execute(text("INSERT INTO alembic_version VALUES ('planning044')"))
        connection.execute(text("CREATE TABLE task_plans (id UUID PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE conversation_sessions (id UUID PRIMARY KEY)"))
        connection.execute(
            text(
                "CREATE TABLE task_input_bindings (id UUID PRIMARY KEY, task_id UUID NOT NULL, "
                "plan_revision INTEGER NOT NULL, step_id VARCHAR(64) NOT NULL, artifact_id UUID NOT NULL, "
                "producer_run_id UUID, purpose VARCHAR(64) NOT NULL, artifact_sha256 VARCHAR(64) NOT NULL, "
                "artifact_size_bytes INTEGER, artifact_media_type VARCHAR(127))"
            )
        )
        row_id = uuid.uuid4()
        connection.execute(
            text(
                "INSERT INTO task_input_bindings VALUES "
                "(:id, :task, 1, 'legacy', :artifact, NULL, 'data', :hash, "
                f"{size_sql}, {media_sql})"
            ),
            {"id": row_id, "task": uuid.uuid4(), "artifact": uuid.uuid4(), "hash": "a" * 64},
        )
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT artifact_size_bytes, artifact_media_type FROM task_input_bindings WHERE id=:id"),
            {"id": row_id},
        ).one() == (None if size_sql == "NULL" else 0, None if media_sql == "NULL" else "text/plain")


@pytest.mark.parametrize(
    ("size_sql", "media_sql"),
    [("0", "NULL"), ("NULL", "'text/plain'")],
)
def test_sqlite_planning044_transition_preserves_one_sided_artifact_metadata(
    tmp_path, size_sql, media_sql
):
    database = tmp_path / f"legacy-{uuid.uuid4().hex}.sqlite"
    url = f"sqlite:///{database}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO alembic_version VALUES ('planning044')"))
        connection.execute(text("CREATE TABLE task_plans (id CHAR(32) PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE conversation_sessions (id CHAR(32) PRIMARY KEY)"))
        connection.execute(
            text(
                "CREATE TABLE task_input_bindings (id CHAR(32) PRIMARY KEY, task_id CHAR(32) NOT NULL, "
                "plan_revision INTEGER NOT NULL, step_id VARCHAR(64) NOT NULL, artifact_id CHAR(32) NOT NULL, "
                "producer_run_id CHAR(32), purpose VARCHAR(64) NOT NULL, artifact_sha256 VARCHAR(64) NOT NULL, "
                "artifact_size_bytes INTEGER, artifact_media_type VARCHAR(127))"
            )
        )
        row_id = uuid.uuid4().hex
        connection.execute(
            text(
                "INSERT INTO task_input_bindings VALUES "
                "(:id, :task, 1, 'legacy', :artifact, NULL, 'data', :hash, "
                f"{size_sql}, {media_sql})"
            ),
            {"id": row_id, "task": uuid.uuid4().hex, "artifact": uuid.uuid4().hex, "hash": "a" * 64},
        )
    api_root = Path(__file__).parents[1]
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT artifact_size_bytes, artifact_media_type FROM task_input_bindings WHERE id=:id"),
            {"id": row_id},
        ).one() == (None if size_sql == "NULL" else 0, None if media_sql == "NULL" else "text/plain")
    engine.dispose()


def test_downgrade_acquires_exclusion_before_authority_preflight():
    migration = Path(__file__).parents[1] / "alembic/versions/045_task_input_authority.py"
    source = migration.read_text()
    downgrade = source.split("def downgrade() -> None:", maxsplit=1)[1]
    assert downgrade.index("LOCK TABLE task_input_bindings IN ACCESS EXCLUSIVE MODE") < downgrade.index(
        "SELECT COUNT(*) FROM task_input_bindings"
    )
    assert downgrade.index("UPDATE task_input_bindings SET id = id WHERE 0") < downgrade.index(
        "SELECT COUNT(*) FROM task_input_bindings"
    )


def test_downgrade_outcome_does_not_depend_on_legacy_producer_marker(
    owned_schema, tmp_path
):
    _, url, engine = owned_schema
    api_root = Path(__file__).parents[1]
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        )
        connection.execute(text("INSERT INTO alembic_version VALUES ('planning044')"))
        connection.execute(text("CREATE TABLE task_plans (id UUID PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE runs (id UUID PRIMARY KEY)"))
        connection.execute(
            text("CREATE TABLE conversation_sessions (id UUID PRIMARY KEY)")
        )
        connection.execute(
            text(
                "CREATE TABLE task_input_bindings ("
                "id UUID PRIMARY KEY, task_id UUID NOT NULL, plan_revision INTEGER NOT NULL, "
                "step_id VARCHAR(64) NOT NULL, artifact_id UUID NOT NULL, "
                "producer_run_id UUID REFERENCES runs(id) ON DELETE SET NULL, "
                "purpose VARCHAR(64) NOT NULL, artifact_sha256 VARCHAR(64) NOT NULL, "
                "artifact_size_bytes INTEGER, artifact_media_type VARCHAR(127))"
            )
        )
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.begin() as connection:
        for marker in (False, True):
            connection.execute(
                text(
                    "INSERT INTO task_input_bindings "
                    "(id, task_id, plan_revision, step_id, artifact_id, producer_run_id, "
                    "purpose, artifact_sha256, producer_run_required) "
                    "VALUES (:id, :task, 1, :step, :artifact, NULL, 'data', :hash, :marker)"
                ),
                {
                    "id": uuid.uuid4(),
                    "task": uuid.uuid4(),
                    "step": f"marker-{marker}",
                    "artifact": uuid.uuid4(),
                    "hash": "a" * 64,
                    "marker": marker,
                },
            )

    downgraded = _run_alembic(api_root, tmp_path, url, "downgrade", "planning044")
    assert downgraded.returncode == 0, downgraded.stderr


def test_planning044_transition_preserves_incomplete_rows_and_downgrade_refuses(
    owned_schema, tmp_path
):
    _, url, engine = owned_schema
    api_root = Path(__file__).parents[1]
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        )
        connection.execute(text("INSERT INTO alembic_version VALUES ('planning044')"))
        connection.execute(text("CREATE TABLE task_plans (id UUID PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE runs (id UUID PRIMARY KEY)"))
        connection.execute(
            text("CREATE TABLE conversation_sessions (id UUID PRIMARY KEY)")
        )
        connection.execute(
            text(
                "CREATE TABLE task_input_bindings ("
                "id UUID PRIMARY KEY, task_id UUID NOT NULL, plan_revision INTEGER NOT NULL, "
                "step_id VARCHAR(64) NOT NULL, artifact_id UUID NOT NULL, "
                "producer_run_id UUID REFERENCES runs(id) ON DELETE SET NULL, "
                "purpose VARCHAR(64) NOT NULL, "
                "artifact_sha256 VARCHAR(64) NOT NULL, artifact_size_bytes INTEGER, "
                "artifact_media_type VARCHAR(127))"
            )
        )
        legacy_id = uuid.uuid4()
        connection.execute(
            text(
                "INSERT INTO task_input_bindings "
                "(id, task_id, plan_revision, step_id, artifact_id, purpose, "
                "artifact_sha256) VALUES (:id, :task, 1, 'legacy', :artifact, 'data', :hash)"
            ),
            {
                "id": legacy_id,
                "task": uuid.uuid4(),
                "artifact": uuid.uuid4(),
                "hash": "a" * 64,
            },
        )
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.begin() as connection:
        assert connection.execute(
            text(
                "SELECT plan_id, plan_digest, session_id, session_epoch, "
                "artifact_size_bytes, artifact_media_type, producer_run_id, "
                "producer_run_required FROM task_input_bindings WHERE id=:id"
            ),
            {"id": legacy_id},
        ).one() == (None, None, None, None, None, None, None, None)
        plan_id, session_id = uuid.uuid4(), uuid.uuid4()
        producer_id, alternate_producer_id = uuid.uuid4(), uuid.uuid4()
        connection.execute(text("INSERT INTO task_plans VALUES (:id)"), {"id": plan_id})
        connection.execute(text("INSERT INTO runs VALUES (:id)"), {"id": producer_id})
        connection.execute(
            text("INSERT INTO runs VALUES (:id)"), {"id": alternate_producer_id}
        )
        connection.execute(
            text("INSERT INTO conversation_sessions VALUES (:id)"), {"id": session_id}
        )
        pinned_id = uuid.uuid4()
        connection.execute(
            text(
                "INSERT INTO task_input_bindings "
                "(id, task_id, plan_revision, plan_id, plan_digest, session_id, "
                "session_epoch, step_id, artifact_id, producer_run_id, purpose, artifact_sha256, "
                "artifact_size_bytes, artifact_media_type) VALUES "
                "(:id, :task, 1, :plan, :digest, :session, 1, 'pinned', :artifact, :producer, "
                "'data', :hash, 0, 'text/plain')"
            ),
            {
                "id": pinned_id,
                "task": uuid.uuid4(),
                "plan": plan_id,
                "digest": "b" * 64,
                "session": session_id,
                "artifact": uuid.uuid4(),
                "producer": producer_id,
                "hash": "c" * 64,
            },
        )
        with (
            pytest.raises(
                SQLAlchemyError, match="task input authority pins are immutable"
            ),
            connection.begin_nested(),
        ):
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET plan_digest=:digest WHERE id=:id"
                ),
                {"digest": "d" * 64, "id": pinned_id},
            )
        with (
            pytest.raises(
                SQLAlchemyError,
                match="task input authority pins are immutable",
            ),
            connection.begin_nested(),
        ):
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET producer_run_id=:producer WHERE id=:id"
                ),
                {"producer": alternate_producer_id, "id": pinned_id},
            )
        connection.execute(text("DELETE FROM runs WHERE id=:id"), {"id": producer_id})
        assert connection.execute(
            text("SELECT producer_run_id FROM task_input_bindings WHERE id=:id"),
            {"id": pinned_id},
        ).one() == (None,)
        with (
            pytest.raises(
                SQLAlchemyError,
                match="task input authority pins are immutable",
            ),
            connection.begin_nested(),
        ):
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET producer_run_id=:producer WHERE id=:id"
                ),
                {"producer": alternate_producer_id, "id": pinned_id},
            )
        connection.execute(
            text(
                "UPDATE task_input_bindings SET producer_run_id=producer_run_id WHERE id=:id"
            ),
            {"id": pinned_id},
        )
    downgraded = _run_alembic(api_root, tmp_path, url, "downgrade", "planning044")
    assert downgraded.returncode != 0
    assert "cannot downgrade while plan/session identity pins exist" in downgraded.stderr
