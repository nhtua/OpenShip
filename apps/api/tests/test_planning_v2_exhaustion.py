"""Cause-preserving exhaustion-event emission and its zero-mint boundaries (19B).

Spec 7.1 (18F-N1) and 7.3 (18F-N3), acceptance property P16. Three facts are
pinned separately, each reached through the maintained routing doors only:

* A genuine v6 ledger fault is never swallowed as a foreign plan. The corrupt
  hard-cap carrier keeps its own ledger ``ValueError``, and a plan row that is
  neither a valid ``TaskPlanV2`` nor an explicitly foreign schema-1 ``TaskPlan``
  refuses through the maintained ``plan_invalid`` vocabulary. Either way the
  emitter mints NO event and no guessed payload, so the lane never reports a
  successful exhaustion emission.
* An explicitly foreign/unprojectable plan row still stops the lane and
  invents nothing: zero events and zero outbox notices, read back through the
  maintained ``Event``/``Outbox`` rows.
* The two zero-mint branches are REACHED, not approximated. The repeated-
  fingerprint stop carries its own ``repair_exhausted`` stop word - never the
  cycle-terminal ``allowance_exhausted`` one - while the same lane shape under
  its attempt ceiling still admits a repair. The stale assessment routes to the
  existing wait edge (``None``), contrasted in the same test against the
  undrifted lane shape, which does mint exactly one event.

The repeated-fingerprint leg stages the diagnostic report bytes through the
maintained ``LocalArtifactStore`` capture path (the same helper
``tests/test_task_verification_v6`` uses) because the exhaustion route reads an
attempt's PUBLISHED bytes, never a declared digest: the maintained
``_repair_exhaustion_lane`` seeds the diagnostic row without stored content,
so this leg re-binds that row's identity to the real staged bytes. No source-
reuse authority is added or widened here.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.contracts import PublishedToolResult, ToolFailure
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.execution.python_publication import (
    FailedPythonReportV1,
    decode_python_report,
    encode_python_report,
)
from src.openship.runs.models import Event, Outbox
from src.openship.runs.task_graph import _settled_failure_repair
from src.openship.runs.tasks.allowances import (
    HARD_CAP_CARRIER_KEY,
    TaskAllowanceRecord,
)
from src.openship.runs.tasks.contracts import TaskPlan
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
from src.openship.runs.tasks.repair import failure_fingerprint
from src.openship.runs.tasks.v6_contracts import TaskPlanV2
from src.openship.runs.tasks.verification import VerificationError
from src.openship.sandboxes.reports import PythonExecutionReportV1
from tests.conftest import TestSessionLocal
from tests.test_planning_v2_public_api import (
    _ATTEMPT_RESULT_DIGEST,
    _DIAGNOSTIC_DIGEST,
    _SOURCE_DIGEST,
    BASE_ALLOWANCE,
    _repair_exhaustion_lane,
)
from tests.test_python_failed_publication import _failed_report
from tests.test_task_verification_v6 import _store

STEP = "s1"


def _plan_row(db, task_id):
    return (
        db.query(TaskPlanRecord).filter_by(task_id=task_id, revision=1).one_or_none()
    )


def _attempts_on_step(db, task_id):
    return (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task_id, step_id=STEP)
        .order_by(TaskStepAttempt.ordinal)
        .all()
    )


def _exhaustion_mint(db, *, conversation_id, run_id) -> tuple[int, int]:
    """The landed moment and its outbox notice, through the maintained rows."""
    events = (
        db.query(Event)
        .filter_by(conversation_id=conversation_id)
        .filter(Event.type == "task.repair_exhausted", Event.run_id == run_id)
        .count()
    )
    notices = (
        db.query(Outbox)
        .filter_by(conversation_id=conversation_id)
        .filter(
            Outbox.destination == "event",
            Outbox.type == "task.repair_exhausted",
            Outbox.run_id == run_id,
        )
        .count()
    )
    return events, notices


def _corrupt_carrier_json() -> str:
    """The lane's base column with the versioned carrier bound to a non-map."""
    return json.dumps(
        {**BASE_ALLOWANCE, HARD_CAP_CARRIER_KEY: ["carrier-is-not-a-map"]},
        sort_keys=True,
    )


def _malformed_v6_plan_json() -> str:
    """A plan row that is neither ``TaskPlanV2`` nor a schema-1 ``TaskPlan``."""
    return json.dumps(
        {"revision": 1, "goal": "chart the supplied observations", "steps": [{"id": STEP}]}
    )


def _foreign_plan_json() -> str:
    """The explicitly foreign schema-1 plan shape the bounded-repair lanes seed."""
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.runs.tasks.contracts import TaskPlan, TaskStep

    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    return TaskPlan(
        revision=1,
        intent="Chart the supplied observations and report their averages.",
        steps=(
            TaskStep(
                id=STEP,
                intent="Chart the observations and report their averages.",
                capability=python_ref,
                completion_checks=("The chart and averages both exist.",),
            ),
        ),
        available_capabilities=(python_ref,),
        status="validated",
    ).model_dump_json()


def _admitted_source_artifact(db, attempt) -> Artifact:
    """The operation's admitted input artifact, read off its own binding."""
    operation = db.get(ToolOperation, attempt.operation_id)
    refs = json.loads(operation.input_artifact_refs)
    return db.get(Artifact, uuid.UUID(str(refs[0]["id"])))


def _published_report(db, attempt) -> PythonExecutionReportV1:
    """The report one settled attempt published as its failure evidence.

    Built from the maintained failed-report contract, bound to that attempt's
    own operation and ordinal plus the step's admitted input artifact: the
    evidence identity ``failure_fingerprint`` hashes (task, step, outcome,
    source digest, findings, evidence refs) is what two attempts of one step
    share, since it excludes the operation and the attempt ordinal.
    """
    plan = _plan_row(db, attempt.task_id)
    source = _admitted_source_artifact(db, attempt)
    return _failed_report().model_copy(
        update={
            "operation_id": attempt.operation_id,
            "run_id": attempt.run_id,
            "task_id": attempt.task_id,
            "plan_revision_id": plan.id,
            "step_id": STEP,
            "attempt": attempt.ordinal,
            "source_artifact_id": source.id,
            "source_digest": source.sha256,
            "evidence_refs": (f"artifact:{source.id}:{source.sha256}",),
        }
    )


def _published_evidence(db, attempt) -> bytes:
    """The retained report bytes the publication chain would store."""
    return encode_python_report(_published_report(db, attempt)).encode("utf-8")


def _stage_artifact_bytes(db, artifact, data: bytes) -> None:
    """Publish real bytes for one diagnostic artifact through the store door.

    The store verifies the staged stream against the declared digest before it
    links the file, and the row then carries exactly what was written, so the
    route's evidence read can only ever see bytes that still prove their own
    digest.
    """
    digest = hashlib.sha256(data).hexdigest()
    store = LocalArtifactStore(settings.artifact_root, settings.artifact_storage_id)
    reference = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=len(data),
        media_type="application/json",
    )
    staged = store.stage(
        artifact.id,
        [data],
        reference,
        project_id=artifact.project_id,
        conversation_id=artifact.conversation_id,
    )
    store.publish_file(staged, artifact.relative_storage_key)
    artifact.sha256 = digest
    artifact.size_bytes = len(data)
    artifact.status = "ready"
    db.flush()


def _next_operation(db, origin, *, ordinal):
    """The replayed attempt's own operation row: same capability, same inputs."""
    values = {
        column.name: getattr(origin, column.name)
        for column in ToolOperation.__table__.columns
        if column.name not in {"id", "logical_call_id"}
    }
    operation = ToolOperation(**values, logical_call_id=f"call-settled-{ordinal}")
    db.add(operation)
    db.flush()
    return operation


def test_exhaustion_rejects_corrupt_v6_carrier_without_silent_success():
    """A corrupt hard-cap carrier is a genuine v6 fault, never a foreign plan.

    The lane is the maintained exhaustion lane at its attempt ceiling, so the
    only remaining decision is the emission door. Reading the public summary
    through the ledger's own accessor fails closed there, and the emitter may
    not dress that up as "nothing to emit": the fault propagates with its own
    ledger identity, no moment lands, and the lane charged nothing.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1)
        task = lane["task"]
        row = db.get(TaskAllowanceRecord, task.id)
        row.base_json = _corrupt_carrier_json()
        consumed_before = row.consumed_json
        db.commit()
        minted = (
            lane["conversation"].id,
            lane["invocation"].claim.run_id,
        )
        assert _exhaustion_mint(db, conversation_id=minted[0], run_id=minted[1]) == (0, 0)
        with pytest.raises(ValueError, match="hard-cap carrier is corrupt") as refused:
            _settled_failure_repair(lane["invocation"], lane["published"])
        assert "persisted hard-cap carrier is corrupt" in str(refused.value)
        assert _exhaustion_mint(db, conversation_id=minted[0], run_id=minted[1]) == (0, 0)
        assert db.get(TaskAllowanceRecord, task.id).consumed_json == consumed_before


def test_exhaustion_rejects_invalid_v6_plan():
    """A plan row no maintained contract can read refuses, instead of emitting zero.

    The row is v6-shaped but incomplete: it is not a valid ``TaskPlanV2`` and
    it is not an explicitly foreign schema-1 ``TaskPlan``, so the emitter may
    not claim the lane is merely unprojectable. The maintained ``plan_invalid``
    reason surfaces, still with no moment and no payload of its own invention.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1)
        task = lane["task"]
        row = _plan_row(db, task.id)
        row.plan_json = _malformed_v6_plan_json()
        db.commit()
        # The row really is malformed for BOTH maintained contracts: this is
        # what separates it from the foreign-plan leg below.
        with pytest.raises(ValidationError):
            TaskPlanV2.model_validate_json(row.plan_json)
        with pytest.raises(ValidationError):
            TaskPlan.model_validate_json(row.plan_json)
        run_id = lane["invocation"].claim.run_id
        with pytest.raises(VerificationError) as refused:
            _settled_failure_repair(lane["invocation"], lane["published"])
        assert refused.value.code == "plan_invalid"
        assert refused.value.message == "the stored plan is not a valid v6 plan"
        assert (
            _exhaustion_mint(
                db, conversation_id=lane["conversation"].id, run_id=run_id
            )
            == (0, 0)
        )


def test_foreign_plan_does_not_invent_public_payload():
    """A plan the public v6 read cannot serve stops the lane and mints nothing.

    This is the explicitly foreign shape the bounded-repair lanes seed, so
    omitting a payload stays correct - and it stays the ONLY honest omission:
    the lane still stops with its maintained stop word and its own awaiting
    words, and neither an event nor its outbox notice appears.
    """
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=1, plan="v5")
        task = lane["task"]
        assert _plan_row(db, task.id).plan_json == _foreign_plan_json()
        route = _settled_failure_repair(lane["invocation"], lane["published"])
        assert route is not None
        assert route["stopped"] == "allowance_exhausted"
        assert route["next_action"] == "stop"
        assert (
            _exhaustion_mint(
                db,
                conversation_id=lane["conversation"].id,
                run_id=lane["invocation"].claim.run_id,
            )
            == (0, 0)
        )
        assert db.get(TaskAllowanceRecord, task.id).consumed_json == json.dumps(
            {}, sort_keys=True
        )


def test_repeated_fingerprint_stop_mints_no_exhaustion_event(tmp_path, monkeypatch):
    """Two settled failures publishing ONE fingerprint stop with no public moment.

    Both attempts sit inside the SAME active repair cycle below its pinned
    ``total_attempts``, so the cycle bound admits the next attempt and could
    mint nothing - the only stop available is 14C's no-progress one, and its
    evidence is the two published reports the store still proves.
    """
    _store(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        lane = _repair_exhaustion_lane(db, total_attempts=3)
        task = lane["task"]
        first = _attempts_on_step(db, task.id)[0]
        origin_operation = db.get(ToolOperation, first.operation_id)

        seeded_diagnostic = db.get(Artifact, first.diagnostic_artifact_id)
        seeded_diagnostic.relative_storage_key = f"repair/{seeded_diagnostic.id}/content"
        db.flush()
        _stage_artifact_bytes(db, seeded_diagnostic, _published_evidence(db, first))
        first.diagnostic_digest = seeded_diagnostic.sha256
        db.commit()

        replay = _next_operation(db, origin_operation, ordinal=first.ordinal + 1)
        diagnostic = Artifact(
            project_id=replay.project_id,
            conversation_id=replay.conversation_id,
            kind="upload",
            media_type="application/json",
            display_name=f"python-report-{replay.id}.json",
            size_bytes=24,
            sha256=_DIAGNOSTIC_DIGEST,
            relative_storage_key=f"repair/{replay.id}/content",
            source="generated",
            status="ready",
        )
        db.add(diagnostic)
        db.flush()
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id).one()
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=first.run_id,
                plan_revision=first.plan_revision,
                step_id=STEP,
                ordinal=first.ordinal + 1,
                graph_version=6,
                cycle_id=cycle.id,
                cycle_ordinal=cycle.ordinal,
                status="failed",
                operation_id=replay.id,
                diagnostic_artifact_id=diagnostic.id,
                input_digest=first.input_digest,
                result_digest=_ATTEMPT_RESULT_DIGEST,
                created_at=first.finished_at,
                finished_at=first.finished_at + timedelta(minutes=1),
            )
        )
        db.flush()
        repeat = _attempts_on_step(db, task.id)[-1]
        _stage_artifact_bytes(db, diagnostic, _published_evidence(db, repeat))
        repeat.diagnostic_digest = diagnostic.sha256
        db.commit()

        marks = {
            attempt.ordinal: failure_fingerprint(
                decode_python_report(_published_evidence(db, attempt).decode("utf-8")), ()
            )
            for attempt in _attempts_on_step(db, task.id)
        }
        assert len(set(marks.values())) == 1, "the two attempts did not publish one fingerprint"

        published = PublishedToolResult(
            operation_id=replay.id,
            status="failed",
            result=FailedPythonReportV1(
                schema_version=1,
                operation_id=replay.id,
                run_id=replay.run_id,
                task_id=task.id,
                step_id=STEP,
                attempt=first.ordinal + 1,
                outcome="python_exception",
                error_code="python_exception",
                completion_observed=True,
                exit_code=1,
                source_artifact_id=_admitted_source_artifact(db, repeat).id,
                source_digest=_SOURCE_DIGEST,
                exception_type="KeyError",
                exception_message="temperature",
                diagnostic_artifact_id=diagnostic.id,
                diagnostic_digest=diagnostic.sha256,
                report_digest=diagnostic.sha256,
                evidence_refs=(f"artifact:{diagnostic.id}:{diagnostic.sha256}",),
            ).model_dump(mode="json"),
            error=ToolFailure(
                code="python_exception",
                message="the step's python run raised the same way again",
            ),
        )
        route = _settled_failure_repair(lane["invocation"], published)
        assert route is not None
        assert route["stopped"] == "repair_exhausted", "the stop did not come from the pair"
        assert route["next_action"] == "stop"
        assert "same failure fingerprint" in route["awaiting"]
        assert (
            _exhaustion_mint(
                db,
                conversation_id=lane["conversation"].id,
                run_id=lane["invocation"].claim.run_id,
            )
            == (0, 0)
        )
        assert db.get(TaskAllowanceRecord, task.id).consumed_json == json.dumps(
            {}, sort_keys=True
        )


def test_stale_assessment_mints_no_exhaustion_event():
    """A lagging claim owns no repair decision at all: the wait edge keeps it.

    The attempt settled without binding its published report digest, so
    freshness refuses the claim before any exhaustion determination - and the
    same lane shape WITHOUT that drift does mint its one moment, which is how
    this pins the freshness branch rather than an earlier guard.
    """
    with TestSessionLocal() as db:
        drifted = _repair_exhaustion_lane(db, total_attempts=1)
        current = _repair_exhaustion_lane(db, total_attempts=1)
        stale_attempt = _attempts_on_step(db, drifted["task"].id)[0]
        stale_attempt.diagnostic_digest = None
        db.commit()

        stale_route = _settled_failure_repair(drifted["invocation"], drifted["published"])
        assert stale_route is None, "a lagging claim reached the repair decision"
        assert (
            _exhaustion_mint(
                db,
                conversation_id=drifted["conversation"].id,
                run_id=drifted["invocation"].claim.run_id,
            )
            == (0, 0)
        )

        fresh_route = _settled_failure_repair(current["invocation"], current["published"])
        assert fresh_route is not None
        assert fresh_route["stopped"] == "allowance_exhausted"
        assert (
            _exhaustion_mint(
                db,
                conversation_id=current["conversation"].id,
                run_id=current["invocation"].claim.run_id,
            )
            == (1, 1)
        )
