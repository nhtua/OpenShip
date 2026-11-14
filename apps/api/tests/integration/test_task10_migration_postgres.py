"""Populated PostgreSQL migration coverage for Task 10's additive schema."""

import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError


def test_041_preserves_existing_input_and_refuses_populated_downgrade(tmp_path):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL migration evidence")
    api_root = Path(__file__).parents[2]
    schema = f"task10_migration_{uuid.uuid4().hex}"
    admin = create_engine(service_url)
    admin_url = make_url(service_url)
    lane_url = admin_url.update_query_dict(
        {"options": f"-csearch_path={schema} -c lock_timeout=5000 -c statement_timeout=30000"}
    ).render_as_string(hide_password=False)
    config = tmp_path / "alembic.ini"
    config.write_text(
        f"""[alembic]
script_location = {api_root / 'alembic'}
sqlalchemy.url = {lane_url.replace('%', '%%')}
[loggers]
keys = root,sqlalchemy,alembic
[handlers]
keys = console
[formatters]
keys = generic
[logger_root]
level = WARN
handlers = console
[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine
[logger_alembic]
level = WARN
handlers =
qualname = alembic
[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
[formatter_generic]
format = %(message)s
"""
    )

    def alembic(*args):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(config), *args],
            cwd=api_root,
            env={
                **os.environ,
                "PYTHONPATH": f"{api_root / 'src'}:{api_root}",
                "ALEMBIC_CONFIG": str(config),
            },
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    engine = None
    try:
        with admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        before_041 = alembic("upgrade", "planning040")
        assert before_041.returncode == 0, before_041.stderr
        engine = create_engine(lane_url)
        user_id, project_id, conversation_id, run_id, task_id, operation_id, artifact_id = (
            str(uuid.uuid4()) for _ in range(7)
        )
        digest = "a" * 64
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (id, username, email, password_hash) "
                    "VALUES (:id, 'task10-pg', 'task10-pg@example.test', 'hash')"
                ),
                {"id": user_id},
            )
            connection.execute(
                text("INSERT INTO projects (id, owner_user_id, name) VALUES (:id, :user, 'task10')"),
                {"id": project_id, "user": user_id},
            )
            connection.execute(
                text(
                    "INSERT INTO conversations (id, user_id, project_id, title) "
                    "VALUES (:id, :user, :project, 'task10')"
                ),
                {"id": conversation_id, "user": user_id, "project": project_id},
            )
            connection.execute(
                text(
                    "INSERT INTO runs (id, conversation_id, project_id, status) "
                    "VALUES (:id, :conversation, :project, 'completed')"
                ),
                {"id": run_id, "conversation": conversation_id, "project": project_id},
            )
            connection.execute(
                text(
                    "INSERT INTO tool_operations (id, run_id, project_id, conversation_id, "
                    "principal_id, logical_call_id, capability_id, capability_version, "
                    "manifest_digest, arguments_json, arguments_digest, request_digest, "
                    "input_artifact_refs, configuration_revision, execution_bundle_digest, "
                    "status, output_artifact_ids) "
                    "VALUES (:id, :run, :project, :conversation, :user, 'legacy-call', "
                    "'python_execute', '1.0.0', :digest, '{}', :digest, :digest, '[]', "
                    "'1', :digest, 'succeeded', '[]')"
                ),
                {
                    "id": operation_id,
                    "run": run_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "user": user_id,
                    "digest": digest,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO task_records "
                    "(id, run_id, project_id, conversation_id, initiator_id) "
                    "VALUES (:id, :run, :project, :conversation, :user)"
                ),
                {
                    "id": task_id,
                    "run": run_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "user": user_id,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO artifacts (id, project_id, conversation_id, originating_run_id, "
                    "originating_operation_id, kind, media_type, display_name, size_bytes, sha256, "
                    "relative_storage_key, status, mutability, source, reserved_bytes) "
                    "VALUES (:id, :project, :conversation, :run, :operation, 'upload', "
                    "'text/plain', 'prior-input.txt', 8, :digest, 'task10/prior/content', "
                    "'ready', 'immutable', 'generated', 0)"
                ),
                {
                    "id": artifact_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "run": run_id,
                    "operation": operation_id,
                    "digest": digest,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO task_input_bindings "
                    "(id, task_id, plan_revision, step_id, artifact_id, producer_run_id, purpose, "
                    "artifact_sha256) VALUES (:id, :task, 1, 'step', :artifact, :run, 'data', :digest)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "task": task_id,
                    "artifact": artifact_id,
                    "run": run_id,
                    "digest": digest,
                },
            )

        at_041 = alembic("upgrade", "planning041")
        assert at_041.returncode == 0, at_041.stderr
        legacy_nullable_source = str(uuid.uuid4())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO python_source_versions "
                    "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                    "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                    "originating_operation_id, reason_digest) "
                    "VALUES (:id, :series, :task, 'legacy-null-size', 1, :digest, 'ready', "
                    ":artifact, :digest, NULL, 'text/plain', :operation, :reason)"
                ),
                {
                    "id": legacy_nullable_source,
                    "series": str(uuid.uuid4()),
                    "task": task_id,
                    "digest": digest,
                    "artifact": artifact_id,
                    "operation": operation_id,
                    "reason": "b" * 64,
                },
            )
            assert connection.execute(
                text(
                    "SELECT artifact_size_bytes FROM python_source_versions WHERE id=:id"
                ),
                {"id": legacy_nullable_source},
            ).scalar_one() is None
        rejected_hardening = alembic("upgrade", "planning042")
        assert rejected_hardening.returncode != 0
        assert "existing rows violate" in rejected_hardening.stderr
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM python_source_versions WHERE id=:id"),
                {"id": legacy_nullable_source},
            )
        upgraded = alembic("upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        source_id, series_id = str(uuid.uuid4()), str(uuid.uuid4())
        attempt_id = str(uuid.uuid4())
        concurrent_series = str(uuid.uuid4())
        competing_operations = (str(uuid.uuid4()), str(uuid.uuid4()))
        with engine.begin() as connection:
            for ordinal, competing_operation in enumerate(competing_operations):
                connection.execute(
                    text(
                        "INSERT INTO tool_operations "
                        "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                        "capability_id, capability_version, manifest_digest, arguments_json, "
                        "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                        "execution_bundle_digest, status, output_artifact_ids) "
                        "VALUES (:id, :run, :project, :conversation, :user, :call, 'python_execute', "
                        "'1.0.0', :digest, '{}', :digest, :digest, '[]', '1', :digest, "
                        "'running', '[]')"
                    ),
                    {
                        "id": competing_operation,
                        "run": run_id,
                        "project": project_id,
                        "conversation": conversation_id,
                        "user": user_id,
                        "call": f"parallel-call-{ordinal}",
                        "digest": "c" * 64,
                    },
                )
            connection.execute(
                text(
                    "INSERT INTO python_source_series (series_id, task_id, step_id) "
                    "VALUES (:series, :task, 'parallel')"
                ),
                {"series": concurrent_series, "task": task_id},
            )
        barrier = Barrier(2)

        def insert_reservation(operation):
            try:
                barrier.wait(timeout=5)
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO python_source_versions "
                            "(id, series_id, task_id, step_id, version, source_sha256, "
                            "capture_state, originating_operation_id, reason_digest) "
                            "VALUES (:id, :series, :task, 'parallel', 1, :digest, "
                            "'capturing', :operation, :reason)"
                        ),
                        {
                            "id": str(uuid.uuid4()),
                            "series": concurrent_series,
                            "task": task_id,
                            "digest": "d" * 64,
                            "operation": operation,
                            "reason": "e" * 64,
                        },
                    )
                return True
            except IntegrityError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent_results = list(pool.map(insert_reservation, competing_operations))
        assert sum(concurrent_results) == 1
        with engine.begin() as connection:
            assert connection.execute(
                text(
                    "SELECT artifact_size_bytes, artifact_media_type "
                    "FROM task_input_bindings WHERE task_id=:task"
                ),
                {"task": task_id},
            ).one() == (None, None)
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET artifact_size_bytes=8, "
                    "artifact_media_type='text/plain' WHERE task_id=:task"
                ),
                {"task": task_id},
            )
            connection.execute(
                text(
                    "INSERT INTO task_step_attempts "
                    "(id, task_id, run_id, plan_revision, step_id, ordinal, graph_version, "
                    "status, operation_id) VALUES (:id, :task, :run, 1, 'step', 1, 5, "
                    "'succeeded', :operation)"
                ),
                {
                    "id": attempt_id,
                    "task": task_id,
                    "run": run_id,
                    "operation": operation_id,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO python_source_series (series_id, task_id, step_id) "
                    "VALUES (:series, :task, 'step')"
                ),
                {"series": series_id, "task": task_id},
            )
            connection.execute(
                text(
                    "INSERT INTO python_source_versions "
                    "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                    "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                    "originating_operation_id, reason_digest) "
                    "VALUES (:id, :series, :task, 'step', 1, :digest, 'ready', :artifact, "
                    ":digest, 8, 'text/plain', :operation, :reason)"
                ),
                {
                    "id": source_id,
                    "series": series_id,
                    "task": task_id,
                    "digest": digest,
                    "artifact": artifact_id,
                    "operation": operation_id,
                    "reason": "b" * 64,
                },
            )
            connection.execute(
                text(
                    "UPDATE task_step_attempts SET source_version_id=:source, "
                    "diagnostic_artifact_id=:artifact, diagnostic_digest=:digest WHERE id=:attempt"
                ),
                {
                    "source": source_id,
                    "artifact": artifact_id,
                    "digest": digest,
                    "attempt": attempt_id,
                },
            )

        def attempt_source_insert(
            *,
            source_task=task_id,
            source_step="step",
            source_version=2,
            source_series=series_id,
            source_digest=digest,
            ref_artifact=artifact_id,
            ref_digest=digest,
            ref_size=8,
            ref_media="text/plain",
            parent=None,
        ):
            candidate_id = str(uuid.uuid4())
            candidate_operation = str(uuid.uuid4())
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO tool_operations "
                        "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                        "capability_id, capability_version, manifest_digest, arguments_json, "
                        "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                        "execution_bundle_digest, status, output_artifact_ids) "
                        "VALUES (:id, :run, :project, :conversation, :user, :call, "
                        "'python_execute', '1.0.0', :digest, '{}', :digest, :digest, '[]', "
                        "'1', :digest, 'running', '[]')"
                    ),
                    {
                        "id": candidate_operation,
                        "run": run_id,
                        "project": project_id,
                        "conversation": conversation_id,
                        "user": user_id,
                        "call": f"adversarial-{candidate_id}",
                        "digest": "c" * 64,
                    },
                )
                if connection.execute(
                    text(
                        "SELECT 1 FROM python_source_series WHERE series_id=:series"
                    ),
                    {"series": source_series},
                ).first() is None:
                    connection.execute(
                        text(
                            "INSERT INTO python_source_series "
                            "(series_id, task_id, step_id) VALUES (:series, :task, :step)"
                        ),
                        {
                            "series": source_series,
                            "task": source_task,
                            "step": source_step,
                        },
                    )
                connection.execute(
                    text(
                        "INSERT INTO python_source_versions "
                        "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                        "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                        "parent_source_id, originating_operation_id, reason_digest) "
                        "VALUES (:id, :series, :task, :step, :version, :source_digest, 'ready', "
                        ":artifact, :ref_digest, :size, :media, :parent, :operation, :reason)"
                    ),
                    {
                        "id": candidate_id,
                        "series": source_series,
                        "task": source_task,
                        "step": source_step,
                        "version": source_version,
                        "source_digest": source_digest,
                        "artifact": ref_artifact,
                        "ref_digest": ref_digest,
                        "size": ref_size,
                        "media": ref_media,
                        "parent": parent,
                        "operation": candidate_operation,
                        "reason": "b" * 64,
                    },
                )

        # Each bad row is attempted in its own transaction so PostgreSQL's
        # failed-statement state cannot mask subsequent constraint checks.
        with pytest.raises(DBAPIError):
            attempt_source_insert(ref_size=None)
        with pytest.raises(DBAPIError):
            attempt_source_insert(source_digest="f" * 64)
        with pytest.raises(DBAPIError):
            attempt_source_insert(source_series=str(uuid.uuid4()))
        other_task_id = str(uuid.uuid4())
        other_run_id = str(uuid.uuid4())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO runs (id, conversation_id, project_id, status) "
                    "VALUES (:id, :conversation, :project, 'completed')"
                ),
                {
                    "id": other_run_id,
                    "conversation": conversation_id,
                    "project": project_id,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO task_records "
                    "(id, run_id, project_id, conversation_id, initiator_id) "
                    "VALUES (:id, :run, :project, :conversation, :user)"
                ),
                {
                    "id": other_task_id,
                    "run": other_run_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "user": user_id,
                },
            )
        with pytest.raises(DBAPIError):
            attempt_source_insert(
                source_task=other_task_id,
                source_step="another-step",
                source_version=1,
                source_series=series_id,
            )
        with pytest.raises(DBAPIError):
            attempt_source_insert(
                source_task=other_task_id,
                source_step="another-step",
                source_version=1,
                source_series=str(uuid.uuid4()),
                parent=source_id,
            )
        with pytest.raises(DBAPIError), engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE python_source_versions SET reason_digest=:reason WHERE id=:id"
                ),
                {"reason": "c" * 64, "id": source_id},
            )
        with pytest.raises(DBAPIError), engine.begin() as connection:
            connection.execute(
                text("DELETE FROM python_source_versions WHERE id=:id"),
                {"id": source_id},
            )
        with pytest.raises(DBAPIError), engine.begin() as connection:
            connection.execute(
                text("UPDATE python_source_series SET step_id='changed' WHERE series_id=:id"),
                {"id": series_id},
            )
        with pytest.raises(DBAPIError), engine.begin() as connection:
            connection.execute(
                text("DELETE FROM python_source_series WHERE series_id=:id"),
                {"id": series_id},
            )

        from fastapi import HTTPException
        from sqlalchemy.orm import Session

        from src.openship.runs.queue import Claim
        from src.openship.sandboxes.source_versions import (
            _assert_capture_claim_live_at_db_clock,
            _lock_capture_claim,
        )

        def seed_fence_case(label, *, lease_interval="30 seconds", pending=False):
            fenced_run = str(uuid.uuid4())
            fenced_conversation = str(uuid.uuid4())
            fenced_task = str(uuid.uuid4())
            fenced_operation = str(uuid.uuid4())
            fenced_source = str(uuid.uuid4())
            fenced_series = str(uuid.uuid4())
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO conversations (id, user_id, project_id, title) "
                        "VALUES (:id, :user, :project, :title)"
                    ),
                    {
                        "id": fenced_conversation,
                        "user": user_id,
                        "project": project_id,
                        "title": f"fence-{label}",
                    },
                )
                connection.execute(
                    text(
                        "INSERT INTO runs (id, conversation_id, project_id, status, fence) "
                        "VALUES (:id, :conversation, :project, 'running', 17)"
                    ),
                    {
                        "id": fenced_run,
                            "conversation": fenced_conversation,
                        "project": project_id,
                    },
                )
                connection.execute(
                    text(
                        "INSERT INTO run_jobs (id, run_id, owner_id, fence, lease_until) "
                        "VALUES (:id, :run, 'fence-owner', 17, "
                        f"clock_timestamp() + interval '{lease_interval}')"
                    ),
                    {"id": str(uuid.uuid4()), "run": fenced_run},
                )
                connection.execute(
                    text(
                        "INSERT INTO task_records "
                        "(id, run_id, project_id, conversation_id, initiator_id) "
                        "VALUES (:id, :run, :project, :conversation, :user)"
                    ),
                    {
                        "id": fenced_task,
                        "run": fenced_run,
                        "project": project_id,
                            "conversation": fenced_conversation,
                        "user": user_id,
                    },
                )
                connection.execute(
                    text(
                        "INSERT INTO tool_operations "
                        "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                        "capability_id, capability_version, manifest_digest, arguments_json, "
                        "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                        "execution_bundle_digest, status, output_artifact_ids) "
                        "VALUES (:id, :run, :project, :conversation, :user, :call, "
                        "'python_execute', '1.0.0', :digest, '{}', :digest, :digest, '[]', "
                        "'1', :digest, 'running', '[]')"
                    ),
                    {
                        "id": fenced_operation,
                        "run": fenced_run,
                        "project": project_id,
                        "conversation": fenced_conversation,
                        "user": user_id,
                        "call": f"fence-{label}-{fenced_operation}",
                        "digest": "d" * 64,
                    },
                )
                if pending:
                    connection.execute(
                        text(
                            "INSERT INTO python_source_series "
                            "(series_id, task_id, step_id) VALUES (:series, :task, :step)"
                        ),
                        {
                            "series": fenced_series,
                            "task": fenced_task,
                            "step": label,
                        },
                    )
                    connection.execute(
                        text(
                            "INSERT INTO python_source_versions "
                            "(id, series_id, task_id, step_id, version, source_sha256, "
                            "capture_state, originating_operation_id, reason_digest) "
                            "VALUES (:id, :series, :task, :step, 1, :digest, "
                            "'capturing', :operation, :reason)"
                        ),
                        {
                            "id": fenced_source,
                            "series": fenced_series,
                            "task": fenced_task,
                            "step": label,
                            "digest": digest if pending else "d" * 64,
                            "operation": fenced_operation,
                            "reason": "e" * 64,
                        },
                    )
            claim = Claim(
                run_id=uuid.UUID(fenced_run),
                fence=17,
                lease_until=datetime.now(UTC) + timedelta(seconds=30),
                worker_id="fence-owner",
                user_id=uuid.UUID(user_id),
            )
            return fenced_run, fenced_task, fenced_operation, fenced_source, claim

        def assert_waiter_rejects_authority_change(label, *, pending, cancel):
            fenced_run, fenced_task, fenced_operation, fenced_source, claim = (
                seed_fence_case(label, pending=pending)
            )
            lock_held = Event()
            release = Event()

            def authority_change():
                with engine.begin() as connection:
                    connection.execute(
                        text("UPDATE runs SET status=:status, fence=18 WHERE id=:run"),
                        {
                            "status": "cancelled" if cancel else "running",
                            "run": fenced_run,
                        },
                    )
                    connection.execute(
                        text(
                            "UPDATE run_jobs SET owner_id='new-owner', fence=18 "
                            "WHERE run_id=:run"
                        ),
                        {"run": fenced_run},
                    )
                    lock_held.set()
                    assert release.wait(timeout=5)

            def stale_capture():
                with Session(engine) as session:
                    session.execute(
                        text("SET application_name='task10_fence_waiter'")
                    )
                    try:
                        _lock_capture_claim(session, claim)
                    except (HTTPException, ValueError):
                        session.rollback()
                        return "rejected"
                    if not pending:
                        unexpected_series = str(uuid.uuid4())
                        session.execute(
                            text(
                                "INSERT INTO python_source_series "
                                "(series_id, task_id, step_id) "
                                "VALUES (:series, :task, :step)"
                            ),
                            {
                                "series": unexpected_series,
                                "task": fenced_task,
                                "step": f"unexpected-{label}",
                            },
                        )
                        session.execute(
                            text(
                                "INSERT INTO python_source_versions "
                                "(id, series_id, task_id, step_id, version, source_sha256, "
                                "capture_state, originating_operation_id, reason_digest) "
                                "VALUES (:id, :series, :task, :step, 1, :digest, "
                                "'capturing', :operation, :reason)"
                            ),
                            {
                                "id": str(uuid.uuid4()),
                                "series": unexpected_series,
                                "task": fenced_task,
                                "step": f"unexpected-{label}",
                                "digest": "f" * 64,
                                "operation": fenced_operation,
                                "reason": "e" * 64,
                            },
                        )
                    else:
                        pending_series = str(uuid.uuid4())
                        session.execute(
                            text(
                                "INSERT INTO python_source_series "
                                "(series_id, task_id, step_id) "
                                "VALUES (:series, :task, :step)"
                            ),
                            {
                                "series": pending_series,
                                "task": fenced_task,
                                "step": f"{label}-pending",
                            },
                        )
                        session.execute(
                            text(
                                "UPDATE python_source_versions SET capture_state='ready', "
                                "artifact_id=:artifact, artifact_sha256=:digest, "
                                "artifact_size_bytes=8, artifact_media_type='text/plain' "
                                "WHERE id=:source"
                            ),
                            {
                                "artifact": artifact_id,
                                "digest": digest,
                                "source": fenced_source,
                            },
                        )
                    session.commit()
                    return "accepted"

            with ThreadPoolExecutor(max_workers=2) as pool:
                change_future = pool.submit(authority_change)
                assert lock_held.wait(timeout=5)
                capture_future = pool.submit(stale_capture)
                deadline = time.monotonic() + 5
                waiting = False
                while time.monotonic() < deadline:
                    with engine.connect() as observer:
                        waiting = observer.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE application_name='task10_fence_waiter' "
                                "AND wait_event_type='Lock')"
                            )
                        ).scalar_one()
                    if waiting:
                        break
                    time.sleep(0.01)
                assert waiting, "capture connection never blocked behind authority update"
                release.set()
                change_future.result(timeout=5)
                assert capture_future.result(timeout=5) == "rejected"
            if pending:
                with engine.connect() as connection:
                    assert connection.execute(
                        text("SELECT capture_state FROM python_source_versions WHERE id=:id"),
                        {"id": fenced_source},
                    ).scalar_one() == "capturing"
            else:
                with engine.connect() as connection:
                    assert connection.execute(
                        text(
                            "SELECT COUNT(*) FROM python_source_versions "
                            "WHERE step_id=:step"
                        ),
                        {"step": f"unexpected-{label}"},
                    ).scalar_one() == 0

        # Two-connection races: owner/fence replacement before a reservation,
        # and cancellation before finalization. The waiting capture cannot
        # commit lineage under the superseded claim.
        assert_waiter_rejects_authority_change(
            "reservation-stale-owner", pending=False, cancel=False
        )
        assert_waiter_rejects_authority_change(
            "reservation-cancelled", pending=False, cancel=True
        )
        assert_waiter_rejects_authority_change(
            "finalization-stale-owner", pending=True, cancel=False
        )
        assert_waiter_rejects_authority_change(
            "finalization-cancelled", pending=True, cancel=True
        )

        def assert_expiry_rolls_back_lineage(label, *, finalization):
            _, fenced_task, fenced_operation, fenced_source, claim = seed_fence_case(
                label, lease_interval="1 second", pending=finalization
            )
            try:
                with Session(engine) as session:
                    _lock_capture_claim(session, claim)
                    _assert_capture_claim_live_at_db_clock(session, claim)
                    if finalization:
                        session.execute(
                            text(
                                "UPDATE python_source_versions SET capture_state='ready', "
                                "artifact_id=:artifact, artifact_sha256=:digest, "
                                "artifact_size_bytes=8, artifact_media_type='text/plain' "
                                "WHERE id=:source"
                            ),
                            {
                                "artifact": artifact_id,
                                "digest": digest,
                                "source": fenced_source,
                            },
                        )
                    else:
                        pending_series = str(uuid.uuid4())
                        session.execute(
                            text(
                                "INSERT INTO python_source_series "
                                "(series_id, task_id, step_id) "
                                "VALUES (:series, :task, :step)"
                            ),
                            {
                                "series": pending_series,
                                "task": fenced_task,
                                "step": f"{label}-pending",
                            },
                        )
                        session.execute(
                            text(
                                "INSERT INTO python_source_versions "
                                "(id, series_id, task_id, step_id, version, source_sha256, "
                                "capture_state, originating_operation_id, reason_digest) "
                                "VALUES (:id, :series, :task, :step, 1, :digest, "
                                "'capturing', :operation, :reason)"
                            ),
                            {
                                "id": str(uuid.uuid4()),
                                "series": pending_series,
                                "task": fenced_task,
                                "step": f"{label}-pending",
                                "digest": "f" * 64,
                                "operation": fenced_operation,
                                "reason": "e" * 64,
                            },
                        )
                    session.flush()
                    session.execute(text("SELECT pg_sleep(1.1)"))
                    with pytest.raises(ValueError, match="expired or changed"):
                        _assert_capture_claim_live_at_db_clock(session, claim)
                    session.rollback()
            finally:
                with engine.connect() as connection:
                    if finalization:
                        assert connection.execute(
                            text(
                                "SELECT capture_state FROM python_source_versions WHERE id=:id"
                            ),
                            {"id": fenced_source},
                        ).scalar_one() == "capturing"
                    else:
                        assert connection.execute(
                            text(
                                "SELECT COUNT(*) FROM python_source_versions "
                                "WHERE step_id=:step"
                            ),
                            {"step": f"{label}-pending"},
                        ).scalar_one() == 0

        # Database-clock expiry is checked after the lineage SQL, immediately
        # before commit; rollback removes reservation and reverts finalization.
        assert_expiry_rolls_back_lineage("reservation-expiry", finalization=False)
        assert_expiry_rolls_back_lineage("finalization-expiry", finalization=True)

        hardened_downgrade = alembic("downgrade", "planning041")
        assert hardened_downgrade.returncode == 0, hardened_downgrade.stderr
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT id, series_id, task_id, step_id, artifact_size_bytes "
                    "FROM python_source_versions WHERE id=:id"
                ),
                {"id": source_id},
            ).one() == (
                uuid.UUID(source_id),
                uuid.UUID(series_id),
                uuid.UUID(task_id),
                "step",
                8,
            )
        refused = alembic("downgrade", "planning040")
        assert refused.returncode != 0
        assert "refusing to downgrade" in refused.stderr.lower()
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT source_version_id FROM task_step_attempts WHERE id=:id"),
                {"id": attempt_id},
            ).scalar_one() == uuid.UUID(source_id)
            assert connection.execute(
                text(
                    "SELECT artifact_size_bytes, artifact_media_type "
                    "FROM task_input_bindings WHERE task_id=:task"
                ),
                {"task": task_id},
            ).one() == (8, "text/plain")
    finally:
        if engine is not None:
            engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.dispose()
