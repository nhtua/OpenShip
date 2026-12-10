"""Populated PostgreSQL migration coverage for Task 10's additive schema."""

import os
import runpy
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError


def test_041_preserves_existing_input_and_refuses_populated_downgrade(
    tmp_path, monkeypatch
):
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
        parent_id, child_id, parent_series_id, child_operation_id = (
            str(uuid.uuid4()) for _ in range(4)
        )
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO tool_operations "
                    "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                    "capability_id, capability_version, manifest_digest, arguments_json, "
                    "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                    "execution_bundle_digest, status, output_artifact_ids) "
                    "SELECT :id, run_id, project_id, conversation_id, principal_id, :call, "
                    "capability_id, capability_version, manifest_digest, arguments_json, "
                    "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                    "execution_bundle_digest, status, output_artifact_ids FROM tool_operations "
                    "WHERE id=:existing"
                ),
                {
                    "id": child_operation_id,
                    "call": f"migration-child-{child_operation_id}",
                    "existing": operation_id,
                },
            )
            for row_id, row_operation, parent, version in (
                (parent_id, operation_id, None, 1),
                (child_id, child_operation_id, parent_id, 2),
            ):
                connection.execute(
                    text(
                        "INSERT INTO python_source_versions "
                        "(id, series_id, task_id, step_id, version, source_sha256, "
                        "capture_state, parent_source_id, originating_operation_id, reason_digest) "
                        "VALUES (:id, :series, :task, 'legacy-chain', :version, :digest, "
                        "'capturing', :parent, :operation, :reason)"
                    ),
                    {
                        "id": row_id,
                        "series": parent_series_id,
                        "task": task_id,
                        "version": version,
                        "digest": "a" * 64,
                        "parent": parent,
                        "operation": row_operation,
                        "reason": "b" * 64,
                    },
                )
        rejected_pending_parent = alembic("upgrade", "planning042")
        assert rejected_pending_parent.returncode != 0
        assert "ready-parent scope" in rejected_pending_parent.stderr
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT COUNT(*) FROM python_source_versions "
                    "WHERE id IN (:parent, :child)"
                ),
                {"parent": parent_id, "child": child_id},
            ).scalar_one() == 2
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM python_source_versions WHERE id=:id"),
                {"id": child_id},
            )
            connection.execute(
                text("DELETE FROM python_source_versions WHERE id=:id"),
                {"id": parent_id},
            )
        # Legacy binding pins are filled here at 041, where the app may still
        # backfill them: migration 045 freezes authority pins afterwards, so a
        # post-head UPDATE is refused by design.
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
        # Keep one valid 041-era source row so the production capture below
        # consumes the mapping actually backfilled by migration 042.
        import hashlib
        import json

        from src.openship.capabilities.contracts import canonical_digest
        from src.openship.runs.tasks.contracts import TaskPlan
        from src.openship.sandboxes.python_tool import PythonArguments

        migrated_capture_operation = str(uuid.uuid4())
        migrated_parent_source = str(uuid.uuid4())
        migrated_series_id = str(uuid.uuid4())
        migrated_source_bytes = b"print('captured after migration')"
        migrated_arguments_json = json.dumps(
            {
                "source": migrated_source_bytes.decode(),
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            }
        )
        migrated_arguments = PythonArguments.model_validate_json(
            migrated_arguments_json
        )
        migrated_plan = TaskPlan.model_validate_json(
            json.dumps(
                {
                    "schema_version": 1,
                    "revision": 1,
                    "intent": "continue migrated source lineage",
                    "steps": [
                        {
                            "schema_version": 1,
                            "id": "migrated-step",
                            "intent": "continue migrated source lineage",
                            "completion_checks": ["source remains versioned"],
                        }
                    ],
                    "status": "validated",
                }
            )
        )
        migrated_call_id = "model:10:call:1"
        migrated_reason = hashlib.sha256(b"migration continuation").hexdigest()
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE runs SET status='running', fence=17 WHERE id=:run"),
                {"run": run_id},
            )
            connection.execute(
                text(
                    "INSERT INTO run_jobs (id, run_id, owner_id, fence, lease_until) "
                    "VALUES (:id, :run, 'migrated-capture-owner', 17, "
                    "clock_timestamp() + interval '90 seconds')"
                ),
                {"id": str(uuid.uuid4()), "run": run_id},
            )
            connection.execute(
                text(
                    "UPDATE task_records SET graph_version=6, mode='auto', "
                    "current_revision=1, digest=:digest, call_bindings_json=:bindings "
                    "WHERE id=:task"
                ),
                {
                    "digest": migrated_plan.digest,
                    "bindings": json.dumps(
                        [
                            {
                                "schema_version": 1,
                                "plan_revision": 1,
                                "step_id": "migrated-step",
                                "attempt": 1,
                                "logical_call_id": migrated_call_id,
                            }
                        ]
                    ),
                    "task": task_id,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO task_plans "
                    "(id, task_id, run_id, revision, digest, status, plan_json) "
                    "VALUES (:id, :task, :run, 1, :digest, 'validated', :plan)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "task": task_id,
                    "run": run_id,
                    "digest": migrated_plan.digest,
                    "plan": migrated_plan.model_dump_json(),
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
                    "'python_execute', '1.0.0', :manifest, :arguments, :args_digest, "
                    ":request, '[]', '1', :bundle, 'running', '[]')"
                ),
                {
                    "id": migrated_capture_operation,
                    "run": run_id,
                    "project": project_id,
                    "conversation": conversation_id,
                    "user": user_id,
                    "call": migrated_call_id,
                    "manifest": "c" * 64,
                    "arguments": migrated_arguments_json,
                    "args_digest": canonical_digest(
                        migrated_arguments.model_dump(mode="json")
                    ),
                    "request": "d" * 64,
                    "bundle": "e" * 64,
                },
            )
            connection.execute(
                text(
                    "INSERT INTO python_source_versions "
                    "(id, series_id, task_id, step_id, version, source_sha256, capture_state, "
                    "artifact_id, artifact_sha256, artifact_size_bytes, artifact_media_type, "
                    "originating_operation_id, reason_digest) "
                    "VALUES (:id, :series, :task, 'migrated-step', 1, :digest, 'ready', "
                    ":artifact, :digest, 8, 'text/plain', :operation, :reason)"
                ),
                {
                    "id": migrated_parent_source,
                    "series": migrated_series_id,
                    "task": task_id,
                    "digest": digest,
                    "artifact": artifact_id,
                    "operation": operation_id,
                    "reason": "b" * 64,
                },
            )
        upgraded = alembic("upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        # Migration 048 leaves existing conversations unmarked; production
        # admission admits only server-marked generation conversations, so
        # mark the migrated rows as the cutover would before capture evidence.
        with engine.begin() as connection:
            connection.execute(text("UPDATE conversations SET agent_runtime='v6-native-1'"))
        source_id, series_id = str(uuid.uuid4()), str(uuid.uuid4())
        attempt_id = str(uuid.uuid4())
        source_operation_id = str(uuid.uuid4())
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
            # Hardening and the authority migration preserve the filled pins.
            assert connection.execute(
                text(
                    "SELECT artifact_size_bytes, artifact_media_type "
                    "FROM task_input_bindings WHERE task_id=:task"
                ),
                {"task": task_id},
            ).one() == (8, "text/plain")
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
                    "INSERT INTO tool_operations "
                    "(id, run_id, project_id, conversation_id, principal_id, logical_call_id, "
                    "capability_id, capability_version, manifest_digest, arguments_json, "
                    "arguments_digest, request_digest, input_artifact_refs, configuration_revision, "
                    "execution_bundle_digest, status, output_artifact_ids) "
                    "SELECT :id, run_id, project_id, conversation_id, principal_id, "
                    "'lineage-source-operation', capability_id, capability_version, "
                    "manifest_digest, arguments_json, arguments_digest, request_digest, "
                    "input_artifact_refs, configuration_revision, execution_bundle_digest, "
                    "status, output_artifact_ids FROM tool_operations WHERE id=:existing"
                ),
                {"id": source_operation_id, "existing": operation_id},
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
                    "operation": source_operation_id,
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
                        "INSERT INTO conversations (id, user_id, project_id, title, "
                        "agent_runtime) VALUES (:id, :user, :project, :title, "
                        "'v6-native-1')"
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

        # Exercise the production capture entry point against PostgreSQL and
        # the real local artifact store. Each injected race happens at an
        # explicit transaction boundary in capture_source_version itself.
        # Mark every conversation the cutover carries forward: admission
        # refuses capture on unmarked (earlier-generation) conversations.
        with engine.begin() as connection:
            connection.execute(text("UPDATE conversations SET agent_runtime='v6-native-1'"))
        import hashlib
        import json
        from types import SimpleNamespace

        from src.openship.artifacts.filesystem import LocalArtifactStore
        from src.openship.capabilities.contracts import canonical_digest
        from src.openship.chat.models import Conversation
        from src.openship.execution.models import ToolOperation
        from src.openship.runs.models import Run, RunJob
        from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
        from src.openship.runs.tasks.contracts import TaskPlan
        from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
        from src.openship.sandboxes import python_tool, source_versions
        from src.openship.sandboxes.python_tool import PythonArguments
        from src.openship.sandboxes.source_versions import (
            SourceSeries,
            SourceVersion,
            capture_source_version,
        )

        def seed_production_capture(label, *, lease_seconds=30, existing_series=False):
            run_uuid, task_uuid, operation_uuid = (uuid.uuid4() for _ in range(3))
            series_uuid, parent_uuid = uuid.uuid4(), uuid.uuid4()
            parent_operation_uuid = uuid.uuid4()
            run_conversation_uuid = uuid.uuid4()
            source = f"print('{label}')".encode()
            logical_call_id = f"model:9:call:{uuid.uuid4().int % 999 + 1}"
            plan = TaskPlan.model_validate_json(
                json.dumps({
                    "schema_version": 1,
                    "revision": 1,
                    "intent": "capture approved python",
                    "steps": [
                        {
                            "schema_version": 1,
                            "id": "analysis",
                            "intent": "capture approved python",
                            "completion_checks": ["source is captured"],
                        }
                    ],
                    "status": "validated",
                })
            )
            arguments_json = json.dumps(
                {
                    "source": source.decode(),
                    "input_ids": {},
                    "parameters": {},
                    "output_media": {},
                }
            )
            with Session(engine) as session:
                session.add(
                    Conversation(
                        id=run_conversation_uuid,
                        user_id=uuid.UUID(user_id),
                        project_id=uuid.UUID(project_id),
                        title=f"capture-{label}",
                        # The server assigns this generation marker when it
                        # creates a conversation; admission requires it.
                        agent_runtime=RUNTIME_GENERATION,
                    )
                )
                session.flush()
                run = Run(
                    id=run_uuid,
                    conversation_id=run_conversation_uuid,
                    project_id=uuid.UUID(project_id),
                    status="running",
                    fence=17,
                    kind="tool",
                    graph_version=6,
                )
                session.add(run)
                session.flush()
                session.add(
                    RunJob(
                        run_id=run_uuid,
                        fence=17,
                        owner_id=f"capture-owner-{label}",
                        lease_until=datetime.now(UTC)
                        + timedelta(seconds=lease_seconds),
                    )
                )
                task = TaskRecord(
                    id=task_uuid,
                    run_id=run_uuid,
                    project_id=uuid.UUID(project_id),
                    conversation_id=run_conversation_uuid,
                    initiator_id=uuid.UUID(user_id),
                    mode="auto",
                    graph_version=6,
                    current_revision=1,
                    digest=plan.digest,
                    call_bindings_json=json.dumps(
                        [
                            {
                                "schema_version": 1,
                                "plan_revision": 1,
                                "step_id": "analysis",
                                "attempt": 1,
                                "logical_call_id": logical_call_id,
                            }
                        ]
                    ),
                )
                session.add(task)
                session.flush()
                session.add(
                    TaskPlanRecord(
                        task_id=task_uuid,
                        run_id=run_uuid,
                        revision=1,
                        digest=plan.digest,
                        status="validated",
                        plan_json=plan.model_dump_json(),
                    )
                )
                parsed_arguments = PythonArguments.model_validate_json(arguments_json)
                session.add(
                    ToolOperation(
                        id=operation_uuid,
                        run_id=run_uuid,
                        project_id=uuid.UUID(project_id),
                        conversation_id=run_conversation_uuid,
                        principal_id=uuid.UUID(user_id),
                        logical_call_id=logical_call_id,
                        capability_id="python_execute",
                        capability_version="1.0.0",
                        manifest_digest="c" * 64,
                        arguments_json=arguments_json,
                        arguments_digest=canonical_digest(
                            parsed_arguments.model_dump(mode="json")
                        ),
                        request_digest="d" * 64,
                        configuration_revision="1",
                        execution_bundle_digest="e" * 64,
                        status="running",
                    )
                )
                if existing_series:
                    session.add(
                        ToolOperation(
                            id=parent_operation_uuid,
                            run_id=run_uuid,
                            project_id=uuid.UUID(project_id),
                                conversation_id=run_conversation_uuid,
                            principal_id=uuid.UUID(user_id),
                            logical_call_id=f"parent:{label}",
                            capability_id="python_execute",
                            capability_version="1.0.0",
                            manifest_digest="c" * 64,
                            arguments_json=arguments_json,
                            arguments_digest=canonical_digest(
                                parsed_arguments.model_dump(mode="json")
                            ),
                            request_digest="f" * 64,
                            configuration_revision="1",
                            execution_bundle_digest="e" * 64,
                            status="succeeded",
                        )
                    )
                    session.flush()
                    session.add(
                        SourceSeries(
                            series_id=series_uuid,
                            task_id=task_uuid,
                            step_id="analysis",
                        )
                    )
                    session.add(
                        SourceVersion(
                            id=parent_uuid,
                            series_id=series_uuid,
                            task_id=task_uuid,
                            step_id="analysis",
                            version=1,
                            source_sha256=digest,
                            capture_state="ready",
                            artifact_id=uuid.UUID(artifact_id),
                            artifact_sha256=digest,
                            artifact_size_bytes=8,
                            artifact_media_type="text/plain",
                            originating_operation_id=parent_operation_uuid,
                            reason_digest="b" * 64,
                        )
                    )
                session.commit()
            claim = Claim(
                run_id=run_uuid,
                fence=17,
                lease_until=datetime.now(UTC) + timedelta(seconds=lease_seconds),
                worker_id=f"capture-owner-{label}",
                user_id=uuid.UUID(user_id),
            )
            store = LocalArtifactStore(
                tmp_path / f"production-capture-{label}",
                uuid.uuid4(),
            )
            store.initialize()
            context = SimpleNamespace(
                session_factory=lambda: Session(engine),
                artifact_store=store,
            )
            return run_uuid, task_uuid, operation_uuid, series_uuid, parent_uuid, claim, context, source

        # Migration 042 backfilled this arbitrary 041 series ID from a
        # populated ready source row. Production capture must extend that exact
        # migrated lineage as v2 instead of inventing UUID5.
        migrated_task = uuid.UUID(task_id)
        migrated_operation = uuid.UUID(migrated_capture_operation)
        migrated_series = uuid.UUID(migrated_series_id)
        migrated_parent = uuid.UUID(migrated_parent_source)
        migrated_claim = Claim(
            run_id=uuid.UUID(run_id),
            fence=17,
            lease_until=datetime.now(UTC) + timedelta(seconds=90),
            worker_id="migrated-capture-owner",
            user_id=uuid.UUID(user_id),
        )
        migrated_store = LocalArtifactStore(
            tmp_path / "production-capture-migrated-lineage",
            uuid.uuid4(),
        )
        migrated_store.initialize()
        migrated_context = SimpleNamespace(
            session_factory=lambda: Session(engine),
            artifact_store=migrated_store,
        )
        migrated_source = migrated_source_bytes
        real_capture = python_tool.capture_python_source

        def assert_storage_has_no_task_lock(context, claim, op_id, source):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT id FROM task_records WHERE id=:task FOR UPDATE NOWAIT"
                    ),
                    {"task": migrated_task},
                )
            return real_capture(context, claim, op_id, source)

        monkeypatch.setattr(
            python_tool,
            "capture_python_source",
            assert_storage_has_no_task_lock,
        )
        migrated_ref = capture_source_version(
            migrated_context,
            migrated_claim,
            operation_id=migrated_operation,
            task_id=migrated_task,
            step_id="migrated-step",
            source=migrated_source,
            parent_source_id=migrated_parent,
            reason_digest=migrated_reason,
        )
        assert migrated_ref.series_id == migrated_series
        assert migrated_ref.version == 2
        assert migrated_ref.parent_source_id == migrated_parent
        monkeypatch.setattr(
            python_tool, "capture_python_source", real_capture
        )

        def take_over(run_uuid, *, cancelled):
            with engine.begin() as connection:
                connection.execute(
                    text("UPDATE runs SET status=:status, fence=18 WHERE id=:run"),
                    {
                        "status": "cancelled" if cancelled else "running",
                        "run": run_uuid,
                    },
                )
                connection.execute(
                    text(
                        "UPDATE run_jobs SET owner_id='capture-takeover', fence=18 "
                        "WHERE run_id=:run"
                    ),
                    {"run": run_uuid},
                )

        # The reservation transaction is paused at the production authority
        # lock boundary after non-locking preflight. A committed cancellation
        # makes the subsequent real production lock/recheck reject reservation.
        (
            reservation_run,
            reservation_task,
            reservation_operation,
            _,
            _,
            reservation_claim,
            reservation_context,
            reservation_source,
        ) = seed_production_capture("prod-reservation-cancel")
        reached_lock = Event()
        release_lock = Event()
        real_lock_claim = source_versions._lock_capture_claim

        def pause_then_lock(session, claim):
            reached_lock.set()
            assert release_lock.wait(timeout=10)
            return real_lock_claim(session, claim)

        monkeypatch.setattr(
            source_versions, "_lock_capture_claim", pause_then_lock
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending_capture = pool.submit(
                capture_source_version,
                reservation_context,
                reservation_claim,
                operation_id=reservation_operation,
                task_id=reservation_task,
                step_id="analysis",
                source=reservation_source,
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"reservation cancellation").hexdigest(),
            )
            assert reached_lock.wait(timeout=10)
            take_over(reservation_run, cancelled=True)
            release_lock.set()
            with pytest.raises(HTTPException):
                pending_capture.result(timeout=20)
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT COUNT(*) FROM python_source_versions "
                    "WHERE originating_operation_id=:operation"
                ),
                {"operation": reservation_operation},
            ).scalar_one() == 0

        monkeypatch.setattr(
            source_versions, "_lock_capture_claim", real_lock_claim
        )

        # For finalization, the production storage path returns a ready artifact,
        # then an independent transaction takes over the claim. Source lineage
        # stays capturing; no ready pointer is committed by the stale owner.
        (
            final_run,
            final_task,
            final_operation,
            _,
            _,
            final_claim,
            final_context,
            final_source,
        ) = seed_production_capture("prod-final-takeover")

        def capture_then_take_over(context, claim, op_id, source):
            artifact_ref = real_capture(context, claim, op_id, source)
            take_over(final_run, cancelled=False)
            return artifact_ref

        monkeypatch.setattr(
            python_tool, "capture_python_source", capture_then_take_over
        )
        with pytest.raises(HTTPException):
            capture_source_version(
                final_context,
                final_claim,
                operation_id=final_operation,
                task_id=final_task,
                step_id="analysis",
                source=final_source,
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"final takeover").hexdigest(),
            )
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT capture_state FROM python_source_versions "
                    "WHERE originating_operation_id=:operation"
                ),
                {"operation": final_operation},
            ).scalar_one() == "capturing"

        monkeypatch.setattr(
            python_tool, "capture_python_source", real_capture
        )

        # Expiry is induced inside the real final ready transaction after the
        # UPDATE/flush but before the final database-clock check; the exception
        # closes the Session and rolls the lineage update back to capturing.
        (
            expiry_run,
            expiry_task,
            expiry_operation,
            _,
            _,
            expiry_claim,
            expiry_context,
            expiry_source,
        ) = seed_production_capture("prod-final-expiry", lease_seconds=2)
        real_expiry_check = source_versions._assert_capture_claim_live_at_db_clock
        expiry_check_count = 0

        def expire_on_final_check(session, claim):
            nonlocal expiry_check_count
            expiry_check_count += 1
            if expiry_check_count == 2:
                remaining = session.execute(
                    text(
                        "SELECT GREATEST(0, EXTRACT(EPOCH FROM "
                        "(lease_until-clock_timestamp()))) FROM run_jobs WHERE run_id=:run"
                    ),
                    {"run": expiry_run},
                ).scalar_one()
                session.execute(
                    text("SELECT pg_sleep(:seconds)"),
                    {"seconds": float(remaining) + 0.15},
                )
            return real_expiry_check(session, claim)

        monkeypatch.setattr(
            source_versions,
            "_assert_capture_claim_live_at_db_clock",
            expire_on_final_check,
        )
        with pytest.raises(ValueError, match="expired or changed"):
            capture_source_version(
                expiry_context,
                expiry_claim,
                operation_id=expiry_operation,
                task_id=expiry_task,
                step_id="analysis",
                source=expiry_source,
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"final expiry").hexdigest(),
            )
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT capture_state FROM python_source_versions "
                    "WHERE originating_operation_id=:operation"
                ),
                {"operation": expiry_operation},
            ).scalar_one() == "capturing"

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
        upgraded_hardening = alembic("upgrade", "planning042")
        assert upgraded_hardening.returncode == 0, upgraded_hardening.stderr
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT task_id, step_id FROM python_source_series "
                    "WHERE series_id=:series"
                ),
                {"series": series_id},
            ).one() == (uuid.UUID(task_id), "step")
        standalone_series_id = uuid.uuid4()
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO python_source_series (series_id, task_id, step_id) "
                    "VALUES (:series, :task, 'standalone')"
                ),
                {"series": standalone_series_id, "task": task_id},
            )
        migration_downgrade = runpy.run_path(
            str(api_root / "alembic/versions/042_harden_python_source_lineage.py")
        )["downgrade"]
        preflight_entered = Event()
        release_preflight = Event()
        insert_reached_sql = Event()
        allow_insert_sql = Event()

        from sqlalchemy import event as sqlalchemy_event

        @sqlalchemy_event.listens_for(engine, "before_cursor_execute")
        def pause_preflight(
            _connection, _cursor, statement, _parameters, _context, _many
        ):
            if "SELECT COUNT(*) FROM python_source_series series" in statement:
                preflight_entered.set()
                assert release_preflight.wait(timeout=10)
            if "INSERT INTO python_source_series" in statement:
                insert_reached_sql.set()
                assert allow_insert_sql.wait(timeout=10)

        def downgrade_mapping_table():
            try:
                with (
                    engine.connect() as connection,
                    connection.begin(),
                    Operations.context(MigrationContext.configure(connection)),
                ):
                    migration_downgrade()
            except RuntimeError as exc:
                return str(exc)
            return None

        concurrent_series_id = uuid.uuid4()
        with ThreadPoolExecutor(max_workers=2) as pool:
            downgrade_result = pool.submit(downgrade_mapping_table)
            assert preflight_entered.wait(timeout=10)

            def insert_mapping():
                with engine.begin() as connection:
                    connection.execute(
                        text(
                            "INSERT INTO python_source_series "
                            "(series_id, task_id, step_id) "
                            "VALUES (:series, :task, 'concurrent')"
                        ),
                        {"series": concurrent_series_id, "task": task_id},
                    )

            insert_result = pool.submit(insert_mapping)
            assert insert_reached_sql.wait(timeout=10)
            allow_insert_sql.set()
            with pytest.raises(TimeoutError):
                insert_result.result(timeout=0.2)
            release_preflight.set()
            assert "source series mappings" in downgrade_result.result(timeout=10)
            insert_result.result(timeout=10)
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one() == "planning042"
            assert connection.execute(
                text(
                    "SELECT COUNT(*) FROM python_source_series "
                    "WHERE series_id IN (:one, :two)"
                ),
                {
                    "one": standalone_series_id,
                    "two": concurrent_series_id,
                },
            ).scalar_one() == 2
            assert connection.execute(
                text(
                    # `pg_trigger` is cluster-wide: scope the count to the schema
                    # this lane migrated, so a sibling lane's schema cannot move it.
                    "SELECT COUNT(*) FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE t.tgname IN ('enforce_python_source_series_immutable', "
                    "'enforce_python_source_lineage') "
                    "AND NOT t.tgisinternal AND n.nspname = current_schema()"
                )
            ).scalar_one() == 2
    finally:
        if engine is not None:
            engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.dispose()
