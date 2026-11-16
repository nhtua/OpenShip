"""Task-input authority races on an isolated, disposable PostgreSQL schema."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.config import settings
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import TaskInputBinding
from tests.integration.postgres import bounded_postgres_url
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _prior_run, _v6_task

_SCHEMA_PREFIX = "task_input_authority_"


def test_cleanup_refuses_schema_outside_owned_namespace():
    class UnexpectedEngine:
        def begin(self):
            pytest.fail("cleanup must not connect for a non-owned schema")

    with pytest.raises(ValueError, match="outside this test's namespace"):
        _drop_owned_schema(UnexpectedEngine(), "public", created=True)


def _drop_owned_schema(engine, schema: str, *, created: bool) -> None:
    if created:
        if re.fullmatch(r"task_input_authority_[0-9a-f]{32}", schema) is None:
            raise ValueError("refusing to drop a schema outside this test's namespace")
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture
def authority_pg(tmp_path, monkeypatch):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL authority evidence")
    parsed = make_url(bounded_postgres_url(service_url))
    schema = f"{_SCHEMA_PREFIX}{uuid.uuid4().hex}"
    admin = create_engine(parsed)
    created = False
    lane_engine = None
    old_database_url = settings.database_url
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        lane_url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        lane_engine = create_engine(lane_url)
        with lane_engine.begin() as connection:
            assert (
                connection.execute(text("SELECT current_schema()")).scalar_one()
                == schema
            )
            connection.execute(
                text(
                    f'CREATE TABLE "{schema}".alembic_version '
                    "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                )
            )
        api_root = Path(__file__).parents[2]
        ini = tmp_path / "alembic.ini"
        ini.write_text(
            f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
            f"sqlalchemy.url = {lane_url.replace('%', '%%')}\n"
            "[loggers]\nkeys = root,sqlalchemy,alembic\n"
            "[handlers]\nkeys = console\n[formatters]\nkeys = generic\n"
            "[logger_root]\nlevel = WARN\nhandlers = console\n"
            "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
            "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
            "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
            "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
        )
        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert migrated.returncode == 0, migrated.stderr
        monkeypatch.setattr(settings, "database_url", lane_url)
        yield sessionmaker(bind=lane_engine, expire_on_commit=False), lane_engine
    finally:
        settings.database_url = old_database_url
        if lane_engine is not None:
            lane_engine.dispose()
        _drop_owned_schema(admin, schema, created=created)
        admin.dispose()


@pytest.mark.postgres
def test_plan_change_during_artifact_io_refuses_without_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"postgres staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def mutate_plan_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("UPDATE task_records SET digest=:digest WHERE id=:id"),
                    {"id": task.id, "digest": "f" * 64},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            mutate_plan_during_io,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail.get("error", {}).get("code") in {
            "task_input_authority_changed",
            "task_input_step_unapproved",
        }
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT current_schema()")).scalar_one()
                != "public"
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_session_takeover_during_artifact_io_refuses_without_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"takeover staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        session_id = (
            lane.db.query(ConversationSession.id)
            .filter_by(conversation_id=lane.conversation.id)
            .scalar()
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def takeover_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text(
                        "UPDATE conversation_sessions SET status='closed' WHERE id=:id"
                    ),
                    {"id": session_id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            takeover_during_io,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        lane.db.rollback()
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()
