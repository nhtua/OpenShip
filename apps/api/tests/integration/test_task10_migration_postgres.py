"""Populated PostgreSQL migration coverage for Task 10's additive schema."""

import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError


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
