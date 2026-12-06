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
* A ``semantic`` criterion keeps the honesty floors: with an explicit question
  but NO reviewed predicate method its honest stage stays ``needs_input`` (citing
  its evidence, never a pass). The reviewed judge decides only its closed
  predicate set over the CITED published rows - uncited, oversized or
  undecidable input still abstains - and a cited contradiction ``fails``.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.contracts import CapabilityRef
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
    NumericValueCriterion,
    PlannedInput,
    RequiredKeysCriterion,
    RowCountCriterion,
    SemanticCriterion,
    StepOutputRef,
    TaskPlanV2,
    TaskStepV2,
)
from src.openship.runs.tasks.v6_verification import resolve_step_outputs, verify_step_v6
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


def _operation(
    db,
    run,
    user_id,
    *,
    status="succeeded",
    result_json,
    logical_call_id,
    capability_id="python_execute",
):
    """One committed operation with its own result identity."""
    payload = json.dumps(result_json)
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=user_id,
        logical_call_id=logical_call_id,
        capability_id=capability_id,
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


def _criterion(
    kind_cls,
    criterion_id,
    binding,
    artifact_key,
    collection_override=None,
    semantic=None,
):
    """One criterion of ``kind_cls`` bound to the named lane artifact identity.

    ``semantic`` replaces the argument set ONLY for the semantic arm - a
    prewritten dict carrying the reviewed predicate parameters - so a lane
    tuple can pin a ``semantic`` criterion that the reviewed judge carries.
    """
    kind, collection = _CRITERION_KIND[kind_cls]
    if kind == "semantic":
        argument = (
            semantic
            if semantic is not None
            else {"question": "Does the published chart depict the supplied observations?"}
        )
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
                    semantic = entry[3] if len(entry) > 3 else None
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
                            semantic,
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
            # The durable verdict ledger: a dependent's criterion may read the
            # producer's published bytes only once the producer carries a
            # current passing verdict at this plan revision.
            verified_steps_json=(
                json.dumps(["fetch"])
                if not skip_dependency and not fail_dependency
                else "[]"
            ),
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
        runtime_generation="v6-native-1",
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


CLAIM_WORDS = "wrote averages.json claiming mean 3.5 and chart.png from the observations"
OBSERVATION_CSV = "observations.csv"
OBSERVATION_CSV_BYTES = b"kind,value\nobs,1\nobs,2\nobs,3\n"


def test_v6_wrong_mean_journey_refuses_completion_and_keeps_repair_admissible(
    monkeypatch,
    tmp_path,
):
    """One real v6 attempt publishes a wrong-mean claim; the gate refuses completion.

    The E4/12D acceptance shape end to end: the step node charges before it
    dispatches (blocker 2's reservation sites are on the real ledger), the
    gateway commits a zero-exit operation whose averages and chart really
    are staged through the blocker-1 publication chain, and the committed
    attempt settles the ledger. The graph's own switch then routes to the
    verify edge on a v6 plan whose numeric criterion binds those published
    rows: ``verify_step_v6`` recomputes the inputs CSV mean (2.0) and the
    published averages claim 3.5, so the criterion is ``failed`` - the
    backend's recompute beats the model's words - and ``completion_stop_v6``
    refuses the completion with an honest bounded blocker naming the
    criterion. The walk never touches ``task.status`` (the durable v6
    completion write is a later unit's; this one pins the refusal), the
    attempt's charges are released exactly once, and one bounded repair
    dispatch (cycle attempt 2 of 2) stays admissible with no continuation
    grant.

    Session membership is the lane's own: a seeded ``ConversationSession``
    owns the claimed run, the state's ``ExecutionConfigV6`` names exactly
    that session, and step/dispatch/switch all run through
    ``_task_from_context``, which rejects a session snapshot that does not
    match the run - so this journey proves membership, unlike the 13C
    graph-level legs whose ``session_id`` was synthetic.
    """
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        WorkCharge,
        charge_dispatch_reservation,
        dispatch_reservation_key,
        settle_dispatch_reservations,
    )
    from src.openship.runs.tasks.models import (
        TaskPlanRecord,
        TaskRecord,
        TaskRepairCycle,
        TaskStepAttempt,
    )
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_model_turn,
        _lane_state,
        _LaneGateway,
        _v6_dispatch_lane,
        _v6_ledger,
    )

    store = _store(monkeypatch, tmp_path)
    lane = _v6_dispatch_lane(monkeypatch)
    probe: list[dict] = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )

    published: dict[str, tuple[uuid.UUID, str]] = {}

    class _PublishingLaneGateway(_LaneGateway):
        """The 12D lane gateway, but its zero-exit leg publishes typed rows."""

        async def _sandbox_leg(self, request):
            from src.openship.capabilities.contracts import (
                AuthorizationContext,
                PublishedToolResult,
                canonical_digest,
            )
            from src.openship.execution.admission import admit_operation
            from src.openship.runs.models import Run
            from tests.conftest import TestSessionLocal

            with TestSessionLocal() as db:
                probe.append(_v6_ledger(db, self.lane["task_id"]))
            authority = AuthorizationContext(
                principal_id=self.lane["user_id"],
                project_id=self.lane["project_id"],
                conversation_id=self.lane["conversation_id"],
                action="execute_tool",
                target_id=str(self.lane["run_id"]),
            )
            with TestSessionLocal() as db:
                operation = admit_operation(
                    db,
                    request["claim"],
                    authority,
                    request["logical_call_id"],
                    request["ref"],
                    request["arguments"],
                    request["inputs"],
                    request.get("task_step_context"),
                )
                run = db.get(Run, self.lane["run_id"])
                averages = _publish(
                    db, store, run, operation,
                    name=AVERAGES, media_type="application/json", data=AVERAGE_BYTES,
                )
                chart = _publish(
                    db, store, run, operation,
                    name=CHART, media_type="image/png", data=CHART_BYTES,
                )
                inputs = _publish(
                    db, store, run, operation,
                    name=OBSERVATION_CSV, media_type="text/plain", data=OBSERVATION_CSV_BYTES,
                )
                result = {"exit_code": 0, "outputs": [], "stdout": CLAIM_WORDS}
                operation.status = "succeeded"
                operation.result_json = json.dumps(result)
                operation.result_digest = canonical_digest(result)
                published.update(
                    averages=(averages.id, averages.sha256),
                    chart=(chart.id, chart.sha256),
                    inputs=(inputs.id, inputs.sha256),
                )
                self.operations.append(operation.id)
                published_result = PublishedToolResult(
                    operation_id=operation.id,
                    status="succeeded",
                    result=result,
                )
                db.commit()
            return published_result

    gateway = _PublishingLaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    # Blocker 2 on the real path: the provider call happens only after the
    # model-turn charge is a committed reservation row, and the sandbox call
    # only after the tool-call charge has joined it - nothing is settled
    # while any call is still outstanding.
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    model_key = dispatch_reservation_key("analyze", 1, "model_turn")
    tool_key = dispatch_reservation_key("analyze", 1, "tool_call")
    assert len(probe) == 2
    assert probe[0]["rows"] == [(model_key, {"steps": 1, "model_turns": 1})]
    assert probe[0]["consumed"] == {}
    assert probe[1]["rows"] == [
        (model_key, {"steps": 1, "model_turns": 1}),
        (tool_key, {"tool_calls": 1}),
    ]
    assert probe[1]["consumed"] == {}

    # The committed attempt settles the attempt's charges exactly once.
    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }, "the published zero-exit attempt released each charge once"
    assert settled["usage"] == {"steps": 1, "model_turns": 1, "tool_calls": 1}

    # The graph's own switch routes the committed step to the verify edge.
    switch_out = graph.builder.nodes["switch"].runnable.invoke(
        {**state, "cursor": dispatch_out["cursor"]}
    )
    assert switch_out["cursor"]["next_action"] == "verify"
    assert switch_out["cursor"]["action_step_id"] == "analyze"

    # The v6 plan record for this task: the durable v6 plan writer is a
    # later unit's (13C's first concern), so the fixture lands the revision
    # the verify edge gates against - seeded exactly as the 13B/13C lanes
    # seed it - and the criterion binds the artifact identities the dispatch
    # really published above.
    numeric_criterion = NumericValueCriterion(
        criterion_id="mean-check",
        kind="numeric_value",
        required=True,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=published["averages"][0],
                expected_sha256=published["averages"][1],
            ),
            EvidenceBinding(
                kind="artifact",
                ref=published["inputs"][0],
                expected_sha256=published["inputs"][1],
            ),
        ),
        json_path=("mean",),
        csv_artifact_ref=published["inputs"][0],
        csv_column="value",
        csv_operation="mean",
        equality_filters=(("kind", "obs"),),
        absolute_tolerance=0.25,
    )
    plan_v2 = TaskPlanV2(
        revision=2,
        goal="Chart the supplied observations and report their averages.",
        summary="One analyze step charts the observations and reports their averages.",
        steps=(
            TaskStepV2(
                id="analyze",
                title="Chart the observations and report their averages",
                completion_criteria=(numeric_criterion,),
            ),
        ),
    )
    plan_json = plan_v2.model_dump_json()
    plan_digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
    with TestSessionLocal() as db:
        db.add(
            TaskPlanRecord(
                task_id=lane["task_id"],
                run_id=lane["run_id"],
                revision=2,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        task = db.get(TaskRecord, lane["task_id"])
        task.current_revision = 2
        task.digest = plan_digest
        db.commit()

    # ``verify_step_v6`` is the independent authority: the published
    # averages (the model's claim) vs the backend's recompute of the
    # published inputs CSV - the claim never wins.
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="analyze"
        )
    assert report.plan_revision == 2
    assert report.status == "failed", "a zero-exit publication is not a pass"
    assert [(item.criterion_id, item.status) for item in report.outcomes] == [
        ("mean-check", "failed")
    ]
    assert report.outcomes[0].evidence_refs == (published["averages"][0],)
    assert "outside the reviewed numeric tolerance" in report.outcomes[0].explanation

    # The real verify node refuses the completion on that verdict, naming
    # the criterion with an honest bounded blocker (13C's edge).
    verify_out = graph.builder.nodes["verify"].runnable.invoke(
        {**state, "cursor": switch_out["cursor"]}
    )
    verdict = verify_out["cursor"]
    assert verdict["advance"] == "finish", "the walk stops; it never walks on to a completion"
    assert verdict["stopped"] == "blocked"
    assert "mean-check" in verdict["awaiting"], "the blocker names the criterion"
    assert "failed against the records" in verdict["awaiting"]
    assert len(verdict["awaiting"]) <= 512, "a bounded, honest blocker"
    assert "analyze" not in verdict["verification_recorded"], (
        "a failed verdict never records the step as verified"
    )
    assert verdict["verification_inspected"] == ["analyze"]

    # Session membership is the lane's own, and the refusal left the task
    # untouched: no durable completion, no fabricated uncertainty.
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        attempt = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .one()
        )
        plan_rows = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=lane["task_id"])
            .order_by(TaskPlanRecord.revision)
            .all()
        )
        session = db.get(ConversationSession, lane["session_id"])
        operation = db.get(ToolOperation, attempt.operation_id)
        cycle = (
            db.query(TaskRepairCycle)
            .filter_by(task_id=lane["task_id"], status="active")
            .one()
        )
    assert task.status != "completed", "the refused completion stays refused"
    assert task.last_disposition != "uncertain"
    assert attempt.status == "succeeded", "the claim survives as recorded evidence"
    assert CLAIM_WORDS in operation.result_json, "the claim is evidence, never authority"
    assert json.loads(operation.output_artifact_ids) == [
        str(published[name][0]) for name in ("averages", "chart", "inputs")
    ], "the zero-exit operation published the typed rows the criterion binds"
    assert [row.revision for row in plan_rows] == [1, 2]
    assert session.owner_run_id == lane["run_id"]
    assert session.epoch == lane["execution"].session_epoch
    assert lane["execution"].session_id == lane["session_id"], (
        "the state's ExecutionConfigV6 names the seeded session, not a "
        "synthetic identity as in the 13C graph-level legs"
    )

    # Exactly-once discipline holds under a replayed settlement site: the
    # row is gone, so the second release is a no-op and the tallies stay.
    with TestSessionLocal() as db:
        second_site = settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=1,
        )
        db.commit()
    assert second_site == {}, "the second settlement site finds no row: never twice"
    with TestSessionLocal() as db:
        after_second_site = _v6_ledger(db, lane["task_id"])
    assert after_second_site["consumed"] == settled["consumed"]

    # Task 14's precondition: one bounded repair dispatch (cycle attempt 2
    # of 2) is still admitted as new work, and admitting it grants nothing
    # else - the continuation count stays at the seeded one.
    with TestSessionLocal() as db:
        repair = charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=2,
            phase="model_turn",
            charge=WorkCharge(steps=1, model_turns=1),
        )
        db.commit()
    assert not repair.replayed, "the bounded repair dispatch is admitted"
    assert cycle.grant_id is None and cycle.total_attempts == 2, (
        "the repair fits the active cycle's two bound attempts; no grant widens it"
    )
    with TestSessionLocal() as db:
        allowance = db.get(TaskAllowanceRecord, lane["task_id"])
        repair_state = _v6_ledger(db, lane["task_id"])
    assert allowance.count == 1, "no continuation grant is implied by the refusal"
    assert repair_state["rows"] == [
        ("step:analyze:attempt:2:model_turn", {"model_turns": 1, "steps": 1})
    ], "only the one bounded repair reservation is open"
    assert _dispatch_consumed(repair_state["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }, "admitting the repair consumes nothing extra"


def test_semantic_criterion_needs_input_without_reviewed_method(monkeypatch, tmp_path):
    """Review Focus 5: cited evidence alone never turns an unjudged criterion
    into a pass - method-less and unsupported-variant semantics abstain.

    The reviewed judge carries a closed predicate set: a semantic criterion
    with cited published evidence but NO predicate method abstains to
    ``needs_input`` naming its cited evidence, and a criterion whose variant
    the judge cannot carry (``field_match`` naming fewer artifacts than it
    compares) abstains too - neither can ever be ``passed``, and the report
    never claims coverage.
    """
    store = _store(monkeypatch, tmp_path)
    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (SemanticCriterion, "chart"),
            (
                SemanticCriterion,
                "chart",
                None,
                {
                    "question": "Do the model's rows name exactly the observed countries?",
                    "predicate": "field_match",
                    "left_path": ("rows",),
                    "right_column": "name",
                },
            ),
            (JsonShapeCriterion, "own"),
        ],
    )
    chart = lane["identities"]["chart"]
    own = lane["identities"]["own"]

    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )

    assert [outcome.criterion_id for outcome in report.outcomes] == [
        "criterion-0",
        "criterion-1",
        "criterion-2",
    ]
    assert [outcome.status for outcome in report.outcomes] == [
        "needs_input",
        "needs_input",
        "passed",
    ]
    abstained, unsupported, deterministic = report.outcomes
    assert abstained.evidence_refs == (chart,), "the cited evidence stays named"
    assert unsupported.evidence_refs == (chart,)
    assert deterministic.evidence_refs == (own,)
    assert "no reviewed predicate method" in abstained.explanation
    assert "field_match compares exactly two cited artifacts" in unsupported.explanation
    assert report.status == "needs_input"
    assert report.status != "passed", "a criterion without a judge can never pass"
    assert all(
        outcome.status != "passed"
        for outcome in report.outcomes
        if outcome.criterion_id in {"criterion-0", "criterion-1"}
    )


def test_reviewed_semantic_judge_cites_evidence_only(monkeypatch, tmp_path):
    """The reviewed judge: closed predicates over CITED rows decide, all else
    abstains - never a guess.

    Lane legs first (real published rows through the blocker-1 chain): a
    supported predicate over the cited published inputs decides ``passed``
    and its contradicting twin decides ``failed``, each citing exactly the
    artifact the criterion cited. A criterion citing an identity nothing
    published abstains even though other pool rows could answer it - the
    judge consults ONLY what was cited and cites nothing else. Oversized
    evidence abstains too. Unit legs then pin the rest of the closed
    predicate set (``equal_normalized``, ``set_inclusion``, ``field_match``,
    ``numeric_agree``) over evidence mappings - the same pure-evaluator
    discipline ``test_task_goal_checks`` pins for the other arms.
    """
    from src.openship.runs.tasks.checks import evaluate_criterion

    store = _store(monkeypatch, tmp_path)

    lane = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (
                SemanticCriterion,
                "dependency",
                None,
                {
                    "question": "Is observation 2 among the published inputs?",
                    "predicate": "contains",
                    "left_path": ("observations",),
                    "expected_values": ("2",),
                },
            ),
            (
                SemanticCriterion,
                "dependency",
                None,
                {
                    "question": "Is observation 7 among the published inputs?",
                    "predicate": "contains",
                    "left_path": ("observations",),
                    "expected_values": ("7",),
                },
            ),
            (RequiredKeysCriterion, "own", ("mean",)),
        ],
    )
    dependency = lane["identities"]["dependency"]
    own = lane["identities"]["own"]
    with TestSessionLocal() as db:
        report = verify_step_v6(
            db, claim=lane["claim"], task_id=lane["task_id"], step_id="render"
        )
    assert [outcome.status for outcome in report.outcomes] == [
        "passed",
        "failed",
        "passed",
    ]
    assert report.outcomes[0].evidence_refs == (dependency,)
    assert report.outcomes[1].evidence_refs == (dependency,)
    assert report.outcomes[2].evidence_refs == (own,)
    assert set(report.evidence_refs) == {dependency, own}
    assert report.status == "failed", "a cited-row contradiction fails, never abstains"

    uncited = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (
                SemanticCriterion,
                "fabricated",
                None,
                {
                    "question": "Does the cited averages name the value 3.5?",
                    "predicate": "contains",
                    "left_path": ("mean",),
                    "expected_values": ("3.5",),
                },
            ),
        ],
    )
    with TestSessionLocal() as db:
        uncited_report = verify_step_v6(
            db,
            claim=uncited["claim"],
            task_id=uncited["task_id"],
            step_id="render",
        )
    assert uncited_report.status == "needs_input"
    assert uncited_report.outcomes[0].status == "needs_input"
    assert uncited_report.outcomes[0].evidence_refs == ()
    assert uncited_report.evidence_refs == (), (
        "the judge cites only what the criterion cited - the published rows "
        "that could have answered it stay unconsulted"
    )

    oversized = _lane(
        monkeypatch,
        tmp_path,
        store=store,
        criteria=[
            (
                SemanticCriterion,
                "own",
                None,
                {
                    "question": "Does the published averages name the value 3.5?",
                    "predicate": "contains",
                    "left_path": ("mean",),
                    "expected_values": ("3.5",),
                },
            ),
        ],
    )
    default_upload_bytes = settings.artifact_upload_max_bytes
    monkeypatch.setattr(settings, "artifact_upload_max_bytes", 8)
    with TestSessionLocal() as db:
        oversized_report = verify_step_v6(
            db,
            claim=oversized["claim"],
            task_id=oversized["task_id"],
            step_id="render",
        )
    assert [outcome.status for outcome in oversized_report.outcomes] == ["needs_input"]
    assert "exceeds the admitted artifact byte limit" in oversized_report.outcomes[0].explanation
    assert oversized_report.status == "needs_input"
    monkeypatch.setattr(settings, "artifact_upload_max_bytes", default_upload_bytes)

    left_ref, right_ref = uuid.uuid4(), uuid.uuid4()
    left, right = b'{"country": " NORTH  America "}', b'{"country": "north america"}'
    check = SemanticCriterion(
        criterion_id="name-agreement",
        kind="semantic",
        required=True,
        question="Do the two published rows name the same country?",
        predicate="equal_normalized",
        left_path=("country",),
        right_path=("country",),
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=left_ref,
                expected_sha256=hashlib.sha256(left).hexdigest(),
            ),
            EvidenceBinding(
                kind="artifact",
                ref=right_ref,
                expected_sha256=hashlib.sha256(right).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence={left_ref: left, right_ref: right})
    assert result.status == "passed", "normalized text agreement decides"
    assert set(result.evidence_refs) == {left_ref, right_ref}

    table_ref = uuid.uuid4()
    table = b"country\nAlger\nBenin\n"
    check = SemanticCriterion(
        criterion_id="name-set",
        kind="semantic",
        required=True,
        question="Does the cited column contain exactly the listed names?",
        predicate="set_inclusion",
        column="country",
        expected_values=("ALGER", "benin", "Benin"),
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=table_ref,
                expected_sha256=hashlib.sha256(table).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence={table_ref: table})
    assert result.status == "passed", "normalized inclusion decides"
    assert result.evidence_refs == (table_ref,)

    claimed_ref, observed_ref = uuid.uuid4(), uuid.uuid4()
    claimed = b'{"rows": ["Alger", "Benin", " Chad"]}'
    observed = b"name\nalgeria\nbenin\n"
    check = SemanticCriterion(
        criterion_id="row-agreement",
        kind="semantic",
        required=True,
        question="Do the model's rows name exactly the observed countries?",
        predicate="field_match",
        left_path=("rows",),
        right_column="name",
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=claimed_ref,
                expected_sha256=hashlib.sha256(claimed).hexdigest(),
            ),
            EvidenceBinding(
                kind="artifact",
                ref=observed_ref,
                expected_sha256=hashlib.sha256(observed).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence={claimed_ref: claimed, observed_ref: observed})
    assert result.status == "failed", "a cited row disagreement fails, never abstains"
    assert set(result.evidence_refs) == {claimed_ref, observed_ref}

    numeric_ref = uuid.uuid4()
    numeric = b'{"mean": 3.4996}'
    check = SemanticCriterion(
        criterion_id="mean-agreement",
        kind="semantic",
        required=True,
        question="Do the two published means agree within the reviewed tolerance?",
        predicate="numeric_agree",
        left_path=("mean",),
        right_path=("mean",),
        absolute_tolerance=0.0005,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=left_ref,
                expected_sha256=hashlib.sha256(left).hexdigest(),
            ),
            EvidenceBinding(
                kind="artifact",
                ref=numeric_ref,
                expected_sha256=hashlib.sha256(numeric).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence={left_ref: left, numeric_ref: numeric})
    assert result.status == "needs_input", "the cited field is not a number to agree on"
    assert "does not contain the reviewed path" in result.explanation
    assert result.evidence_refs == (left_ref,)

    near_ref, far_ref = uuid.uuid4(), uuid.uuid4()
    near, far = b'{"mean": 3.4996}', b'{"mean": 3.5011}'
    evidence = {left_ref: b'{"mean": 3.5}', near_ref: near, far_ref: far}
    check = SemanticCriterion(
        criterion_id="mean-agreement",
        kind="semantic",
        required=True,
        question="Do the two published means agree within the reviewed tolerance?",
        predicate="numeric_agree",
        left_path=("mean",),
        right_path=("mean",),
        absolute_tolerance=0.0005,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=left_ref,
                expected_sha256=hashlib.sha256(evidence[left_ref]).hexdigest(),
            ),
            EvidenceBinding(
                kind="artifact",
                ref=near_ref,
                expected_sha256=hashlib.sha256(near).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "passed", "agreement within the reviewed tolerance decides"
    assert set(result.evidence_refs) == {left_ref, near_ref}

    check = SemanticCriterion(
        criterion_id="mean-disagreement",
        kind="semantic",
        required=True,
        question="Do the two published means agree within the reviewed tolerance?",
        predicate="numeric_agree",
        left_path=("mean",),
        right_path=("mean",),
        absolute_tolerance=0.0005,
        evidence_bindings=(
            EvidenceBinding(
                kind="artifact",
                ref=left_ref,
                expected_sha256=hashlib.sha256(evidence[left_ref]).hexdigest(),
            ),
            EvidenceBinding(
                kind="artifact",
                ref=far_ref,
                expected_sha256=hashlib.sha256(far).hexdigest(),
            ),
        ),
    )
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "failed", "beyond the tolerance the cited numbers disagree"
    assert set(result.evidence_refs) == {left_ref, far_ref}


def _seed_download_plan_lane(
    db,
    store,
    *,
    artifacts: list[tuple[str, bytes]],
    declared_aliases: tuple[str, ...],
    bound_alias: str,
):
    """Seed a download_file -> workspace_read_file v6 lane for step_output alias tests."""
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f"v6dl_{suffix}",
        email=f"v6dl_{suffix}@test",
        password_hash="x",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=suffix)
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="v6-download-alias"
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

    download_op = _operation(
        db,
        run,
        user.id,
        capability_id="download_file",
        logical_call_id="model:0:call:download",
        result_json={"name": artifacts[0][0], "format": "csv"},
    )
    published = [
        _publish(
            db,
            store,
            run,
            download_op,
            name=name,
            media_type="text/plain",
            data=data,
        )
        for name, data in artifacts
    ]
    read_op = _operation(
        db,
        run,
        user.id,
        capability_id="workspace_read_file",
        logical_call_id="model:0:call:read",
        result_json={"name": artifacts[0][0], "rows": 2},
    )

    selector = StepOutputRef(step_id="download_cars", alias=bound_alias)
    self_check = RowCountCriterion(
        criterion_id="cars-row-count",
        kind="row_count",
        required=True,
        minimum=2,
        maximum=3,
        evidence_bindings=(EvidenceBinding(kind="step_output", selector=selector),),
    )
    downstream_check = SemanticCriterion(
        criterion_id="downstream-cars-makes",
        kind="semantic",
        required=True,
        question="Does the downloaded CSV list toyota and honda makes?",
        predicate="set_inclusion",
        column="make",
        expected_values=("toyota", "honda"),
        evidence_bindings=(EvidenceBinding(kind="step_output", selector=selector),),
    )
    plan = TaskPlanV2(
        revision=1,
        goal="Download cars.csv and read it.",
        summary="Download cars.csv, then read it in the workspace.",
        steps=(
            TaskStepV2(
                id="download_cars",
                title="Download cars.csv",
                capability=CapabilityRef(
                    id="download_file",
                    version="1.0.0",
                    manifest_digest="b" * 64,
                ),
                output_aliases=declared_aliases,
                completion_criteria=(self_check,),
            ),
            TaskStepV2(
                id="read_cars",
                title="Read cars.csv",
                capability=CapabilityRef(
                    id="workspace_read_file",
                    version="1.0.0",
                    manifest_digest="b" * 64,
                ),
                dependencies=("download_cars",),
                input_bindings=(
                    PlannedInput(
                        binding_id=uuid.uuid4(),
                        kind="step_output",
                        selector=selector,
                    ),
                ),
                output_aliases=("cars_table",),
                completion_criteria=(downstream_check,),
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
        verified_steps_json="[]",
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
    db.add(
        TaskStepAttempt(
            task_id=task.id,
            run_id=run.id,
            plan_revision=1,
            step_id="download_cars",
            ordinal=1,
            graph_version=6,
            status="succeeded",
            operation_id=download_op.id,
            result_digest=download_op.result_digest,
        )
    )
    db.add(
        TaskStepAttempt(
            task_id=task.id,
            run_id=run.id,
            plan_revision=1,
            step_id="read_cars",
            ordinal=1,
            graph_version=6,
            status="succeeded",
            operation_id=read_op.id,
            result_digest=read_op.result_digest,
        )
    )
    db.commit()
    claim = Claim(
        run_id=run.id,
        fence=1,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="v6-download-alias-worker",
        user_id=user.id,
    )
    return task, plan, claim, published


def test_download_file_single_output_alias_resolves_self_and_downstream(
    monkeypatch, tmp_path
):
    """A single download_file artifact resolves its single declared logical output_alias."""
    store = _store(monkeypatch, tmp_path)
    cars_bytes = b"make,model\ntoyota,corolla\nhonda,civic\n"

    with TestSessionLocal() as db:
        task, plan, claim, published = _seed_download_plan_lane(
            db,
            store,
            artifacts=[("cars.csv", cars_bytes)],
            declared_aliases=("cars_csv",),
            bound_alias="cars_csv",
        )
        cars_artifact = published[0]

        self_report = verify_step_v6(
            db, claim=claim, task_id=task.id, step_id="download_cars"
        )
        assert self_report.outcomes[0].evidence_refs == (cars_artifact.id,)
        assert "CSV has 3 records" in self_report.outcomes[0].explanation
        assert "bound evidence is missing" not in self_report.outcomes[0].explanation

        task.verified_steps_json = json.dumps(["download_cars"])
        db.commit()

        resolved = resolve_step_outputs(
            db,
            task=task,
            task_id=task.id,
            plan=plan,
            step=plan.steps[1],
            skipped=set(),
            verified={"download_cars"},
            pool={},
        )
        assert resolved["selectors"][("download_cars", "cars_csv")] == cars_artifact.id
        assert resolved["selectors"][("download_cars", "cars.csv")] == cars_artifact.id
        assert resolved["evidence"][cars_artifact.id] == cars_bytes

        downstream_report = verify_step_v6(
            db, claim=claim, task_id=task.id, step_id="read_cars"
        )
        assert downstream_report.status == "passed"
        assert [outcome.status for outcome in downstream_report.outcomes] == ["passed"]
        assert downstream_report.outcomes[0].evidence_refs == (cars_artifact.id,)


def test_download_file_alias_resolution_fails_closed_on_ambiguity(
    monkeypatch, tmp_path
):
    """Multiple artifacts or multiple aliases stay needs_input without display_name match."""
    store = _store(monkeypatch, tmp_path)
    cars_bytes = b"make,model\ntoyota,corolla\nhonda,civic\n"
    trucks_bytes = b"make,model\nford,f150\nram,1500\n"

    with TestSessionLocal() as db:
        multi_artifact_task, multi_artifact_plan, multi_artifact_claim, _ = (
            _seed_download_plan_lane(
                db,
                store,
                artifacts=[("cars.csv", cars_bytes), ("trucks.csv", trucks_bytes)],
                declared_aliases=("cars_csv",),
                bound_alias="cars_csv",
            )
        )
        multi_artifact_report = verify_step_v6(
            db,
            claim=multi_artifact_claim,
            task_id=multi_artifact_task.id,
            step_id="download_cars",
        )
        assert multi_artifact_report.status == "needs_input"
        assert [outcome.status for outcome in multi_artifact_report.outcomes] == [
            "needs_input"
        ]
        assert multi_artifact_report.outcomes[0].evidence_refs == ()
        assert "bound evidence is missing" in multi_artifact_report.outcomes[0].explanation
        multi_resolved = resolve_step_outputs(
            db,
            task=multi_artifact_task,
            task_id=multi_artifact_task.id,
            plan=multi_artifact_plan,
            step=multi_artifact_plan.steps[1],
            skipped=set(),
            verified={"download_cars"},
            pool={},
        )
        assert ("download_cars", "cars_csv") not in multi_resolved["selectors"]

    with TestSessionLocal() as db:
        multi_alias_task, multi_alias_plan, multi_alias_claim, _ = (
            _seed_download_plan_lane(
                db,
                store,
                artifacts=[("cars.csv", cars_bytes)],
                declared_aliases=("cars_csv", "backup_csv"),
                bound_alias="cars_csv",
            )
        )
        multi_alias_report = verify_step_v6(
            db,
            claim=multi_alias_claim,
            task_id=multi_alias_task.id,
            step_id="download_cars",
        )
        assert multi_alias_report.status == "needs_input"
        assert [outcome.status for outcome in multi_alias_report.outcomes] == [
            "needs_input"
        ]
        assert multi_alias_report.outcomes[0].evidence_refs == ()
        assert "bound evidence is missing" in multi_alias_report.outcomes[0].explanation
        multi_alias_resolved = resolve_step_outputs(
            db,
            task=multi_alias_task,
            task_id=multi_alias_task.id,
            plan=multi_alias_plan,
            step=multi_alias_plan.steps[1],
            skipped=set(),
            verified={"download_cars"},
            pool={},
        )
        assert ("download_cars", "cars_csv") not in multi_alias_resolved["selectors"]
