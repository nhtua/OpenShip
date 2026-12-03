"""Compiled chat-v6 Task 8 input staging and refusal journeys.

The shared lane fixture (``test_v6_composed_worker_postgres.v6_pg``) yields the
owned-schema :class:`PgTestScope`, so every journey here opens the scope's
session factory (``v6_pg.sessions``) and mutates through ``v6_pg.engine``.
"""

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
from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
from src.openship.runs.inbox.admission import submit_message
from src.openship.runs.inbox.contracts import MessageAdmissionRequest
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Event, Outbox, ProviderAttempt, Run, RunJob
from src.openship.runs.nodes import execution as execution_nodes
from src.openship.runs.queue import claim_run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks import inputs as task_inputs
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import read_plan
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import (
    ExecutionConfigV6,
    TaskDecisionCommandV2,
    read_canonical_plan,
)
from src.openship.runs.tasks.v6_decisions import apply_task_decision_v2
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


#: The one plan step the plan answer, the consumer's durable rows, its bindings and
#: every probe use.
CONSUMER_STEP = "analyze"

#: The producer step the seeded workspace-read attempts belong to. It is a
#: different step on purpose: the refusals assert that the CONSUMER step gains no
#: binding or successful attempt, so the producer's attempts must never share its id.
PRODUCER_STEP = "read"

#: The interpretation answer: the admitted turn is a task.
_ASSESSMENT = {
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

#: The planning answer on the CURRENT contract: ``goal``/``summary``/``constraints``
#: and steps naming ``id``/``title``/``capability`` only. The step declares no
#: ``input_names``: the consumer's own tool call names the artifact it consumes,
#: so staging is decided at dispatch from that call, not from the plan.
_PLAN_ANSWER = {
    "plan": {
        "goal": "Read the committed file and print it",
        "summary": "One python step prints the committed file's contents.",
        "constraints": [],
        "steps": [
            {
                "id": CONSUMER_STEP,
                "title": "Print the committed file's contents",
                "intent": "Print the committed file's contents.",
                "capability": "python_execute",
            }
        ],
    }
}


class _ScriptedStream:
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


def _install_scripted_model(monkeypatch, bound_id: list[str], model_calls: list):
    """Answer each stage from the markers the CURRENT product prompts carry.

    The model SDK transport is the only replaced edge: the interpretation
    stage, the planning stage, the step's tool turn and the synthesis stage
    each get their pre-written answer, selected by the stage header the
    product itself renders. A request no marker describes is refused loudly.
    """

    class SyntheticModelTransport:
        async def create(self, **kwargs):
            prompt = kwargs["messages"][-1]["content"]
            model_calls.append(
                (
                    kwargs.get("tool_choice"),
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
            elif "Stage: interpret the admitted conversation turn." in prompt:
                chunks = provider_stream(
                    "openai", text=(json.dumps({"assessment": _ASSESSMENT}),)
                )
            elif "Stage: draft the executable plan for the admitted turn." in prompt:
                chunks = provider_stream("openai", text=(json.dumps(_PLAN_ANSWER),))
            elif "Stage: synthesize final verified answer" in prompt:
                chunks = provider_stream(
                    "openai",
                    text=("The committed file was analyzed and verified.",),
                )
            else:
                raise AssertionError(
                    f"no scripted answer describes this stage request: {prompt[:120]!r}"
                )
            return _ScriptedStream(chunks)

    def adapter_factory(_profile):
        return make_adapter("openai", SyntheticModelTransport())

    monkeypatch.setitem(_adapter_factories, "openai", adapter_factory)


def _assert_parked_on_plan_confirmation(db, task: TaskRecord) -> None:
    """A parked Copilot run owes one open plan confirmation on its only step.

    The run has released its session writer while it waits, so the durable
    ledger is read directly (the admitted-context reader refuses a snapshot
    whose owner has moved on): the current revision's canonical plan names the
    one consumer step, an open decision pins that revision, and no attempt or
    skip has settled any step - the next eligible step is still the first.
    """
    row = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task.id, revision=task.current_revision)
        .one()
    )
    plan = read_canonical_plan(row)
    assert plan is not None
    assert [step.id for step in plan.steps] == [CONSUMER_STEP]
    decision = (
        db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
    )
    assert decision.plan_revision == task.current_revision
    committed = {
        attempt.step_id
        for attempt in db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        if attempt.status in {"succeeded", "failed", "interrupted"}
    } | set(json.loads(task.skipped_steps_json or "[]"))
    assert not committed
    pending = next(
        (
            (index, step.id)
            for index, step in enumerate(plan.steps)
            if step.id not in committed and set(step.dependencies) <= committed
        ),
        None,
    )
    assert pending == (0, CONSUMER_STEP)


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

    bound_id: list[str] = []
    model_calls: list = []
    _install_scripted_model(monkeypatch, bound_id, model_calls)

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
    with v6_pg.sessions() as db:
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

    worker = Worker(worker_id=claim.worker_id, session_factory=v6_pg.sessions)
    try:
        assert worker.process_job(claim)
    finally:
        worker.close()

    with v6_pg.sessions() as waiting_session:
        waiting = waiting_session.get(Run, run_id)
        assert waiting.status == "waiting_plan"
        task = waiting_session.query(TaskRecord).filter_by(run_id=run_id).one()
        _assert_parked_on_plan_confirmation(waiting_session, task)
        task_id = task.id

    with v6_pg.sessions() as db:
        task = db.query(TaskRecord).filter_by(run_id=run_id).one()
        request = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
        )
        parked_session = db.get(ConversationSession, session_id)
        apply_task_decision_v2(
            db,
            principal_id=user.id,
            task_id=task.id,
            command=TaskDecisionCommandV2(
                client_request_id=uuid.uuid4(),
                request_id=request.request_id,
                session_id=parked_session.id,
                epoch=int(parked_session.epoch),
                task_id=task.id,
                originating_run_id=request.run_id,
                plan_revision=int(task.current_revision),
                expected_digest=request.expected_digest,
                allowance_revision=1,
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
        session_factory=v6_pg.sessions,
        claim=next_claim.claim,
    )
    gateway = ToolGateway(v6_pg.sessions)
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
    with v6_pg.sessions() as attempt_db:
        attempt_db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=run_id,
                plan_revision=1,
                step_id=PRODUCER_STEP,
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=published.operation_id,
            )
        )
        attempt_db.commit()

    with v6_pg.sessions() as probe:
        probe_task = probe.query(TaskRecord).filter_by(run_id=run_id).one()
        probe_context = TaskExecutionContext.from_admitted(
            run_id=run_id,
            execution=execution,
            task_id=probe_task.id,
            plan_revision=probe_task.current_revision,
            plan_digest=probe_task.digest,
        )
        probe_plan = read_plan(probe, context=probe_context)
        assert [step.id for step in probe_plan.steps] == [CONSUMER_STEP]

    worker = Worker(worker_id=next_claim.claim.worker_id, session_factory=v6_pg.sessions)
    try:
        assert worker.process_job(next_claim.claim), model_calls
    finally:
        worker.close()

    with v6_pg.sessions() as fresh:
        completed = fresh.get(Run, run_id)
        assert completed.status == "completed", completed.error_code
        # The settled run has released its session writer, so the consumer
        # step's durable attempts are read straight from the ledger.
        consumer_attempts = (
            fresh.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP)
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )
        assert consumer_attempts
        assert consumer_attempts[0].status == "succeeded"
        assert consumer_attempts[0].step_id == CONSUMER_STEP
        bindings = (
            fresh.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP)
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
        assert binding.step_id == CONSUMER_STEP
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
        assert input_refs[0]["pin"]["step_id"] == CONSUMER_STEP
        completed_attempt = (
            fresh.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP, status="succeeded")
            .one()
        )
        completed_attempt_id = completed_attempt.id
        assert completed_attempt.step_id == CONSUMER_STEP
        assert any(data == payload for data in captured_uploads), captured_uploads
        assert staged_observations, staged_observations

    with v6_pg.sessions() as reloaded:
        reloaded_binding = reloaded.get(TaskInputBinding, binding_id)
        assert reloaded_binding is not None
        assert reloaded_binding.id == binding_id
        assert reloaded_binding.artifact == binding_artifact
        assert reloaded_binding.step_id == CONSUMER_STEP
        reloaded_attempt = (
            reloaded.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP, status="succeeded")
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

    bound_id: list[str] = []
    model_calls: list = []
    _install_scripted_model(monkeypatch, bound_id, model_calls)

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
    with v6_pg.sessions() as db:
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

    worker = Worker(worker_id=claim.worker_id, session_factory=v6_pg.sessions)
    try:
        assert worker.process_job(claim)
    finally:
        worker.close()

    with v6_pg.sessions() as waiting_session:
        waiting = waiting_session.get(Run, run_id)
        assert waiting.status == "waiting_plan"
        task = waiting_session.query(TaskRecord).filter_by(run_id=run_id).one()
        _assert_parked_on_plan_confirmation(waiting_session, task)
        task_id = task.id

    with v6_pg.sessions() as db:
        task = db.query(TaskRecord).filter_by(run_id=run_id).one()
        request = (
            db.query(TaskDecisionRecord).filter_by(task_id=task.id, state="open").one()
        )
        parked_session = db.get(ConversationSession, session_id)
        apply_task_decision_v2(
            db,
            principal_id=user.id,
            task_id=task.id,
            command=TaskDecisionCommandV2(
                client_request_id=uuid.uuid4(),
                request_id=request.request_id,
                session_id=parked_session.id,
                epoch=int(parked_session.epoch),
                task_id=task.id,
                originating_run_id=request.run_id,
                plan_revision=int(task.current_revision),
                expected_digest=request.expected_digest,
                allowance_revision=1,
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
        session_factory=v6_pg.sessions,
        claim=next_claim.claim,
    )
    gateway = ToolGateway(v6_pg.sessions)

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
        with v6_pg.sessions() as attempt_db:
            attempt_db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=run_id,
                    plan_revision=1,
                    step_id=PRODUCER_STEP,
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
            with v6_pg.sessions() as attempt_db:
                attempt_db.add(
                    TaskStepAttempt(
                        task_id=task_id,
                        run_id=run_id,
                        plan_revision=1,
                        step_id=PRODUCER_STEP,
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
                with v6_pg.sessions.begin() as mutation:
                    operation = mutation.get(ToolOperation, target_operation_id)
                    result = json.loads(operation.result_json)
                    result["sha256"] = "f" * 64
                    operation.result_json = json.dumps(result)
                    operation.result_digest = hashlib.sha256(
                        operation.result_json.encode("utf-8")
                    ).hexdigest()
                with v6_pg.sessions() as observed:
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
    original_project = execution_nodes._project_gateway_refusal

    def observe_projected_refusal(refused, **kwargs):
        projected = original_project(refused, **kwargs)
        refusal_observations.append(
            (projected.code, projected.safe_message, isinstance(refused, HTTPException))
        )
        return projected

    monkeypatch.setattr(
        execution_nodes, "_project_gateway_refusal", observe_projected_refusal
    )

    with v6_pg.sessions() as before:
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

    worker = Worker(worker_id=next_claim.claim.worker_id, session_factory=v6_pg.sessions)
    try:
        assert worker.process_job(next_claim.claim), model_calls
    finally:
        worker.close()

    with v6_pg.sessions() as fresh:
        completed = fresh.get(Run, run_id)
        failure = (
            fresh.query(Event).filter_by(run_id=run_id, type="run.failed").one_or_none()
        )
        failure_payload = json.loads(failure.payload) if failure is not None else None
        bindings = (
            fresh.query(TaskInputBinding)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP)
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
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP, status="succeeded")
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

    with v6_pg.sessions() as after_rollback:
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
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP)
            .count()
            == 0
        )
        assert (
            after_rollback.query(TaskStepAttempt)
            .filter_by(task_id=task_id, step_id=CONSUMER_STEP, status="succeeded")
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
