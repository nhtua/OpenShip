"""Verification over backend-resolved step outputs and canonical revisions.

Task 2's verification boundary: a criterion may only consume evidence the
backend resolved itself - the step's committed publication, a dependency's
verified publication, or the step's declared verified inputs (an admitted
upload or a producer's resolved ``StepOutputRef``). Nothing is invented: a
result-only step declares no capability and derives its verified outputs from
declared inputs, and a revision keeps history while it invalidates exactly the
descendants its change affects.

The honesty floors pinned here:

* A dependent step's ``StepOutputRef`` binding resolves only after the
  producer's committed publication with a succeeded latest attempt; a failed
  or skipped producer contributes nothing, so the dependent stays unverified.
* A required semantic criterion with no reviewed predicate method stays
  ``needs_input`` - never a pass.
* A model-selected numeric target that contradicts the user-approved goal's
  exact input bytes is refused at plan validation: the expectation derives
  from the goal and the admitted bytes, never from a target that happens to
  match its own output.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.catalog import load_aws_read_catalog
from src.openship.capabilities.contracts import CapabilityRef
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.providers.errors import ProviderError
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.evidence import (
    EvidenceCatalog,
    EvidenceRef,
    _catalog_digest,
)
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.contracts import (
    TaskContext,
)
from src.openship.runs.tasks.inference import validate_plan_draft
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import (
    save_plan,
)
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    DateCoverageCriterion,
    EvidenceBinding,
    ExecutionConfigV6,
    NumericValueCriterion,
    PlannedInput,
    SemanticCriterion,
    StepOutputRef,
    TaskPlanV2,
    TaskStepV2,
    canonical_plan_bytes,
)
from src.openship.runs.tasks.v6_state import record_v6_step_verification
from src.openship.runs.tasks.v6_verification import verify_step_v6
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
RESULT_JSON = b'{"mean": 35.0}'
RESULT_SHA = hashlib.sha256(RESULT_JSON).hexdigest()
_GOAL = "Compute the mean wage and write result.json"


def _python_ref():
    from src.openship.capabilities.catalog import list_capability_manifests

    matches = [item for item in list_capability_manifests() if item.id == "python_execute"]
    assert matches, "python_execute is production-registered"
    manifest = matches[0]
    return CapabilityRef(
        id=manifest.id, version=manifest.version, manifest_digest=manifest.manifest_digest
    )


def _execution_for(lane):
    """The pinned snapshot the lane's Run carries, rebuilt for the doors."""
    return ExecutionConfigV6.model_validate_json(lane["execution_json"])


def _draft_catalog(lane):
    """The stage receipt naming the admitted request and the upload."""
    msg_id = uuid.uuid4()
    payload = {
        "session_id": lane["session_id"],
        "run_id": lane["run_id"],
        "admitted_message_ids": (msg_id,),
        "message_refs": (EvidenceRef(kind="message", id=msg_id, text=_GOAL),),
        "artifact_refs": (
            EvidenceRef(
                kind="artifact",
                id=lane["uploaded_id"],
                sha256=WAGES_SHA,
                size_bytes=len(WAGES_CSV),
                media_type="text/plain",
                display_name="wages.csv",
            ),
        ),
        "result_refs": (),
    }
    return EvidenceCatalog(**payload, digest=_catalog_digest(payload))


def _store(monkeypatch, tmp_path):
    root = tmp_path / "artifact-volume"
    storage_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    store = LocalArtifactStore(root, storage_id)
    store.initialize()
    return store


def _lane(monkeypatch, tmp_path, *, producer_status="succeeded", upload=True, producer_verified=True):
    """Seed one v6 lane: an admitted upload, a producer step, its publication.

    ``producer_verified`` is the durable verdict state: the task's verified-
    step ledger carries the producer's passing verdict only when it is True,
    so a succeeded-but-unverified producer is a lane this module can ask about.
    """
    store = _store(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"v6ver_{suffix}", email=f"v6ver_{suffix}@test", password_hash="x"
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="v6-verify"
        )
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
                owner_id="v6-verify-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        db.flush()
        uploaded = None
        if upload:
            upload_id = uuid.uuid4()
            uploaded = Artifact(
                id=upload_id,
                conversation_id=conversation.id,
                project_id=project.id,
                kind="upload",
                media_type="text/plain",
                display_name="wages.csv",
                size_bytes=len(WAGES_CSV),
                sha256=WAGES_SHA,
                relative_storage_key=f"{upload_id}/content",
                status="ready",
                source="upload",
                originating_run_id=run.id,
            )
            db.add(uploaded)
            db.flush()
            upload_staged = store.stage(
                upload_id,
                (WAGES_CSV,),
                ArtifactRef(
                    id=upload_id,
                    sha256=WAGES_SHA,
                    size_bytes=len(WAGES_CSV),
                    media_type="text/plain",
                ),
                project_id=project.id,
                conversation_id=conversation.id,
            )
            store.publish_file(upload_staged, f"{upload_id}/content")
            db.flush()
        session.owner_run_id = run.id
        session.owner_fence = 1
        catalog = runtime_catalog()
        execution = ExecutionConfigV6(
            runtime_generation="v6-native-1",
            session_id=session.id,
            session_epoch=1,
            input_frontier=1,
            allowed_capabilities=(_python_ref(),),
            selected_artifacts=(
                ArtifactRef(
                    id=uploaded.id,
                    sha256=WAGES_SHA,
                    size_bytes=len(WAGES_CSV),
                    media_type="text/plain",
                ),
            )
            if uploaded is not None
            else (),
            connector_refs=(),
            credential_binding_refs=(),
            admitted_context_message_ids=(),
            conversation_artifacts=(),
            preferred_search_kind=None,
            aws_read_catalog_digest=load_aws_read_catalog().digest,
            profile_catalog=catalog,
            profile_catalog_digest=catalog_digest(catalog),
            task_context=TaskContext(
                root_run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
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
        run.execution_configuration = execution.model_dump_json()
        db.commit()

        task_id = uuid.uuid5(session.id, "task:" + str(run.id))
        plan = TaskPlanV2(
            schema_version=2,
            task_id=task_id,
            revision=1,
            goal=_GOAL,
            summary="One producer step publishes result.json.",
            constraints=(),
            steps=(
                TaskStepV2(
                    id="produce",
                    title="Publish result.json",
                    capability=_python_ref(),
                    output_aliases=("result",),
                    input_bindings=(
                        PlannedInput(
                            binding_id=uuid.uuid5(session.id, "input:produce:wages"),
                            kind="artifact",
                            ref=uploaded.id,
                        ),
                    ),
                    completion_criteria=(
                        NumericValueCriterion(
                            criterion_id="mean-wage-produced",
                            kind="numeric_value",
                            required=True,
                            evidence_bindings=(
                                EvidenceBinding(
                                    kind="step_output",
                                    ref=None,
                                    selector=StepOutputRef(
                                        step_id="produce", alias="result"
                                    ),
                                ),
                                EvidenceBinding(
                                    kind="artifact",
                                    ref=uploaded.id,
                                    expected_sha256=WAGES_SHA,
                                ),
                            ),
                            csv_operation="mean",
                            csv_column="wage",
                            csv_artifact_ref=uploaded.id,
                            json_path=("mean",),
                        ),
                    ),
                ),
                TaskStepV2(
                    id="consume",
                    title="Check the published mean",
                    dependencies=("produce",),
                    input_bindings=(
                        PlannedInput(
                            binding_id=uuid.uuid5(
                                session.id, "input:consume:result"
                            ),
                            kind="step_output",
                            selector=StepOutputRef(step_id="produce", alias="result"),
                        ),
                        PlannedInput(
                            binding_id=uuid.uuid5(
                                session.id, "input:consume:wages"
                            ),
                            kind="artifact",
                            ref=uploaded.id,
                        ),
                    ),
                    completion_criteria=(
                        NumericValueCriterion(
                            criterion_id="mean-wage",
                            kind="numeric_value",
                            required=True,
                            evidence_bindings=(
                                EvidenceBinding(
                                    kind="step_output",
                                    ref=None,
                                    selector=StepOutputRef(
                                        step_id="produce", alias="result"
                                    ),
                                ),
                                EvidenceBinding(
                                    kind="artifact",
                                    ref=uploaded.id,
                                    expected_sha256=WAGES_SHA,
                                ),
                            ),
                            csv_operation="mean",
                            csv_column="wage",
                            csv_artifact_ref=uploaded.id,
                            json_path=("mean",),
                        ),
                    ),
                ),
            ),
        )
        stored = canonical_plan_bytes(plan)
        digest = hashlib.sha256(stored).hexdigest()
        db.add(
            TaskRecord(
                id=task_id,
                run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=1,
                status="planned",
                digest=digest,
                verified_steps_json=(
                    json.dumps(["produce"]) if producer_verified else "[]"
                ),
            )
        )
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task_id,
                run_id=run.id,
                revision=1,
                digest=digest,
                status="validated",
                plan_json=stored.decode("utf-8"),
            )
        )
        db.flush()

        operation = None
        published = None
        if producer_status != "skipped":
            operation = ToolOperation(
                run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                principal_id=user.id,
                logical_call_id="model:0:call:0",
                capability_id="python_execute",
                capability_version="1.0.0",
                manifest_digest="b" * 64,
                arguments_json='{"source": "pass"}',
                arguments_digest="a" * 64,
                request_digest=uuid.uuid4().hex + "0" * 32,
                input_artifact_refs="[]",
                configuration_revision="1",
                execution_bundle_digest="f" * 64,
                status=producer_status,
                result_json=json.dumps({"exit_code": 0}),
                result_digest=hashlib.sha256(b'{"exit_code": 0}').hexdigest(),
                output_artifact_ids="[]",
            )
            db.add(operation)
            db.flush()
            if producer_status == "succeeded":
                published_id = uuid.uuid4()
                published = Artifact(
                    id=published_id,
                    project_id=project.id,
                    conversation_id=conversation.id,
                    originating_run_id=run.id,
                    originating_operation_id=operation.id,
                    kind="analysis_output",
                    media_type="application/json",
                    display_name="result",
                    size_bytes=len(RESULT_JSON),
                    sha256=RESULT_SHA,
                    relative_storage_key=f"{published_id}/content",
                    status="ready",
                    source="tool",
                )
                db.add(published)
                db.flush()
                staged = store.stage(
                    published_id,
                    (RESULT_JSON,),
                    ArtifactRef(
                        id=published_id,
                        sha256=RESULT_SHA,
                        size_bytes=len(RESULT_JSON),
                        media_type="application/json",
                    ),
                    project_id=project.id,
                    conversation_id=conversation.id,
                )
                store.publish_file(staged, f"{published_id}/content")
                operation.output_artifact_ids = json.dumps([str(published_id)])
                db.flush()
            db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=run.id,
                    plan_revision=1,
                    step_id="produce",
                    ordinal=1,
                    graph_version=6,
                    status=producer_status,
                    operation_id=operation.id,
                    result_digest=operation.result_digest,
                )
            )
            db.flush()
        if producer_status == "skipped":
            task_row = db.get(TaskRecord, task_id)
            task_row.skipped_steps_json = json.dumps(["produce"])
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="v6-verify-worker",
            user_id=user.id,
        )
        return {
            "task_id": task_id,
            "run_id": run.id,
            "session_id": session.id,
            "claim": claim,
            "plan": plan,
            "digest": digest,
            "uploaded_id": uploaded.id if uploaded is not None else None,
            "published_id": published.id if published is not None else None,
            "execution_json": execution.model_dump_json(),
        }


def test_dependency_output_binds_only_after_producer_verification(monkeypatch, tmp_path):
    """A dependent criterion resolves its producer only after publication."""
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded")
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="consume")
    assert report.status == "passed"
    assert report.outcomes[0].status == "passed"
    assert lane["published_id"] in report.outcomes[0].evidence_refs

    failed = _lane(monkeypatch, tmp_path, producer_status="failed")
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=failed["claim"], task_id=failed["task_id"], step_id="consume"
        )
    assert report.status == "needs_input"
    assert report.outcomes[0].status == "needs_input"

    skipped = _lane(monkeypatch, tmp_path, producer_status="skipped")
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=skipped["claim"], task_id=skipped["task_id"], step_id="consume"
        )
    assert report.status == "needs_input"


def test_succeeded_but_unverified_producer_exposes_nothing(monkeypatch, tmp_path):
    """A producer whose latest attempt succeeded but carries no verdict abstains.

    Success alone is not coverage: the dependent's criterion may only read the
    producer's published bytes once the durable ledger carries a current
    passing verdict for that producer at this plan revision.
    """
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded", producer_verified=False)
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="consume"
        )
    assert report.status == "needs_input"
    assert report.outcomes[0].status == "needs_input"


def test_invalidated_producer_verdict_exposes_nothing(monkeypatch, tmp_path):
    """A verdict dropped by the current revision does not stand for coverage."""
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded")
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        # The revision invalidated the producer's verdict: the durable ledger
        # no longer names it, so its published output is not evidence.
        task.verified_steps_json = "[]"
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="consume"
        )
    assert report.status == "needs_input"
    assert report.outcomes[0].status == "needs_input"


def test_result_only_step_requires_verified_declared_evidence(monkeypatch, tmp_path):
    """A result-only step resolves declared inputs without inventing an operation."""
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded")
    with TestSessionLocal() as db:
        # The consume step declares no capability and has no attempt of its own:
        # its verdict comes only from its declared, verified input evidence.
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="consume")
            .count()
        )
        operations = (
            db.query(ToolOperation)
            .filter_by(run_id=lane["run_id"])
            .count()
        )
        assert attempts == 0
        assert operations == 1
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="consume"
        )
    assert report.status == "passed"
    assert lane["published_id"] in report.evidence_refs


def test_dispatch_binds_declared_inputs_through_the_maintained_door(monkeypatch, tmp_path):
    """A verified producer's output binds; an unverified one resolves to nothing.

    The dispatch stage resolves the step's declared inputs - an admitted upload
    directly, a ``step_output`` selector only through a producer carrying a
    current passing verdict - and binds them through the maintained task-input
    door. Nothing is invented: the unverified lane binds nothing.
    """
    from src.openship.artifacts.models import Artifact
    from src.openship.capabilities.contracts import ArtifactRef
    from src.openship.config import settings
    from src.openship.runs.tasks.inputs import bind_task_input
    from src.openship.runs.tasks.models import (
        TaskInputBinding,
        TaskPlanRecord,
        TaskRecord,
    )
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2
    from src.openship.runs.tasks.v6_verification import resolve_step_outputs

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded")
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        row = db.query(TaskPlanRecord).filter_by(
            task_id=lane["task_id"], revision=1
        ).one()
        plan = TaskPlanV2.model_validate_json(row.plan_json)
        step = next(item for item in plan.steps if item.id == "consume")
        resolved = resolve_step_outputs(
            db,
            task=task,
            task_id=lane["task_id"],
            plan=plan,
            step=step,
            skipped=set(),
            verified={"produce"},
            pool={},
        )
    assert resolved["selectors"][("produce", "result")] == lane["published_id"]

    with TestSessionLocal() as db:
        published_row = db.get(Artifact, lane["published_id"])
        ref = ArtifactRef(
            id=published_row.id,
            sha256=published_row.sha256,
            size_bytes=published_row.size_bytes,
            media_type=published_row.media_type,
        )
        bind_task_input(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            plan_revision=1,
            step_id="consume",
            artifact=ref,
            purpose="data",
        )
    with TestSessionLocal() as db:
        assert (
            db.query(TaskInputBinding)
            .filter_by(task_id=lane["task_id"], step_id="consume")
            .count()
            == 1
        )

    unverified = _lane(monkeypatch, tmp_path, producer_status="succeeded", producer_verified=False)
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, unverified["task_id"])
        row = db.query(TaskPlanRecord).filter_by(
            task_id=unverified["task_id"], revision=1
        ).one()
        plan = TaskPlanV2.model_validate_json(row.plan_json)
        step = next(item for item in plan.steps if item.id == "consume")
        resolved = resolve_step_outputs(
            db,
            task=task,
            task_id=unverified["task_id"],
            plan=plan,
            step=step,
            skipped=set(),
            verified=set(),
            pool={},
        )
    assert ("produce", "result") not in resolved["selectors"]


def test_revision_preserves_history_and_invalidates_only_affected_descendants(monkeypatch, tmp_path):
    """A revision keeps history and drops only the verdicts its change affects."""
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded")
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        counters_before = task.counters_json
        # The durable state says both steps were verified with one output.
        task.verified_steps_json = json.dumps(["produce", "consume"])
        task.verified_outputs_json = json.dumps(
            [
                {
                    "id": str(lane["published_id"]),
                    "sha256": RESULT_SHA,
                    "size_bytes": len(RESULT_JSON),
                    "media_type": "application/json",
                }
            ]
        )
        row_one = (
            db.query(TaskPlanRecord).filter_by(task_id=lane["task_id"], revision=1).one()
        )
        original_bytes = row_one.plan_json.encode("utf-8")
        db.commit()

        replacement = TaskPlanV2(
            schema_version=2,
            task_id=lane["task_id"],
            revision=2,
            goal=_GOAL,
            summary="Revised: the producer now also reports the count.",
            constraints=(),
            steps=(
                TaskStepV2(
                    id="produce",
                    title="Publish result.json",
                    capability=_python_ref(),
                    output_aliases=("result",),
                    completion_criteria=(),
                ),
                TaskStepV2(
                    id="consume",
                    title="Check the published mean and count",
                    dependencies=("produce",),
                    completion_criteria=(
                        NumericValueCriterion(
                            criterion_id="mean-wage",
                            kind="numeric_value",
                            required=True,
                            evidence_bindings=(
                                EvidenceBinding(
                                    kind="artifact",
                                    ref=lane["published_id"],
                                    expected_sha256=RESULT_SHA,
                                ),
                            ),
                            json_path=("mean",),
                            target=35.0,
                        ),
                    ),
                ),
            ),
        )
        context = TaskExecutionContext.from_admitted(
            run_id=lane["run_id"],
            execution=_execution_for(lane),
            task_id=lane["task_id"],
            plan_revision=1,
            plan_digest=lane["digest"],
        )
        save_plan(
            db,
            lane["claim"],
            replacement,
            expected_revision=1,
            context=context,
        )
        db.commit()
        task = db.get(TaskRecord, lane["task_id"])
        row_two = (
            db.query(TaskPlanRecord).filter_by(task_id=lane["task_id"], revision=2).one()
        )
        assert row_one.plan_json.encode("utf-8") == original_bytes
        assert row_two.plan_json.encode("utf-8") != original_bytes
        assert task.current_revision == 2
        assert task.counters_json == counters_before
        verified = json.loads(task.verified_steps_json)
        # The changed producer invalidates its own and descendant verdicts;
        # stable step identities are retained and unaffected outputs stay.
        assert "produce" not in verified
        assert "consume" not in verified
        assert json.loads(task.verified_outputs_json) == []
        assert {step.id for step in replacement.steps} == {"produce", "consume"}


def test_fix_diff_revision_retains_unaffected_producer_output(monkeypatch, tmp_path):
    """A fix-diff revision keeps a verified producer's output usable downstream.

    Revision 2 rewrites only the step being checked: the producer's own
    definition is byte-identical and the plan-level goal, summary and
    constraints never moved, so the durable writer keeps the producer's
    verdict and its verified output current. The maintained verifier then
    resolves the producer's published alias across the revision - the
    attempt is older, but the step it covers is unaffected - and the
    dependent's criterion passes over the retained bytes.
    """
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded", producer_verified=False)
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    first = lane["plan"]
    replacement = TaskPlanV2(
        schema_version=2,
        task_id=lane["task_id"],
        revision=2,
        goal=first.goal,
        summary=first.summary,
        constraints=first.constraints,
        steps=(
            first.steps[0],
            TaskStepV2(
                id="consume",
                title="Check the published mean (revised wording)",
                dependencies=("produce",),
                input_bindings=first.steps[1].input_bindings,
                completion_criteria=first.steps[1].completion_criteria,
            ),
        ),
    )
    context = TaskExecutionContext.from_admitted(
        run_id=lane["run_id"],
        execution=_execution_for(lane),
        task_id=lane["task_id"],
        plan_revision=1,
        plan_digest=lane["digest"],
    )
    with TestSessionLocal() as db:
        # The producer's declared input lands as durable task-input authority
        # through the maintained binding door - the same pin the dispatch path
        # makes - so the numeric criterion resolves its CSV from the admitted
        # bytes, and the producer's verdict is the product's own.
        from src.openship.artifacts.contracts import ArtifactRef
        from src.openship.runs.tasks.inputs import bind_task_input

        uploaded_row = db.get(Artifact, uuid.UUID(str(lane["uploaded_id"])))
        bind_task_input(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            plan_revision=1,
            step_id="produce",
            artifact=ArtifactRef(
                id=uploaded_row.id,
                sha256=uploaded_row.sha256,
                size_bytes=uploaded_row.size_bytes,
                media_type=uploaded_row.media_type,
            ),
            purpose="data",
        )
        # The producer's verdict is the PRODUCT's: the maintained verifier
        # door passes over the execution rows the product landed, and the
        # verify writer lands both the verdict and the durable verified-output
        # entry for the producer's published alias - no seeded verdict here.
        producer_report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="produce"
        )
        assert producer_report.status == "passed"
        record_v6_step_verification(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            verified_step_ids=("produce",),
            report=producer_report,
        )
        db.commit()
        save_plan(
            db,
            lane["claim"],
            replacement,
            expected_revision=1,
            context=context,
        )
        db.commit()
        task = db.get(TaskRecord, lane["task_id"])
        assert task.current_revision == 2
        assert "produce" in json.loads(
            task.verified_steps_json
        ), "the unaffected producer's verdict stays current"
        outputs = json.loads(task.verified_outputs_json or "[]")
        assert str(lane["published_id"]) in [item["id"] for item in outputs], (
            "the product's verified-output entry names the published alias"
        )
        owner = next(item for item in outputs if item["id"] == str(lane["published_id"]))
        published_row = db.get(Artifact, uuid.UUID(str(lane["published_id"])))
        assert owner["sha256"] == published_row.sha256
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="consume"
        )
    assert report.plan_revision == 2
    assert report.status == "passed"
    assert report.outcomes and all(
        outcome.status == "passed" for outcome in report.outcomes
    )
    assert lane["published_id"] in report.evidence_refs


def test_model_selected_target_cannot_change_requested_goal(monkeypatch, tmp_path):
    """A target contradicting the goal's exact input bytes is refused."""
    lane = _lane(monkeypatch, tmp_path)
    draft = {
        "goal": _GOAL,
        "summary": "One step computes the mean wage.",
        "constraints": [],
        "steps": [
            {
                "id": "compute",
                "title": "Compute the mean wage",
                "capability": "python_execute",
                "input_names": ["wages.csv"],
                "output_aliases": ["result"],
                "reviewed_checks": [
                    {
                        "criterion_id": "mean-wage",
                        "kind": "numeric_value",
                        "required": True,
                        "csv_input": "wages.csv",
                        "csv_column": "wage",
                        "csv_operation": "mean",
                        "json_path": ["mean"],
                        "output_alias": "result",
                        "target": 999.0,
                    }
                ],
            }
        ],
    }
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=lane["task_id"],
            revision=1,
            execution=_execution_for(lane),
            catalog=None,
        )
    assert refused.value.code == "invalid_response"


def test_required_semantic_draft_without_reviewed_predicate_is_refused(monkeypatch, tmp_path):
    """A plan whose required semantic check is a bare question is refused."""
    lane = _lane(monkeypatch, tmp_path)
    draft = {
        "goal": _GOAL,
        "summary": "One step reports the mean.",
        "constraints": [],
        "steps": [
            {
                "id": "produce",
                "title": "Publish result.json",
                "capability": "python_execute",
                "input_names": ["wages.csv"],
                "output_aliases": ["result"],
                "reviewed_checks": [
                    {
                        "criterion_id": "meaning",
                        "kind": "semantic",
                        "required": True,
                        "question": "Does result.json report the requested mean wage?",
                    }
                ],
            }
        ],
    }
    with pytest.raises(ProviderError) as refused:
        validate_plan_draft(
            draft,
            task_id=lane["task_id"],
            revision=1,
            execution=_execution_for(lane),
            catalog=_draft_catalog(lane),
        )
    assert refused.value.code == "invalid_response"
    assert "reviewed predicate" in refused.value.safe_message


def test_required_semantic_draft_with_reviewed_predicate_validates(monkeypatch, tmp_path):
    """An attached closed-set predicate reaches the judge, never a method abstention."""
    lane = _lane(monkeypatch, tmp_path)
    draft = {
        "goal": _GOAL,
        "summary": "One step reports the mean.",
        "constraints": [],
        "steps": [
            {
                "id": "produce",
                "title": "Publish result.json",
                "capability": "python_execute",
                "input_names": ["wages.csv"],
                "output_aliases": ["result"],
                "reviewed_checks": [
                    {
                        "criterion_id": "meaning",
                        "kind": "semantic",
                        "required": True,
                        "question": "Does result.json report the requested mean wage?",
                        "output_alias": "result",
                        "predicate": "equal_normalized",
                        "left_path": ["mean"],
                        "right_path": ["result", "mean"],
                    }
                ],
            }
        ],
    }
    plan = validate_plan_draft(
        draft,
        task_id=lane["task_id"],
        revision=1,
        execution=_execution_for(lane),
        catalog=_draft_catalog(lane),
    )
    check = plan.steps[0].completion_criteria[0]
    assert check.predicate == "equal_normalized"
    assert check.evidence_bindings


def test_required_semantic_without_reviewed_method_stays_unverified(monkeypatch, tmp_path):
    """A required semantic criterion with no reviewed predicate abstains."""
    lane = _lane(monkeypatch, tmp_path)
    plan = TaskPlanV2(
        schema_version=2,
        task_id=lane["task_id"],
        revision=1,
        goal=_GOAL,
        summary="One step reports the mean.",
        constraints=(),
        steps=(
            TaskStepV2(
                id="produce",
                title="Publish result.json",
                capability=_python_ref(),
                output_aliases=("result",),
                completion_criteria=(
                    SemanticCriterion(
                        criterion_id="meaning",
                        kind="semantic",
                        required=True,
                        evidence_bindings=(
                            EvidenceBinding(
                                kind="artifact",
                                ref=lane["published_id"],
                                expected_sha256=RESULT_SHA,
                            ),
                        ),
                        question="Does result.json report the requested mean wage?",
                    ),
                ),
            ),
        ),
    )
    stored = canonical_plan_bytes(plan)
    digest = hashlib.sha256(stored).hexdigest()
    with TestSessionLocal() as db:
        row = db.query(TaskPlanRecord).filter_by(task_id=lane["task_id"], revision=1).one()
        row.plan_json = stored.decode("utf-8")
        row.digest = digest
        task = db.get(TaskRecord, lane["task_id"])
        task.digest = digest
        db.commit()
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="produce"
        )
    assert report.status == "needs_input"
    assert report.outcomes[0].status == "needs_input"


def test_unsupported_check_cannot_pass(monkeypatch, tmp_path):
    """A reviewed-but-underspecified criterion abstains, never passes."""
    lane = _lane(monkeypatch, tmp_path)
    plan = TaskPlanV2(
        schema_version=2,
        task_id=lane["task_id"],
        revision=1,
        goal=_GOAL,
        summary="One step reports the mean.",
        constraints=(),
        steps=(
            TaskStepV2(
                id="produce",
                title="Publish result.json",
                capability=_python_ref(),
                output_aliases=("result",),
                completion_criteria=(
                    DateCoverageCriterion(
                        criterion_id="window",
                        kind="date_coverage",
                        required=True,
                        evidence_bindings=(
                            EvidenceBinding(
                                kind="artifact",
                                ref=lane["published_id"],
                                expected_sha256=RESULT_SHA,
                            ),
                        ),
                        start="2026-01-01",
                        end="2026-12-31",
                    ),
                ),
            ),
        ),
    )
    stored = canonical_plan_bytes(plan)
    digest = hashlib.sha256(stored).hexdigest()
    with TestSessionLocal() as db:
        row = db.query(TaskPlanRecord).filter_by(task_id=lane["task_id"], revision=1).one()
        row.plan_json = stored.decode("utf-8")
        row.digest = digest
        task = db.get(TaskRecord, lane["task_id"])
        task.digest = digest
        db.commit()
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="produce"
        )
    assert report.status == "needs_input"
    assert report.outcomes[0].status == "needs_input"


def test_empty_required_checks_do_not_verify_output(monkeypatch, tmp_path):
    """A step with no required criterion is never covered by its verdict."""
    lane = _lane(monkeypatch, tmp_path)
    plan = TaskPlanV2(
        schema_version=2,
        task_id=lane["task_id"],
        revision=1,
        goal=_GOAL,
        summary="One step reports the mean.",
        constraints=(),
        steps=(
            TaskStepV2(
                id="produce",
                title="Publish result.json",
                capability=_python_ref(),
                output_aliases=("result",),
                completion_criteria=(
                    NumericValueCriterion(
                        criterion_id="mean-wage",
                        kind="numeric_value",
                        required=False,
                        evidence_bindings=(
                            EvidenceBinding(
                                kind="artifact",
                                ref=lane["published_id"],
                                expected_sha256=RESULT_SHA,
                            ),
                        ),
                        json_path=("mean",),
                        target=35.0,
                    ),
                ),
            ),
        ),
    )
    stored = canonical_plan_bytes(plan)
    digest = hashlib.sha256(stored).hexdigest()
    with TestSessionLocal() as db:
        row = db.query(TaskPlanRecord).filter_by(task_id=lane["task_id"], revision=1).one()
        row.plan_json = stored.decode("utf-8")
        row.digest = digest
        task = db.get(TaskRecord, lane["task_id"])
        task.digest = digest
        db.commit()
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="produce"
        )
    # A passing optional check must not stand in for a required one: the step
    # stays unverified until a required criterion covers its output.
    assert report.status == "needs_input"


def test_unchecked_operation_output_is_never_a_verified_output(monkeypatch, tmp_path):
    """Only artifacts a PASSING criterion checked become verified outputs.

    The producer's operation publishes a second, ready artifact no criterion
    ever checked. The product's verify writer records verified outputs for the
    checked evidence only, so the unchecked artifact never lands in the
    durable verified-output ledger and the maintained projection never
    exposes it - a later stage cannot cite bytes the step never proved.
    """
    from src.openship.runs.tasks.inputs import bind_task_input
    from src.openship.runs.tasks.v6_projections import project_task_summary_v2
    from src.openship.runs.tasks.v6_state import record_v6_step_verification
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    lane = _lane(monkeypatch, tmp_path, producer_status="succeeded", producer_verified=False)
    with TestSessionLocal() as db:
        task_row = db.get(TaskRecord, lane["task_id"])
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=lane["run_id"], status="succeeded")
            .one()
        )
        unchecked = Artifact(
            id=uuid.uuid4(),
            conversation_id=task_row.conversation_id,
            project_id=task_row.project_id,
            kind="analysis_output",
            media_type="application/json",
            display_name="side-effect.json",
            size_bytes=2,
            sha256=hashlib.sha256(b"{}").hexdigest(),
            relative_storage_key=f"{lane['task_id']}/side",
            status="ready",
            source="tool",
            originating_operation_id=operation.id,
            originating_run_id=lane["run_id"],
        )
        db.add(unchecked)
        unchecked_id = str(unchecked.id)
        outputs = json.loads(operation.output_artifact_ids or "[]")
        outputs.append(str(unchecked.id))
        operation.output_artifact_ids = json.dumps(outputs)
        db.commit()

        uploaded_row = db.get(Artifact, lane["uploaded_id"])
        bind_task_input(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            plan_revision=1,
            step_id="produce",
            artifact=ArtifactRef(
                id=uploaded_row.id,
                sha256=uploaded_row.sha256,
                size_bytes=uploaded_row.size_bytes,
                media_type=uploaded_row.media_type,
            ),
            purpose="data",
        )
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="produce"
        )
        assert report.status == "passed"
        record_v6_step_verification(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            verified_step_ids=("produce",),
            report=report,
        )
        db.commit()
        task = db.get(TaskRecord, lane["task_id"])
        recorded = [item["id"] for item in json.loads(task.verified_outputs_json or "[]")]
        summary = project_task_summary_v2(db, task_id=lane["task_id"])

    assert str(lane["published_id"]) in recorded
    assert unchecked_id not in recorded, (
        "an artifact no passing criterion checked is not a verified output"
    )
    assert summary is not None
    exposed = {str(item.id) for item in summary.verified_outputs}
    assert unchecked_id not in exposed
    assert str(lane["published_id"]) in exposed


def _observation_lane(
    monkeypatch,
    tmp_path,
    *,
    tampered=False,
    skipped=False,
    foreign=False,
    capability_id="workspace_list_files",
):
    """Seed one v6 lane whose step published NO rows and left its payload on the operation.

    The observation-only shape the maintained verifier door resolves: the
    operation carries the committed payload and its recorded digest, the
    attempt links the step to it, and the criterion cites the step's own
    declared output alias. ``tampered`` corrupts the payload against its
    recorded digest, ``skipped`` carries the durable skip state, ``foreign``
    moves the operation onto a run the task never bound - each must resolve
    to nothing and keep the criterion unverified.
    """
    store = _store(monkeypatch, tmp_path)
    payload = {"mean": 35.0}
    payload_bytes = json.dumps(payload).encode()
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(username=f"v6obs_{suffix}", email=f"v6obs_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="v6-observe")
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
                owner_id="v6-observe-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        db.flush()
        upload_id = uuid.uuid4()
        uploaded = Artifact(
            id=upload_id,
            conversation_id=conversation.id,
            project_id=project.id,
            kind="upload",
            media_type="text/plain",
            display_name="wages.csv",
            size_bytes=len(WAGES_CSV),
            sha256=WAGES_SHA,
            relative_storage_key=f"{upload_id}/content",
            status="ready",
            source="upload",
            originating_run_id=run.id,
        )
        db.add(uploaded)
        db.flush()
        staged = store.stage(
            upload_id,
            (WAGES_CSV,),
            ArtifactRef(
                id=upload_id,
                sha256=WAGES_SHA,
                size_bytes=len(WAGES_CSV),
                media_type="text/plain",
            ),
            project_id=project.id,
            conversation_id=conversation.id,
        )
        store.publish_file(staged, f"{upload_id}/content")
        db.flush()

        from src.openship.capabilities.catalog import list_capability_manifests

        obs_manifest = next(
            item for item in list_capability_manifests() if item.id == capability_id
        )
        obs_ref = CapabilityRef(
            id=obs_manifest.id,
            version=obs_manifest.version,
            manifest_digest=obs_manifest.manifest_digest,
        )
        task_id = uuid.uuid5(session.id, "task:" + str(run.id))
        plan = TaskPlanV2(
            schema_version=2,
            task_id=task_id,
            revision=1,
            goal=_GOAL,
            summary="One observation-only step leaves its payload on the operation.",
            constraints=(),
            steps=(
                TaskStepV2(
                    id="observe",
                    title="Observe the mean",
                    capability=obs_ref,
                    output_aliases=("observation",),
                    input_bindings=(
                        PlannedInput(
                            binding_id=uuid.uuid5(session.id, "input:observe:wages"),
                            kind="artifact",
                            ref=uploaded.id,
                        ),
                    ),
                    completion_criteria=(
                        NumericValueCriterion(
                            criterion_id="observed-mean",
                            kind="numeric_value",
                            required=True,
                            evidence_bindings=(
                                EvidenceBinding(
                                    kind="step_output",
                                    ref=None,
                                    selector=StepOutputRef(step_id="observe", alias="observation"),
                                ),
                                EvidenceBinding(
                                    kind="artifact",
                                    ref=uploaded.id,
                                    expected_sha256=WAGES_SHA,
                                ),
                            ),
                            csv_operation="mean",
                            csv_column="wage",
                            csv_artifact_ref=uploaded.id,
                            json_path=("mean",),
                        ),
                    ),
                ),
            ),
        )
        stored = canonical_plan_bytes(plan)
        digest = hashlib.sha256(stored).hexdigest()
        db.add(
            TaskRecord(
                id=task_id,
                run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=1,
                status="planned",
                digest=digest,
                verified_steps_json="[]",
            )
        )
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task_id,
                run_id=run.id,
                revision=1,
                digest=digest,
                status="validated",
                plan_json=stored.decode("utf-8"),
            )
        )
        db.flush()

        operation = ToolOperation(
            run_id=uuid.uuid4() if foreign else run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=user.id,
            logical_call_id="model:0:call:0",
            capability_id=obs_ref.id,
            capability_version=obs_ref.version,
            manifest_digest=obs_ref.manifest_digest,
            arguments_json='{"source": "pass"}',
            arguments_digest="a" * 64,
            request_digest=uuid.uuid4().hex + "0" * 32,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="f" * 64,
            status="succeeded",
            result_json=payload_bytes.decode(),
            result_digest=(
                hashlib.sha256(b'{"mean": 34.0}').hexdigest()
                if tampered
                else hashlib.sha256(payload_bytes).hexdigest()
            ),
            output_artifact_ids="[]",
        )
        db.add(operation)
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=run.id,
                plan_revision=1,
                step_id="observe",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=operation.id,
                result_digest=operation.result_digest,
            )
        )
        db.flush()
        if skipped:
            task_row = db.get(TaskRecord, task_id)
            task_row.skipped_steps_json = json.dumps(["observe"])
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="v6-observe-worker",
            user_id=user.id,
        )
        return {
            "task_id": task_id,
            "run_id": run.id,
            "claim": claim,
            "operation_id": operation.id,
            "uploaded_id": uploaded.id,
        }


def test_committed_observation_resolves_under_the_operation_identity(monkeypatch, tmp_path):
    """The observation door resolves the step's own payload and the verdict passes.

    The criterion cites the step's declared output alias; the step published
    no rows, so the maintained door returns the operation's committed payload
    under the OPERATION's identity, rehashed against the recorded digest. The
    report cites the operation row - the provenance the product recorded - and
    the independently expected mean over the stored CSV agrees with it.
    """
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    lane = _observation_lane(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="observe")
    assert report.status == "passed"
    (outcome,) = report.outcomes
    assert outcome.status == "passed"
    assert outcome.evidence_refs == (lane["operation_id"],), (
        "the verdict cites something other than the operation's own payload"
    )
    assert report.evidence_refs == (lane["operation_id"],)


def test_tampered_observation_fails_closed(monkeypatch, tmp_path):
    """A payload that does not match its recorded digest resolves to nothing."""
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    lane = _observation_lane(monkeypatch, tmp_path, tampered=True)
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="observe")
    assert report.status == "needs_input"
    (outcome,) = report.outcomes
    assert outcome.status == "needs_input"
    assert outcome.evidence_refs == ()


def test_skipped_step_observation_resolves_nothing(monkeypatch, tmp_path):
    """The durable skip state keeps the step's payload out of every criterion."""
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    lane = _observation_lane(monkeypatch, tmp_path, skipped=True)
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="observe")
    assert report.status == "needs_input"
    (outcome,) = report.outcomes
    assert outcome.status == "needs_input"


def test_foreign_run_operation_observation_resolves_nothing(monkeypatch, tmp_path):
    """An operation on a run the task never bound is not this task's evidence."""
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    lane = _observation_lane(monkeypatch, tmp_path, foreign=True)
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="observe")
    assert report.status == "needs_input"
    (outcome,) = report.outcomes
    assert outcome.status == "needs_input"


def test_artifact_publishing_capability_cannot_verify_via_committed_observation(
    monkeypatch, tmp_path
):
    """An artifact-publishing operation with zero artifacts cannot pass via result_json."""
    from src.openship.runs.tasks.v6_verification import verify_step_v6

    lane = _observation_lane(monkeypatch, tmp_path, capability_id="python_execute")
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="observe"
        )
    assert report.status == "needs_input"
    (outcome,) = report.outcomes
    assert outcome.status == "needs_input"
    assert outcome.evidence_refs == ()
    

def test_non_string_check_kind_is_an_invalid_response_not_a_type_error():
    from src.openship.runs.tasks.inference import _rebuild_criterion

    with pytest.raises(ProviderError) as refused:
        _rebuild_criterion(
            {"kind": ["numeric_value"]},
            {},
            "s",
            (),
            request_binding=None,
            capability=None,
            input_selectors=(),
        )
    assert refused.value.code == "invalid_response"


def _seed_operation_verification_lane(
    monkeypatch,
    tmp_path,
    *,
    capability_id: str,
    attempt_status: str = "succeeded",
    operation_status: str = "succeeded",
    result_payload: dict | None = None,
    tamper_digest: bool = False,
    foreign_task: bool = False,
    skipped: bool = False,
    step_revision: int = 1,
    current_revision: int = 1,
    extra_step: bool = False,
):
    from src.openship.capabilities.definitions import get_tool_definition_by_id

    _store(monkeypatch, tmp_path)
    entry = get_tool_definition_by_id(capability_id)
    cap_ref = CapabilityRef(
        id=entry.manifest.id,
        version=entry.manifest.version,
        manifest_digest=entry.manifest.manifest_digest,
    )
    payload_dict = result_payload if result_payload is not None else {"ok": True}
    payload_bytes = json.dumps(payload_dict).encode("utf-8")
    payload_digest = (
        hashlib.sha256(b'{"tampered": true}').hexdigest()
        if tamper_digest
        else hashlib.sha256(payload_bytes).hexdigest()
    )
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(username=f"v6mode_{suffix}", email=f"v6mode_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="v6-mode")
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
        other_run = None
        if foreign_task:
            other_conv = Conversation(user_id=user.id, project_id=project.id, title="v6-mode-other")
            db.add(other_conv)
            db.flush()
            other_session = ConversationSession(
                id=uuid.uuid4(),
                conversation_id=other_conv.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="active",
                input_frontier=1,
            )
            db.add(other_session)
            db.flush()
            other_run = Run(
                conversation_id=other_conv.id,
                project_id=project.id,
                session_id=other_session.id,
                graph_thread_id=str(other_session.id),
                status="running",
                kind="chat",
                graph_version=6,
                fence=1,
                attempt=1,
                execution_configuration="{}",
            )
            db.add(other_run)
            db.flush()

        task_id = uuid.uuid5(session.id, "task:" + str(run.id))
        steps = [
            TaskStepV2(
                id="run-op",
                title="Execute tool step",
                capability=cap_ref,
                completion_criteria=(),
            )
        ]
        if extra_step:
            steps.append(
                TaskStepV2(
                    id="follow-up",
                    title="Follow up",
                    dependencies=("run-op",),
                    capability=cap_ref,
                    completion_criteria=(),
                )
            )
        plan = TaskPlanV2(
            schema_version=2,
            task_id=task_id,
            revision=current_revision,
            goal="Verify descriptor verification_mode dispatch",
            summary="Verify step without completion_criteria.",
            steps=tuple(steps),
        )
        stored = canonical_plan_bytes(plan)
        digest = hashlib.sha256(stored).hexdigest()
        db.add(
            TaskRecord(
                id=task_id,
                run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=current_revision,
                status="running",
                digest=digest,
                skipped_steps_json=json.dumps(["run-op"]) if skipped else "[]",
            )
        )
        db.flush()
        if step_revision != current_revision:
            old_plan = plan.model_copy(
                update={
                    "revision": step_revision,
                    "steps": (
                        TaskStepV2(
                            id="run-op",
                            title="Execute tool step (previous revision)",
                            capability=cap_ref,
                            completion_criteria=(),
                        ),
                    ),
                }
            )
            old_bytes = canonical_plan_bytes(old_plan)
            db.add(
                TaskPlanRecord(
                    task_id=task_id,
                    run_id=run.id,
                    revision=step_revision,
                    digest=hashlib.sha256(old_bytes).hexdigest(),
                    status="validated",
                    plan_json=old_bytes.decode("utf-8"),
                )
            )
        db.add(
            TaskPlanRecord(
                task_id=task_id,
                run_id=run.id,
                revision=current_revision,
                digest=digest,
                status="validated",
                plan_json=stored.decode("utf-8"),
            )
        )
        db.flush()
        op = None
        if attempt_status != "missing":
            op = ToolOperation(
                run_id=other_run.id if other_run is not None else run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                principal_id=user.id,
                logical_call_id="op:1",
                capability_id=capability_id,
                capability_version=cap_ref.version,
                manifest_digest=cap_ref.manifest_digest,
                arguments_json="{}",
                arguments_digest="a" * 64,
                request_digest=uuid.uuid4().hex + "0" * 32,
                input_artifact_refs="[]",
                configuration_revision="1",
                execution_bundle_digest="f" * 64,
                status=operation_status,
                result_json=payload_bytes.decode("utf-8"),
                result_digest=payload_digest,
                output_artifact_ids="[]",
            )
            db.add(op)
            db.flush()
            db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=run.id,
                    plan_revision=step_revision,
                    step_id="run-op",
                    ordinal=1,
                    graph_version=6,
                    status=attempt_status,
                    operation_id=op.id,
                    result_digest=payload_digest,
                )
            )
            db.flush()
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="v6-mode-worker",
            user_id=user.id,
        )
        return {
            "task_id": task_id,
            "claim": claim,
            "plan": plan,
            "operation_id": op.id if op is not None else None,
        }


def test_execution_outcome_verification_mode_and_completion_stop(monkeypatch, tmp_path):
    """execution_outcome verifies without completion_criteria and passes completion_stop_v6."""
    from src.openship.runs.tasks.v6_contracts import completion_stop_v6

    lane = _seed_operation_verification_lane(
        monkeypatch,
        tmp_path,
        capability_id="brave_web_search",
        result_payload={"results": [{"url": "https://example.com"}]},
    )
    with TestSessionLocal() as db:
        report = verify_step_v6(db, claim=lane["claim"], task_id=lane["task_id"], step_id="run-op")
    assert report.status == "passed"
    assert len(report.outcomes) == 1
    assert report.outcomes[0].criterion_id == "execution_outcome"
    assert report.outcomes[0].status == "passed"
    assert report.evidence_refs == (lane["operation_id"],)
    assert completion_stop_v6(plan=lane["plan"], step_id="run-op", report=report) is None

    # Failed attempt -> failed report + completion_stop_v6 blocks cleanly.
    failed = _seed_operation_verification_lane(
        monkeypatch,
        tmp_path,
        capability_id="brave_web_search",
        attempt_status="failed",
        operation_status="failed",
    )
    with TestSessionLocal() as db:
        failed_report = verify_step_v6(
            db, claim=failed["claim"], task_id=failed["task_id"], step_id="run-op"
        )
    assert failed_report.status == "failed"
    assert failed_report.outcomes[0].criterion_id == "execution_outcome"
    stop = completion_stop_v6(plan=failed["plan"], step_id="run-op", report=failed_report)
    assert stop is not None and stop.disposition == "blocked"
    assert stop.criterion_id == "execution_outcome"

    # Skipped, missing attempt, foreign operation, and stale changed revision all stay needs_input.
    for kwargs in (
        {"skipped": True},
        {"attempt_status": "missing"},
        {"foreign_task": True},
        {"step_revision": 1, "current_revision": 2},
    ):
        bad = _seed_operation_verification_lane(
            monkeypatch, tmp_path, capability_id="brave_web_search", **kwargs
        )
        with TestSessionLocal() as db:
            bad_report = verify_step_v6(
                db, claim=bad["claim"], task_id=bad["task_id"], step_id="run-op"
            )
        assert bad_report.status == "needs_input"
        assert bad_report.outcomes[0].status == "needs_input"

    # Multi-step plan with execution_outcome: unverified second step blocks cleanly without "criterion None".
    multi = _seed_operation_verification_lane(
        monkeypatch, tmp_path, capability_id="brave_web_search", extra_step=True
    )
    with TestSessionLocal() as db:
        multi_report = verify_step_v6(
            db, claim=multi["claim"], task_id=multi["task_id"], step_id="run-op"
        )
    assert multi_report.status == "passed"
    multi_stop = completion_stop_v6(
        plan=multi["plan"], step_id="run-op", report=multi_report, verified_step_ids=()
    )
    assert multi_stop is not None
    assert multi_stop.step_id == "follow-up"
    assert "None" not in multi_stop.message
    assert (
        completion_stop_v6(
            plan=multi["plan"],
            step_id="run-op",
            report=multi_report,
            verified_step_ids=("follow-up",),
        )
        is None
    )


def test_observation_schema_verification_mode_validates_output_schema(monkeypatch, tmp_path):
    """observation_schema validates committed result_json against descriptor.output_schema."""
    from pydantic import BaseModel, ConfigDict, Field

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )
    from src.openship.runs.tasks.checks import validate_observation_schema
    from src.openship.runs.tasks.v6_contracts import completion_stop_v6

    class ObsItem(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str
        count: int = Field(ge=1)

    class ObsArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        query: str = "x"

    class ObsResult(BaseModel):
        model_config = ConfigDict(extra="forbid")
        items: list[ObsItem]
        total: int = Field(ge=0)
        note: str | None = None

    tool_id = "dummy_obs_schema_tool"
    impl_files = ("tests/test_v6_native_plan_verification.py",)
    fields = {
        "schema_version": 2,
        "id": tool_id,
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(impl_files),
        "description": "Synthetic tool with observation_schema verification.",
        "input_schema": ObsArgs.model_json_schema(),
        "output_schema": ObsResult.model_json_schema(),
        "effect": "read_only_local",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 10},
        "outputs": (),
        "connector_kinds": (),
        "operations": ("inspect",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    manifest = CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
    entry = ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=ObsArgs,
        result_model=ObsResult,
        handler=lambda _a, _c, _k: {"items": [], "total": 0},
        implementation_files=impl_files,
        summary="Observation schema test tool.",
        risk_tier="read_only_local",
        io_traits=CapabilityIOTraits(),
        verification_mode="observation_schema",
    )
    register_tool_definition(entry)
    try:
        valid_lane = _seed_operation_verification_lane(
            monkeypatch,
            tmp_path,
            capability_id=tool_id,
            result_payload={"items": [{"name": "lat", "count": 2}], "total": 1, "note": None},
        )
        with TestSessionLocal() as db:
            ok_report = verify_step_v6(
                db, claim=valid_lane["claim"], task_id=valid_lane["task_id"], step_id="run-op"
            )
        assert ok_report.status == "passed"
        assert ok_report.outcomes[0].criterion_id == "observation_schema"
        assert completion_stop_v6(plan=valid_lane["plan"], step_id="run-op", report=ok_report) is None

        # Schema violations fail verification: missing required key, wrong type (bool for int), bound violation.
        for bad_payload in (
            {"items": []},  # missing total
            {"items": [{"name": "lat", "count": True}], "total": 1},  # bool is not int
            {"items": [{"name": "lat", "count": 0}], "total": 1},  # count < 1
            {"items": [], "total": 0, "unexpected": 1},  # additionalProperties: false
        ):
            bad_lane = _seed_operation_verification_lane(
                monkeypatch, tmp_path, capability_id=tool_id, result_payload=bad_payload
            )
            with TestSessionLocal() as db:
                bad_report = verify_step_v6(
                    db, claim=bad_lane["claim"], task_id=bad_lane["task_id"], step_id="run-op"
                )
            assert bad_report.status == "failed"
            assert bad_report.outcomes[0].criterion_id == "observation_schema"
            assert bad_report.outcomes[0].status == "failed"

        # Tampered digest fails closed with needs_input.
        tampered = _seed_operation_verification_lane(
            monkeypatch,
            tmp_path,
            capability_id=tool_id,
            result_payload={"items": [], "total": 0},
            tamper_digest=True,
        )
        with TestSessionLocal() as db:
            tampered_report = verify_step_v6(
                db, claim=tampered["claim"], task_id=tampered["task_id"], step_id="run-op"
            )
        assert tampered_report.status == "needs_input"

        # Direct validator safety checks: cyclic $ref and bool/int enum discrimination.
        cyclic = {"$defs": {"A": {"$ref": "#/$defs/A"}}, "$ref": "#/$defs/A"}
        ok_cyc, msg_cyc = validate_observation_schema({}, cyclic)
        assert not ok_cyc and "cyclic" in msg_cyc
        ok_enum, _ = validate_observation_schema(True, {"enum": [1]})
        assert not ok_enum
    finally:
        unregister_tool_definition(tool_id)
