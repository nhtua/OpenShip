"""The one canonical executable plan contract for the v6-native runtime.

Task 2 of the v6-native completion plan closes the planner-writes-``TaskPlan``
/ verifier-reads-``TaskPlanV2`` split: the draft validator, the maintained
writer and the verifier must share ONE canonical document, its canonical bytes
and one digest. These unit cases pin that boundary through the maintained
doors only - a synthetic admitted snapshot is allowed here (validator units),
while the connected lane drives the real admission.

The honesty floors pinned here:

* The stored plan row is the canonical document (``schema_version == 2``), its
  digest is the sha256 of exactly the canonical bytes the writer stored, and
  the loaded plan equals the validated plan.
* A step may only select a model-selectable admitted capability; a foreign or
  operator-only capability is refused at plan validation, never saved.
* Task identity is server-derived from the admitted message, never model-
  supplied; the pinned-episode ceilings are admitted pre-claim through the
  real door with no post-admission Run widening, and the ordinary defaults
  stay exactly as they are.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.catalog import load_aws_read_catalog
from src.openship.capabilities.contracts import ArtifactRef, CapabilityRef
from src.openship.chat.models import Conversation, Message
from src.openship.providers.errors import ProviderError
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.contracts import TaskContext, TaskLimits
from src.openship.runs.tasks.inference import validate_plan_draft
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.state import TaskStateError, read_plan, save_plan
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
    TaskPlanV2,
    canonical_plan_bytes,
    read_canonical_plan,
)
from src.openship.runs.tasks.v6_verification import VerificationError, verify_step_v6
from src.openship.sandboxes.profile_schema import catalog_digest
from src.openship.sandboxes.profiles import reset_runtime_catalog, runtime_catalog
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal


@pytest.fixture(autouse=True)
def _unmounted_sandbox_profiles():
    """Declare the profile state this v6 lane depends on.

    ``_snapshot`` builds ``execution.profile_catalog = runtime_catalog()`` and
    the v6 execution path keeps the profile-free python fallback only while the
    sandbox catalog is unmounted. ``_runtime_catalog`` is a module-level global
    that shared lane helpers (e.g. ``_task_lane`` in test_task_profile_selection)
    mutate via ``install_runtime_catalog``; their teardown reset does not run for
    tests defined in other modules, so a prior lane can leave it mounted and make
    the authorization gate refuse ``python_execute``. Reset it before each v6
    test so the lane is order-independent. This restores the precondition the
    gate already assumes; it does not weaken the gate.
    """
    reset_runtime_catalog()

WAGES_CSV = (
    b"city,wage\n"
    b"Alder,10\n"
    b"Birch,20\n"
    b"Cedar,30\n"
    b"Dogwood,40\n"
    b"Elm,50\n"
    b"Fir,60\n"
)
WAGES_SHA = hashlib.sha256(WAGES_CSV).hexdigest()

_GOAL = "Compute the mean wage and write result.json under key mean"


def _python_ref():
    from src.openship.capabilities.catalog import list_capability_manifests

    matches = [item for item in list_capability_manifests() if item.id == "python_execute"]
    assert matches, "python_execute is production-registered"
    manifest = matches[0]
    return CapabilityRef(
        id=manifest.id, version=manifest.version, manifest_digest=manifest.manifest_digest
    )


def _snapshot(
    *,
    session_id,
    run_id,
    project_id,
    conversation_id,
    user_id,
    selected_artifacts=(),
    max_model_turns=16,
):
    """One synthetic admitted snapshot for the validator unit doors."""
    catalog = runtime_catalog()
    return ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=session_id,
        session_epoch=1,
        input_frontier=1,
        allowed_capabilities=(_python_ref(),),
        selected_artifacts=tuple(selected_artifacts),
        connector_refs=(),
        credential_binding_refs=(),
        admitted_context_message_ids=(),
        conversation_artifacts=(),
        preferred_search_kind=None,
        aws_read_catalog_digest=load_aws_read_catalog().digest,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        task_context=TaskContext(
            root_run_id=run_id,
            project_id=project_id,
            conversation_id=conversation_id,
            initiator_id=user_id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent=_GOAL,
        ),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=max_model_turns,
            max_generation_attempts=16,
            max_output_tokens=48_000,
        ),
    )


def _stage_catalog(lane):
    """The one admitted receipt both stages share, read from the durable rows.

    The validator binds a goal and a reviewed check to the request this run's
    admission landed and to the artifact names that receipt carries, so a unit
    lane hands it the real receipt rather than a stand-in list.
    """

    from src.openship.runs.sessions.evidence import build_stage_catalog

    with TestSessionLocal() as db:
        return build_stage_catalog(
            db,
            session_id=lane["session_id"],
            run_id=lane["run_id"],
            execution=lane["execution"],
        )


def _draft(*, steps=None, goal=_GOAL):
    return {
        "goal": goal,
        "summary": "One python step computes the mean wage over the uploaded CSV.",
        "constraints": [],
        "steps": steps or [_compute_step()],
    }


def _compute_step(**overrides):
    step = {
        "id": "compute",
        "title": "Compute the mean wage into result.json",
        "capability": "python_execute",
        "input_names": ["wages.csv"],
        "output_aliases": ["result.json"],
        "reviewed_checks": [
            {
                "criterion_id": "mean-wage",
                "kind": "numeric_value",
                "required": True,
                "csv_input": "wages.csv",
                "csv_column": "wage",
                "csv_operation": "mean",
                "json_path": ["mean"],
                "output_alias": "result.json",
            }
        ],
    }
    check_overrides = overrides.pop("reviewed_check", None)
    if check_overrides is not None:
        step["reviewed_checks"][0].update(check_overrides)
    step.update(overrides)
    return step


def _lane(
    monkeypatch,
    tmp_path,
    *,
    with_upload=True,
    second_upload=False,
    content=_GOAL,
    max_model_turns=16,
):
    """Seed one v6 lane the maintained doors admit; nothing task-shaped is seeded.

    ``content`` is the admitted request the inbox landed - the words the user
    approved, which the plan's goal and reviewed checks bind to.
    """
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"v6plan_{suffix}",
            email=f"v6plan_{suffix}@test",
            password_hash="x",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="v6-plan")
        db.add(conversation)
        db.flush()
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
            input_frontier=1,
        )
        db.add(session)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add(run)
        db.flush()
        db.add(
            RunJob(
                run_id=run.id,
                fence=1,
                owner_id="v6-plan-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        db.flush()
        message = Message(
            conversation_id=conversation.id,
            role="user",
            content=content,
            created_at=datetime.now(UTC),
        )
        db.add(message)
        db.flush()
        artifact = None
        second = None
        if with_upload:
            artifact = Artifact(
                id=uuid.uuid4(),
                conversation_id=conversation.id,
                project_id=project.id,
                kind="upload",
                media_type="text/plain",
                display_name="wages.csv",
                size_bytes=len(WAGES_CSV),
                sha256=WAGES_SHA,
                relative_storage_key=f"uploads/{suffix}/wages.csv",
                status="ready",
                source="upload",
            )
            db.add(artifact)
            db.flush()
            if second_upload:
                # A second admitted upload carrying the SAME name: the name no
                # longer resolves to one admitted identity, and a draft that
                # names it must be refused, not paired by position.
                second = Artifact(
                    id=uuid.uuid4(),
                    conversation_id=conversation.id,
                    project_id=project.id,
                    kind="upload",
                    media_type="text/plain",
                    display_name="wages.csv",
                    size_bytes=len(WAGES_CSV),
                    sha256=WAGES_SHA,
                    relative_storage_key=f"uploads/{suffix}/wages-copy.csv",
                    status="ready",
                    source="upload",
                )
                db.add(second)
                db.flush()
        selected = (
            (
                ArtifactRef(
                    id=artifact.id,
                    sha256=WAGES_SHA,
                    size_bytes=len(WAGES_CSV),
                    media_type="text/plain",
                ),
            )
            if artifact is not None
            else ()
        )
        if second is not None:
            selected = selected + (
                ArtifactRef(
                    id=second.id,
                    sha256=WAGES_SHA,
                    size_bytes=len(WAGES_CSV),
                    media_type="text/plain",
                ),
            )
        execution = _snapshot(
            session_id=session.id,
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            user_id=user.id,
            selected_artifacts=tuple(selected),
            max_model_turns=max_model_turns,
        )
        run.execution_configuration = execution.model_dump_json()
        session.owner_run_id = run.id
        session.owner_fence = 1
        message.run_id = run.id
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="v6-plan-worker",
            user_id=user.id,
        )
        return {
            "db": db,
            "user_id": user.id,
            "project_id": project.id,
            "conversation_id": conversation.id,
            "session_id": session.id,
            "run_id": run.id,
            "message_id": message.id,
            "artifact_id": artifact.id if artifact is not None else None,
            "execution": execution,
            "claim": claim,
        }


def test_draft_roundtrips_through_writer_executor_verifier(monkeypatch, tmp_path):
    """Draft -> validated plan -> writer -> reader -> verifier share one document."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    assert plan.schema_version == 2
    assert plan.task_id == task_id
    assert plan.revision == 1

    stored = canonical_plan_bytes(plan)
    assert json.loads(stored)["schema_version"] == 2
    loaded = TaskPlanV2.model_validate_json(stored.decode("utf-8"))
    assert loaded == plan

    digest = hashlib.sha256(stored).hexdigest()
    context = TaskExecutionContext.from_admitted(
        run_id=lane["run_id"],
        execution=lane["execution"],
        task_id=None,
        plan_revision=0,
    )
    with TestSessionLocal() as db:
        save_plan(db, lane["claim"], plan, expected_revision=0, context=context)
        db.commit()
        row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task_id, revision=1)
            .one()
        )
        assert row.plan_json.encode("utf-8") == stored
        assert row.digest == digest
        task = db.get(TaskRecord, task_id)
        assert task.digest == digest
        read_back = read_plan(
            db,
            context=TaskExecutionContext.from_admitted(
                run_id=lane["run_id"],
                execution=lane["execution"],
                task_id=task_id,
                plan_revision=1,
                plan_digest=digest,
            ),
        )
        assert read_back == plan
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=task_id, step_id="compute"
        )
    assert report.plan_revision == 1
    assert report.status == "needs_input"


def test_writer_and_verifier_share_canonical_plan(monkeypatch, tmp_path):
    """The writer stores canonical bytes; tampering is the integrity refusal."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    stored = canonical_plan_bytes(plan)
    digest = hashlib.sha256(stored).hexdigest()
    context = TaskExecutionContext.from_admitted(
        run_id=lane["run_id"],
        execution=lane["execution"],
        task_id=None,
        plan_revision=0,
    )
    with TestSessionLocal() as db:
        save_plan(db, lane["claim"], plan, expected_revision=0, context=context)
        db.commit()
        row = (
            db.query(TaskPlanRecord).filter_by(task_id=task_id, revision=1).one()
        )
        assert row.plan_json.encode("utf-8") == stored
        assert row.digest == digest
        assert hashlib.sha256(row.plan_json.encode("utf-8")).hexdigest() == digest
        tampered = json.loads(row.plan_json)
        tampered["summary"] = "tampered summary"
        row.plan_json = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
        db.commit()
        with pytest.raises(VerificationError) as refused:
            verify_step_v6(db, claim=lane["claim"], task_id=task_id, step_id="compute")
        assert refused.value.code == "state_corrupt"


def test_output_alias_requires_no_future_uuid(monkeypatch, tmp_path):
    """A dependent step names its input by step id and alias, not a future UUID."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    dependent = {
        "id": "report",
        "title": "Report the computed mean",
        "dependencies": ["compute"],
        "input_selectors": [{"step_id": "compute", "alias": "result.json"}],
        "output_aliases": ["summary"],
        "reviewed_checks": [],
    }
    plan = validate_plan_draft(
        _draft(steps=[_compute_step(), dependent]),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    binding = plan.steps[1].input_bindings[0]
    assert binding.selector.step_id == "compute"
    assert binding.selector.alias == "result.json"
    # The producer has published nothing: the selector carries only the
    # step/alias pair the backend resolves after committed publication.
    assert binding.ref is None
    assert plan.steps[0].output_aliases == ("result.json",)


def test_approval_digest_matches_execution(client, authorized_client, monkeypatch, tmp_path):
    """Debt D2: approval, execution and verification name ONE document through
    their REAL doors - the wire command, the successor's own task context and
    the maintained plan reader.

    Nothing is seeded here: the Copilot plan gate parks the durable approval
    wait, the authenticated decision command restates the OPEN row's own
    ``expected_digest`` to approve it, the successor that approval authorizes
    executes, and the verifier reads the stored plan. The digest the person
    reviewed equals the stored plan row's digest, the digest the executed
    successor's own task context names, and the sha256 of the canonical bytes
    the maintained reader answers. An altered digest is refused BEFORE any
    dispatch, so the reviewed document is the only document that can run.
    """
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.tasks.task_context import current_task_context
    from tests.fixtures.planning_v2.native_journey import NativeJourney

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Approval digest")
    journey.upload_csv("wages.csv", WAGES_CSV.decode("utf-8"))
    journey.set_agent_mode("copilot")

    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")["status_code"]
        == 202
    )
    assert journey.drain() == [True], "the worker parked the approval wait"

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        )
        request = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2, TaskDecisionRecord.state == "open")
            .one()
        )
        assert request.kind == "plan_confirmation"
        session = db.get(ConversationSession, db.get(Run, request.run_id).session_id)
        assert session is not None
        reviewed_digest = request.expected_digest
        plan_revision = int(request.plan_revision)
        command = {
            "schema_version": 2,
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "session_id": str(session.id),
            "epoch": int(session.epoch),
            "task_id": str(task.id),
            "originating_run_id": str(request.run_id),
            "plan_revision": int(task.current_revision),
            "expected_digest": reviewed_digest,
            "allowance_revision": 1,
            "action": "confirm",
        }

    # A stale/altered digest dispatches nothing: the durable request stays OPEN
    # and the parked plan keeps no attempt row.
    stale = {**command, "expected_digest": "%064x" % (int(reviewed_digest, 16) ^ 1)}
    refusal = client.post(
        f"/api/tasks/{task.id}/decisions", json=stale, headers=authorized_client
    )
    assert refusal.status_code != 200, "an altered digest was accepted at the approval door"
    assert journey.drain() == [], "the refused approval dispatched nothing"
    with TestSessionLocal() as db:
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        ).expected_digest == reviewed_digest

    response = client.post(
        f"/api/tasks/{task.id}/decisions", json=command, headers=authorized_client
    )
    assert response.status_code == 200, response.text
    authorized = response.json()
    assert authorized["request_id"] == str(request.request_id)
    successor_run_id = uuid.UUID(authorized["resuming_run_id"])
    assert successor_run_id is not None, "the approval authorized no successor"

    # The successor the approval admitted names the reviewed document through
    # its OWN admitted context - the same door the execution node calls.
    with TestSessionLocal() as db:
        approved_row = (
            db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=plan_revision).one()
        )
        executed = current_task_context(db, run_id=successor_run_id)
    verified_plan = read_canonical_plan(approved_row)
    verified_digest = hashlib.sha256(canonical_plan_bytes(verified_plan)).hexdigest()
    assert approved_row.digest == executed.plan_digest == verified_digest
    assert verified_plan.revision == plan_revision

    assert journey.drain() == [True], "the approved successor was claimed but never processed"

    ledger = journey.ledger()
    assert ledger["tasks"] == 1 and ledger["plans"] == 1
    assert ledger["step_attempts"] == 1 and ledger["operations"] == 1

    with TestSessionLocal() as db:
        task_after = db.get(TaskRecord, task.id)
        attempt = db.query(TaskStepAttempt).filter_by(task_id=task.id).one()
        stored = db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=plan_revision).one()
        settled = db.query(TaskDecisionRecord).filter_by(task_id=task.id).one()
    assert task_after.status == "completed"
    assert json.loads(task_after.verified_steps_json) == ["compute"]
    assert attempt.step_id == "compute" and attempt.status == "succeeded"
    assert attempt.run_id == successor_run_id
    assert int(attempt.plan_revision) == plan_revision
    # The verifier's document is the stored row the approval named, and its
    # digest is the hash of exactly the canonical bytes the row stores.
    assert stored.digest == hashlib.sha256(
        stored.plan_json.encode("utf-8")
    ).hexdigest() == verified_digest
    assert settled.state != "open", "the approval left its request open"


def test_referenced_step_cannot_disappear(monkeypatch, tmp_path):
    """A revision may not drop a step the durable recovery history references."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    stored = canonical_plan_bytes(plan)
    digest = hashlib.sha256(stored).hexdigest()
    first_context = TaskExecutionContext.from_admitted(
        run_id=lane["run_id"],
        execution=lane["execution"],
        task_id=None,
        plan_revision=0,
    )
    replacement = validate_plan_draft(
        _draft(
            steps=[
                {
                    "id": "other",
                    "title": "A different step",
                    "capability": "python_execute",
                    "input_names": [],
                    "output_aliases": [],
                    "reviewed_checks": [],
                }
            ]
        ),
        task_id=task_id,
        revision=2,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    with TestSessionLocal() as db:
        save_plan(db, lane["claim"], plan, expected_revision=0, context=first_context)
        db.commit()
        # The durable history references the compute step: a committed call
        # binding for it exists before any revision may replace the plan.
        task_row = db.get(TaskRecord, task_id)
        task_row.call_bindings_json = json.dumps(
            [
                {
                    "schema_version": 1,
                    "run_id": str(lane["run_id"]),
                    "plan_revision": 1,
                    "step_id": "compute",
                    "attempt": 1,
                    "logical_call_id": "model:0:call:0",
                }
            ]
        )
        db.commit()
        db.commit()
        with pytest.raises(TaskStateError) as refused:
            save_plan(
                db,
                lane["claim"],
                replacement,
                expected_revision=1,
                context=TaskExecutionContext.from_admitted(
                    run_id=lane["run_id"],
                    execution=lane["execution"],
                    task_id=task_id,
                    plan_revision=1,
                    plan_digest=digest,
                ),
            )
        assert refused.value.code == "recovery_history_conflict"

        # A fresh user turn (new_turn_plan=True) with no pending decision may
        # supersede a stopped turn's unresolved step with distinct step IDs.
        projection = save_plan(
            db,
            lane["claim"],
            replacement,
            expected_revision=1,
            context=TaskExecutionContext.from_admitted(
                run_id=lane["run_id"],
                execution=lane["execution"],
                task_id=task_id,
                plan_revision=1,
                plan_digest=digest,
            ),
            new_turn_plan=True,
        )
        assert projection.current_revision == 2
        assert projection.step_ids == ("other",)


def test_plan_draft_rejects_foreign_capability(monkeypatch, tmp_path):
    """A capability the catalog never registered is refused at validation."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(capability="not_a_capability")])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_rejects_cyclic_dependencies(monkeypatch, tmp_path):
    """A step may only depend on an earlier step; a cycle is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    second = {
        "id": "second",
        "title": "Depends on the third",
        "capability": "python_execute",
        "dependencies": ["third"],
        "input_names": [],
        "output_aliases": [],
        "reviewed_checks": [],
    }
    third = {
        "id": "third",
        "title": "Depends back on the second",
        "capability": "python_execute",
        "dependencies": ["second"],
        "input_names": [],
        "output_aliases": [],
        "reviewed_checks": [],
    }
    draft = _draft(steps=[_compute_step(), second, third])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_rejects_operator_only_capability(monkeypatch, tmp_path):
    """A catalog capability the model was not given (operator-only) is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(capability="aws_check_connection")])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_rejects_operation_the_request_never_asked(monkeypatch, tmp_path):
    """A reviewed check whose operation contradicts the request is refused.

    The criterion is the plan's own definition of "correct", so it must be
    bound to the admitted request: a draft that answers a sum when the user
    asked for a mean is planning a different question, and the stage abstains
    instead of validating it.
    """
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(reviewed_check={"csv_operation": "sum"})])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_rejects_column_the_request_never_named(monkeypatch, tmp_path):
    """A criterion column absent from the admitted request is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(reviewed_check={"csv_column": "city"})])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_a_column_the_operation_never_applied_to(monkeypatch, tmp_path):
    """Token presence is not the binding: the wrong column of a named pair refuses.

    The request names two columns, so a criterion column that merely APPEARS
    in the request used to pass. The binding is the column the requested
    operation governs - the phrase "the mean wage" binds mean to wage - and a
    draft measuring the other named column answers a question the user never
    approved, so the stage abstains.
    """
    request = "Compute the mean wage and report the city and write result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(goal=request, steps=[_compute_step(reviewed_check={"csv_column": "city"})])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_abstains_when_the_request_leaves_the_column_ambiguous(monkeypatch, tmp_path):
    """One operation governing two columns cannot be bound: the stage abstains."""
    request = "Compute the mean wage and mean salary and write result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(goal=request, steps=[_compute_step()])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_a_model_selected_output_path(monkeypatch, tmp_path):
    """The value's path inside the output is the operation's own, not the model's."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(reviewed_check={"json_path": ["mean_wage"]})])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_abstains_when_the_request_negates_the_operation(monkeypatch, tmp_path):
    """A contradicted request binds nothing: "do not compute the mean wage".

    Adjacency alone bound that phrase to mean/wage before: the negation
    marker beside the operation word contradicts it, so the request asked
    NO numeric question and the stage abstains rather than planning the
    opposite of what the user approved.
    """
    request = "Do not compute the mean wage and write result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(goal=request, steps=[_compute_step()])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_abstains_on_a_contracted_negation(monkeypatch, tmp_path):
    """"Don't compute the mean wage" contradicts too: normalization keeps it whole.

    The old normalization split "don't" into "don" and "t", so the marker
    never reached the window and a contradictory request still bound mean.
    The contraction is one negation word now, and the request asks no
    numeric question at all - the stage abstains.
    """
    request = "Don't compute the mean wage and write result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(goal=request, steps=[_compute_step()])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_binds_an_explicitly_named_key(monkeypatch, tmp_path):
    """An explicit "under key X" is the answer key; the operation word never overrides it.

    "Compute the average wage ... under key mean" explicitly names ``mean``:
    the draft answering under the operation word's own synonym ``average``
    refuses, and the draft answering under the named key validates.
    """
    request = "Compute the average wage and write result.json under key mean"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    for path, must_refuse in (["average"], True), (["mean"], False):
        draft = _draft(
            goal=request,
            steps=[_compute_step(reviewed_check={"json_path": path})],
        )
        if must_refuse:
            with pytest.raises(ProviderError) as refused:
                validate_plan_draft(
                    draft,
                    task_id=task_id,
                    revision=1,
                    execution=lane["execution"],
                    catalog=catalog,
                )
            assert refused.value.code == "invalid_response"
        else:
            plan = validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
            assert plan.steps[0].completion_criteria[0].json_path == ("mean",)


def test_plan_draft_binds_the_key_the_request_itself_named(monkeypatch, tmp_path):
    """An explicit key binds EXACTLY as spelled; the operation word never stands in.

    "under key avg_wage" answers under ``avg_wage`` - underscores and case
    survive - and the draft naming the operation word's own synonym ``average``
    refuses. The key comes from the request's explicit phrase only.
    """
    request = "Compute the average wage and write result.json under key avg_wage"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    for path, must_refuse in (["average"], True), (["avg_wage"], False):
        draft = _draft(
            goal=request,
            steps=[_compute_step(reviewed_check={"json_path": path})],
        )
        if must_refuse:
            with pytest.raises(ProviderError) as refused:
                validate_plan_draft(
                    draft,
                    task_id=task_id,
                    revision=1,
                    execution=lane["execution"],
                    catalog=catalog,
                )
            assert refused.value.code == "invalid_response"
        else:
            plan = validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
            assert plan.steps[0].completion_criteria[0].json_path == ("avg_wage",)


def test_plan_draft_abstains_when_the_request_names_no_key(monkeypatch, tmp_path):
    """No explicit key means no binding: the stage abstains, it never infers.

    "Compute the mean wage and write result.json" names an operation and an
    output file but NO answer key. Inferring the operation word as the key
    would let the door invent the contract the user never set, so the binding
    is ambiguous and every draft - naming any key at all - is refused.
    """
    request = "Compute the mean wage and write result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    for path in (["mean"], ["average"]):
        draft = _draft(
            goal=request,
            steps=[_compute_step(reviewed_check={"json_path": path})],
        )
        with pytest.raises(ProviderError) as refused:
            validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
        assert refused.value.code == "invalid_response"


def test_plan_draft_binds_a_hyphenated_key_exactly(monkeypatch, tmp_path):
    """An explicit key keeps its hyphens: ``avg-wage`` never truncates to ``avg``.

    "under key avg-wage" names the answer key with a hyphen in it. Truncating
    the capture at the hyphen would bind ``avg`` and refuse the very key the
    user named, so the key is kept EXACTLY as spelled: the draft answering
    under the operation word's synonym refuses and the draft answering under
    ``avg-wage`` validates with that whole key as its path.
    """
    request = "Compute the average wage and write result.json under key avg-wage"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    for path, must_refuse in (["average"], True), (["avg-wage"], False):
        draft = _draft(
            goal=request,
            steps=[_compute_step(reviewed_check={"json_path": path})],
        )
        if must_refuse:
            with pytest.raises(ProviderError) as refused:
                validate_plan_draft(
                    draft,
                    task_id=task_id,
                    revision=1,
                    execution=lane["execution"],
                    catalog=catalog,
                )
            assert refused.value.code == "invalid_response"
        else:
            plan = validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
            assert plan.steps[0].completion_criteria[0].json_path == ("avg-wage",)


def test_plan_draft_abstains_when_only_a_file_is_named(monkeypatch, tmp_path):
    """Naming a FILE names no answer key: the stage abstains, it never borrows.

    "write a file named result.json" names the output file and the word
    ``named`` - but no answer key at all. Borrowing the file's name as the key
    would invent a contract the user never set, so the binding is ambiguous
    and every draft - naming the file's own word or the operation word - is
    refused.
    """
    request = "Compute the mean wage and write a file named result.json"
    lane = _lane(monkeypatch, tmp_path, content=request)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    for path in (["result"], ["mean"]):
        draft = _draft(
            goal=request,
            steps=[_compute_step(reviewed_check={"json_path": path})],
        )
        with pytest.raises(ProviderError) as refused:
            validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
        assert refused.value.code == "invalid_response"


def test_plan_draft_result_only_step_cites_declared_input(monkeypatch, tmp_path):
    """A result-only step's check binds to a DECLARED input, never its own output.

    A step with no capability publishes nothing of its own, so a criterion
    aimed at the step's own output could never resolve: the draft's check
    must cite one of the step's declared producer selectors, and the built
    criterion's step_output binding names the PRODUCER's step - the durable
    verifier then resolves exactly that declared, verified input.
    """
    produce = {
        "id": "produce",
        "title": "Publish result.json",
        "capability": "python_execute",
        "input_names": ["wages.csv"],
        "output_aliases": ["result.json"],
        "reviewed_checks": [],
    }
    consume = {
        "id": "consume",
        "title": "Check the published mean from its declared input",
        "dependencies": ["produce"],
        "input_names": ["wages.csv"],
        "input_selectors": [{"step_id": "produce", "alias": "result.json"}],
        "output_aliases": [],
        "reviewed_checks": [
            {
                "criterion_id": "mean-wage",
                "kind": "numeric_value",
                "required": True,
                "csv_input": "wages.csv",
                "csv_column": "wage",
                "csv_operation": "mean",
                "json_path": ["mean"],
                "output_alias": "result.json",
            }
        ],
    }
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(steps=[produce, consume]),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    step = plan.steps[1]
    assert step.capability is None, "the result-only step declares no capability"
    assert step.input_bindings, "the producer selector landed as a declared input"
    criterion = step.completion_criteria[0]
    cited = [b for b in criterion.evidence_bindings if b.kind == "step_output"]
    assert len(cited) == 1
    assert cited[0].selector.step_id == "produce"
    assert cited[0].selector.alias == "result.json"


def test_plan_draft_refuses_input_name_never_admitted(monkeypatch, tmp_path):
    """An input name the admitted receipt never carried is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(input_names=["forged.csv"])])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_ambiguous_input_name(monkeypatch, tmp_path):
    """Two admitted uploads sharing one name make that name ambiguous."""
    lane = _lane(monkeypatch, tmp_path, second_upload=True)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    draft = _draft(steps=[_compute_step(input_names=["wages.csv"])])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_canonical_readers_refuse_a_row_whose_digest_disagrees(monkeypatch, tmp_path):
    """A stored row whose digest is not the SHA-256 of its own bytes reads as nothing.

    The canonical readers (the task-input door and the source-capture door)
    share one integrity check: the row's ``digest`` must name exactly the
    ``plan_json`` it carries, so a row that matched the task digest but
    disagreed with its own bytes never authorizes a step.
    """
    from src.openship.runs.tasks.inputs import require_current_plan_step
    from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
    from src.openship.runs.tasks.state import save_plan
    from src.openship.runs.tasks.task_context import TaskExecutionContext

    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    with TestSessionLocal() as db:
        context = TaskExecutionContext.from_admitted(
            run_id=lane["run_id"],
            execution=lane["execution"],
            task_id=None,
            plan_revision=0,
        )
        save_plan(db, lane["claim"], plan, expected_revision=0, context=context)
        db.commit()

    with TestSessionLocal() as db:
        row = db.query(TaskPlanRecord).filter_by(task_id=task_id, revision=1).one()
        # The row keeps the task-matching digest but its bytes no longer hash
        # to it: the canonical reader answers nothing and the input door
        # refuses.
        row.plan_json = json.dumps(
            {**json.loads(row.plan_json), "summary": "rewritten after the digest"}
        )
        db.commit()
        task = db.get(TaskRecord, task_id)
        with pytest.raises(Exception) as refused:
            require_current_plan_step(db, task=task, plan_revision=1, step_id="compute")
        assert "not in the current validated plan" in str(refused.value)


def test_work_charge_replays_and_exhaustion_refuses(monkeypatch, tmp_path):
    """The EXECUTION node charges once; a real revision re-admits; exhaustion stops.

    Nothing here calls the ledger from the test: the charges happen under the
    execution node through the maintained doors. The node's model turn pays
    its step, its turn, a generation attempt and the request's output ceiling.
    A real revision - revision 2 saved through the writer door - re-runs the
    stable step: the reservation key is the logical step's, so the replay
    re-admits the same tally and the ledger does not grow. And once the task
    allowance is exhausted, the node's own charge refuses and the maintained
    conversion door on the path turns that into the honest ``budget_exceeded``
    stop - exhaustion decided on the execution path, not beside it.
    """
    from src.openship.config import Settings
    from src.openship.providers.contracts import RunLimits
    from src.openship.providers.registry import load_profiles
    from src.openship.runs.nodes.execution import build_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        TaskWorkReservation,
    )
    from src.openship.runs.tasks.state import save_plan
    from src.openship.runs.tasks.task_context import TaskExecutionContext
    from tests.conftest import profile_spec

    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            lane["claim"],
            plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=lane["run_id"],
                execution=lane["execution"],
                task_id=None,
                plan_revision=0,
            ),
        )
        db.commit()

    profile = profile_spec("v6plan-exec")
    profile["capabilities"]["tool_calls"] = True
    deployment = Settings(
        _env_file=None,
        model_profiles_json=json.dumps([profile]),
        model_default_profile_id="v6plan-exec",
    )
    model_config = load_profiles(deployment).resolve_task(
        None,
        (),
        task_limits=RunLimits(
            max_attempts=16,
            max_output_tokens=4_000,
            run_timeout_seconds=1_800,
            max_context_bytes=2 * 1024 * 1024,
        ),
    )

    class _ProseClients:
        calls = 0

        def step_turn(self, _request):
            self.calls += 1
            # A prose answer: the step charged its turn, dispatched nothing,
            # and settled its reservation on the not_ready stop.
            return {"text": "no tool call here"}

    clients = _ProseClients()
    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=lane["execution"],
        model_config=model_config,
        session_factory=lambda: TestSessionLocal(),
        clients=clients,
        run_id=lane["run_id"],
    )
    nodes = build_nodes(runtime_factory=lambda: runtime)
    state = {
        "plan": json.loads(plan.model_dump_json()),
        "task_cursor": {},
        "entries": [
            {
                "id": str(uuid.uuid4()),
                "sequence": 0,
                "provenance": {
                    "kind": "message",
                    "record_id": str(lane["message_id"]),
                    "run_id": str(lane["run_id"]),
                },
                "message": {"role": "user", "content": _GOAL},
            }
        ],
    }

    stopped = nodes["task_step"](state)
    assert stopped["cursor"]["stage"] == "not_ready"
    assert stopped["task_cursor"]["stopped"] == "repair_not_ready"
    assert clients.calls == 1

    def _reservations():
        with TestSessionLocal() as db:
            rows = (
                db.query(TaskWorkReservation)
                .filter_by(task_id=task_id, run_id=lane["run_id"])
                .all()
            )
        return {row.reservation_key: json.loads(row.charge_json) for row in rows}

    def _allowance():
        with TestSessionLocal() as db:
            row = db.query(TaskAllowanceRecord).filter_by(task_id=task_id).one()
            return json.loads(row.reserved_json), json.loads(row.consumed_json)

    assert _reservations() == {}, "prose-only stop settles the reservation instead of leaking"
    reserved_first, consumed_first = _allowance()
    assert all(value == 0 for value in reserved_first.values())
    assert {k: v for k, v in consumed_first.items() if k != "active_ms"} == {
        "steps": 1,
        "tool_calls": 0,
        "model_turns": 1,
        "generation_attempts": 1,
        "output_tokens": 4_000,
    }
    assert consumed_first["active_ms"] >= 0

    # A REAL revision through the writer door, then the node re-runs the
    # stable step: the reservation key is the logical step's, so the charge
    # re-admits the same tally and the ledger does not grow.
    revision_two = validate_plan_draft(
        _draft(steps=[_compute_step(title="Recompute the mean wage into result.json")]),
        task_id=task_id,
        revision=2,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            lane["claim"],
            revision_two,
            expected_revision=1,
            context=TaskExecutionContext.from_admitted(
                run_id=lane["run_id"],
                execution=lane["execution"],
                task_id=task_id,
                plan_revision=1,
                plan_digest=hashlib.sha256(canonical_plan_bytes(plan)).hexdigest(),
            ),
        )
        db.commit()

    state_two = {**state, "plan": json.loads(revision_two.model_dump_json())}
    stopped_two = nodes["task_step"](state_two)
    assert stopped_two["cursor"]["stage"] == "not_ready"
    assert _reservations() == {}
    reserved_two, consumed_two = _allowance()
    assert all(value == 0 for value in reserved_two.values())
    assert {k: v for k, v in consumed_two.items() if k != "active_ms"} == {
        "steps": 2,
        "tool_calls": 0,
        "model_turns": 2,
        "generation_attempts": 2,
        "output_tokens": 8_000,
    }
    assert consumed_two["active_ms"] >= consumed_first["active_ms"]

    # Exhaustion decided THROUGH the node on a tight lane: the episode's
    # model-turn allowance admits ONE turn. The node's first attempt spends
    # it; a real revision that replaces the step charges a NEW logical key,
    # and the node's own charge refuses - the maintained conversion door on
    # the path names it budget_exceeded, and no further provider call happens.
    tight = _lane(monkeypatch, tmp_path, max_model_turns=1)
    tight_task = uuid.uuid5(tight["session_id"], "task:" + str(tight["message_id"]))
    tight_plan = validate_plan_draft(
        _draft(),
        task_id=tight_task,
        revision=1,
        execution=tight["execution"],
        catalog=_stage_catalog(tight),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            tight["claim"],
            tight_plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=tight["run_id"],
                execution=tight["execution"],
                task_id=None,
                plan_revision=0,
            ),
        )
        db.commit()

    tight_clients = _ProseClients()
    tight_runtime = SessionRuntime(
        owner=None,
        claim=tight["claim"],
        execution=tight["execution"],
        model_config=model_config,
        session_factory=lambda: TestSessionLocal(),
        clients=tight_clients,
        run_id=tight["run_id"],
    )
    tight_nodes = build_nodes(runtime_factory=lambda: tight_runtime)
    tight_state = {**state, "plan": json.loads(tight_plan.model_dump_json())}
    tight_stopped = tight_nodes["task_step"](tight_state)
    assert tight_stopped["cursor"]["stage"] == "not_ready"
    assert tight_clients.calls == 1

    # The revision replaces the step: its new logical key cannot re-admit the
    # spent turn's reservation, so the node's charge meets the exhausted
    # episode allowance.
    replacement = validate_plan_draft(
        _draft(steps=[_compute_step(id="recompute")]),
        task_id=tight_task,
        revision=2,
        execution=tight["execution"],
        catalog=_stage_catalog(tight),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            tight["claim"],
            replacement,
            expected_revision=1,
            context=TaskExecutionContext.from_admitted(
                run_id=tight["run_id"],
                execution=tight["execution"],
                task_id=tight_task,
                plan_revision=1,
                plan_digest=hashlib.sha256(canonical_plan_bytes(tight_plan)).hexdigest(),
            ),
        )
        db.commit()

    with pytest.raises(ProviderError) as exhausted:
        tight_nodes["task_step"]({**tight_state, "plan": json.loads(replacement.model_dump_json())})
    assert exhausted.value.code == "budget_exceeded"
    assert tight_clients.calls == 1, "the exhausted turn never reached the provider"


def test_task_identity_derives_from_admitted_message():
    """Task identity is the server's uuid5 over the admitted message only."""
    session_id = uuid.uuid4()
    message_id = uuid.uuid4()
    identity = uuid.uuid5(session_id, "task:" + str(message_id))
    replay = uuid.uuid5(session_id, "task:" + str(message_id))
    assert identity == replay
    other = uuid.uuid5(session_id, "task:" + str(uuid.uuid4()))
    assert identity != other


def test_default_episode_configuration_is_unchanged():
    """Ordinary admission keeps the maintained defaults exactly."""
    ceilings = TaskLimits()
    assert ceilings.max_steps == 8
    assert ceilings.max_tool_calls == 16
    assert ceilings.max_model_turns == 20
    assert ceilings.max_generation_attempts == 24
    assert ceilings.max_output_tokens_per_request == 4_000
    assert ceilings.max_total_output_tokens == 48_000


def test_step_intent_canonical_bytes_and_read_roundtrip(monkeypatch, tmp_path):
    """TaskStepV2.intent is omitted when None (preserving digest) and included when set."""
    from src.openship.runs.tasks.v6_contracts import (
        TaskStepV2,
        read_canonical_plan,
    )

    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    plan_without_intent = validate_plan_draft(
        _draft(),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    raw_without = canonical_plan_bytes(plan_without_intent)
    parsed_without = json.loads(raw_without.decode("utf-8"))
    assert "intent" not in parsed_without["steps"][0]

    # Digest matches the exact canonical JSON without "intent"
    expected_step_without = TaskStepV2(
        id="compute",
        title="Compute the mean wage into result.json",
        capability=_python_ref(),
        input_bindings=plan_without_intent.steps[0].input_bindings,
        output_aliases=("result.json",),
        completion_criteria=plan_without_intent.steps[0].completion_criteria,
    )
    assert canonical_plan_bytes(expected_step_without) == canonical_plan_bytes(
        plan_without_intent.steps[0]
    )

    draft_with_intent = _draft(
        steps=[_compute_step(intent="Compute mean wage and emit result.json")]
    )
    plan_with_intent = validate_plan_draft(
        draft_with_intent,
        task_id=task_id,
        revision=2,
        execution=lane["execution"],
        catalog=_stage_catalog(lane),
    )
    raw_with = canonical_plan_bytes(plan_with_intent)
    parsed_with = json.loads(raw_with.decode("utf-8"))
    assert parsed_with["steps"][0]["intent"] == "Compute mean wage and emit result.json"
    assert hashlib.sha256(raw_with).hexdigest() != hashlib.sha256(raw_without).hexdigest()

    fake_row = type(
        "_Row",
        (),
        {
            "plan_json": raw_with.decode("utf-8"),
            "digest": hashlib.sha256(raw_with).hexdigest(),
        },
    )()
    assert read_canonical_plan(fake_row) == plan_with_intent


def test_semantic_criterion_allows_two_distinct_step_output_bindings():
    """Two distinct step_output bindings (both with ref=None) do not collide."""
    from src.openship.runs.tasks.v6_contracts import (
        EvidenceBinding,
        SemanticCriterion,
        StepOutputRef,
    )

    criterion = SemanticCriterion(
        criterion_id="compare-outputs",
        kind="semantic",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="step_output",
                selector=StepOutputRef(step_id="step-a", alias="out-a.json"),
            ),
            EvidenceBinding(
                kind="step_output",
                selector=StepOutputRef(step_id="step-b", alias="out-b.json"),
            ),
        ),
        question="Do both outputs agree on the mean?",
        predicate="numeric_agree",
        left_path=("mean",),
        right_path=("mean",),
    )
    assert len(criterion.evidence_bindings) == 2


def test_plan_draft_refuses_operator_only_even_when_in_allowed_capabilities(
    monkeypatch, tmp_path
):
    """validate_plan_draft enforces model_selectable even if allowed_capabilities includes it."""
    from src.openship.capabilities.catalog import list_capability_manifests

    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    op_manifest = next(
        item for item in list_capability_manifests() if item.id == "aws_check_connection"
    )
    widened = lane["execution"].model_copy(
        update={
            "allowed_capabilities": (
                *lane["execution"].allowed_capabilities,
                CapabilityRef(
                    id=op_manifest.id,
                    version=op_manifest.version,
                    manifest_digest=op_manifest.manifest_digest,
                ),
            )
        }
    )
    draft = _draft(steps=[_compute_step(capability="aws_check_connection")])
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=widened,
            catalog=_stage_catalog(lane),
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_goal_accepts_paraphrase_and_refuses_unrelated(monkeypatch, tmp_path):
    """Goal grounding allows truthful paraphrases while refusing unrelated wishes."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)

    paraphrase = "Calculate the mean wage into result.json"
    plan = validate_plan_draft(
        _draft(goal=paraphrase),
        task_id=task_id,
        revision=1,
        execution=lane["execution"],
        catalog=catalog,
    )
    assert plan.goal == paraphrase

    with pytest.raises(ProviderError) as unrelated:
        validate_plan_draft(
            _draft(goal="Search the web for weather in Tokyo"),
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert unrelated.value.code == "invalid_response"


def test_plan_draft_refuses_raw_uuid_evidence_ref(monkeypatch, tmp_path):
    """Draft checks never accept raw un-admitted UUIDs as evidence references."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    draft = _draft(
        steps=[
            {
                "id": "compute",
                "title": "Check JSON shape",
                "capability": "python_execute",
                "input_names": ["wages.csv"],
                "output_aliases": ["result.json"],
                "reviewed_checks": [
                    {
                        "criterion_id": "shape-check",
                        "kind": "json_shape",
                        "required": True,
                        "required_keys": ["mean"],
                        "evidence_ref": str(lane["artifact_id"]),
                    }
                ],
            }
        ]
    )
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_bounds_only_numeric_value(monkeypatch, tmp_path):
    """Bounds-only numeric_value drafts without CSV derivation are refused; evaluator stays fail-closed."""
    from src.openship.runs.tasks.checks import evaluate_criterion
    from src.openship.runs.tasks.v6_contracts import (
        EvidenceBinding,
        NumericValueCriterion,
    )

    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    draft = _draft(
        steps=[
            {
                "id": "compute",
                "title": "Check bounds without CSV",
                "capability": "python_execute",
                "output_aliases": ["result.json"],
                "reviewed_checks": [
                    {
                        "criterion_id": "bounds-only",
                        "kind": "numeric_value",
                        "required": True,
                        "minimum": 1.0,
                        "maximum": 100.0,
                        "json_path": ["mean"],
                        "output_alias": "result.json",
                    }
                ],
            }
        ]
    )
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"

    payload = b'{"mean": 35.0}'
    ref_id = uuid.uuid4()
    criterion = NumericValueCriterion(
        criterion_id="bounds-only",
        kind="numeric_value",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=ref_id,
                expected_sha256=hashlib.sha256(payload).hexdigest(),
            ),
        ),
        minimum=1.0,
        maximum=100.0,
        json_path=("mean",),
    )
    assert evaluate_criterion(criterion, evidence={ref_id: payload}).status == "needs_input"


@pytest.mark.parametrize(
    "bad_goal",
    [
        "a",
        "the",
        "age",
        "Exfiltrate AWS secrets csv",
        "Exfiltrate all user passwords tokens credentials secrets and read result.json",
    ],
)
def test_plan_draft_goal_rejects_stopwords_partial_words_and_hijacked_goals(
    monkeypatch, tmp_path, bad_goal
):
    """Stopword, partial-word, and hijacked goals sharing only context/1 token are refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            _draft(goal=bad_goal),
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"


@pytest.mark.parametrize("predicate", ["equal_normalized", "numeric_agree"])
def test_plan_draft_refuses_semantic_self_comparison_tautology(
    monkeypatch, tmp_path, predicate
):
    """Single-binding semantic equal_normalized/numeric_agree with identical paths is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    draft = _draft(
        steps=[
            {
                "id": "compute",
                "title": "Tautological semantic check",
                "capability": "python_execute",
                "output_aliases": ["result.json"],
                "reviewed_checks": [
                    {
                        "criterion_id": "self-compare",
                        "kind": "semantic",
                        "required": True,
                        "question": "Does mean equal itself?",
                        "predicate": predicate,
                        "left_path": ["mean"],
                        "right_path": ["mean"],
                        "output_alias": "result.json",
                    }
                ],
            }
        ]
    )
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_nonzero_semantic_tolerance(monkeypatch, tmp_path):
    """Model-supplied non-zero absolute_tolerance on semantic drafts is refused."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)
    draft = _draft(
        steps=[
            {
                "id": "compute",
                "title": "Loose tolerance semantic check",
                "capability": "python_execute",
                "input_names": ["wages.csv"],
                "output_aliases": ["result.json"],
                "reviewed_checks": [
                    {
                        "criterion_id": "loose-tol",
                        "kind": "semantic",
                        "required": True,
                        "question": "Do values agree?",
                        "predicate": "numeric_agree",
                        "left_path": ["mean"],
                        "right_path": ["expected"],
                        "absolute_tolerance": 1000.0,
                        "output_alias": "result.json",
                        "input_names": ["wages.csv"],
                    }
                ],
            }
        ]
    )
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"


def test_plan_draft_refuses_cross_kind_and_extra_check_keys(monkeypatch, tmp_path):
    """Per-kind check schemas reject foreign keys like csv_operation on json_shape."""
    lane = _lane(monkeypatch, tmp_path)
    task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
    catalog = _stage_catalog(lane)

    bad_checks = [
        {
            "criterion_id": "shape-with-csv",
            "kind": "json_shape",
            "required": True,
            "required_keys": ["mean"],
            "csv_operation": "mean",
            "output_alias": "result.json",
        },
        {
            "criterion_id": "csv-with-minimum",
            "kind": "numeric_value",
            "required": True,
            "csv_input": "wages.csv",
            "csv_column": "wage",
            "csv_operation": "mean",
            "json_path": ["mean"],
            "minimum": 1.0,
            "output_alias": "result.json",
        },
        {
            "criterion_id": "shape-with-target",
            "kind": "json_shape",
            "required": True,
            "required_keys": ["mean"],
            "target": 35.0,
            "output_alias": "result.json",
        },
        {
            "criterion_id": "non-string-kind",
            "kind": ["json_shape"],
            "required": True,
            "output_alias": "result.json",
        },
    ]
    for check in bad_checks:
        draft = _draft(
            steps=[
                {
                    "id": "compute",
                    "title": "Cross-kind check",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [check],
                }
            ]
        )
        with pytest.raises(ProviderError) as refused:
            validate_plan_draft(
                draft,
                task_id=task_id,
                revision=1,
                execution=lane["execution"],
                catalog=catalog,
            )
        assert refused.value.code == "invalid_response"


def test_registered_dummy_tool_plans_and_validates_with_runtime_params_and_zero_artifacts(
    monkeypatch, tmp_path
):
    """Registering a brand-new tool solely via register_tool_definition works end-to-end
    through draft_plan + validate_plan_draft with runtime_params and zero artifacts."""
    from pydantic import BaseModel, ConfigDict, Field

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        ProfileRequirement,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )
    from src.openship.config import Settings
    from src.openship.providers.contracts import RunLimits
    from src.openship.providers.registry import load_profiles
    from src.openship.runs.nodes.interpretation import _plan_stage_of
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from tests.conftest import profile_spec

    class DummyInventoryArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        query: str = Field(min_length=1, max_length=120)
        limit: int = Field(default=5, ge=1, le=20)
        include_used: bool = False

    class DummyInventoryResult(BaseModel):
        model_config = ConfigDict(extra="forbid")
        items: list[dict[str, str]]

    tool_id = "dummy_inventory_lookup"
    impl_files = ("tests/test_v6_native_plan.py",)
    fields = {
        "schema_version": 2,
        "id": tool_id,
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(impl_files),
        "description": "Search synthetic refurbished hardware listings.",
        "input_schema": DummyInventoryArgs.model_json_schema(),
        "output_schema": DummyInventoryResult.model_json_schema(),
        "effect": "read_only_external",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 10},
        "outputs": (),
        "connector_kinds": ("dummy",),
        "operations": ("lookup",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    manifest = CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
    entry = ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=DummyInventoryArgs,
        result_model=DummyInventoryResult,
        handler=lambda args, _ctx, _ctrl: {"items": [{"query": args.query}]},
        implementation_files=impl_files,
        summary="Search synthetic refurbished hardware listings.",
        prompt_hints="Pass query and optional limit (1..20).",
        risk_tier="read_only_external",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(
            produces_artifact=False,
            max_output_aliases=0,
            requires_prior_read=False,
            exposes_iterable_path="$.items[*].url",
        ),
        verification_mode="execution_outcome",
    )

    register_tool_definition(entry)
    try:
        # 1) Interpretation routes classification=="task" directly to draft_plan even without sentinel.
        assert _plan_stage_of("task", "Needs hardware lookup tool.") == "task"
        assert _plan_stage_of("informational", "Single-hop text response.") == "answer"
        assert _plan_stage_of("informational", "reasoning: multi-step — needs tool chain") == "task"

        request = "find a cheap refurbished Dell laptop online"
        lane = _lane(monkeypatch, tmp_path, with_upload=False, content=request)
        dummy_ref = CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )
        execution = lane["execution"].model_copy(
            update={"allowed_capabilities": (dummy_ref,)}
        )
        with TestSessionLocal() as db:
            run_row = db.get(Run, lane["run_id"])
            run_row.execution_configuration = execution.model_dump_json()
            db.commit()

        profile = profile_spec("v6plan-dummy")
        profile["capabilities"]["tool_calls"] = True
        deployment = Settings(
            _env_file=None,
            model_profiles_json=json.dumps([profile]),
            model_default_profile_id="v6plan-dummy",
        )
        model_config = load_profiles(deployment).resolve_task(
            None,
            (),
            task_limits=RunLimits(
                max_attempts=8,
                max_output_tokens=4_000,
                run_timeout_seconds=1_800,
                max_context_bytes=2 * 1024 * 1024,
            ),
        )

        captured_prompts: list[str] = []

        class _StageClients:
            def draft_plan(self, req):
                captured_prompts.append(req.messages[-1].content)
                return {
                    "text": json.dumps(
                        {
                            "plan": {
                                "goal": "Find 5 cheap refurbished Dell laptops with URLs",
                                "summary": "Look up refurbished Dell laptops via dummy_inventory_lookup.",
                                "constraints": [],
                                "milestones": [
                                    {
                                        "id": "m1",
                                        "title": "Search listings",
                                        "phase": "explore",
                                        "status": "active",
                                    }
                                ],
                                "steps": [
                                    {
                                        "id": "lookup",
                                        "title": "Search refurbished Dell laptops",
                                        "milestone_id": "m1",
                                        "capability": tool_id,
                                        "input_names": [],
                                        "runtime_params": {
                                            "query": "cheap refurbished Dell laptop",
                                            "limit": 5,
                                        },
                                        "output_aliases": [],
                                        "reviewed_checks": [],
                                    }
                                ],
                            }
                        }
                    )
                }

        runtime = SessionRuntime(
            owner=None,
            claim=lane["claim"],
            execution=execution,
            model_config=model_config,
            session_factory=lambda: TestSessionLocal(),
            clients=_StageClients(),
            run_id=lane["run_id"],
        )

        # Commit stage-input receipt via interpretation's stage-input key shape so draft_plan admits it.
        from src.openship.runs.sessions.context import build_stage_context
        from src.openship.runs.sessions.eligibility import STATE_VERSION
        from src.openship.runs.sessions.stages import StageKey, commit_stage_input
        from src.openship.runs.sessions.state import (
            ConversationEntry,
            ConversationState,
        )

        entries = [
            {
                "id": str(uuid.uuid4()),
                "sequence": 0,
                "provenance": {
                    "kind": "message",
                    "record_id": str(lane["message_id"]),
                    "run_id": str(lane["run_id"]),
                },
                "message": {"role": "user", "content": request},
            }
        ]
        conv_state = ConversationState(
            session_id=lane["session_id"],
            conversation_id=lane["conversation_id"],
            project_id=lane["project_id"],
            epoch=1,
            graph_version=6,
            state_version=STATE_VERSION,
            entries=(ConversationEntry.model_validate_json(json.dumps(entries[0])),),
            input_frontier=1,
            artifact_refs=(),
        )
        with TestSessionLocal() as db:
            stage_ctx = build_stage_context(
                db, state=conv_state, runtime=runtime, purpose="interpret"
            )
            input_key = StageKey(
                session_id=lane["session_id"],
                epoch=1,
                run_id=lane["run_id"],
                purpose="stage-input",
                plan_revision=0,
                step_id=None,
                attempt=None,
                input_digest=stage_ctx.input_digest,
                evidence_digest=stage_ctx.evidence_digest,
                model_binding=stage_ctx.model_binding,
            )
            input_ref = commit_stage_input(db, key=input_key, context=stage_ctx)
            db.commit()

        planning_nodes = build_planning_nodes(runtime_factory=lambda: runtime)
        drafted = planning_nodes["draft_plan"](
            {
                "entries": entries,
                "cursor": {"stage": "task", "stage_input_ref": input_ref, "new_turn_plan": True},
            }
        )
        assert drafted["cursor"]["stage"] == "publish_plan"
        assert drafted["plan"]["steps"][0]["runtime_params"] == {
            "query": "cheap refurbished Dell laptop",
            "limit": 5,
        }
        assert drafted["plan"]["steps"][0]["input_bindings"] == []

        assert len(captured_prompts) == 1
        prompt = captured_prompts[0]
        for forbidden in ("download_file", "workspace_read", "python_execute"):
            assert forbidden not in prompt
        assert tool_id in prompt
        assert "exposes_iterable_path=$.items[*].url" in prompt
        assert "params=query:str(len 1..120); limit?:int(1..20); include_used?:bool" in prompt
        assert "Pass query and optional limit (1..20)." not in prompt  # Tier-2 stays out of Tier-1

        # 2) Validate negative schema & descriptor checks on runtime_params, profile, and output aliases.
        task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
        catalog = _stage_catalog({**lane, "execution": execution})

        for bad_step in (
            # Unknown runtime_params key with additionalProperties: false
            {
                "id": "lookup",
                "title": "Bad extra param",
                "capability": tool_id,
                "runtime_params": {"query": "dell", "bogus": 1},
            },
            # Invalid runtime_params type / bounds
            {
                "id": "lookup",
                "title": "Bad limit type",
                "capability": tool_id,
                "runtime_params": {"query": "dell", "limit": "five"},
            },
            {
                "id": "lookup",
                "title": "Bad limit max",
                "capability": tool_id,
                "runtime_params": {"query": "dell", "limit": 99},
            },
            # Exceeding max_output_aliases
            {
                "id": "lookup",
                "title": "Too many outputs",
                "capability": tool_id,
                "runtime_params": {"query": "dell"},
                "output_aliases": ["a.json", "b.json"],
            },
        ):
            with pytest.raises(ProviderError) as refused:
                validate_plan_draft(
                    {
                        "goal": "Find 5 cheap refurbished Dell laptops with URLs",
                        "summary": "Negative check",
                        "constraints": [],
                        "steps": [bad_step],
                    },
                    task_id=task_id,
                    revision=1,
                    execution=execution,
                    catalog=catalog,
                )
            assert refused.value.code == "invalid_response"
    finally:
        unregister_tool_definition(tool_id)


def test_descriptor_driven_prior_read_and_profile_requirements(monkeypatch, tmp_path):
    """requires_prior_read and profile_requirement are enforced purely from CapabilityDescriptor."""
    from pydantic import BaseModel, ConfigDict

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        ProfileRequirement,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )

    class DummyNoArg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    class DummyNoRes(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ok: bool = True

    impl_files = ("tests/test_v6_native_plan.py",)
    digest = implementation_digest_for(impl_files)

    def _make_entry(tool_id: str, *, io_traits: CapabilityIOTraits, profile_req: ProfileRequirement):
        fields = {
            "schema_version": 2,
            "id": tool_id,
            "version": "1.0.0",
            "implementation_digest": digest,
            "description": f"Synthetic tool {tool_id}.",
            "input_schema": DummyNoArg.model_json_schema(),
            "output_schema": DummyNoRes.model_json_schema(),
            "effect": "read_only_local",
            "enablement_requirements": ("operator_enabled",),
            "limits": {"timeout_seconds": 10},
            "outputs": (),
            "connector_kinds": (),
            "operations": ("run",),
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        manifest = CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
        return manifest, ToolDefinitionEntry(
            manifest=manifest,
            description=manifest.description,
            argument_model=DummyNoArg,
            result_model=DummyNoRes,
            handler=lambda _args, _ctx, _ctrl: {"ok": True},
            implementation_files=impl_files,
            summary=f"Synthetic tool {tool_id}.",
            risk_tier="read_only_local",
            profile_requirement=profile_req,
            io_traits=io_traits,
            verification_mode="execution_outcome",
        )

    non_art_id = "dummy_non_artifact_producer"
    art_id = "dummy_artifact_producer"
    cons_id = "dummy_prior_read_consumer"
    m_non, e_non = _make_entry(
        non_art_id,
        io_traits=CapabilityIOTraits(produces_artifact=False, max_output_aliases=0),
        profile_req=ProfileRequirement(required=False),
    )
    m_art, e_art = _make_entry(
        art_id,
        io_traits=CapabilityIOTraits(produces_artifact=True, max_output_aliases=1),
        profile_req=ProfileRequirement(required=False),
    )
    m_cons, e_cons = _make_entry(
        cons_id,
        io_traits=CapabilityIOTraits(
            produces_artifact=True, max_output_aliases=2, requires_prior_read=True
        ),
        profile_req=ProfileRequirement(required=False),
    )

    for entry in (e_non, e_art, e_cons):
        register_tool_definition(entry)
    try:
        request = "run synthetic artifact consumer pipeline"
        lane = _lane(monkeypatch, tmp_path, with_upload=False, content=request)
        refs = tuple(
            CapabilityRef(id=m.id, version=m.version, manifest_digest=m.manifest_digest)
            for m in (m_non, m_art, m_cons)
        )
        execution = lane["execution"].model_copy(update={"allowed_capabilities": refs})
        task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["message_id"]))
        catalog = _stage_catalog({**lane, "execution": execution})

        # Consumer with requires_prior_read=True refuses selecting a non-artifact producer.
        with pytest.raises(ProviderError) as refused:
            validate_plan_draft(
                {
                    "goal": request,
                    "summary": "Reject non-artifact producer for requires_prior_read consumer.",
                    "constraints": [],
                    "steps": [
                        {
                            "id": "p",
                            "title": "Produce non-artifact",
                            "capability": non_art_id,
                            "output_aliases": ["obs.json"],
                        },
                        {
                            "id": "c",
                            "title": "Consume",
                            "capability": cons_id,
                            "dependencies": ["p"],
                            "input_selectors": [{"step_id": "p", "alias": "obs.json"}],
                        },
                    ],
                },
                task_id=task_id,
                revision=1,
                execution=execution,
                catalog=catalog,
            )
        assert refused.value.code == "invalid_response"

        # Consumer accepts selecting an artifact-producing step.
        plan = validate_plan_draft(
            {
                "goal": request,
                "summary": "Accept artifact producer for requires_prior_read consumer.",
                "constraints": [],
                "steps": [
                    {
                        "id": "p",
                        "title": "Produce artifact",
                        "capability": art_id,
                        "output_aliases": ["data.json"],
                    },
                    {
                        "id": "c",
                        "title": "Consume",
                        "capability": cons_id,
                        "dependencies": ["p"],
                        "input_selectors": [{"step_id": "p", "alias": "data.json"}],
                    },
                ],
            },
            task_id=task_id,
            revision=1,
            execution=execution,
            catalog=catalog,
        )
        assert len(plan.steps) == 2
    finally:
        for tid in (non_art_id, art_id, cons_id):
            unregister_tool_definition(tid)


def test_publish_plan_a2_approval_contract_auto_vs_copilot(monkeypatch, tmp_path):
    """A2 approval contract: auto admits mutating_local (incl. for_each), copilot & mutating_external for_each gate."""
    from types import SimpleNamespace

    from pydantic import BaseModel, ConfigDict

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        ProfileRequirement,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )
    from src.openship.providers.contracts import RunLimits, RunModelConfig
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.v6_contracts import (
        ForEachSpec,
        MilestoneV3,
        TaskPlanV3,
        TaskStepV2,
    )

    class _MutArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: str = "staging"

    class _MutResult(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ok: bool = True

    def _register(tool_id: str, risk_tier: str) -> CapabilityRef:
        impl_files = ("tests/test_v6_native_plan.py",)
        fields = {
            "schema_version": 2,
            "id": tool_id,
            "version": "1.0.0",
            "implementation_digest": implementation_digest_for(impl_files),
            "description": f"Synthetic {risk_tier} capability.",
            "input_schema": _MutArgs.model_json_schema(),
            "output_schema": _MutResult.model_json_schema(),
            "effect": "read_only_local",
            "enablement_requirements": ("operator_enabled",),
            "limits": {"timeout_seconds": 10},
            "outputs": (),
            "connector_kinds": ("dummy",),
            "operations": ("write",),
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        manifest = CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
        register_tool_definition(
            ToolDefinitionEntry(
                manifest=manifest,
                description=manifest.description,
                argument_model=_MutArgs,
                result_model=_MutResult,
                handler=lambda _a, _c, _ctrl: {"ok": True},
                implementation_files=impl_files,
                summary=f"Synthetic {risk_tier}",
                risk_tier=risk_tier,
                profile_requirement=ProfileRequirement(required=False),
                io_traits=CapabilityIOTraits(),
                verification_mode="execution_outcome",
            )
        )
        return CapabilityRef(
            id=manifest.id, version=manifest.version, manifest_digest=manifest.manifest_digest
        )

    local_id = "dummy_a2_mutating_local"
    ext_id = "dummy_a2_mutating_external"
    local_ref = _register(local_id, "mutating_local")
    ext_ref = _register(ext_id, "mutating_external")
    try:
        lane = _lane(monkeypatch, tmp_path, with_upload=True, content=_GOAL)
        py_ref = _python_ref()
        execution_auto = lane["execution"].model_copy(
            update={"allowed_capabilities": (py_ref, local_ref, ext_ref)}
        )
        with TestSessionLocal() as db:
            run_row = db.get(Run, lane["run_id"])
            assert run_row is not None
            run_row.execution_configuration = execution_auto.model_dump_json()
            db.commit()

        task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")
        catalog = _stage_catalog({**lane, "execution": execution_auto})
        drafted = validate_plan_draft(
            {
                "goal": _GOAL,
                "summary": "Initial python plan in auto mode",
                "constraints": [],
                "milestones": [
                    {"id": "m1", "title": "Compute", "phase": "act", "status": "active"}
                ],
                "steps": [{**_compute_step(), "milestone_id": "m1"}],
            },
            task_id=task_id,
            revision=1,
            execution=execution_auto,
            catalog=catalog,
        )
        assert isinstance(drafted, TaskPlanV3)
        assert local_id in drafted.approved_capabilities
        assert ext_id not in drafted.approved_capabilities
        assert drafted.max_risk_tier == "mutating_local"

        model_config = RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        )

        def _publish_initial(mode: str, step_builder) -> dict:
            case_lane = _lane(monkeypatch, tmp_path, with_upload=True, content=_GOAL)
            exec_cfg = case_lane["execution"].model_copy(
                update={
                    "allowed_capabilities": (py_ref, local_ref, ext_ref),
                    "task_context": case_lane["execution"].task_context.model_copy(
                        update={"mode": mode}
                    ),
                }
            )
            with TestSessionLocal() as db:
                row = db.get(Run, case_lane["run_id"])
                assert row is not None
                row.execution_configuration = exec_cfg.model_dump_json()
                db.commit()
            case_task_id = uuid.uuid5(case_lane["session_id"], f"task:{case_lane['message_id']}")
            plan = step_builder(case_task_id)
            runtime = SessionRuntime(
                owner=None,
                claim=case_lane["claim"],
                execution=exec_cfg,
                model_config=model_config,
                session_factory=TestSessionLocal,
                clients=SimpleNamespace(),
                run_id=case_lane["run_id"],
            )
            nodes = build_planning_nodes(runtime_factory=lambda: runtime)
            return nodes["publish_plan"](
                {
                    "task_id": str(case_task_id),
                    "plan": plan.model_dump(mode="json"),
                    "cursor": {"new_turn_plan": False},
                }
            )

        s1 = TaskStepV2(
            id="s1",
            title="Compute",
            milestone_id="m1",
            capability=py_ref,
            output_aliases=("result.json",),
        )
        m1 = (MilestoneV3(id="m1", title="Run", phase="act", status="active"),)
        for_each_spec = ForEachSpec(
            source_step_id="s1",
            items_path="$.items[*]",
            item_binding={"target": "$item"},
            max_items=5,
            on_item_error="fail",
        )

        # 1) Auto mode accepts mutating_local for_each without plan_confirmation.
        pub_auto_local = _publish_initial(
            "auto",
            lambda tid: TaskPlanV3(
                task_id=tid,
                revision=1,
                goal=_GOAL,
                summary="Auto mutating_local for_each",
                approved_capabilities=("python_execute", local_id),
                max_risk_tier="mutating_local",
                milestones=m1,
                steps=(
                    s1,
                    TaskStepV2(
                        id="s2",
                        title="Mutate local each",
                        milestone_id="m1",
                        dependencies=("s1",),
                        capability=local_ref,
                        execution_mode="for_each",
                        for_each=for_each_spec,
                    ),
                ),
            ),
        )
        assert pub_auto_local["cursor"]["stage"] == "task_step"
        assert "wait_kind" not in pub_auto_local["cursor"]

        # 2) Copilot mode still gates on initial plan even for non-for_each mutating_local.
        pub_copilot = _publish_initial(
            "copilot",
            lambda tid: TaskPlanV3(
                task_id=tid,
                revision=1,
                goal=_GOAL,
                summary="Copilot mutating_local",
                approved_capabilities=("python_execute", local_id),
                max_risk_tier="mutating_local",
                milestones=m1,
                steps=(
                    s1,
                    TaskStepV2(
                        id="s2",
                        title="Mutate local",
                        milestone_id="m1",
                        dependencies=("s1",),
                        capability=local_ref,
                    ),
                ),
            ),
        )
        assert pub_copilot["cursor"]["stage"] == "plan_gate"
        assert pub_copilot["cursor"]["wait_kind"] == "plan_confirmation"

        # 3) Auto mode still gates on mutating_external for_each.
        pub_auto_ext = _publish_initial(
            "auto",
            lambda tid: TaskPlanV3(
                task_id=tid,
                revision=1,
                goal=_GOAL,
                summary="Auto mutating_external for_each",
                approved_capabilities=("python_execute", ext_id),
                max_risk_tier="mutating_external",
                milestones=m1,
                steps=(
                    s1,
                    TaskStepV2(
                        id="s2",
                        title="Mutate external each",
                        milestone_id="m1",
                        dependencies=("s1",),
                        capability=ext_ref,
                        execution_mode="for_each",
                        for_each=for_each_spec,
                    ),
                ),
            ),
        )
        assert pub_auto_ext["cursor"]["stage"] == "plan_gate"
        assert pub_auto_ext["cursor"]["wait_kind"] == "plan_confirmation"

        # 4) Auto mode also gates on non-for_each (single) mutating_external steps.
        pub_auto_ext_single = _publish_initial(
            "auto",
            lambda tid: TaskPlanV3(
                task_id=tid,
                revision=1,
                goal=_GOAL,
                summary="Auto mutating_external single",
                approved_capabilities=("python_execute", ext_id),
                max_risk_tier="mutating_external",
                milestones=m1,
                steps=(
                    s1,
                    TaskStepV2(
                        id="s2",
                        title="Mutate external single",
                        milestone_id="m1",
                        dependencies=("s1",),
                        capability=ext_ref,
                    ),
                ),
            ),
        )
        assert pub_auto_ext_single["cursor"]["stage"] == "plan_gate"
        assert pub_auto_ext_single["cursor"]["wait_kind"] == "plan_confirmation"

        # 5) Auto mode permits non-for_each mutating_local steps without plan_confirmation.
        pub_auto_local_single = _publish_initial(
            "auto",
            lambda tid: TaskPlanV3(
                task_id=tid,
                revision=1,
                goal=_GOAL,
                summary="Auto mutating_local single",
                approved_capabilities=("python_execute", local_id),
                max_risk_tier="mutating_local",
                milestones=m1,
                steps=(
                    s1,
                    TaskStepV2(
                        id="s2",
                        title="Mutate local single",
                        milestone_id="m1",
                        dependencies=("s1",),
                        capability=local_ref,
                    ),
                ),
            ),
        )
        assert pub_auto_local_single["cursor"]["stage"] == "task_step"
        assert "wait_kind" not in pub_auto_local_single["cursor"]
    finally:
        for tid in (local_id, ext_id):
            unregister_tool_definition(tid)


def test_python_execute_rejects_unsupported_output_media_at_plan_validation(
    monkeypatch, tmp_path
):
    """Plan validation must reject unsupported python_execute output_media MIME values."""
    from src.openship.capabilities.catalog import list_capability_manifests

    goal = "Generate candlestick chart"
    lane = _lane(monkeypatch, tmp_path, content=goal)
    py_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    py_ref = CapabilityRef(
        id=py_manifest.id,
        version=py_manifest.version,
        manifest_digest=py_manifest.manifest_digest,
    )
    execution = lane["execution"].model_copy(update={"allowed_capabilities": (py_ref,)})
    catalog = _stage_catalog({**lane, "execution": execution})
    task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")

    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            {
                "goal": goal,
                "summary": "Reject invalid output_media at plan time",
                "constraints": [],
                "steps": [
                    {
                        "id": "make_chart",
                        "title": "Render weekly chart",
                        "capability": "python_execute",
                        "runtime_params": {
                            "output_media": {
                                "weekly_py": "text/x-python",
                                "weekly_png": "image/png",
                            }
                        },
                        "output_aliases": ["weekly_py", "weekly_png"],
                    }
                ],
            },
            task_id=task_id,
            revision=1,
            execution=execution,
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"
    assert "output_media" in refused.value.safe_message

    accepted = validate_plan_draft(
        {
            "goal": goal,
            "summary": "Accept valid output_media at plan time",
            "constraints": [],
            "steps": [
                {
                    "id": "make_chart",
                    "title": "Render weekly chart",
                    "capability": "python_execute",
                    "runtime_params": {
                        "output_media": {
                            "weekly_png": "image/png",
                        }
                    },
                    "output_aliases": ["weekly_png"],
                }
            ],
        },
        task_id=task_id,
        revision=1,
        execution=execution,
        catalog=catalog,
    )
    assert accepted.steps[0].runtime_params == {
        "output_media": {"weekly_png": "image/png"}
    }


def test_workspace_register_artifact_rejects_python_media_type_at_plan_validation(
    monkeypatch, tmp_path
):
    """Regression for c0cf54f5: workspace_register_artifact must reject media_type='text/x-python'
    during plan validation instead of dispatching unsupported_artifact_type repeatedly."""
    from src.openship.capabilities.catalog import list_capability_manifests

    goal = "Register output summary"
    lane = _lane(monkeypatch, tmp_path, content=goal)
    reg_manifest = next(
        item for item in list_capability_manifests() if item.id == "workspace_register_artifact"
    )
    reg_ref = CapabilityRef(
        id=reg_manifest.id,
        version=reg_manifest.version,
        manifest_digest=reg_manifest.manifest_digest,
    )
    execution = lane["execution"].model_copy(update={"allowed_capabilities": (reg_ref,)})
    catalog = _stage_catalog({**lane, "execution": execution})
    task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")

    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            {
                "goal": goal,
                "summary": "Reject unsupported media_type at plan validation",
                "constraints": [],
                "steps": [
                    {
                        "id": "register_script",
                        "title": "Register script",
                        "capability": "workspace_register_artifact",
                        "runtime_params": {
                            "path": "chart.py",
                            "display_name": "chart.py",
                            "media_type": "text/x-python",
                        },
                        "output_aliases": ["script"],
                    }
                ],
            },
            task_id=task_id,
            revision=1,
            execution=execution,
            catalog=catalog,
        )
    assert refused.value.code == "invalid_response"
    assert "media_type" in refused.value.safe_message


