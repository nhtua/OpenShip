"""v6 verification reports per-criterion outcomes bound to published evidence.

Every case seeds the real durable records a v6 lane leaves behind - a v6 task
with a current ``TaskPlanV2`` revision, committed ``ToolOperation`` rows,
artifact rows whose bytes really are staged in the local store (the blocker-1
publication shape), and the step attempts that bind them - and then asks
``verify_step_v6`` what the records prove. A criterion may only consume
evidence the backend resolved itself: artifact rows recorded by the
operation the attempt bound, same-scope provenance and bytes that still
match their stored identity.

The honesty floors pinned here:

* A dependency step that was skipped (the durable user-skip state
  ``test_task_verification.py`` pins) or whose latest attempt FAILED - even
  one that really did publish failure-diagnostic artifacts through the
  blocker-1 chain - cannot contribute verified evidence to a dependent
  criterion: the dependent outcome stays ``needs_input``/``failed``, never
  ``passed``.
* A semantic criterion with an explicit question and cited evidence has no
  reviewed judge method, so its honest stage is ``needs_input``; passing one
  requires Blocker 5's reviewed inference work, not a verdict here.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run
from src.openship.runs.queue import Claim
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import (
    EvidenceBinding,
    JsonShapeCriterion,
    RequiredKeysCriterion,
    SemanticCriterion,
    TaskPlanV2,
    TaskStepV2,
)
from src.openship.runs.tasks.v6_verification import verify_step_v6
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

AVERAGES = "averages.json"
INPUTS = "inputs.json"
CHART = "chart.png"
DIAGNOSTIC = "failure-diagnostic.json"
AVERAGE_BYTES = b'{"mean": 3.5}'
INPUT_BYTES = b'{"observations": [1, 2, 3]}'
CHART_BYTES = b"\x89PNG\r\n\x1a\nv6-chart-bytes"
DIAGNOSTIC_BYTES = b'{"exit_code": 1, "stderr": "chart write failed"}'

_CRITERION_KIND = {
    RequiredKeysCriterion: ("required_keys", "keys"),
    JsonShapeCriterion: ("json_shape", "required_keys"),
    SemanticCriterion: ("semantic", "question"),
}


def _store(monkeypatch, tmp_path):
    """The installation's artifact volume for this case, with its identity set."""
    root = tmp_path / "artifact-volume"
    storage_id = uuid.uuid4()
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    store = LocalArtifactStore(root, storage_id)
    store.initialize()
    return store


def _operation(db, run, user_id, *, status="succeeded", result_json, logical_call_id):
    """One committed python operation with its own result identity."""
    payload = json.dumps(result_json)
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=user_id,
        logical_call_id=logical_call_id,
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        arguments_json='{"source": "pass"}',
        arguments_digest="a" * 64,
        request_digest=uuid.uuid4().hex + "0" * 32,
        input_artifact_refs="[]",
        configuration_revision="1",
        execution_bundle_digest="f" * 64,
        status=status,
        result_json=payload,
        result_digest=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    return operation


def _publish(db, store, run, operation, *, name, media_type, data):
    """Real published bytes for one output, recorded on the operation itself."""
    artifact_id = uuid.uuid4()
    sha = hashlib.sha256(data).hexdigest()
    reference = ArtifactRef(
        id=artifact_id,
        sha256=sha,
        size_bytes=len(data),
        media_type=media_type,
    )
    staged = store.stage(
        artifact_id,
        [data],
        reference,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
    )
    store.publish_file(staged, f"{artifact_id}/content")
    row = Artifact(
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        originating_run_id=run.id,
        originating_operation_id=operation.id,
        kind="analysis_output",
        media_type=media_type,
        display_name=name,
        size_bytes=len(data),
        sha256=sha,
        relative_storage_key=f"{artifact_id}/content",
        status="ready",
        source="tool",
    )
    db.add(row)
    db.flush()
    recorded = json.loads(operation.output_artifact_ids or "[]")
    operation.output_artifact_ids = json.dumps([*recorded, str(row.id)])
    db.flush()
    return row


def _criterion(kind_cls, criterion_id, binding, artifact_key, collection_override=None):
    """One criterion of ``kind_cls`` bound to the named lane artifact identity."""
    kind, collection = _CRITERION_KIND[kind_cls]
    if kind == "semantic":
        argument = {
            "question": "Does the published chart depict the supplied observations?"
        }
    elif collection_override is not None:
        argument = {collection: collection_override}
    elif artifact_key == "dependency" or artifact_key == "fabricated":
        argument = {collection: ("observations",)}
    else:
        argument = {collection: ("mean",)}
    return kind_cls(
        criterion_id=criterion_id,
        kind=kind,
        required=True,
        evidence_bindings=(binding,),
        **argument,
    )


def _lane(
    monkeypatch,
    tmp_path,
    *,
    store,
    criteria,
    dependency_criteria=None,
    render_claim=None,
    skip_dependency=False,
    fail_dependency=False,
):
    """Seed one v6 lane; ``criteria`` is a list of (kind class, artifact key).

    ``criteria`` entries build the render step's criteria; a prebuilt criterion
    object may be passed through as-is. ``dependency_criteria`` builds criteria
    for the fetch step itself, which is what makes a verified dependency path
    observable. ``render_claim`` is the model's own words about its step: the
    attempt records them, and only the backend's records decide a verdict.

    Artifact keys: ``own`` is render's published averages, ``chart`` render's
    published chart, ``dependency`` fetch's published inputs - a fresh
    identity nothing published when fetch was skipped - ``diagnostic`` the
    failure diagnostic a FAILED fetch operation really published, and
    ``fabricated`` an identity no record ever published.
    """
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"v6ver_{suffix}",
            email=f"v6ver_{suffix}@test",
            password_hash="x",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="v6-verification"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(run)
        db.flush()

        fetch_operation = None
        fetch_artifact = None
        if not skip_dependency:
            fetch_operation = _operation(
                db,
                run,
                user.id,
                logical_call_id="model:0:call:fetch",
                status="failed" if fail_dependency else "succeeded",
                result_json=(
                    {"exit_code": 1, "stderr": "chart write failed"}
                    if fail_dependency
                    else {"exit_code": 0, "stdout": "inputs staged"}
                ),
            )
            fetch_artifact = _publish(
                db,
                store,
                run,
                fetch_operation,
                name=(DIAGNOSTIC if fail_dependency else INPUTS),
                media_type="application/json",
                data=(DIAGNOSTIC_BYTES if fail_dependency else INPUT_BYTES),
            )

        render_operation = _operation(
            db,
            run,
            user.id,
            logical_call_id="model:0:call:render",
            result_json=(
                {"exit_code": 0, "stdout": render_claim}
                if render_claim
                else {"exit_code": 0, "stdout": "chart and averages written"}
            ),
        )
        averages = _publish(
            db,
            store,
            run,
            render_operation,
            name=AVERAGES,
            media_type="application/json",
            data=AVERAGE_BYTES,
        )
        chart = _publish(
            db,
            store,
            run,
            render_operation,
            name=CHART,
            media_type="image/png",
            data=CHART_BYTES,
        )

        identities = {"own": averages.id, "chart": chart.id}
        digests = {"own": averages.sha256, "chart": chart.sha256}
        dependency_key = "diagnostic" if fail_dependency else "dependency"
        identities[dependency_key] = fetch_artifact.id if fetch_artifact else uuid.uuid4()
        digests[dependency_key] = (
            fetch_artifact.sha256 if fetch_artifact else hashlib.sha256(INPUT_BYTES).hexdigest()
        )
        identities["fabricated"] = uuid.uuid4()
        digests["fabricated"] = hashlib.sha256(AVERAGE_BYTES).hexdigest()

        def _build(entries):
            built = []
            for index, entry in enumerate(entries):
                if isinstance(entry, tuple):
                    kind_cls, artifact_key = entry[0], entry[1]
                    override = entry[2] if len(entry) > 2 else None
                    binding = EvidenceBinding(
                        kind="artifact",
                        ref=identities[artifact_key],
                        expected_sha256=digests[artifact_key],
                    )
                    built.append(
                        _criterion(
                            kind_cls,
                            f"criterion-{index}",
                            binding,
                            artifact_key,
                            override,
                        )
                    )
                else:
                    built.append(entry)
            return built

        step_criteria = _build(criteria)
        dependency_step_criteria = _build(dependency_criteria or [])

        plan = TaskPlanV2(
            revision=1,
            goal="Chart the supplied observations and report their averages.",
            summary="Fetch the observations, then chart them and report averages.",
            steps=(
                TaskStepV2(
                    id="fetch",
                    title="Fetch the observations",
                    completion_criteria=tuple(dependency_step_criteria),
                ),
                TaskStepV2(
                    id="render",
                    title="Chart the observations and report averages",
                    dependencies=("fetch",),
                    completion_criteria=tuple(step_criteria),
                ),
            ),
        )
        plan_json = plan.model_dump_json()
        plan_digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan_digest,
        )
        db.add(task)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=run.id,
                revision=1,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        if fetch_operation is not None:
            db.add(
                TaskStepAttempt(
                    task_id=task.id,
                    run_id=run.id,
                    plan_revision=1,
                    step_id="fetch",
                    ordinal=1,
                    graph_version=6,
                    status=("failed" if fail_dependency else "succeeded"),
                    operation_id=fetch_operation.id,
                    result_digest=fetch_operation.result_digest,
                )
            )
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=run.id,
                plan_revision=1,
                step_id="render",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=render_operation.id,
                result_digest=render_operation.result_digest,
            )
        )
        if skip_dependency:
            task.skipped_steps_json = json.dumps(["fetch"])
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="v6-verification-worker",
            user_id=user.id,
        )
        return {
            "task_id": task.id,
            "run_id": run.id,
            "project_id": project.id,
            "conversation_id": conversation.id,
            "user_id": user.id,
            "claim": claim,
            "identities": identities,
            "plan": plan,
        }


def test_v6_verify_step_reports_criteria_honestly(monkeypatch, tmp_path):
    store = _store(monkeypatch, tmp_path)
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (RequiredKeysCriterion, "own"),
            (JsonShapeCriterion, "own"),
            (RequiredKeysCriterion, "dependency"),
        ],
    )
    own = lane["identities"]["own"]
    dependency = lane["identities"]["dependency"]

    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )

    assert report.step_id == "render"
    assert report.plan_revision == 1
    assert report.status == "passed"
    assert [outcome.status for outcome in report.outcomes] == ["passed", "passed", "passed"]
    assert report.outcomes[0].evidence_refs == (own,)
    assert report.outcomes[2].evidence_refs == (dependency,)
    assert set(report.evidence_refs) == {own, dependency}

    lane2 = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[(RequiredKeysCriterion, "own"), (RequiredKeysCriterion, "fabricated")],
    )
    with TestSessionLocal() as db:
        report2 = verify_step_v6(
            db, claim=lane2["claim"], task_id=lane2["task_id"], step_id="render"
        )
    assert report2.status == "needs_input"
    assert [outcome.status for outcome in report2.outcomes] == ["passed", "needs_input"]
    assert report2.outcomes[1].evidence_refs == ()
    assert set(report2.evidence_refs) == {lane2["identities"]["own"]}


def test_skipped_or_failed_dependency_cannot_supply_verified_input(monkeypatch, tmp_path):
    store = _store(monkeypatch, tmp_path)
    skipped = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        skip_dependency=True,
        criteria=[
            (RequiredKeysCriterion, "own"),
            (RequiredKeysCriterion, "dependency"),
        ],
    )
    with TestSessionLocal() as db:
        skip_report = verify_step_v6(
            db, claim=skipped["claim"], task_id=skipped["task_id"], step_id="render"
        )
    assert skip_report.status == "needs_input"
    assert [outcome.status for outcome in skip_report.outcomes] == ["passed", "needs_input"]

    failed = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        fail_dependency=True,
        criteria=[
            (RequiredKeysCriterion, "own"),
            (RequiredKeysCriterion, "diagnostic"),
        ],
    )
    diagnostic = failed["identities"]["diagnostic"]
    with TestSessionLocal() as db:
        fail_report = verify_step_v6(
            db, claim=failed["claim"], task_id=failed["task_id"], step_id="render"
        )
    assert fail_report.status == "needs_input"
    assert [outcome.status for outcome in fail_report.outcomes] == ["passed", "needs_input"]
    assert diagnostic not in fail_report.evidence_refs
    assert all(outcome.status != "passed" or outcome.criterion_id == "criterion-0" for outcome in fail_report.outcomes)


def test_v6_semantic_criterion_needs_input_without_method(monkeypatch, tmp_path):
    store = _store(monkeypatch, tmp_path)
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (SemanticCriterion, "chart"),
            (RequiredKeysCriterion, "own"),
        ],
    )
    chart = lane["identities"]["chart"]

    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )

    semantic, deterministic = report.outcomes
    assert semantic.status == "needs_input"
    assert semantic.evidence_refs == (chart,)
    assert deterministic.status == "passed"
    assert report.status == "needs_input"
    assert set(report.evidence_refs) == {chart, lane["identities"]["own"]}


def _v6_execution(lane):
    """The admitted v6 snapshot the task graph hands its verify edge."""
    from src.openship.runs.tasks.contracts import TaskContext
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import ProfileCatalog

    return ExecutionConfigV6(
        session_id=uuid.uuid4(),
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=lane["run_id"],
            project_id=lane["project_id"],
            conversation_id=lane["conversation_id"],
            initiator_id=lane["user_id"],
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Chart the supplied observations and report their averages.",
        ),
        profile_catalog=ProfileCatalog(schema_version=1, profiles={}),
        profile_catalog_digest=hashlib.sha256(b"v6-profile-catalog").hexdigest(),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=32,
            max_generation_attempts=64,
            max_output_tokens=4_000,
        ),
    )


def _verify_edge(lane, cursor):
    """One pass of the graph's real verify node for this v6 lane's step."""
    from types import SimpleNamespace

    from src.openship.runs.task_graph import build_task_graph
    from tests.conftest import TestSessionLocal

    graph = build_task_graph(
        None,
        None,
        lambda _state: SimpleNamespace(
            claim=lane["claim"], session_factory=TestSessionLocal
        ),
    )
    state = {
        "run_id": str(lane["run_id"]),
        "conversation_id": str(lane["conversation_id"]),
        "execution_configuration": _v6_execution(lane).model_dump_json(),
        "cursor": cursor,
    }
    return graph.builder.nodes["verify"].runnable.invoke(state)["cursor"]


def test_unsupported_required_check_is_unverified(monkeypatch, tmp_path):
    """A required criterion nothing can evaluate refuses completion, honestly."""
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from src.openship.runs.tasks.v6_contracts import completion_stop_v6
    from tests.conftest import TestSessionLocal

    store = _store(monkeypatch, tmp_path)
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[(SemanticCriterion, "chart"), (RequiredKeysCriterion, "fabricated")],
    )
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )
    assert report.status == "needs_input"
    assert [outcome.status for outcome in report.outcomes] == [
        "needs_input",
        "needs_input",
    ]

    stop = completion_stop_v6(
        plan=lane["plan"],
        step_id="render",
        report=report,
        verified_step_ids=(),
    )
    assert stop is not None, "an unsatisfiable required criterion blocks completion"
    assert stop.disposition == "blocked"
    assert stop.reason == "needs_input", "an honest blocker, never a fabricated kind"
    assert stop.reason != "uncertain"
    assert stop.criterion_id == "criterion-0"
    assert stop.step_id == "render"
    assert "criterion-0" in stop.message
    assert len(stop.message) <= 512

    cursor = _verify_edge(
        lane,
        {
            "action_step_id": "render",
            "verification_recorded": [],
            "verification_inspected": [],
        },
    )
    assert cursor["advance"] == "finish", "the edge never walks on to a completion"
    assert cursor["stopped"] == "blocked"
    assert "criterion-0" in cursor["awaiting"]
    assert "render" not in cursor["verification_recorded"]

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        settled = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert task.status != "completed", "completion is refused, never success"
    assert task.last_disposition != "uncertain", "no fabricated uncertainty either"
    assert len(settled) == 2, "the gate re-reads records: it never re-dispatched work"


def test_model_pass_cannot_override_backend_failure(monkeypatch, tmp_path):
    """The model's claim is evidence; the backend's failed criterion is authority."""
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from src.openship.runs.tasks.v6_contracts import completion_stop_v6
    from tests.conftest import TestSessionLocal

    store = _store(monkeypatch, tmp_path)
    claim_words = "the chart and every average are done, the task is complete"
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[(RequiredKeysCriterion, "own", ("median_total",))],
        render_claim=claim_words,
    )
    own = lane["identities"]["own"]
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )
    assert report.status == "failed"
    assert [outcome.status for outcome in report.outcomes] == ["failed"]

    stop = completion_stop_v6(
        plan=lane["plan"],
        step_id="render",
        report=report,
        verified_step_ids=("fetch",),
    )
    assert stop is not None, "a claimed pass cannot complete a disproved step"
    assert stop.disposition == "blocked"
    assert stop.reason != "uncertain"
    assert stop.criterion_id == "criterion-0"
    assert "criterion-0" in stop.message
    assert stop.evidence_refs == (own,), "the record's own bytes are the evidence"

    cursor = _verify_edge(
        lane,
        {
            "action_step_id": "render",
            "verification_recorded": ["fetch"],
            "verification_inspected": [],
        },
    )
    assert cursor["advance"] == "finish"
    assert cursor["stopped"] == "blocked"
    assert "criterion-0" in cursor["awaiting"]
    assert "render" not in cursor["verification_recorded"]

    with TestSessionLocal() as db:
        attempt = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="render")
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )[-1]
        operation = db.get(ToolOperation, attempt.operation_id)
        task = db.get(TaskRecord, lane["task_id"])
    assert attempt.status == "succeeded", "the claim stays recorded as evidence"
    assert claim_words in operation.result_json
    assert task.status != "completed", "and is never authority"


def test_v6_task_completes_only_with_all_required_criteria_passed(monkeypatch, tmp_path):
    """Completion needs every required criterion passed and every dependency verified."""
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.tasks.v6_contracts import completion_stop_v6
    from tests.conftest import TestSessionLocal

    store = _store(monkeypatch, tmp_path)
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (RequiredKeysCriterion, "own"),
            (RequiredKeysCriterion, "dependency"),
        ],
        dependency_criteria=[(RequiredKeysCriterion, "dependency")],
    )

    fetch_cursor = _verify_edge(
        lane,
        {
            "action_step_id": "fetch",
            "verification_recorded": [],
            "verification_inspected": [],
        },
    )
    assert fetch_cursor["verification_recorded"] == ["fetch"]
    assert "stopped" not in fetch_cursor

    render_cursor = _verify_edge(
        lane,
        {
            **fetch_cursor,
            "action_step_id": "render",
            "verification_recorded": fetch_cursor["verification_recorded"],
        },
    )
    assert render_cursor["verification_recorded"] == ["fetch", "render"]
    assert "stopped" not in render_cursor

    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )
        settled = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
    assert report.status == "passed"
    assert all(row.status == "succeeded" for row in settled)

    gate = completion_stop_v6(
        plan=lane["plan"],
        step_id="render",
        report=report,
        verified_step_ids=tuple(render_cursor["verification_recorded"]),
    )
    assert gate is None, "every required criterion passed and every dependency path verified"

    partial = completion_stop_v6(
        plan=lane["plan"],
        step_id="render",
        report=report,
        verified_step_ids=("render",),
    )
    assert partial is not None, "settled operations are not verified dependency paths"
    assert partial.step_id == "fetch"
    assert partial.criterion_id == "criterion-0"
    assert partial.reason == "needs_input"
    assert "fetch" in partial.message and "criterion-0" in partial.message
