"""Composed v6 worker lifecycle on an owned disposable PostgreSQL schema."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.events.service import append_event
from src.openship.execution.models import ToolOperation
from src.openship.messaging.models import MessageTransportState
from src.openship.providers.registry import _adapter_factories
from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Event, Outbox, Run, RunJob
from src.openship.runs.queue import claim_run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import _committed_steps, _pending_step
from src.openship.runs.tasks.contracts import TaskAssessment, TaskDecisionCommand
from src.openship.runs.tasks.decisions import apply_decision
from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRecord
from src.openship.runs.tasks.state import read_plan, read_progress
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from src.openship.runs.tasks.verification import verify_step
from src.openship.runs.worker import Worker
from src.openship.workspace.models import Project
from tests.conftest import configure_profiles, profile_spec
from tests.integration.postgres import bounded_postgres_url
from tests.providers.conftest import (
    make_adapter,
    provider_stream,
    sdk_tool_chunk,
)

pytestmark = pytest.mark.postgres

_SCHEMA_PREFIX = "openship_v6_worker_"


def _schema_name() -> str:
    return f"{_SCHEMA_PREFIX}{uuid.uuid4().hex}"


def _drop_owned_schema(engine, schema: str, *, created: bool) -> None:
    if not created:
        return
    if re.fullmatch(r"openship_v6_worker_[0-9a-f]{32}", schema) is None:
        raise ValueError("refusing to drop a schema outside this test's namespace")
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture
def v6_pg(tmp_path, monkeypatch):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for the v6 worker integration")
    parsed = make_url(bounded_postgres_url(service_url))
    schema = _schema_name()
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
            {"options": f"{options} -c search_path={schema},public".strip()},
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
            "[handlers]\nkeys = console\n"
            "[formatters]\nkeys = generic\n"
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
        factory = sessionmaker(bind=lane_engine, expire_on_commit=False)
        yield factory
    finally:
        settings.database_url = old_database_url
        if lane_engine is not None:
            lane_engine.dispose()
        _drop_owned_schema(admin, schema, created=created)
        admin.dispose()


def test_v6_inbox_admission_pins_worker_execution(v6_pg, monkeypatch, tmp_path):
    """The admitted v6 session plans and parks through the production worker."""
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "agentic_tasks_enabled", True)
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    monkeypatch.setattr(settings, "agentic_task_profile_ids", "primary-fixture")
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 8)
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "synthetic-search-provider-key")
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    storage_id = uuid.uuid4()
    LocalArtifactStore(artifact_root, storage_id).initialize()
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    profile = profile_spec("primary-fixture")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {"max_attempts": 12}
    configure_profiles(monkeypatch, [profile], "primary-fixture")

    assessment = {
        "classification": "task",
        "explanation": "A bounded search can answer this request.",
        "evidence_refs": [],
        "missing_information": [],
        "failure": "none",
        "step_id": None,
        "unknowns": [],
        "risks": [],
        "recommended_recovery_action": None,
    }
    plan_answer = {
        "assessment": assessment,
        "plan": {
            "intent": "Find and summarize a source.",
            "constraints": [],
            "steps": [
                {
                    "id": "search",
                    "intent": "Find a relevant source.",
                    "depends_on": [],
                    "capability": "brave_web_search",
                    "profile_id": None,
                    "expected_outputs": [],
                    "completion_checks": ["A source result is committed."],
                }
            ],
        },
    }

    model_calls = []

    class SyntheticModelTransport:
        async def create(self, **kwargs):
            choices = kwargs.get("tool_choice")
            prompt = kwargs["messages"][-1]["content"]
            model_calls.append(
                (
                    choices,
                    tuple(tool["function"]["name"] for tool in kwargs.get("tools", ())),
                )
            )
            if kwargs.get("tools"):
                chunks = [
                    sdk_tool_chunk(
                        fragments=[
                            {
                                "index": 0,
                                "id": "search-call-1",
                                "type": "function",
                                "name": "brave_web_search",
                                "arguments": json.dumps(
                                    {
                                        "query": "bounded worker session lifecycle",
                                        "max_results": 1,
                                    }
                                ),
                            }
                        ],
                        finish_reason="tool_calls",
                    )
                ]
            elif "Stage: assessment_and_plan." in prompt:
                chunks = provider_stream("openai", text=(json.dumps(plan_answer),))
            elif "Stage: assessment." in prompt:
                chunks = provider_stream(
                    "openai",
                    text=(json.dumps({"assessment": assessment}),),
                )
            else:
                chunks = provider_stream(
                    "openai",
                    text=("A relevant source was found and verified.",),
                )

            class Stream:
                def __init__(self, items):
                    self.items = iter(items)

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    try:
                        return next(self.items)
                    except StopIteration:
                        raise StopAsyncIteration from None

                async def aclose(self):
                    return None

            return Stream(chunks)

    def adapter_factory(_profile):
        return make_adapter("openai", SyntheticModelTransport())

    monkeypatch.setitem(_adapter_factories, "openai", adapter_factory)

    search_requests = []

    class SyntheticSearchTransport(httpx.AsyncBaseTransport):
        def __init__(self, _endpoint):
            pass

        async def handle_async_request(self, request):
            search_requests.append(str(request.url))

            class JsonBody(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield json.dumps(
                        {
                            "web": {
                                "results": [
                                    {
                                        "title": "Lifecycle reference",
                                        "url": "https://example.test/lifecycle",
                                        "description": "A synthetic committed search result.",
                                    }
                                ]
                            }
                        }
                    ).encode()

                async def aclose(self):
                    return None

            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=JsonBody(),
                request=request,
            )

    monkeypatch.setattr(
        "src.openship.tools.search.http.PinnedHttpTransport",
        SyntheticSearchTransport,
    )

    with v6_pg() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"v6_worker_{suffix}",
            email=f"v6_worker_{suffix}@example.test",
            password_hash="test-only",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="v6 worker integration")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="v6 worker integration"
        )
        db.add(conversation)
        db.flush()
        append_event(
            db,
            conversation.id,
            None,
            "conversation.created",
            {"schema_version": 1},
            actor_id=user.id,
        )
        admission = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="Find and summarize a source.",
                client_request_id=str(uuid.uuid4()),
                enable_tools=True,
                provider_profile_id="primary-fixture",
            ),
        )
        db.flush()
        run = (
            db.get(Run, admission.run_id)
            if admission.run_id is not None
            else promote_next_message(db, conversation_id=conversation.id)
        )
        assert run is not None, admission
        execution = ExecutionConfigV6.model_validate_json(
            run.execution_configuration or ""
        )
        assert execution.graph_version == 6
        assert any(
            ref.id == "brave_web_search" for ref in execution.allowed_capabilities
        )
        run_id = run.id
        session_id = execution.session_id
        db.commit()
        command = (
            db.query(Outbox)
            .filter_by(run_id=run_id, destination="command", type="run.execute")
            .one()
        )
        transport = db.query(MessageTransportState).filter_by(id=1).one()
        transport.active = True
        transport.execution_open = True
        db.flush()
        decision = claim_run(
            db,
            run_id=run_id,
            generation=command.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="v6-lifecycle-worker",
            lease_seconds=120,
        )
        claim = decision.claim
        assert decision.kind == "claimed" and claim is not None, decision
        db.refresh(run)
        session_row = db.get(ConversationSession, session_id)
        assert (
            run.status,
            run.fence,
            session_row.owner_run_id,
            session_row.owner_fence,
        ) == ("running", claim.fence, run_id, claim.fence)

    worker = Worker(worker_id=claim.worker_id, session_factory=v6_pg)
    try:
        assert worker.process_job(claim)
    finally:
        worker.close()

    with v6_pg() as waiting_session:
        waiting = waiting_session.get(Run, run_id)
        assert waiting.status == "waiting_plan"
        task = waiting_session.query(TaskRecord).filter_by(run_id=run_id).one()
        waiting_context = TaskExecutionContext.from_admitted(
            run_id=run_id,
            execution=execution,
            task_id=task.id,
            plan_revision=task.current_revision,
            plan_digest=task.digest,
        )
        waiting_plan = read_plan(waiting_session, context=waiting_context)
        waiting_projection = read_progress(waiting_session, context=waiting_context)
        assert waiting_projection.pending_decision is not None
        assert _pending_step(
            waiting_plan,
            {},
            waiting_projection,
            _committed_steps(waiting_projection),
        ) == (0, "search")

    with v6_pg() as db:
        task = db.query(TaskRecord).filter_by(run_id=run_id).one()
        request = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
        )
        apply_decision(
            db,
            principal_id=claim.user_id,
            run_id=run_id,
            command=TaskDecisionCommand(
                client_request_id=uuid.uuid4(),
                request_id=request.request_id,
                plan_revision=request.plan_revision,
                expected_digest=request.expected_digest,
                action="confirm",
            ),
            now=datetime.now(UTC),
        )
        db.commit()
        job = db.query(RunJob).filter_by(run_id=run_id).one()
        command = (
            db.query(Outbox)
            .filter_by(
                run_id=run_id,
                destination="command",
                type="run.execute",
                dispatch_generation=job.dispatch_generation,
            )
            .one()
        )
        transport = db.query(MessageTransportState).filter_by(id=1).one()
        next_claim = claim_run(
            db,
            run_id=run_id,
            generation=command.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="v6-lifecycle-worker",
            lease_seconds=120,
        )
        assert next_claim.kind == "claimed" and next_claim.claim is not None

    worker = Worker(worker_id=next_claim.claim.worker_id, session_factory=v6_pg)
    try:
        assert worker.process_job(next_claim.claim), model_calls
    finally:
        worker.close()

    with v6_pg() as fresh:
        completed = fresh.get(Run, run_id)
        assert completed.status == "completed", completed.error_code
        assert any("brave_web_search" in tools for _, tools in model_calls)
        assert len(search_requests) == 1
        task = fresh.query(TaskRecord).filter_by(run_id=run_id).one()
        context = TaskExecutionContext.from_admitted(
            run_id=run_id,
            execution=execution,
            task_id=task.id,
            plan_revision=task.current_revision,
            plan_digest=task.digest,
        )
        plan = read_plan(fresh, context=context)
        projection = read_progress(fresh, context=context)
        assert plan == waiting_plan
        assert plan is not None and plan.intent == "Find and summarize a source."
        assert projection.pending_decision is None
        assert projection.verified_steps == ("search",), (
            projection.model_dump(),
            model_calls,
        )
        assert projection.attempts
        assert projection.attempts[0].status == "succeeded"
        assert projection.attempts[0].step_id == "search"
        operation = (
            fresh.query(ToolOperation)
            .filter_by(run_id=run_id, status="succeeded")
            .one()
        )
        assert json.loads(operation.result_json)["items"][0]["title"] == (
            "Lifecycle reference"
        )
        verdict = verify_step(
            fresh,
            run_id=run_id,
            step_id="search",
            assessment=TaskAssessment(
                classification="task",
                explanation="The search result was committed and is readable.",
            ),
            context=context,
        )
        assert verdict.passed is True
        assert verdict.evidence_refs
        recorded = (
            fresh.query(Event)
            .filter_by(run_id=run_id, type="task.verification_recorded")
            .one()
        )
        assert json.loads(recorded.payload)["passed"] is True
        assert session_id == execution.session_id
