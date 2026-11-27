"""Compiled chat-v6 Task 8 input staging and refusal journeys."""

from __future__ import annotations

pytest_plugins = ("tests.integration.test_v6_composed_worker_postgres",)

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ToolInvocationContext,
)
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.events.service import append_event
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.messaging.models import MessageTransportState
from src.openship.providers.configuration import destination_label
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import SAFE_MESSAGES
from src.openship.providers.registry import _adapter_factories
from src.openship.runs import task_graph as task_graph_module
from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Event, Outbox, ProviderAttempt, Run, RunJob
from src.openship.runs.queue import claim_run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import _committed_steps, _pending_step
from src.openship.runs.tasks import inputs as task_inputs
from src.openship.runs.tasks.contracts import TaskDecisionCommand
from src.openship.runs.tasks.decisions import apply_decision
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskInputBinding,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import read_plan, read_progress
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from src.openship.runs.worker import Worker
from src.openship.sandboxes import profiles as sandbox_profiles
from src.openship.sandboxes import tool as sandbox_tool
from src.openship.sandboxes.client import OpenSandboxClient
from src.openship.sandboxes.profiles import ProfileCatalog
from src.openship.workspace.models import Project
from tests.integration.test_v6_composed_worker_postgres import (
    configure_profiles,
    profile_spec,
)
from tests.providers.conftest import (
    make_adapter,
    provider_stream,
    sdk_tool_chunk,
)
from tests.sandboxes.test_tool import Provider, enable_sandbox
from tests.test_task_profile_selection import (
    _all_profiles,
    _catalog,
)


def _store_lane_artifact(store, project_id, conversation_id, data: bytes) -> Artifact:
    artifact_id = uuid.uuid4()
    conversation_id = conversation_id or artifact_id
    key = (
        f"projects/{project_id}/conversations/{conversation_id}"
        f"/artifacts/{artifact_id}/content"
    )
    expected = ArtifactRef(
        id=artifact_id,
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        media_type="text/plain",
    )
    staged = store.stage(
        artifact_id,
        (data,),
        expected,
        project_id=project_id,
        conversation_id=conversation_id,
    )
    store.publish_file(staged, key)
    return Artifact(
        id=artifact_id,
        project_id=project_id,
        conversation_id=conversation_id,
        kind="upload",
        media_type="text/plain",
        display_name="lane-input.txt",
        size_bytes=len(data),
        sha256=expected.sha256,
        relative_storage_key=key,
        status="ready",
        mutability="immutable",
        source="upload",
    )


@pytest.mark.postgres
def test_v6_worker_composes_admitted_input_through_staging_and_reload(
    v6_pg, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "agentic_tasks_enabled", True)
    monkeypatch.setattr(settings, "agentic_task_profile_ids", "primary-fixture")
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 8)
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(
        settings, "tool_enabled_ids", "workspace_read_file,python_execute"
    )
    monkeypatch.setattr(settings, "sandbox_profile_id", "standard")
    sandbox_catalog = _catalog(_all_profiles())
    monkeypatch.setattr(
        sandbox_profiles, "_runtime_catalog", sandbox_catalog
    )
    pinned_catalog = sandbox_catalog

    def read_mount(_path: object) -> ProfileCatalog:
        del _path
        return pinned_catalog

    monkeypatch.setattr(sandbox_profiles, "load_runtime_catalog", read_mount)
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    storage_id = uuid.uuid4()
    store = LocalArtifactStore(artifact_root, storage_id)
    store.initialize()
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    profile = profile_spec("primary-fixture")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {"max_attempts": 12}
    configure_profiles(monkeypatch, [profile], "primary-fixture")

    assessment = {
        "classification": "task",
        "explanation": "A committed file can be analyzed by this step.",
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
            "intent": "Read the committed file and analyze it.",
            "constraints": [],
            "steps": [
                {
                    "id": "analyze",
                    "intent": "Print the committed file's contents.",
                    "depends_on": [],
                    "capability": "python_execute",
                    "profile_id": None,
                    "expected_outputs": [],
                    "completion_checks": ["The file contents are printed."],
                }
            ],
        },
    }

    bound_id: list[str] = []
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
                assert bound_id, "the consumer leg runs only after seeding"
                chunks = [
                    sdk_tool_chunk(
                        fragments=[
                            {
                                "index": 0,
                                "id": "analyze-call-1",
                                "type": "function",
                                "name": "python_execute",
                                "arguments": json.dumps(
                                    {
                                        "source": "print('consumed')\n",
                                        "input_ids": {"bound.txt": bound_id[0]},
                                        "parameters": {},
                                        "output_media": {},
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
                    text=("The committed file was analyzed and verified.",),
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

    captured_uploads = []
    staged_observations = []
    original_prepare = sandbox_tool.prepare_execution

    def observe_prepare(*args, **kwargs):
        staged_observations.append(kwargs.get("inputs"))
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(sandbox_tool, "prepare_execution", observe_prepare)

    provider = Provider()

    def route(request):
        if request.url.path.endswith("/files/upload"):
            envelope = (
                b"Content-Type: "
                + request.headers["content-type"].encode()
                + b"\r\nMIME-Version: 1.0\r\n\r\n"
                + request.content
            )
            multipart = BytesParser(policy=policy.default).parsebytes(envelope)
            captured_uploads.extend(
                part.get_payload(decode=True) for part in multipart.iter_parts()
            )
        return provider.route(request)

    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    monkeypatch.setattr(
        sandbox_tool,
        "sandbox_client_factory",
        lambda: OpenSandboxClient(
            "http://sandbox.test",
            "lane-test-key",
            http=httpx.AsyncClient(transport=httpx.MockTransport(route)),
        ),
    )

    suffix = uuid.uuid4().hex
    with v6_pg() as db:
        user = User(
            username=f"v6_scratch_{suffix}",
            email=f"v6_scratch_{suffix}@example.test",
            password_hash="test-only",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="v6 scratch")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="v6 scratch"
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
        payload = b"committed source bytes, exactly as staged\n"
        source = _store_lane_artifact(store, project.id, conversation.id, payload)
        db.add(source)
        db.flush()
        bound_id.append(str(source.id))
        admission = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="Read the committed file and print it.",
                client_request_id=str(uuid.uuid4()),
                enable_tools=True,
                provider_profile_id="primary-fixture",
                artifact_ids=[source.id],
            ),
        )
        db.flush()
        run = (
            db.get(Run, admission.run_id)
            if admission.run_id is not None
            else promote_next_message(db, conversation_id=conversation.id)
        )
        assert run is not None, admission
        source.originating_run_id = run.id
        execution = ExecutionConfigV6.model_validate_json(
            run.execution_configuration or ""
        )
        assert execution.graph_version == 6
        pinned_ids = {ref.id for ref in execution.allowed_capabilities}
        assert {"workspace_read_file", "python_execute"} <= pinned_ids
        assert any(
            ref.id == uuid.UUID(bound_id[0]) for ref in execution.selected_artifacts
        ), execution.selected_artifacts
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
            worker_id="scratch-worker",
            lease_seconds=600,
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
            waiting_plan, {}, waiting_projection, _committed_steps(waiting_projection)
        ) == (0, "analyze")
        task_id = task.id

    with v6_pg() as db:
        task = db.query(TaskRecord).filter_by(run_id=run_id).one()
        request = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
        )
        apply_decision(
            db,
            principal_id=user.id,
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
            worker_id="scratch-worker",
            lease_seconds=600,
        )
        assert next_claim.kind == "claimed" and next_claim.claim is not None

    read_ref = next(
        ref for ref in execution.allowed_capabilities if ref.id == "workspace_read_file"
    )
    producer_context = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action="execute_tool",
            target_id=str(run_id),
        ),
        execution=execution,
        credential_resolver=lambda _name: None,
        artifact_store=store,
        session_factory=v6_pg,
        claim=next_claim.claim,
    )
    gateway = ToolGateway(v6_pg)
    published = asyncio.run(
        gateway.execute_tool(
            claim=next_claim.claim,
            context=producer_context,
            logical_call_id="producer:workspace-read",
            ref=read_ref,
            arguments={
                "artifact_id": str(source.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
    )
    assert published.status == "succeeded", published.error
    with v6_pg() as attempt_db:
        attempt_db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=run_id,
                plan_revision=1,
                step_id="read",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=published.operation_id,
            )
        )
        attempt_db.commit()

    with v6_pg() as probe:
        probe_task = probe.query(TaskRecord).filter_by(run_id=run_id).one()
        probe_context = TaskExecutionContext.from_admitted(
            run_id=run_id,
            execution=execution,
            task_id=probe_task.id,
            plan_revision=probe_task.current_revision,
            plan_digest=probe_task.digest,
        )
        probe_plan = read_plan(probe, context=probe_context)
        assert [step.id for step in probe_plan.steps] == ["analyze"]

    worker = Worker(worker_id=next_claim.claim.worker_id, session_factory=v6_pg)
    try:
        assert worker.process_job(next_claim.claim), model_calls
    finally:
        worker.close()

    with v6_pg() as fresh:
        completed = fresh.get(Run, run_id)
        assert completed.status == "completed", completed.error_code
        task = fresh.query(TaskRecord).filter_by(run_id=run_id).one()
        context = TaskExecutionContext.from_admitted(
            run_id=run_id,
            execution=execution,
            task_id=task.id,
            plan_revision=task.current_revision,
            plan_digest=task.digest,
        )
        projection = read_progress(fresh, context=context)
        assert projection.attempts
        assert projection.attempts[0].status == "succeeded"
        assert projection.attempts[0].step_id == "analyze"
        bindings = (
            fresh.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="analyze")
            .all()
        )
        assert len(bindings) == 1
        binding = bindings[0]
        assert binding.artifact_id == source.id
        assert binding.artifact == ArtifactRef(
            id=source.id,
            sha256=source.sha256,
            size_bytes=source.size_bytes,
            media_type=source.media_type,
        )
        binding_id = binding.id
        binding_artifact = binding.artifact
        assert binding.step_id == "analyze"
        consumer_operation = (
            fresh.query(ToolOperation)
            .filter_by(
                run_id=run_id, capability_id="python_execute", status="succeeded"
            )
            .one()
        )
        input_refs = json.loads(consumer_operation.input_artifact_refs)
        assert input_refs[0]["pin"]["binding_id"] == str(binding.id)
        assert input_refs[0]["pin"]["task_id"] == str(task_id)
        assert input_refs[0]["pin"]["step_id"] == "analyze"
        completed_attempt = (
            fresh.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id="analyze", status="succeeded")
            .one()
        )
        completed_attempt_id = completed_attempt.id
        assert completed_attempt.step_id == "analyze"
        assert any(data == payload for data in captured_uploads), captured_uploads
        assert staged_observations, staged_observations

    with v6_pg() as reloaded:
        reloaded_binding = reloaded.get(TaskInputBinding, binding_id)
        assert reloaded_binding is not None
        assert reloaded_binding.id == binding_id
        assert reloaded_binding.artifact == binding_artifact
        assert reloaded_binding.step_id == "analyze"
        reloaded_attempt = (
            reloaded.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id="analyze", status="succeeded")
            .one()
        )
        assert reloaded_attempt.operation_id == completed_attempt.operation_id
        assert reloaded_attempt.id == completed_attempt_id


def _expected_model_summary(snapshot, attempts):
    """Mirror the durable model projection from the run snapshot and attempts."""
    config = json.loads(snapshot)
    primary = config["primary"]
    fallbacks = config.get("fallbacks", ())
    profiles = (primary, *fallbacks)
    fallback_ids = tuple(profile["id"] for profile in fallbacks)
    labels = {profile["id"]: profile["label"] for profile in profiles}
    serving = next(
        (
            attempt
            for attempt in reversed(tuple(attempts))
            if attempt.outcome == "succeeded"
        ),
        None,
    )
    assert serving is not None
    serving_profile = next(
        (profile for profile in profiles if profile["id"] == serving.profile_id),
        None,
    )
    capabilities = serving_profile.get("capabilities") if serving_profile else None
    context_tokens = (
        capabilities.get("context_tokens") if isinstance(capabilities, dict) else None
    )
    serving_context_tokens = (
        context_tokens
        if isinstance(context_tokens, int)
        and not isinstance(context_tokens, bool)
        and context_tokens > 0
        else None
    )
    actual_model = serving.actual_model if serving.actual_model else None
    if not actual_model:
        for attempt in reversed(tuple(attempts)):
            if attempt.outcome == "succeeded" and attempt.actual_model:
                actual_model = attempt.actual_model
                break
    primary_endpoint = primary["endpoint"]
    return {
        "profile_id": primary["id"],
        "label": primary["label"],
        "adapter": primary["adapter"],
        "requested_model": primary["model"],
        "serving_context_tokens": serving_context_tokens,
        "actual_model": actual_model,
        "destination_label": destination_label(primary_endpoint),
        "serving_profile_id": serving.profile_id,
        "serving_label": labels.get(serving.profile_id, serving.profile_id),
        "serving_adapter": serving.adapter,
        "serving_destination_label": serving.destination_label,
        "fallback_profile_ids": list(fallback_ids),
        "recorded": True,
    }


def _run_journey(v6_pg, monkeypatch, tmp_path, scenario: str):
    """One full v6 journey; ``scenario`` selects the durable seed variant."""
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "agentic_tasks_enabled", True)
    monkeypatch.setattr(settings, "agentic_task_profile_ids", "primary-fixture")
    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 8)
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(
        settings, "tool_enabled_ids", "workspace_read_file,python_execute"
    )
    monkeypatch.setattr(settings, "sandbox_profile_id", "standard")
    sandbox_catalog = _catalog(_all_profiles())
    monkeypatch.setattr(
        sandbox_profiles, "_runtime_catalog", sandbox_catalog
    )
    pinned_catalog = sandbox_catalog

    def read_mount(_path: object) -> ProfileCatalog:
        del _path
        return pinned_catalog

    monkeypatch.setattr(sandbox_profiles, "load_runtime_catalog", read_mount)
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    storage_id = uuid.uuid4()
    store = LocalArtifactStore(artifact_root, storage_id)
    store.initialize()
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    profile = profile_spec("primary-fixture")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {"max_attempts": 12}
    configure_profiles(monkeypatch, [profile], "primary-fixture")

    assessment = {
        "classification": "task",
        "explanation": "A committed file can be analyzed by this step.",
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
            "intent": "Read the committed file and analyze it.",
            "constraints": [],
            "steps": [
                {
                    "id": "analyze",
                    "intent": "Print the committed file's contents.",
                    "depends_on": [],
                    "capability": "python_execute",
                    "profile_id": None,
                    "expected_outputs": [],
                    "completion_checks": ["The file contents are printed."],
                }
            ],
        },
    }

    bound_id: list[str] = []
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
                assert bound_id, "the consumer leg runs only after seeding"
                chunks = [
                    sdk_tool_chunk(
                        fragments=[
                            {
                                "index": 0,
                                "id": "analyze-call-1",
                                "type": "function",
                                "name": "python_execute",
                                "arguments": json.dumps(
                                    {
                                        "source": "print('consumed')\n",
                                        "input_ids": {"bound.txt": bound_id[0]},
                                        "parameters": {},
                                        "output_media": {},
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
                    text=("The committed file was analyzed and verified.",),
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

    captured_uploads = []
    staged_observations = []
    original_prepare = sandbox_tool.prepare_execution

    def observe_prepare(*args, **kwargs):
        staged_observations.append(kwargs.get("inputs"))
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(sandbox_tool, "prepare_execution", observe_prepare)

    provider = Provider()

    def route(request):
        if request.url.path.endswith("/files/upload"):
            envelope = (
                b"Content-Type: "
                + request.headers["content-type"].encode()
                + b"\r\nMIME-Version: 1.0\r\n\r\n"
                + request.content
            )
            multipart = BytesParser(policy=policy.default).parsebytes(envelope)
            captured_uploads.extend(
                part.get_payload(decode=True) for part in multipart.iter_parts()
            )
        return provider.route(request)

    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    monkeypatch.setattr(
        sandbox_tool,
        "sandbox_client_factory",
        lambda: OpenSandboxClient(
            "http://sandbox.test",
            "lane-test-key",
            http=httpx.AsyncClient(transport=httpx.MockTransport(route)),
        ),
    )

    suffix = uuid.uuid4().hex
    with v6_pg() as db:
        user = User(
            username=f"v6_ref_{suffix}",
            email=f"v6_ref_{suffix}@example.test",
            password_hash="test-only",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="v6 refusal lane")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="v6 refusal lane"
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
        payload = b"committed source bytes, exactly as staged\n"
        source = _store_lane_artifact(store, project.id, conversation.id, payload)
        db.add(source)
        db.flush()
        bound_id.append(str(source.id))
        admission = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="Read the committed file and print it.",
                client_request_id=str(uuid.uuid4()),
                enable_tools=True,
                provider_profile_id="primary-fixture",
                artifact_ids=[source.id],
            ),
        )
        db.flush()
        run = (
            db.get(Run, admission.run_id)
            if admission.run_id is not None
            else promote_next_message(db, conversation_id=conversation.id)
        )
        assert run is not None, admission
        source.originating_run_id = run.id
        execution = ExecutionConfigV6.model_validate_json(
            run.execution_configuration or ""
        )
        assert execution.graph_version == 6
        pinned_ids = {ref.id for ref in execution.allowed_capabilities}
        assert {"workspace_read_file", "python_execute"} <= pinned_ids
        assert any(
            ref.id == uuid.UUID(bound_id[0]) for ref in execution.selected_artifacts
        ), execution.selected_artifacts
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
            worker_id="scratch-worker",
            lease_seconds=600,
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
            waiting_plan, {}, waiting_projection, _committed_steps(waiting_projection)
        ) == (0, "analyze")
        task_id = task.id

    with v6_pg() as db:
        task = db.query(TaskRecord).filter_by(run_id=run_id).one()
        request = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
        )
        apply_decision(
            db,
            principal_id=user.id,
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
            worker_id="scratch-worker",
            lease_seconds=600,
        )
        assert next_claim.kind == "claimed" and next_claim.claim is not None

    read_ref = next(
        ref for ref in execution.allowed_capabilities if ref.id == "workspace_read_file"
    )
    producer_context = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action="execute_tool",
            target_id=str(run_id),
        ),
        execution=execution,
        credential_resolver=lambda _name: None,
        artifact_store=store,
        session_factory=v6_pg,
        claim=next_claim.claim,
    )
    gateway = ToolGateway(v6_pg)

    def _publish_read(call_tag: str):
        return asyncio.run(
            gateway.execute_tool(
                claim=next_claim.claim,
                context=producer_context,
                logical_call_id=f"producer:{call_tag}",
                ref=read_ref,
                arguments={
                    "artifact_id": str(source.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
        )

    published = None
    published = _publish_read("workspace-read")
    assert published.status == "succeeded", published.error
    if scenario != "required":
        with v6_pg() as attempt_db:
            attempt_db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=run_id,
                    plan_revision=1,
                    step_id="read",
                    ordinal=1,
                    graph_version=6,
                    status="succeeded",
                    operation_id=published.operation_id,
                )
            )
            attempt_db.commit()
        if scenario == "ambiguous":
            second = asyncio.run(
                gateway.execute_tool(
                    claim=next_claim.claim,
                    context=producer_context,
                    logical_call_id="producer:workspace-read-2",
                    ref=read_ref,
                    arguments={
                        "artifact_id": str(source.id),
                        "offset": 0,
                        "max_bytes": 4096,
                    },
                    control=InvocationControl(),
                )
            )
            assert second.status == "succeeded", second.error
            with v6_pg() as attempt_db:
                attempt_db.add(
                    TaskStepAttempt(
                        task_id=task_id,
                        run_id=run_id,
                        plan_revision=1,
                        step_id="read",
                        ordinal=2,
                        graph_version=6,
                        status="succeeded",
                        operation_id=second.operation_id,
                    )
                )
                attempt_db.commit()

    if scenario == "changed":
        assert published is not None
        target_operation_id = published.operation_id
        interposed_ledger_write = []

        original_bind = task_inputs._bind_workspace_read_input

        def observe_bind_after_mutating_committed_result(db, **kwargs):
            if kwargs.get("operation_id") == target_operation_id:
                with v6_pg.begin() as mutation:
                    operation = mutation.get(ToolOperation, target_operation_id)
                    result = json.loads(operation.result_json)
                    result["sha256"] = "f" * 64
                    operation.result_json = json.dumps(result)
                    operation.result_digest = hashlib.sha256(
                        operation.result_json.encode("utf-8")
                    ).hexdigest()
                with v6_pg() as observed:
                    operation = observed.get(ToolOperation, target_operation_id)
                    interposed_ledger_write.append(
                        (operation.result_json, operation.result_digest)
                    )
            return original_bind(db, **kwargs)

        monkeypatch.setattr(
            task_inputs,
            "_bind_workspace_read_input",
            observe_bind_after_mutating_committed_result,
        )

    refusal_observations = []
    original_project = task_graph_module._project_gateway_refusal

    def observe_projected_refusal(refused, **kwargs):
        projected = original_project(refused, **kwargs)
        refusal_observations.append(
            (projected.code, projected.safe_message, isinstance(refused, HTTPException))
        )
        return projected

    monkeypatch.setattr(
        task_graph_module, "_project_gateway_refusal", observe_projected_refusal
    )

    with v6_pg() as before:
        operations_before = before.query(ToolOperation).filter_by(run_id=run_id).count()
        attempts_before = (
            before.query(TaskStepAttempt).filter_by(task_id=task_id).count()
        )
        bindings_before = (
            before.query(TaskInputBinding).filter_by(task_id=task_id).count()
        )
        producer_rows_before = [
            (
                row.id,
                row.logical_call_id,
                row.status,
                row.result_json,
                row.result_digest,
            )
            for row in before.query(ToolOperation)
            .filter_by(run_id=run_id, capability_id="workspace_read_file")
            .order_by(ToolOperation.logical_call_id)
            .all()
        ]

    worker = Worker(worker_id=next_claim.claim.worker_id, session_factory=v6_pg)
    try:
        assert worker.process_job(next_claim.claim), model_calls
    finally:
        worker.close()

    with v6_pg() as fresh:
        completed = fresh.get(Run, run_id)
        failure = (
            fresh.query(Event).filter_by(run_id=run_id, type="run.failed").one_or_none()
        )
        failure_payload = json.loads(failure.payload) if failure is not None else None
        bindings = (
            fresh.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="analyze")
            .all()
        )
        provider_attempts = (
            fresh.query(ProviderAttempt)
            .filter_by(run_id=run_id)
            .order_by(ProviderAttempt.ordinal)
            .all()
        )
        pinned_config = json.loads(completed.model_configuration)
        assert pinned_config["primary"]["id"] == "primary-fixture"
        assert pinned_config["primary"]["adapter"] == profile["adapter"]
        assert pinned_config["primary"]["model"] == profile["model"]
        assert pinned_config["primary"]["label"] == profile["label"]
        assert pinned_config["primary"]["endpoint"] == profile["endpoint"]
        expected_model = _expected_model_summary(
            completed.model_configuration, provider_attempts
        )
        event_payload = json.loads(failure.payload) if failure is not None else None
        counts_after = (
            fresh.query(ToolOperation).filter_by(run_id=run_id).count(),
            fresh.query(TaskStepAttempt).filter_by(task_id=task_id).count(),
            fresh.query(TaskInputBinding).filter_by(task_id=task_id).count(),
        )
        producer_rows_after = [
            (
                row.id,
                row.logical_call_id,
                row.status,
                row.result_json,
                row.result_digest,
            )
            for row in fresh.query(ToolOperation)
            .filter_by(run_id=run_id, capability_id="workspace_read_file")
            .order_by(ToolOperation.logical_call_id)
            .all()
        ]
        analyze_successes = (
            fresh.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id="analyze", status="succeeded")
            .count()
        )
        python_operations = (
            fresh.query(ToolOperation)
            .filter_by(run_id=run_id, capability_id="python_execute")
            .count()
        )
        fresh.rollback()
        if scenario == "ok":
            assert completed.status == "completed", completed.error_code
            assert not failure_payload
            assert len(bindings) == 1
            assert any(data == payload for data in captured_uploads)
            assert staged_observations
            return
        expected = {
            "required": "task_input_workspace_read_required",
            "ambiguous": "task_input_workspace_read_ambiguous",
            "changed": "task_input_workspace_read_changed",
        }[scenario]
        assert completed.status == "failed", completed.status
        assert completed.error_code == expected
        assert event_payload == {
            "error_code": expected,
            "error": SAFE_MESSAGES[expected],
            "model": expected_model,
        }
        assert refusal_observations[0][0] == expected
        assert refusal_observations[0][1] == SAFE_MESSAGES[expected]
        assert refusal_observations[0][2] is True
        assert not bindings
        assert counts_after == (
            operations_before,
            attempts_before,
            bindings_before,
        )
        assert analyze_successes == 0
        assert python_operations == 0
        if scenario == "changed":
            assert interposed_ledger_write
            target_id = published.operation_id
            expected_producer_rows = [
                (
                    operation_id,
                    logical_call_id,
                    status,
                    interposed_ledger_write[0][0],
                    interposed_ledger_write[0][1],
                )
                if operation_id == target_id
                else (
                    operation_id,
                    logical_call_id,
                    status,
                    result_json,
                    result_digest,
                )
                for (
                    operation_id,
                    logical_call_id,
                    status,
                    result_json,
                    result_digest,
                ) in producer_rows_before
            ]
            assert producer_rows_after == expected_producer_rows
        else:
            assert producer_rows_after == producer_rows_before

    with v6_pg() as after_rollback:
        assert (
            after_rollback.query(ToolOperation).filter_by(run_id=run_id).count(),
            after_rollback.query(TaskStepAttempt).filter_by(task_id=task_id).count(),
            after_rollback.query(TaskInputBinding).filter_by(task_id=task_id).count(),
        ) == counts_after
        producer_rows_after_rollback = [
            (
                row.id,
                row.logical_call_id,
                row.status,
                row.result_json,
                row.result_digest,
            )
            for row in after_rollback.query(ToolOperation)
            .filter_by(run_id=run_id, capability_id="workspace_read_file")
            .order_by(ToolOperation.logical_call_id)
            .all()
        ]
        assert producer_rows_after_rollback == producer_rows_after
        assert (
            after_rollback.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id="analyze")
            .count()
            == 0
        )
        assert (
            after_rollback.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id="analyze", status="succeeded")
            .count()
            == 0
        )


@pytest.mark.postgres
def test_v6_compiled_surface_task_input_required(v6_pg, monkeypatch, tmp_path):
    _run_journey(v6_pg, monkeypatch, tmp_path, "required")


@pytest.mark.postgres
def test_v6_compiled_surface_task_input_ambiguous(v6_pg, monkeypatch, tmp_path):
    _run_journey(v6_pg, monkeypatch, tmp_path, "ambiguous")


@pytest.mark.postgres
def test_v6_compiled_surface_task_input_changed(v6_pg, monkeypatch, tmp_path):
    _run_journey(v6_pg, monkeypatch, tmp_path, "changed")


def test_chat_v6_task_path_is_refused_when_planning_gate_is_off(monkeypatch):
    """The production default is off; tests enable it only when needed."""
    execution = ExecutionConfigV6.model_construct(graph_kind="chat", graph_version=6)
    monkeypatch.setattr(settings, "planning_v2_enabled", False)

    with pytest.raises(UnsupportedGraphVersion):
        resolve_graph("chat", 6, execution)
