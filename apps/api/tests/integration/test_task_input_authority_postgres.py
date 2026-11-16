"""Task-input authority races on an isolated, disposable PostgreSQL schema."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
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
from src.openship.runs.tasks.models import TaskInputBinding, TaskPlanRecord, TaskRecord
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
def test_session_epoch_change_during_byte_read_refuses_before_staging_returns(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"epoch changed during read")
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
        lane.db.commit()
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes
        read_finished = []

        def change_epoch_during_read(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text(
                        "UPDATE conversation_sessions SET epoch=epoch + 1 WHERE id=:id"
                    ),
                    {"id": session_id},
                )
            read_finished.append(True)

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            change_epoch_during_read,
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
        assert read_finished
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_authority_rows_are_unlocked_during_artifact_byte_read(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"inspect byte-read lock scope")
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
        observed = []

        def inspect_locks_during_read(row, ref):
            binder_pid = lane.db.execute(text("SELECT pg_backend_pid()")).scalar_one()
            original_verify(row, ref)
            with factory() as observer:
                locks = observer.execute(
                    text(
                        "SELECT c.relname, l.locktype, l.mode FROM pg_locks l "
                        "JOIN pg_class c ON c.oid=l.relation "
                        "WHERE l.pid=:pid "
                        "AND c.relname IN ('task_records', 'task_plans', "
                        "'task_run_bindings', 'conversation_sessions') "
                        "AND (l.locktype='tuple' OR (l.locktype='relation' "
                        "AND l.mode IN ('RowShareLock', 'RowExclusiveLock', "
                        "'ShareRowExclusiveLock', 'ExclusiveLock', "
                        "'AccessExclusiveLock')))"
                    ),
                    {"pid": binder_pid},
                ).all()
                observed.extend(locks)

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            inspect_locks_during_read,
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        assert observed == []
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_populated_planning044_upgrade_preserves_bindings_and_downgrade_refuses_pins(
    authority_pg, tmp_path, monkeypatch
):
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    api_root = Path(__file__).parents[2]
    ini = tmp_path / "alembic-migration.ini"
    ini.write_text(
        f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
        f"sqlalchemy.url = {engine.url.render_as_string(hide_password=False).replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers = console\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
    )

    def alembic(*args):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), *args],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"legacy populated binding")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        binding_id = binding.id
        plan_id, plan_digest = (
            lane.db.query(TaskPlanRecord.id, TaskPlanRecord.digest)
            .filter_by(task_id=task.id, revision=1)
            .one()
        )
        session_id = (
            lane.db.query(ConversationSession.id)
            .filter_by(conversation_id=lane.conversation.id)
            .scalar()
        )
        lane.db.commit()
        with engine.begin() as connection:
            # Model a planning044 legacy row: those columns did not exist yet,
            # so the immutable-identity trigger must be bypassed only to create
            # the pre-upgrade state. The populated-row migration guard below is
            # evaluated with the trigger enabled; the post-upgrade backfill and
            # downgrade refusal assertions are likewise performed with it on.
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "DISABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET plan_id=NULL, plan_digest=NULL, "
                    "session_id=NULL, session_epoch=NULL WHERE id=:id"
                ),
                {"id": binding_id},
            )
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "ENABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
        downgraded = alembic("downgrade", "planning044")
        assert downgraded.returncode == 0, downgraded.stderr
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM task_input_bindings WHERE id=:id"),
                    {"id": binding_id},
                ).scalar_one()
                == 1
            )
        upgraded = alembic("upgrade", "planning045")
        assert upgraded.returncode == 0, upgraded.stderr
        with engine.begin() as connection:
            row = connection.execute(
                text(
                    "SELECT plan_id, plan_digest, session_id, session_epoch "
                    "FROM task_input_bindings WHERE id=:id"
                ),
                {"id": binding_id},
            ).one()
            assert tuple(row) == (None, None, None, None)
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "DISABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET plan_id=:plan, plan_digest=:digest, "
                    "session_id=:session, session_epoch=1 WHERE id=:id"
                ),
                {
                    "id": binding_id,
                    "plan": plan_id,
                    "digest": plan_digest,
                    "session": session_id,
                },
            )
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "ENABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
        refused = alembic("downgrade", "planning044")
        assert refused.returncode != 0
        assert (
            "cannot downgrade while plan/session identity pins exist" in refused.stderr
        )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_failure_after_flushed_binding_rolls_back_without_row(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"rollback staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        from sqlalchemy.orm import Session

        original_flush = Session.flush
        injected = []

        def flush_then_fail(session, *args, **kwargs):
            has_binding = any(
                isinstance(item, TaskInputBinding) for item in session.new
            )
            original_flush(session, *args, **kwargs)
            if has_binding:
                injected.append(True)
                raise RuntimeError("injected after binding flush")

        monkeypatch.setattr(Session, "flush", flush_then_fail)
        with pytest.raises(RuntimeError, match="injected after binding flush"):
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert injected
        lane.db.rollback()
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_lease_check_does_not_autoflush_pending_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"check lease before binding insert")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        from src.openship.execution import admission

        original_check = admission.require_live_claim_at_db_clock
        pending_binding_at_check = []

        def inspect_before_check(db, claim):
            pending_binding_at_check.extend(
                item for item in db.new if isinstance(item, TaskInputBinding)
            )
            return original_check(db, claim)

        monkeypatch.setattr(
            admission, "require_live_claim_at_db_clock", inspect_before_check
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        assert pending_binding_at_check == []
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_claim_ownership_change_during_artifact_io_is_not_reported_as_expiry(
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
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def takeover_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text(
                        "UPDATE run_jobs SET owner_id='replacement-worker' "
                        "WHERE run_id=:id"
                    ),
                    {"id": lane.claim.run_id},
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


@pytest.mark.postgres
def test_binding_revocation_during_byte_read_refuses_without_recreating_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"binding revoked during byte read")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes
        reads = []

        def revoke_after_read(row, ref):
            original_verify(row, ref)
            reads.append(ref.id)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("DELETE FROM task_input_bindings WHERE id=:id"),
                    {"id": binding.id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes", revoke_after_read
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
        assert reads == [artifact.id]
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_unavailable_artifact_before_bind_refuses_without_byte_read(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"revoked binding bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        with factory.begin() as concurrent:
            concurrent.execute(
                text("UPDATE artifacts SET status='unavailable' WHERE id=:id"),
                {"id": artifact.id},
            )
        reads = []
        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            lambda row, ref: reads.append(ref),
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
        assert refused.value.detail["error"]["code"] == "task_input_unavailable"
        assert reads == []
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_stale_task_identity_map_does_not_mask_concurrent_status_change(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"stale task bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        task_id = task.id
        lane.db.expire_all()
        stale_task = lane.db.get(TaskRecord, task_id)
        assert stale_task.status == "planned"
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def fail_task_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("UPDATE task_records SET status='completed' WHERE id=:id"),
                    {"id": task_id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes", fail_task_during_io
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_lease_expiry_while_waiting_for_task_lock_refuses_without_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    finished = threading.Event()
    attempting_bind = threading.Event()
    result = []
    worker_error = []
    holder = None
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"expired lease bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        holder = engine.connect()
        transaction = holder.begin()
        holder.execute(
            text("SELECT id FROM task_records WHERE id=:id FOR UPDATE"),
            {"id": task.id},
        )
        with factory.begin() as shorten_lease:
            shorten_lease.execute(
                text(
                    "UPDATE run_jobs SET lease_until=clock_timestamp() + interval '1 second' "
                    "WHERE run_id=:id"
                ),
                {"id": lane.claim.run_id},
            )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def run_waiting_bind():
            try:
                with factory() as contender:
                    original_verify(artifact, reference)
                    attempting_bind.set()
                    result.append(
                        bind_task_input(
                            contender,
                            claim=lane.claim,
                            task_id=task.id,
                            plan_revision=1,
                            step_id="analyze",
                            artifact=reference,
                            purpose="data",
                        )
                    )
            except Exception as error:  # noqa: BLE001
                worker_error.append(error)
            finally:
                finished.set()

        worker = threading.Thread(target=run_waiting_bind)
        worker.start()
        assert attempting_bind.wait(timeout=10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with engine.connect() as observer:
                waiting = observer.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname=current_database() AND wait_event_type='Lock' "
                        "AND query LIKE '%task_records%'"
                    )
                ).scalar_one()
            if waiting:
                break
            time.sleep(0.05)
        else:
            pytest.fail("contender never waited on the task row lock")
        time.sleep(1.2)
        transaction.commit()
        holder.close()
        holder = None
        assert finished.wait(timeout=15)
        worker.join(timeout=15)
        assert not result
        assert len(worker_error) == 1
        assert isinstance(worker_error[0], HTTPException)
        assert worker_error[0].detail["error"]["code"] == "lease_lost"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        if holder is not None:
            holder.close()
        lane.db.close()
