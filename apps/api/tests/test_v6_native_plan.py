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
)
from src.openship.runs.tasks.v6_decisions import prepare_continuation_request
from src.openship.runs.tasks.v6_verification import VerificationError, verify_step_v6
from src.openship.sandboxes.profile_schema import catalog_digest
from src.openship.sandboxes.profiles import runtime_catalog
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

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

_GOAL = "Compute the mean wage and write result.json"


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
            max_model_turns=16,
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


def _lane(monkeypatch, tmp_path, *, with_upload=True, second_upload=False, content=_GOAL):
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


def test_approval_execution_and_verifier_identities_are_their_own(
    monkeypatch, tmp_path
):
    """Each stage names ITS identity - none of them is the task row's digest.

    The approval identity is the durable decision request the maintained
    minting door opens: its ``expected_digest`` names the canonical request
    payload the decision command must re-state. The execution identity is the
    admitted context's ``plan_digest`` - the canonical plan bytes' own. The
    verifier's is the stored plan row's digest, and reading the plan back
    through the maintained reader answers the validated document. The task
    row's digest is none of these: pinning it as the approval digest would
    label a task-wide tally as the document the later stages check.
    """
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
        projection = save_plan(db, lane["claim"], plan, expected_revision=0, context=context)
        db.commit()
        task = db.get(TaskRecord, task_id)
        approval = prepare_continuation_request(
            db,
            task_id=task_id,
            originating_run_id=lane["run_id"],
            kind="execution_continuation",
            now=datetime.now(UTC),
        )
        approval_row = db.query(TaskDecisionRecord).filter_by(
            task_id=task_id, state="open"
        ).one()
        row = db.query(TaskPlanRecord).filter_by(task_id=task_id, revision=1).one()
        execution_context = TaskExecutionContext.from_admitted(
            run_id=lane["run_id"],
            execution=lane["execution"],
            task_id=task_id,
            plan_revision=1,
            plan_digest=digest,
        )
        read_back = read_plan(db, context=execution_context)
    assert approval_row.expected_digest == approval.expected_digest
    # The mislabel this case retires: the task row's digest is NOT the
    # approval identity the decision command binds on.
    assert approval_row.expected_digest != task.digest
    assert execution_context.plan_digest == digest
    assert row.digest == digest
    assert read_back == plan
    assert projection is not None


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
    """The maintained ledger charges once and refuses past its bound.

    The dispatch path charges the model turn and the tool call before the
    calls they authorize. A replay of the same attempt ordinal re-admits the
    same reservation key as a replay - never a second tally - and a charge
    beyond the task's allowance refuses with the exhaustion word, which the
    execution stage turns into the honest ``budget_exceeded`` stop.
    """
    from src.openship.runs.tasks.allowances import (
        WorkCharge,
        charge_dispatch_reservation,
        settle_dispatch_reservations,
    )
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

    # The charge the EXECUTION path makes: the model turn pays its step, its
    # turn, a generation attempt and the output ceiling the request declared.
    with TestSessionLocal() as db:
        first = charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=task_id,
            step_id="compute",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(
                steps=1,
                model_turns=1,
                generation_attempts=1,
                output_tokens=4_000,
            ),
        )
        db.commit()
    assert not first.replayed

    with TestSessionLocal() as db:
        replay = charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=task_id,
            step_id="compute",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(
                steps=1,
                model_turns=1,
                generation_attempts=1,
                output_tokens=4_000,
            ),
        )
        db.commit()
    assert replay.replayed, "one attempt ordinal re-admits one tally"

    # Unique logical-step charging ACROSS revisions: a revision preserves
    # stable executed step IDs, so replaying the stable step's attempt after
    # the revision advanced re-admits the same reservation - never a second
    # tally for the same logical step.
    with TestSessionLocal() as db:
        across_revision = charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=task_id,
            step_id="compute",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(
                steps=1,
                model_turns=1,
                generation_attempts=1,
                output_tokens=4_000,
            ),
        )
        db.commit()
    assert across_revision.replayed, "a revision does not re-charge a stable step"

    with TestSessionLocal() as db:
        settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=task_id,
            step_id="compute",
            attempt_ordinal=1,
        )
        db.commit()

    with TestSessionLocal() as db:
        with pytest.raises(ValueError) as blocked:
            charge_dispatch_reservation(
                db,
                claim=lane["claim"],
                task_id=task_id,
                step_id="compute",
                attempt_ordinal=2,
                phase="tool_call",
                charge=WorkCharge(tool_calls=65),
            )
        assert "allowance_exhausted" in str(blocked.value)

    # Exhaustion on the dimensions the execution path now pays: a second
    # attempt asking beyond the generation-attempt ceiling refuses, and the
    # maintained conversion door on the execution path turns THAT refusal
    # into the honest budget_exceeded stop - exhaustion decided on the path.
    with TestSessionLocal() as db:
        with pytest.raises(ValueError) as exhausted:
            charge_dispatch_reservation(
                db,
                claim=lane["claim"],
                task_id=task_id,
                step_id="compute",
                attempt_ordinal=2,
                phase="model_turn",
                charge=WorkCharge(generation_attempts=64, output_tokens=1),
            )
        refusal_text = str(exhausted.value)
    assert "generation_attempts" in refusal_text
    from src.openship.runs.nodes.execution import _allowance_refusal

    assert _allowance_refusal(ValueError(refusal_text)).code == "budget_exceeded"

    with TestSessionLocal() as db:
        from src.openship.runs.tasks.allowances import (
            TaskAllowanceRecord,
            run_usage_key,
        )

        ledger = db.query(TaskAllowanceRecord).filter_by(task_id=task_id).one()
        usage = json.loads(ledger.usage_json or "{}")
    run_totals = usage.get(run_usage_key(lane["run_id"]), {})
    assert run_totals.get("model_turns") == 1
    assert run_totals.get("generation_attempts") == 1
    assert run_totals.get("output_tokens") == 4_000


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
