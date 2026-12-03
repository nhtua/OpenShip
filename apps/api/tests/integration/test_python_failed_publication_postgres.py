"""Checkpoint C: failed Python evidence published, replayed and reloaded on real PostgreSQL.

Integrated-PG leg of Checkpoint C (carried open at blocker 1): the credential-free
E3/E4 anatomy is mirrored against the durable PG ledger instead of the sqlite lane.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import uuid as uuidlib
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres

_SCHEMA_PREFIX = "openship_python_publication_"


def _new_schema_name() -> str:
    return f"{_SCHEMA_PREFIX}{uuidlib.uuid4().hex}"


def _drop_owned_schema(engine, schema: str, *, created: bool) -> None:
    if not created:
        return
    if re.fullmatch(r"openship_python_publication_[0-9a-f]{32}", schema) is None:
        raise ValueError("refusing to drop a schema outside this test's namespace")
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture(scope="module")
def failed_python_pg(tmp_path_factory):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip(
            "TEST_POSTGRES_URL is required for PostgreSQL publication evidence"
        )
    bounded = bounded_postgres_url(service_url)
    parsed = make_url(bounded)
    schema = _new_schema_name()
    admin = create_engine(bounded)
    schema_created = False
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        schema_created = True
        options = parsed.query.get("options", "")
        lane_url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        alembic_engine = create_engine(lane_url)
        try:
            with alembic_engine.begin() as connection:
                current_schema = connection.execute(
                    text("SELECT current_schema()")
                ).scalar_one()
                if not current_schema.startswith(_SCHEMA_PREFIX):
                    raise RuntimeError(
                        "migration connection escaped its owned schema"
                    )
                connection.execute(
                    text(
                        f'CREATE TABLE "{current_schema}".alembic_version '
                        "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                    )
                )
        finally:
            alembic_engine.dispose()
        api_root = Path(__file__).parents[2]
        ini = tmp_path_factory.mktemp("python-publication") / "alembic.ini"
        ini.write_text(
            f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
            f"sqlalchemy.url = {lane_url.replace('%', '%%')}\n"
            "[loggers]\nkeys = root,sqlalchemy,alembic\n"
            "[handlers]\nkeys = console\n"
            "[formatters]\nkeys = generic\n"
            "[logger_root]\nlevel = WARN\nhandlers = console\n"
            "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
            "[logger_alembic]\nlevel = INFO\nhandlers =\nqualname = alembic\n"
            "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
            "level = NOTSET\nformatter = generic\n"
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
        with admin.connect() as connection:
            # The lane never writes to the service's own schema: the public head
            # stays where it is and the fresh lane reaches the same head.
            assert connection.execute(
                text("SELECT version_num FROM public.alembic_version")
            ).scalar_one() == "planning049"
            assert connection.execute(
                text("SELECT to_regclass(:qualified)::oid"),
                {"qualified": f"{schema}.task_input_bindings"},
            ).scalar_one_or_none() is not None
        test_engine = create_engine(lane_url)
        try:
            yield sessionmaker(bind=test_engine, expire_on_commit=False)
        finally:
            test_engine.dispose()
    finally:
        _drop_owned_schema(admin, schema, created=schema_created)
        admin.dispose()


_V6_FAILURE_SOURCE = b"values['temperature']\n"

_V6_FAILURE_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "main.py", line 7, in <module>\n'
    "KeyError: 'temperature'\n"
)


def _v6_failure_stream(stderr=_V6_FAILURE_STDERR):
    return (
        json.dumps({"type": "stderr", "text": stderr})
        + "\n"
        + json.dumps({"type": "execution_complete", "exit_code": 1})
        + "\n"
    ).encode()


def _v6_task_step_context(task):
    return {
        "task_id": str(task.id),
        "step_id": "analysis",
        "plan_revision": 1,
    }


def _v6_route_arguments(input_ref, source: bytes):
    """One python route call whose only input is the bound task artifact."""
    return {
        "source": source.decode(),
        "input_ids": {"data.txt": str(input_ref.id)},
        "parameters": {},
        "output_media": {},
    }


async def _pg_publish_failure(pg_session, monkeypatch, tmp_path):
    """Run the maintained v6 task lane once over real PostgreSQL against a
    failing program.

    Mirrors the credential-free E3/E4 anatomy (``test_python_source_versions.
    _v6_python_lane``) against the durable PG ledger: validated plan, committed
    call bindings, a durable task input pin and a pinned ``ExecutionConfigV6``
    — the same admission the maintained doors require on the real database.
    Only the sandbox transport is synthetic (``Provider`` mock transport), which
    is what Checkpoint C asks for: retained failure/source identity through the
    maintained client, gateway and publication over real PostgreSQL.
    """
    import httpx

    from src.openship.artifacts.contracts import ArtifactRef
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.config import settings
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.contracts import TaskContext, TaskPlan
    from src.openship.runs.tasks.inputs import bind_task_input
    from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
    from tests.sandboxes.test_python_tool import PythonLane
    from tests.sandboxes.test_tool import Provider, enable_sandbox

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    lane = PythonLane(tmp_path, session_factory=pg_session)
    monkeypatch.setattr(settings, "artifact_root", lane.store.root)
    monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
    lane.run.kind = "chat"
    lane.run.graph_version = 6
    session = ConversationSession(
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        owner_run_id=lane.run.id,
        owner_fence=lane.claim.fence,
        status="active",
    )
    lane.db.add(session)
    lane.db.flush()
    lane.run.session_id = session.id
    task = TaskRecord(
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        initiator_id=lane.user.id,
        mode="auto",
        graph_version=6,
        current_revision=1,
        status="planned",
        digest="e" * 64,
        call_bindings_json=json.dumps(
            [
                {
                    "schema_version": 1,
                    "plan_revision": 1,
                    "step_id": "analysis",
                    "attempt": 1,
                    "logical_call_id": "model:1:call:1",
                },
                {
                    "schema_version": 1,
                    "plan_revision": 1,
                    "step_id": "analysis",
                    "attempt": 2,
                    "logical_call_id": "model:1:call:2",
                },
            ]
        ),
    )
    lane.db.add(task)
    lane.db.flush()
    plan = TaskPlan.model_validate_json(
        json.dumps(
            {
                "schema_version": 1,
                "revision": 1,
                "intent": "Analyze the committed data.",
                "steps": [
                    {
                        "schema_version": 1,
                        "id": "analysis",
                        "intent": "Analyze the selected data.",
                        "completion_checks": ["A verified analysis result exists."],
                    }
                ],
                "status": "validated",
            }
        )
    )
    task.digest = plan.digest
    lane.db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=lane.run.id,
            revision=1,
            digest=plan.digest,
            status="validated",
            plan_json=plan.model_dump_json(),
        )
    )
    # A v6 Python dispatch only runs on bytes the durable task binding pins.
    input_artifact = lane.store_artifact(b"analysis-input-42\n")
    input_artifact.originating_run_id = lane.run.id
    lane.db.commit()
    input_ref = ArtifactRef(
        id=input_artifact.id,
        sha256=input_artifact.sha256,
        size_bytes=input_artifact.size_bytes,
        media_type=input_artifact.media_type,
    )
    bind_task_input(
        lane.db,
        claim=lane.claim,
        task_id=task.id,
        plan_revision=1,
        step_id="analysis",
        artifact=input_ref,
        purpose="data",
    )
    lane.db.commit()
    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    lane.execution = ExecutionConfigV6(
        # The contract requires the generation with no default: a pinned v6
        # snapshot names the runtime generation it belongs to, exactly as
        # ``runs/sessions/eligibility.py`` assigns it.
        runtime_generation=RUNTIME_GENERATION,
        session_id=session.id,
        session_epoch=session.epoch,
        input_frontier=0,
        allowed_capabilities=(python_ref,),
        selected_artifacts=(input_ref,),
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Analyze the committed data.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=4,
            max_tool_calls=6,
            max_model_turns=8,
            max_generation_attempts=8,
            max_output_tokens=32_000,
        ),
    )
    lane.run.execution_configuration = lane.execution.model_dump_json()
    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(
        200, content=_v6_failure_stream()
    )
    provider.listing = lambda _path: []
    provider.install(monkeypatch)
    lane.db.commit()
    published = await ToolGateway(pg_session).execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="model:1:call:1",
        ref=python_ref,
        arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
        inputs=(),
        task_step_context=_v6_task_step_context(task),
        control=InvocationControl(),
    )
    return lane, provider, published, task, python_ref, input_ref


@pytest.mark.asyncio
async def test_failed_report_survives_publication_replay_and_reload(
    failed_python_pg, monkeypatch, tmp_path
):
    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.execution.python_publication import (
        decode_failed_python_result,
    )
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.models import Event

    lane, provider, published, task, python_ref, _input_ref = await _pg_publish_failure(
        failed_python_pg, monkeypatch, tmp_path
    )
    try:
        assert published.status == "failed", published.error
        assert published.error.code == "python_exception"
        assert published.result["outcome"] == "python_exception"
        assert published.result["exit_code"] == 1
        assert published.result["completion_observed"] is True
        assert published.result["step_id"] == "analysis"
        assert published.result["attempt"] == 1
        assert published.result["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert published.result["exception_type"] == "KeyError"
        assert published.result["report_digest"] == published.result[
            "diagnostic_digest"
        ]

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "python_exception"
        assert operation.result_digest == hashlib.sha256(
            operation.result_json.encode("utf-8")
        ).hexdigest()
        ledger = decode_failed_python_result(operation.result_json)
        assert ledger == json.loads(json.dumps(published.result))

        replay = await ToolGateway(failed_python_pg).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(_input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert len(provider.commands) == 1, "the failed dispatch is never repeated"
        assert replay.status == "failed"
        assert replay.error == published.error
        assert decode_failed_python_result(
            json.dumps(replay.result)
        ) == ledger

        lane.db.expire_all()
        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.error == published.error
        assert decode_failed_python_result(
            json.dumps(reloaded.result)
        ) == ledger

        failure_events = (
            lane.db.query(Event)
            .filter(Event.run_id == lane.run.id, Event.type == "tool.failed")
            .all()
        )
        assert len(failure_events) == 1
        payload = json.loads(failure_events[0].payload)
        assert payload["outcome"] == "python_exception"
        assert payload["error_code"] == "python_exception"
        assert payload["exit_code"] == 1
        assert payload["source_digest"] == ledger["source_digest"]
        assert payload["result_digest"] == operation.result_digest
        assert payload["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert payload["report_digest"] == ledger["report_digest"]
        assert payload["evidence_refs"] == ledger["evidence_refs"]
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_failed_outputs_are_not_accepted_deliverables(
    failed_python_pg, monkeypatch, tmp_path
):
    from src.openship.artifacts.models import Artifact
    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.tasks.models import TaskStepAttempt

    lane, _provider, published, task, python_ref, input_ref = await _pg_publish_failure(
        failed_python_pg, monkeypatch, tmp_path
    )
    try:
        assert published.status == "failed", published.error
        assert published.artifacts == (), "a failed report is not an accepted output"

        reports = (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == published.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .all()
        )
        assert len(reports) == 1, "the failed report stays retained evidence"
        (report,) = reports
        assert report.status == "ready"
        assert report.kind == "upload"
        assert report.media_type == "application/json"
        assert report.display_name.startswith("python-report-")
        assert report.display_name.endswith(".json")
        assert report.sha256 == published.result["report_digest"]
        assert published.result["evidence_refs"] == [
            f"artifact:{report.id}:{report.sha256}",
        ]

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert json.loads(operation.output_artifact_ids) == [], (
            "no accepted deliverables on a failed dispatch"
        )

        attempts = (
            lane.db.query(TaskStepAttempt)
            .filter(TaskStepAttempt.operation_id == published.operation_id)
            .all()
        )
        assert len(attempts) == 1
        (step_attempt,) = attempts
        assert step_attempt.status == "failed"
        assert step_attempt.diagnostic_artifact_id == report.id
        assert step_attempt.diagnostic_digest == report.sha256
        assert step_attempt.input_digest == operation.arguments_digest
        assert str(step_attempt.source_version_id) == published.result[
            "source_version_id"
        ]

        replay = await ToolGateway(failed_python_pg).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.artifacts == ()

        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.artifacts == ()
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_failed_tool_message_contains_actionable_diagnostic(
    failed_python_pg, monkeypatch, tmp_path
):
    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.providers.control import InvocationControl

    lane, _provider, published, task, python_ref, input_ref = await _pg_publish_failure(
        failed_python_pg, monkeypatch, tmp_path
    )
    try:
        assert published.error is not None
        assert published.error.code == "python_exception"
        message = published.error.message
        assert "KeyError" in message, "the typed failure names the exception"
        assert "'temperature'" in message, "and the failing lookup key"
        assert published.result["source_artifact_id"] in message, (
            "with a source artifact ref"
        )
        assert "unavailable" not in message, (
            "never the generic provider copy"
        )

        replay = await ToolGateway(failed_python_pg).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.error == published.error
        assert replay.error.message == message

        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.error.message == message
    finally:
        lane.db.close()
