"""Unit tests for Task 5 — Slice 5A (contracts, extracted repair helpers,
TaskPlanV2 revision classification, bounded envelope correction & refusal codes).
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import get_args

import pytest

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.providers.contracts import (
    ProviderTurnResult,
    RunLimits,
    RunModelConfig,
)
from src.openship.providers.errors import ProviderError
from src.openship.runs.models import Event, Run
from src.openship.runs.nodes.interpretation import (
    build_nodes as build_interpretation_nodes,
)
from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
from src.openship.runs.sessions.context import StagePurpose
from src.openship.runs.sessions.evidence import (
    EvidenceCatalog,
    EvidenceRef,
    _catalog_digest,
    render_stage_prompt,
)
from src.openship.runs.sessions.models import SessionStageRecord
from src.openship.runs.sessions.runtime import SessionRuntime
from src.openship.runs.sessions.state import (
    ConversationEntry,
    EntryProvenance,
    ExecutionCursor,
)
from src.openship.runs.tasks.models import (
    TaskRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
from src.openship.runs.tasks.repair import (
    assessment_is_current_for_claim,
    failure_fingerprint,
    no_progress_signature,
)
from src.openship.runs.tasks.routing import classify_revision, partition_revision_steps
from src.openship.runs.tasks.v6_contracts import (
    EvidenceBinding,
    JsonShapeCriterion,
    PlannedInput,
    RepairDisposition,
    SettledFailure,
    StepOutputRef,
    TaskAttemptV2,
    TaskPlanV2,
    TaskProgressV2,
    TaskStepV2,
)
from src.openship.sandboxes.contracts import ExecutionRequest, RuntimeRequirements
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
    PythonProcessObservationV1,
    bind_python_execution_report,
)
from src.openship.sandboxes.source_versions import SourceVersion
from tests.conftest import TestSessionLocal
from tests.test_planning_v2_public_api import _repair_exhaustion_lane
from tests.test_v6_native_plan import _lane


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _cap_ref(capability_id: str) -> CapabilityRef:
    manifest = next(item for item in list_capability_manifests() if item.id == capability_id)
    return CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )


def _v2_plan(
    *,
    task_id: uuid.UUID | None = None,
    revision: int = 1,
    goal: str = "Compute the mean wage and write result.json",
    steps: tuple[TaskStepV2, ...],
) -> TaskPlanV2:
    return TaskPlanV2(
        schema_version=2,
        task_id=task_id or uuid.uuid4(),
        revision=revision,
        goal=goal,
        summary="Plan summary",
        constraints=(),
        steps=steps,
    )


def _v2_step(
    step_id: str,
    *,
    capability_id: str | None = "python_execute",
    profile_id: str | None = "standard",
    dependencies: tuple[str, ...] = (),
    input_bindings: tuple[PlannedInput, ...] = (),
    output_aliases: tuple[str, ...] = ("result.json",),
    title: str | None = None,
) -> TaskStepV2:
    cap = _cap_ref(capability_id) if capability_id is not None else None
    criterion_binding = (
        EvidenceBinding(
            kind="step_output",
            selector=StepOutputRef(step_id=step_id, alias=output_aliases[0]),
        )
        if capability_id is not None and output_aliases
        else EvidenceBinding(kind="artifact", ref=uuid.uuid4(), expected_sha256=_digest("art"))
    )
    return TaskStepV2(
        id=step_id,
        title=title or f"Run {step_id}",
        dependencies=dependencies,
        capability=cap,
        profile_id=profile_id if cap is not None else None,
        input_bindings=input_bindings,
        output_aliases=output_aliases if cap is not None else (),
        completion_criteria=(
            JsonShapeCriterion(
                criterion_id=f"check-{step_id}",
                kind="json_shape",
                required=True,
                required_keys=("mean",),
                evidence_bindings=(criterion_binding,),
            ),
        ),
    )


def _python_report(
    *,
    task_id: uuid.UUID,
    step_id: str = "compute",
    source_bytes: bytes = b"print(row['wage'])\n",
    operation_id: uuid.UUID | None = None,
    attempt: int = 1,
    outcome: str = "python_exception",
    exit_code: int | None = 1,
    completion_observed: bool = True,
    diagnostics_available: bool = True,
    exception_type: str | None = "KeyError",
    exception_message: str | None = "'wage'",
    source_line: int | None = 4,
    stderr: str | None = None,
) -> PythonExecutionReportV1:
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    return PythonExecutionReportV1(
        schema_version=1,
        operation_id=operation_id or uuid.uuid4(),
        run_id=uuid.uuid4(),
        task_id=task_id,
        plan_revision_id=uuid.uuid4(),
        step_id=step_id,
        attempt=attempt,
        source_artifact_id=uuid.uuid4(),
        source_digest=source_sha,
        outcome=outcome,
        infrastructure_reason=(
            "output_evidence_unavailable" if outcome == "infrastructure_failed" else None
        ),
        completion_observed=completion_observed,
        exit_code=exit_code,
        diagnostics=DiagnosticSummaryV1(
            stdout="",
            stderr=(
                ""
                if not diagnostics_available
                else (
                    stderr
                    if stderr is not None
                    else f'File "/tmp/run_{attempt}.py", line {source_line or 1}\n{exception_type}: {exception_message}'
                )
            ),
            diagnostics_available=diagnostics_available,
            exception_type=exception_type if diagnostics_available else None,
            exception_message=exception_message if diagnostics_available else None,
            source_line=source_line if diagnostics_available else None,
        ),
    )


def test_execution_cursor_and_stage_purpose_contracts():
    assert {"assess", "synthesize"} <= set(get_args(StagePurpose))

    cursor = ExecutionCursor(
        run_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        plan_revision=2,
        step_id="compute",
        attempt=1,
        stage_key="k" * 64,
        decision_id=uuid.uuid4(),
        stage="assess_next",
        stage_input_ref="r" * 64,
    )
    round_tripped = ExecutionCursor.model_validate_json(cursor.model_dump_json())
    assert round_tripped == cursor

    msg_id = uuid.uuid4()
    msg_ref = EvidenceRef(kind="message", id=msg_id, text="Compute mean wage")
    cat_payload = {
        "session_id": uuid.uuid4(),
        "run_id": uuid.uuid4(),
        "admitted_message_ids": (msg_id,),
        "message_refs": (msg_ref,),
        "artifact_refs": (),
        "result_refs": (),
    }
    catalog = EvidenceCatalog(
        **cat_payload,
        digest=_catalog_digest(
            {
                "session_id": str(cat_payload["session_id"]),
                "run_id": str(cat_payload["run_id"]),
                "admitted_message_ids": [str(msg_id)],
                "message_refs": [msg_ref.model_dump(mode="json")],
                "artifact_refs": [],
                "result_refs": [],
            }
        ),
    )
    assess_prompt = render_stage_prompt(catalog, purpose="assess").prompt
    synth_prompt = render_stage_prompt(catalog, purpose="synthesize").prompt
    assert "assess" in assess_prompt.lower()
    assert "synthesize" in synth_prompt.lower()
    assert assess_prompt != synth_prompt


def test_repair_disposition_covers_all_v6_actions_and_refuse_compat():
    for action in (
        "revise",
        "needs_input",
        "repair_exhausted",
        "repeated_failure_pair",
        "allowance_wait",
        "blocked",
        "uncertain",
    ):
        disposition = RepairDisposition(
            action=action,
            step_id="compute",
            dimension="tool_calls" if action == "allowance_wait" else None,
            blocker="task" if action == "allowance_wait" else None,
            message=f"Disposition {action} in tool_calls dimension",
        )
        assert disposition.action == action

    compat_refuse = RepairDisposition(
        action="refuse",
        reason="allowance_exhausted",
        blocker="task",
        dimension="tool_calls",
        message="Blocked on tool_calls",
    )
    assert compat_refuse.action == "refuse"

    with pytest.raises(ValueError):
        RepairDisposition(action="refuse", blocker=None, dimension="tool_calls", message="tool_calls")

    repair = RepairDisposition(
        action="repair",
        step_id="compute",
        next_ordinal=2,
        message="Retry compute",
    )
    assert repair.next_ordinal == 2


def test_no_progress_signature_matches_distinct_sources_and_rejects_unavailable():
    task_id = uuid.uuid4()
    input_sha = _digest("input-csv-v1")
    report_a = _python_report(
        task_id=task_id,
        source_bytes=b"data = {}\nprint(data['wage'])\n",
        attempt=1,
        source_line=2,
        stderr='Traceback (most recent call last):\n  File "/sandbox/a.py", line 2\nKeyError: \'wage\'',
    )
    report_b = _python_report(
        task_id=task_id,
        source_bytes=b"rows = []\nval = {}['wage']\n# different source\n",
        attempt=2,
        source_line=9,
        stderr='Traceback (most recent call last):\n  File "/sandbox/b.py", line 9\nKeyError: \'wage\'',
    )

    assert failure_fingerprint(report_a, ()) != failure_fingerprint(report_b, ())
    sig_a = no_progress_signature(report_a, input_digests=(input_sha,))
    sig_b = no_progress_signature(report_b, input_digests=(input_sha,))
    assert sig_a is not None
    assert sig_a == sig_b

    # Different input digest or exception message must NOT match
    assert no_progress_signature(report_a, input_digests=(_digest("input-csv-v2"),)) != sig_a
    report_c = _python_report(
        task_id=task_id,
        source_bytes=b"print({}['salary'])\n",
        exception_message="'salary'",
    )
    assert no_progress_signature(report_c, input_digests=(input_sha,)) != sig_a

    # Missing/unavailable diagnostics or uncertain outcome must return None
    unavailable = _python_report(
        task_id=task_id,
        outcome="process_failed",
        exit_code=2,
        diagnostics_available=False,
    )
    assert no_progress_signature(unavailable, input_digests=(input_sha,)) is None
    missing_type = _python_report(
        task_id=task_id,
        exception_type=None,
        exception_message=None,
    )
    assert no_progress_signature(missing_type, input_digests=(input_sha,)) is None
    uncertain = _python_report(
        task_id=task_id,
        outcome="execution_uncertain",
        exit_code=None,
        completion_observed=False,
    )
    assert no_progress_signature(uncertain, input_digests=(input_sha,)) is None


def test_assessment_is_current_for_claim_canonical_plan_and_evidence_digest():
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    plan_digest = _digest("canonical-plan-v1")
    source_digest = _digest("source-v1")
    evidence_digest = _digest("evidence-v1")
    report_digest = _digest("report-v1")
    check_digest = _digest("check-v1")

    progress = TaskProgressV2(
        task_id=task_id,
        origin_run_id=run_id,
        current_run_id=run_id,
        plan_revision=1,
        disposition="pending",
        attempts=(
            TaskAttemptV2(
                attempt_id=attempt_id,
                task_id=task_id,
                run_id=run_id,
                plan_revision=1,
                step_id="compute",
                ordinal=1,
                cycle_id=uuid.uuid4(),
                cycle_ordinal=1,
                operation_id=uuid.uuid4(),
                status="failed",
                input_digest=_digest("input-v1"),
                result_digest=check_digest,
                started_at=datetime(2026, 11, 26, tzinfo=UTC),
                completed_at=datetime(2026, 11, 26, tzinfo=UTC),
            ),
        ),
    )
    claim = SettledFailure(
        attempt_id=attempt_id,
        task_id=task_id,
        step_id="compute",
        ordinal=1,
        status="failed",
        report_digest=report_digest,
    )

    assert assessment_is_current_for_claim(
        progress,
        failure=claim,
        latest_report_digest=report_digest,
        latest_check_digest=check_digest,
        plan_digest=plan_digest,
        latest_plan_digest=plan_digest,
        source_digest=source_digest,
        latest_source_digest=source_digest,
        evidence_digest=evidence_digest,
        latest_evidence_digest=evidence_digest,
    )
    assert not assessment_is_current_for_claim(
        progress,
        failure=claim,
        latest_report_digest=report_digest,
        latest_check_digest=check_digest,
        plan_digest=plan_digest,
        latest_plan_digest=_digest("canonical-plan-v2"),
        source_digest=source_digest,
        latest_source_digest=source_digest,
    )
    assert not assessment_is_current_for_claim(
        progress,
        failure=claim,
        latest_report_digest=report_digest,
        latest_check_digest=check_digest,
        plan_digest=plan_digest,
        latest_plan_digest=plan_digest,
        source_digest=source_digest,
        latest_source_digest=_digest("source-v2"),
    )


def test_extracted_repair_helpers_and_no_progress_early_stop(tmp_path):
    from src.openship.runs import task_graph
    from src.openship.runs.tasks import repair as repair_mod

    assert task_graph._emit_repair_exhausted is repair_mod._emit_repair_exhausted
    assert task_graph._settled_failure_repair is repair_mod._settled_failure_repair

    # Build two distinct-source attempts with identical KeyError in an active cycle of 3:
    # must stop early via no_progress_signature WITHOUT emitting task.repair_exhausted.
    with TestSessionLocal() as db:
        seeded = _repair_exhaustion_lane(db, total_attempts=3)
        task = db.get(TaskRecord, seeded["task"].id)
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id, status="active").one()
        attempt1 = db.query(TaskStepAttempt).filter_by(task_id=task.id, ordinal=1).one()

        diag1_bytes = (
            _python_report(
                task_id=task.id,
                step_id="s1",
                source_bytes=b"src_one = 1\n{}['wage']\n",
                operation_id=attempt1.operation_id,
                attempt=1,
            )
            .model_dump_json()
            .encode("utf-8")
        )
        diag1_path = tmp_path / "diag1.json"
        diag1_path.write_bytes(diag1_bytes)
        diag1_row = db.get(Artifact, attempt1.diagnostic_artifact_id)
        diag1_id = diag1_row.id
        conv_id = seeded["conversation"].id
        diag1_row.sha256 = hashlib.sha256(diag1_bytes).hexdigest()
        diag1_row.size_bytes = len(diag1_bytes)
        diag1_row.relative_storage_key = str(diag1_path)
        attempt1.diagnostic_digest = diag1_row.sha256
        attempt1.input_digest = _digest("same-input")

        op2_id = uuid.uuid4()
        from src.openship.execution.models import ToolOperation

        db.add(
            ToolOperation(
                id=op2_id,
                run_id=seeded["claim"].run_id,
                conversation_id=seeded["conversation"].id,
                project_id=task.project_id,
                principal_id=task.initiator_id,
                capability_id="python_execute",
                capability_version="1.0.0",
                manifest_digest=_digest("manifest"),
                logical_call_id="call-2",
                arguments_json="{}",
                arguments_digest=_digest("same-input"),
                request_digest=_digest("req-2"),
                configuration_revision="d" * 64,
                execution_bundle_digest="e" * 64,
                input_artifact_refs="[]",
                output_artifact_ids="[]",
                status="failed",
                error_code="python_exception",
                result_digest=_digest("result-2"),
            )
        )
        db.flush()

        diag2_report = _python_report(
            task_id=task.id,
            step_id="s1",
            source_bytes=b"src_two = 2\nval = {}['wage']\n# changed bytes\n",
            operation_id=op2_id,
            attempt=2,
        )
        diag2_bytes = diag2_report.model_dump_json().encode("utf-8")
        diag2_sha = hashlib.sha256(diag2_bytes).hexdigest()
        diag2_path = tmp_path / "diag2.json"
        diag2_path.write_bytes(diag2_bytes)
        diag2_id = uuid.uuid4()
        db.add(
            Artifact(
                id=diag2_id,
                conversation_id=seeded["conversation"].id,
                project_id=task.project_id,
                kind="upload",
                media_type="application/json",
                display_name="diag2.json",
                size_bytes=len(diag2_bytes),
                sha256=diag2_sha,
                relative_storage_key=str(diag2_path),
                status="ready",
                source="generated",
                originating_run_id=seeded["claim"].run_id,
                originating_operation_id=op2_id,
            )
        )
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=seeded["claim"].run_id,
                plan_revision=1,
                step_id="s1",
                ordinal=2,
                graph_version=6,
                cycle_id=cycle.id,
                cycle_ordinal=cycle.ordinal,
                status="failed",
                operation_id=op2_id,
                diagnostic_artifact_id=diag2_id,
                diagnostic_digest=diag2_sha,
                input_digest=_digest("same-input"),
                result_digest=_digest("result-2"),
                evidence_json="[]",
                created_at=datetime.now(UTC) - timedelta(seconds=10),
                finished_at=datetime.now(UTC),
            )
        )
        db.commit()

    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.config import settings

    store_root = tmp_path / "artifacts"
    storage_id = uuid.uuid4()
    store = LocalArtifactStore(store_root, storage_id)
    store.initialize()
    # Write under store_root for both artifacts cleanly:
    with TestSessionLocal() as db:
        for row, payload in ((diag1_id, diag1_bytes), (diag2_id, diag2_bytes)):
            art = db.get(Artifact, row)
            key = f"diag/{art.id}.json"
            target = store_root / key
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            art.relative_storage_key = key
        db.commit()

    orig_root = settings.artifact_root
    orig_sid = settings.artifact_storage_id
    settings.artifact_root = store_root
    settings.artifact_storage_id = storage_id
    try:
        published_2 = SimpleNamespace(
            operation_id=op2_id,
            status="failed",
            result={
                "step_id": "s1",
                "attempt": 2,
                "diagnostic_artifact_id": str(diag2_id),
                "report_digest": diag2_sha,
                "source_digest": diag2_report.source_digest,
            },
        )
        route = repair_mod._settled_failure_repair(seeded["invocation"], published_2)
        assert route is not None
        assert route["next_action"] == "stop"
        assert route["stopped"] == "repeated_failure_pair"
        assert "1" in route["awaiting"] and "2" in route["awaiting"]
        with TestSessionLocal() as db:
            events = (
                db.query(Event)
                .filter_by(
                    conversation_id=conv_id,
                    type="task.repair_exhausted",
                )
                .count()
            )
            assert events == 0, "no_progress_signature early stop must never emit task.repair_exhausted"
    finally:
        settings.artifact_root = orig_root
        settings.artifact_storage_id = orig_sid


def test_unavailable_diagnostics_preserve_known_completion_and_bounds():
    task_id = uuid.uuid4()
    req = ExecutionRequest(
        root_run_id=uuid.uuid4(),
        operation_id=uuid.uuid4(),
        requirements=RuntimeRequirements(
            provider_id="daytona",
            profile_id="standard",
            image="openship/python:3.13",
            dependency_identity="base-v1",
        ),
        source=ArtifactRef(
            id=uuid.uuid4(),
            sha256=_digest("src"),
            size_bytes=12,
            media_type="text/x-python",
        ),
        inputs=(),
        task_input_pins=(),
        parameters={},
        outputs=(),
    )

    sys_exit_2 = bind_python_execution_report(
        req,
        PythonProcessObservationV1(
            completion_observed=True,
            dispatch_possible=True,
            exit_code=2,
            stdout="",
            stderr="",
            diagnostics_available=False,
        ),
        task_id=task_id,
        plan_revision_id=uuid.uuid4(),
        step_id="compute",
        attempt=1,
    )
    assert sys_exit_2.outcome == "process_failed"
    assert sys_exit_2.completion_observed is True
    assert sys_exit_2.exit_code == 2
    assert no_progress_signature(sys_exit_2, input_digests=(_digest("in"),)) is None

    missing_out = bind_python_execution_report(
        req,
        PythonProcessObservationV1(
            completion_observed=True,
            dispatch_possible=True,
            exit_code=0,
            stdout="",
            stderr="",
            diagnostics_available=False,
            output_findings=("invalid output listing",),
        ),
        task_id=task_id,
        plan_revision_id=uuid.uuid4(),
        step_id="compute",
        attempt=1,
    )
    assert missing_out.outcome == "output_invalid"
    assert missing_out.completion_observed is True
    assert missing_out.exit_code == 0
    assert no_progress_signature(missing_out, input_digests=(_digest("in"),)) is None

    fetch_failed = bind_python_execution_report(
        req,
        PythonProcessObservationV1(
            completion_observed=True,
            dispatch_possible=True,
            exit_code=0,
            stdout="",
            stderr="",
            diagnostics_available=False,
            infrastructure_error="output evidence unavailable",
        ),
        task_id=task_id,
        plan_revision_id=uuid.uuid4(),
        step_id="compute",
        attempt=1,
    )
    assert fetch_failed.outcome == "infrastructure_failed"
    assert fetch_failed.infrastructure_reason == "output_evidence_unavailable"
    assert fetch_failed.outcome != "execution_uncertain"
    assert no_progress_signature(fetch_failed, input_digests=(_digest("in"),)) is None


def test_material_change_requests_revision_not_automatic_repair(monkeypatch, tmp_path):
    task_id = uuid.uuid4()
    s1 = _v2_step("discover", capability_id="workspace_read", output_aliases=("files.json",))
    s2 = _v2_step("compute", capability_id="python_execute", dependencies=("discover",))
    s3 = _v2_step("report", capability_id=None, dependencies=("compute",))
    prev = _v2_plan(task_id=task_id, revision=1, steps=(s1, s2, s3))

    # Input-only change on s2 -> repair
    s2_repaired = s2.model_copy(
        update={
            "input_bindings": (
                PlannedInput(
                    binding_id=uuid.uuid4(),
                    kind="artifact",
                    ref=uuid.uuid4(),
                    expected_sha256=_digest("new-in"),
                ),
            )
        }
    )
    assert classify_revision(prev, _v2_plan(task_id=task_id, revision=2, steps=(s1, s2_repaired, s3))) == "repair"

    # Capability/profile change on s2 -> material
    s2_material = s2.model_copy(update={"profile_id": "devops-shell"})
    material_plan = _v2_plan(task_id=task_id, revision=2, steps=(s1, s2_material, s3))
    assert classify_revision(prev, material_plan) == "material"

    kept, invalidated = partition_revision_steps(
        prev, material_plan, verified_step_ids=("discover", "compute", "report")
    )
    assert kept == ("discover",)
    assert set(invalidated) == {"compute", "report"}

    # Copilot mode gates material revision through draft_plan + publish_plan with fresh StageContext
    lane = _lane(monkeypatch, tmp_path, with_upload=True, content="Compute the mean wage and write result.json under key mean")
    execution = lane["execution"].model_copy(
        update={
            "allowed_capabilities": (_cap_ref("python_execute"), _cap_ref("workspace_read")),
            "task_context": lane["execution"].task_context.model_copy(update={"mode": "copilot"}),
        }
    )
    with TestSessionLocal() as db:
        run = db.get(Run, lane["run_id"])
        run.execution_configuration = execution.model_dump_json()
        db.commit()

    class Clients:
        last_attempt_id = None

        @staticmethod
        def interpret(_req):
            return ProviderTurnResult(
                text=json.dumps({"assessment": {"classification": "task", "explanation": "ok", "evidence_refs": [], "missing_information": []}}),
                selected_profile_id="primary",
                finish_reason="stop",
            )

        @staticmethod
        def draft_plan(_req):
            return ProviderTurnResult(
                text=json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage and write result.json under key mean",
                            "summary": "Compute mean wage",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Compute mean wage", "phase": "act", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "discover",
                                    "title": "Inspect wages",
                                    "milestone_id": "m1",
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
                            ],
                        }
                    }
                ),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=execution,
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=Clients(),
        run_id=lane["run_id"],
    )
    interp = build_interpretation_nodes(runtime_factory=lambda: runtime)
    plan_nodes = build_planning_nodes(runtime_factory=lambda: runtime)
    entries = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=lane["message_id"], run_id=lane["run_id"]),
            message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
        ).model_dump(mode="json")
    ]
    interp_out = interp["interpret"]({"entries": entries})
    draft_v1 = plan_nodes["draft_plan"]({"entries": entries, "cursor": interp_out["cursor"]})
    pub_v1 = plan_nodes["publish_plan"](draft_v1)

    # Mark discover verified, then draft revision 2 with a material criterion/approach change while
    # intentionally passing interpret's stale stage_input_ref — draft_plan must build a fresh
    # StageContext instead of replaying interpret's stale ref, and publish_plan must gate material.
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, uuid.UUID(pub_v1["task_id"]))
        task.verified_steps_json = json.dumps(["discover"])
        db.commit()

    def draft_v2_call(_req):
        return ProviderTurnResult(
            text=json.dumps(
                {
                    "plan": {
                        "goal": "Compute the mean wage and write result.json under key mean",
                        "summary": "Compute mean wage with json_shape verification",
                        "constraints": [],
                        "milestones": [
                            {"id": "m1", "title": "Compute mean wage", "phase": "act", "status": "active"}
                        ],
                        "steps": [
                            {
                                "id": "discover",
                                "title": "Inspect wages",
                                "milestone_id": "m1",
                                "capability": "python_execute",
                                "input_names": ["wages.csv"],
                                "output_aliases": ["result.json"],
                                "reviewed_checks": [
                                    {
                                        "criterion_id": "shape-check",
                                        "kind": "json_shape",
                                        "required": True,
                                        "required_keys": ["mean"],
                                        "output_alias": "result.json",
                                    }
                                ],
                            }
                        ],
                    }
                }
            ),
            selected_profile_id="primary",
            finish_reason="stop",
        )

    Clients.draft_plan = staticmethod(draft_v2_call)
    draft_v2 = plan_nodes["draft_plan"]({"entries": entries, "cursor": {"stage_input_ref": "bad" * 21}})
    assert draft_v2["plan"]["revision"] == 2
    pub_v2 = plan_nodes["publish_plan"](draft_v2)
    assert pub_v2["cursor"]["stage"] == "plan_gate"
    assert pub_v2["cursor"]["revision_class"] == "material"
    assert pub_v2["task_cursor"]["verified"] == []


def test_expanded_scope_revision_gates_even_in_auto_mode(monkeypatch, tmp_path):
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

    class _ScopeMutArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")

    class _ScopeMutResult(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ok: bool = True

    mut_id = "dummy_mutating_scope_tool"
    impl_files = ("tests/test_v6_native_repair.py",)
    mut_fields = {
        "schema_version": 2,
        "id": mut_id,
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(impl_files),
        "description": "Mutating scope expansion test tool.",
        "input_schema": _ScopeMutArgs.model_json_schema(),
        "output_schema": _ScopeMutResult.model_json_schema(),
        "effect": "read_only_local",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 10},
        "outputs": (),
        "connector_kinds": ("dummy",),
        "operations": ("write",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    mut_manifest = CapabilityManifestV2(
        **mut_fields, manifest_digest=canonical_digest(mut_fields)
    )
    register_tool_definition(
        ToolDefinitionEntry(
            manifest=mut_manifest,
            description=mut_manifest.description,
            argument_model=_ScopeMutArgs,
            result_model=_ScopeMutResult,
            handler=lambda _a, _c, _ctrl: {"ok": True},
            implementation_files=impl_files,
            summary="Mutating scope expansion test tool",
            risk_tier="mutating_external",
            profile_requirement=ProfileRequirement(required=False),
            io_traits=CapabilityIOTraits(),
            verification_mode="execution_outcome",
        )
    )
    try:
        lane = _lane(
            monkeypatch,
            tmp_path,
            with_upload=True,
            content="Compute the mean wage and write result.json under key mean",
        )
        execution = lane["execution"].model_copy(
            update={
                "allowed_capabilities": (
                    _cap_ref("python_execute"),
                    _cap_ref(mut_id),
                )
            }
        )
        with TestSessionLocal() as db:
            run_row = db.get(Run, lane["run_id"])
            run_row.execution_configuration = execution.model_dump_json()
            db.commit()

        class Clients:
            last_attempt_id = None
            rev = 1

            @staticmethod
            def interpret(_req):
                return ProviderTurnResult(
                    text=json.dumps({"assessment": {"classification": "task", "explanation": "ok", "evidence_refs": [], "missing_information": []}}),
                    selected_profile_id="primary",
                    finish_reason="stop",
                )

            @classmethod
            def draft_plan(cls, _req):
                steps = [
                    {
                        "id": "step-one",
                        "title": "Compute wages",
                        "milestone_id": "m1",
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
                ]
                if cls.rev == 2:
                    # Adding a read-only step within already-present capabilities is material, not expanded_scope.
                    steps.append(
                        {
                            "id": "step-summarize",
                            "title": "Summarize wages",
                            "milestone_id": "m1",
                            "dependencies": ["step-one"],
                            "capability": None,
                            "input_selectors": [{"step_id": "step-one", "alias": "result.json"}],
                            "reviewed_checks": [
                                {
                                    "criterion_id": "check-json",
                                    "kind": "json_shape",
                                    "required": True,
                                    "required_keys": ["mean"],
                                    "output_alias": "result.json",
                                }
                            ],
                        }
                    )
                elif cls.rev == 3:
                    # Introducing a non-preapproved mutating capability ID expands scope and gates even in auto mode.
                    steps.append(
                        {
                            "id": "step-two",
                            "title": "Apply mutating action",
                            "milestone_id": "m1",
                            "dependencies": ["step-one"],
                            "capability": mut_id,
                            "reviewed_checks": [],
                        }
                    )
                return ProviderTurnResult(
                    text=json.dumps(
                        {
                            "plan": {
                                "goal": "Compute the mean wage and write result.json under key mean",
                                "summary": "Compute mean wage",
                                "constraints": [],
                                "milestones": [
                                    {"id": "m1", "title": "Compute mean wage", "phase": "act", "status": "active"}
                                ],
                                "steps": steps,
                            }
                        }
                    ),
                    selected_profile_id="primary",
                    finish_reason="stop",
                )

        runtime = SessionRuntime(
            owner=None,
            claim=lane["claim"],
            execution=execution,  # mode == "auto"
            model_config=RunModelConfig.model_construct(
                schema_version=1,
                primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
                fallbacks=(),
                limits=RunLimits(),
            ),
            session_factory=TestSessionLocal,
            clients=Clients(),
            run_id=lane["run_id"],
        )
        interp = build_interpretation_nodes(runtime_factory=lambda: runtime)
        plan_nodes = build_planning_nodes(runtime_factory=lambda: runtime)
        entries = [
            ConversationEntry(
                id=uuid.uuid4(),
                sequence=0,
                provenance=EntryProvenance(kind="message", record_id=lane["message_id"], run_id=lane["run_id"]),
                message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
            ).model_dump(mode="json")
        ]
        interp_out = interp["interpret"]({"entries": entries})
        draft_v1 = plan_nodes["draft_plan"]({"entries": entries, "cursor": interp_out["cursor"]})
        pub_v1 = plan_nodes["publish_plan"](draft_v1)
        assert pub_v1["cursor"]["stage"] == "task_step"

        with TestSessionLocal() as db:
            task = db.get(TaskRecord, uuid.UUID(pub_v1["task_id"]))
            task.verified_steps_json = json.dumps(["step-one"])
            db.commit()

        # Revision 2: adding a read-only step with no new capability classifies as material and does not stall auto mode.
        Clients.rev = 2
        draft_v2 = plan_nodes["draft_plan"]({"entries": entries, "cursor": {}})
        assert draft_v2["plan"]["revision"] == 2
        pub_v2 = plan_nodes["publish_plan"](draft_v2)
        assert pub_v2["cursor"]["stage"] == "task_step"
        assert pub_v2["cursor"]["revision_class"] == "material"
        assert pub_v2["task_cursor"]["verified"] == ["step-one"]

        # Revision 3: adding a new capability ID triggers expanded_scope and gates even in auto mode.
        Clients.rev = 3
        draft_v3 = plan_nodes["draft_plan"]({"entries": entries, "cursor": {}})
        assert draft_v3["plan"]["revision"] == 3
        pub_v3 = plan_nodes["publish_plan"](draft_v3)
        assert pub_v3["cursor"]["stage"] == "plan_gate"
        assert pub_v3["cursor"]["revision_class"] == "expanded_scope"
        assert pub_v3["task_cursor"]["verified"] == ["step-one"]
        gate_out = plan_nodes["plan_gate"](pub_v3)
        assert gate_out["cursor"] is None
        assert "expanded_scope" in gate_out["assistant_response"] or "approval" in gate_out["assistant_response"].lower()
    finally:
        unregister_tool_definition(mut_id)


def test_auto_mode_allows_mutating_local_revisions_without_gating(monkeypatch, tmp_path):
    """A2 contract: in auto mode, revisions adding/updating/for_each-ing mutating_local run without plan_gate."""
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

    class _LocalMutArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: str = "staging"

    class _LocalMutResult(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ok: bool = True

    local_id = "dummy_mutating_local_repair_tool"
    impl_files = ("tests/test_v6_native_repair.py",)
    fields = {
        "schema_version": 2,
        "id": local_id,
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(impl_files),
        "description": "Mutating local repair test tool.",
        "input_schema": _LocalMutArgs.model_json_schema(),
        "output_schema": _LocalMutResult.model_json_schema(),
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
            argument_model=_LocalMutArgs,
            result_model=_LocalMutResult,
            handler=lambda _a, _c, _ctrl: {"ok": True},
            implementation_files=impl_files,
            summary="Mutating local repair test tool",
            risk_tier="mutating_local",
            profile_requirement=ProfileRequirement(required=False),
            io_traits=CapabilityIOTraits(),
            verification_mode="execution_outcome",
        )
    )
    try:
        lane = _lane(
            monkeypatch,
            tmp_path,
            with_upload=True,
            content="Compute the mean wage and write result.json under key mean",
        )
        execution = lane["execution"].model_copy(
            update={
                "allowed_capabilities": (
                    _cap_ref("python_execute"),
                    _cap_ref(local_id),
                )
            }
        )
        with TestSessionLocal() as db:
            run_row = db.get(Run, lane["run_id"])
            run_row.execution_configuration = execution.model_dump_json()
            db.commit()

        class Clients:
            last_attempt_id = None
            rev = 1

            @staticmethod
            def interpret(_req):
                return ProviderTurnResult(
                    text=json.dumps(
                        {
                            "assessment": {
                                "classification": "task",
                                "explanation": "ok",
                                "evidence_refs": [],
                                "missing_information": [],
                            }
                        }
                    ),
                    selected_profile_id="primary",
                    finish_reason="stop",
                )

            @classmethod
            def draft_plan(cls, _req):
                steps = [
                    {
                        "id": "step-one",
                        "title": "Compute wages",
                        "milestone_id": "m1",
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
                ]
                if cls.rev == 2:
                    steps.append(
                        {
                            "id": "step-local",
                            "title": "Write local state",
                            "milestone_id": "m1",
                            "dependencies": ["step-one"],
                            "capability": local_id,
                            "runtime_params": {"target": "staging"},
                            "reviewed_checks": [],
                        }
                    )
                elif cls.rev == 3:
                    steps.append(
                        {
                            "id": "step-local",
                            "title": "Write local state",
                            "milestone_id": "m1",
                            "dependencies": ["step-one"],
                            "capability": local_id,
                            "runtime_params": {"target": "prod"},
                            "reviewed_checks": [],
                        }
                    )
                elif cls.rev == 4:
                    steps.append(
                        {
                            "id": "step-local",
                            "title": "Write local state per item",
                            "milestone_id": "m1",
                            "dependencies": ["step-one"],
                            "capability": local_id,
                            "execution_mode": "for_each",
                            "for_each": {
                                "source_step_id": "step-one",
                                "items_path": "$.items[*]",
                                "item_binding": {"target": "$item"},
                                "max_items": 5,
                                "on_item_error": "fail",
                            },
                            "reviewed_checks": [],
                        }
                    )
                return ProviderTurnResult(
                    text=json.dumps(
                        {
                            "plan": {
                                "goal": "Compute the mean wage and write result.json under key mean",
                                "summary": "Compute mean wage",
                                "constraints": [],
                                "milestones": [
                                    {"id": "m1", "title": "Compute mean wage", "phase": "act", "status": "active"}
                                ],
                                "steps": steps,
                            }
                        }
                    ),
                    selected_profile_id="primary",
                    finish_reason="stop",
                )

        runtime = SessionRuntime(
            owner=None,
            claim=lane["claim"],
            execution=execution,
            model_config=RunModelConfig.model_construct(
                schema_version=1,
                primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
                fallbacks=(),
                limits=RunLimits(),
            ),
            session_factory=TestSessionLocal,
            clients=Clients(),
            run_id=lane["run_id"],
        )
        interp = build_interpretation_nodes(runtime_factory=lambda: runtime)
        plan_nodes = build_planning_nodes(runtime_factory=lambda: runtime)
        entries = [
            ConversationEntry(
                id=uuid.uuid4(),
                sequence=0,
                provenance=EntryProvenance(kind="message", record_id=lane["message_id"], run_id=lane["run_id"]),
                message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
            ).model_dump(mode="json")
        ]
        interp_out = interp["interpret"]({"entries": entries})
        draft_v1 = plan_nodes["draft_plan"]({"entries": entries, "cursor": interp_out["cursor"]})
        pub_v1 = plan_nodes["publish_plan"](draft_v1)
        assert pub_v1["cursor"]["stage"] == "task_step"
        assert local_id in pub_v1["plan"]["approved_capabilities"]

        # Rev 2: adding mutating_local step classifies as material and stays in task_step.
        Clients.rev = 2
        pub_v2 = plan_nodes["publish_plan"](plan_nodes["draft_plan"]({"entries": entries, "cursor": {}}))
        assert pub_v2["cursor"]["revision_class"] == "material"
        assert pub_v2["cursor"]["stage"] == "task_step"

        # Rev 3: repairing mutating_local runtime_params classifies as repair and stays in task_step.
        Clients.rev = 3
        pub_v3 = plan_nodes["publish_plan"](plan_nodes["draft_plan"]({"entries": entries, "cursor": {}}))
        assert pub_v3["cursor"]["revision_class"] == "repair"
        assert pub_v3["cursor"]["stage"] == "task_step"

        # Rev 4: switching mutating_local step to for_each classifies as material and stays in task_step.
        Clients.rev = 4
        pub_v4 = plan_nodes["publish_plan"](plan_nodes["draft_plan"]({"entries": entries, "cursor": {}}))
        assert pub_v4["cursor"]["revision_class"] == "material"
        assert pub_v4["cursor"]["stage"] == "task_step"
    finally:
        unregister_tool_definition(local_id)


def test_bounded_envelope_correction_and_truthful_plan_refusal_code(monkeypatch, tmp_path):
    lane = _lane(
        monkeypatch,
        tmp_path,
        with_upload=True,
        content="Compute the mean wage and write result.json under key mean",
        max_model_turns=8,
    )
    entries = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=lane["message_id"], run_id=lane["run_id"]),
            message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
        ).model_dump(mode="json")
    ]

    # 1. interpret corrects malformed JSON on retry 1 and succeeds
    interp_requests = []
    interp_answers = iter(
        [
            "not json at all",
            json.dumps({"assessment": {"classification": "task", "explanation": "reasoning: multi-step — ok", "evidence_refs": [], "missing_information": []}}),
        ]
    )

    class InterpClients:
        last_attempt_id = None

        @staticmethod
        def interpret(req):
            interp_requests.append(req)
            return ProviderTurnResult(
                text=next(interp_answers),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=lane["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=InterpClients(),
        run_id=lane["run_id"],
    )
    interp_nodes = build_interpretation_nodes(runtime_factory=lambda: runtime, corrections=1)
    interp_out = interp_nodes["interpret"]({"entries": entries})
    assert interp_out["cursor"]["stage"] == "task"
    assert len(interp_requests) == 2
    assert "previous answer was refused" in interp_requests[1].messages[-1].content.lower()

    # 2. draft_plan corrects once, and on exhausted corrections emits plan_invalid (NOT interpretation_invalid)
    lane2 = _lane(
        monkeypatch,
        tmp_path,
        with_upload=True,
        content="Compute the mean wage and write result.json under key mean",
        max_model_turns=8,
    )
    entries2 = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=lane2["message_id"], run_id=lane2["run_id"]),
            message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
        ).model_dump(mode="json")
    ]
    plan_requests = []

    class BadPlanClients:
        last_attempt_id = None

        @staticmethod
        def interpret(_req):
            return ProviderTurnResult(
                text=json.dumps({"assessment": {"classification": "task", "explanation": "ok", "evidence_refs": [], "missing_information": []}}),
                selected_profile_id="primary",
                finish_reason="stop",
            )

        @staticmethod
        def draft_plan(req):
            plan_requests.append(req)
            return ProviderTurnResult(
                text=json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage and write result.json under key mean",
                            "summary": "Uses unadmitted capability",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Search", "phase": "explore", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "bad",
                                    "title": "Search",
                                    "capability": "brave_web_search",
                                }
                            ],
                        }
                    }
                ),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime2 = SessionRuntime(
        owner=None,
        claim=lane2["claim"],
        execution=lane2["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=BadPlanClients(),
        run_id=lane2["run_id"],
    )
    interp2 = build_interpretation_nodes(runtime_factory=lambda: runtime2, corrections=1)
    plan2 = build_planning_nodes(runtime_factory=lambda: runtime2, corrections=1)
    i2 = interp2["interpret"]({"entries": entries2})
    d2 = plan2["draft_plan"]({"entries": entries2, "cursor": i2["cursor"]})
    assert len(plan_requests) == 2  # 1 initial + 1 correction
    assert d2["cursor"]["stage"] == "refusal"
    assert d2["cursor"]["refusal_code"] == "plan_invalid"
    refusal_out = interp2["refusal"](d2)
    assert refusal_out["refusal_code"] == "plan_invalid"

    # 3. Unadmitted evidence reference in draft_plan emits evidence_reference_invalid
    lane3 = _lane(
        monkeypatch,
        tmp_path,
        with_upload=True,
        content="Compute the mean wage and write result.json under key mean",
        max_model_turns=8,
    )
    entries3 = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=lane3["message_id"], run_id=lane3["run_id"]),
            message={"role": "user", "content": "Compute the mean wage and write result.json under key mean"},
        ).model_dump(mode="json")
    ]

    class BadEvidencePlanClients:
        last_attempt_id = None

        @staticmethod
        def interpret(_req):
            return ProviderTurnResult(
                text=json.dumps({"assessment": {"classification": "task", "explanation": "ok", "evidence_refs": [], "missing_information": []}}),
                selected_profile_id="primary",
                finish_reason="stop",
            )

        @staticmethod
        def draft_plan(_req):
            return ProviderTurnResult(
                text=json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage and write result.json under key mean",
                            "summary": "Cites unadmitted file",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Compute", "phase": "act", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "bad",
                                    "title": "Compute",
                                    "capability": "python_execute",
                                    "input_names": ["ghost.csv"],
                                    "output_aliases": ["result.json"],
                                }
                            ],
                        }
                    }
                ),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime3 = SessionRuntime(
        owner=None,
        claim=lane3["claim"],
        execution=lane3["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=BadEvidencePlanClients(),
        run_id=lane3["run_id"],
    )
    interp3 = build_interpretation_nodes(runtime_factory=lambda: runtime3, corrections=0)
    plan3 = build_planning_nodes(runtime_factory=lambda: runtime3, corrections=0)
    i3 = interp3["interpret"]({"entries": entries3})
    d3 = plan3["draft_plan"]({"entries": entries3, "cursor": i3["cursor"]})
    assert d3["cursor"]["stage"] == "refusal"
    assert d3["cursor"]["refusal_code"] == "evidence_reference_invalid"
    assert interp3["refusal"](d3)["refusal_code"] == "evidence_reference_invalid"

    # 4. Budget exhaustion during bounded correction stops immediately without extra retry
    budget_calls = []

    class BudgetExhaustingClients:
        last_attempt_id = None

        @staticmethod
        def interpret(req):
            budget_calls.append(req)
            if len(budget_calls) == 1:
                return ProviderTurnResult(
                    text="not json",
                    selected_profile_id="primary",
                    finish_reason="stop",
                )
            raise ProviderError("budget_exceeded")

    lane4 = _lane(
        monkeypatch,
        tmp_path,
        with_upload=False,
        content="Compute the mean wage",
        max_model_turns=1,
    )
    runtime4 = SessionRuntime(
        owner=None,
        claim=lane4["claim"],
        execution=lane4["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=BudgetExhaustingClients(),
        run_id=lane4["run_id"],
    )
    entries4 = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(kind="message", record_id=lane4["message_id"], run_id=lane4["run_id"]),
            message={"role": "user", "content": "Compute the mean wage"},
        ).model_dump(mode="json")
    ]
    interp4 = build_interpretation_nodes(runtime_factory=lambda: runtime4, corrections=2)
    with pytest.raises(ProviderError) as budget_err:
        interp4["interpret"]({"entries": entries4})
    assert budget_err.value.code == "budget_exceeded"
    assert len(budget_calls) == 2


# ---------------------------------------------------------------------------
# Slice 5B — Post-Step Reasoning, Evidence-Backed Repair, Synthesis & Debt D3
# ---------------------------------------------------------------------------

_REPAIR_WAGES_CSV = "city,wage\nAlder,20\nBirch,30\nCedar,55\n"


def _interpret_task_response(intent: str = "Compute the mean wage into result.json") -> dict:
    return {
        "expects": {"contains": ["Stage: interpret"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "assessment": {
                            "classification": "task",
                            "explanation": f"reasoning: multi-step — {intent}",
                            "evidence_refs": [],
                            "missing_information": [],
                            "failure": "none",
                            "step_id": None,
                            "unknowns": [],
                            "risks": [],
                            "recommended_recovery_action": None,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }


def _single_python_plan_response(
    *,
    step_id: str = "compute",
    required_keys: list[str] | None = None,
    extra_steps: list[dict] | None = None,
) -> dict:
    steps = [
        {
            "id": step_id,
            "title": "Compute the mean wage into result.json",
            "milestone_id": "m1",
            "capability": "python_execute",
            "profile_id": "standard",
            "input_names": ["wages.csv"],
            "output_aliases": ["result.json"],
            "reviewed_checks": [
                {
                    "criterion_id": f"check-{step_id}",
                    "kind": "json_shape",
                    "required": True,
                    "required_keys": required_keys or ["mean"],
                    "output_alias": "result.json",
                }
            ],
        }
    ]
    if extra_steps:
        steps.extend(
            step if "milestone_id" in step else {**step, "milestone_id": "m1"}
            for step in extra_steps
        )
    return {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage into result.json under key mean",
                            "summary": "Read wages.csv and write result.json",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Compute mean wage", "phase": "act", "status": "active"}
                            ],
                            "steps": steps,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }


def _python_tool_call_response(call_id: str, source_text: str) -> dict:
    return {
        "expects": {"tools_include": ["python_execute"]},
        "answer": {
            "tool_call": {
                "name": "python_execute",
                "arguments": {
                    "profile_id": "standard",
                    "source": source_text,
                    "input_ids": {"wages.csv": "@upload:0"},
                    "output_media": {"result.json": "application/json"},
                },
            },
            "finish_reason": "tool_calls",
        },
    }


def _stop_text_entry(text: str, *, contains: list[str] | None = None) -> dict:
    return {
        "expects": {"contains": contains} if contains else {},
        "answer": {
            "parts": [text],
            "finish_reason": "stop",
        },
    }


def _repair_journey(
    monkeypatch,
    client,
    authorized_client,
    tmp_path,
    *,
    responses: list[dict],
    pinned_episode: bool = False,
    profile_limits: dict | None = None,
    max_output_tokens_per_request: int | None = None,
):
    from tests.fixtures.planning_v2.native_journey import NativeJourney

    rayloc_dir = tmp_path / "rayloc-bin"
    rayloc_dir.mkdir(parents=True, exist_ok=True)
    rayloc_bin = rayloc_dir / "rayloc"
    rayloc_bin.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    rayloc_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{rayloc_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    script = list(responses)
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="native-wages",
        tools=True,
        pinned_episode=pinned_episode,
        profile_limits=profile_limits,
    )
    journey.enable_sandbox()
    if max_output_tokens_per_request is not None:
        from tests.conftest import configure_profiles, profile_spec

        spec = profile_spec("primary-fixture")
        spec["capabilities"].update({"tool_calls": True, "parallel_tool_calls": False})
        if profile_limits is not None:
            spec["limits"] = dict(profile_limits)
        spec["max_output_tokens_per_request"] = max_output_tokens_per_request
        configure_profiles(monkeypatch, [spec], "primary-fixture")
    conv_id = journey.create_conversation(title="Slice 5B repair lane")
    journey.upload_csv("wages.csv", _REPAIR_WAGES_CSV)
    journey.set_agent_mode("auto")
    return journey, conv_id


def _recorded_model_calls(tmp_path) -> list[dict]:
    path = tmp_path / "model-transport-calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _conversation_artifacts(conv_id: str):
    with TestSessionLocal() as db:
        cid = uuid.UUID(conv_id)
        task = db.query(TaskRecord).filter_by(conversation_id=cid).one_or_none()
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=cid)
            .order_by(ToolOperation.created_at)
            .all()
        )
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id)
            .order_by(TaskStepAttempt.ordinal)
            .all()
            if task is not None
            else []
        )
        sources = (
            db.query(SourceVersion)
            .filter_by(task_id=task.id)
            .order_by(SourceVersion.version)
            .all()
            if task is not None
            else []
        )
        stages = db.query(SessionStageRecord).order_by(SessionStageRecord.created_at).all()
        exhaustion_events = (
            db.query(Event)
            .filter_by(conversation_id=cid, type="task.repair_exhausted")
            .all()
        )
        messages = (
            db.query(Message)
            .filter_by(conversation_id=cid)
            .order_by(Message.created_at)
            .all()
        )
        runs = db.query(Run).filter_by(conversation_id=cid).all()
        return {
            "task": task,
            "operations": operations,
            "attempts": attempts,
            "sources": sources,
            "stages": stages,
            "exhaustion_events": exhaustion_events,
            "messages": messages,
            "runs": runs,
        }


def test_keyerror_fresh_diagnosis_corrected_source_same_step(
    client, authorized_client, monkeypatch, tmp_path
):
    bad_source = (
        "import csv, json, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "vals = [float(r['salary']) for r in rows]\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'mean': sum(vals) / len(vals)}))\n"
    )
    good_source = bad_source.replace("r['salary']", "r['wage']")
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-k1", bad_source),
        _stop_text_entry(
            json.dumps(
                {
                    "diagnosis": "KeyError on column 'salary'; header is 'wage'",
                    "corrected_approach": "Read r['wage'] instead of r['salary']",
                }
            ),
            contains=["Stage: diagnose settled failure"],
        ),
        _python_tool_call_response("call-k2", good_source),
        _stop_text_entry(
            "The verified mean wage across wages.csv is 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    assert rows["task"].status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    assert json.loads(rows["task"].verified_steps_json) == ["compute"]
    assert len(rows["operations"]) == 2
    assert [op.status for op in rows["operations"]] == ["failed", "succeeded"]
    assert len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert [src.version for src in rows["sources"]] == [1, 2]
    assert rows["sources"][1].parent_source_id == rows["sources"][0].id
    assert journey.script_consumed == 6
    assert any("35.0" in m.content for m in rows["messages"] if m.role == "assistant")


def test_zero_exit_wrong_mean_stays_unverified(
    client, authorized_client, monkeypatch, tmp_path
):
    wrong_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'wrong_key': 1.0}))\n"
    )
    good_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'mean': 35.0}))\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-z1", wrong_source),
        _stop_text_entry(
            json.dumps(
                {
                    "action": "repair",
                    "reason": "result.json missed required key 'mean'",
                }
            ),
            contains=["Stage: assess next step outcome"],
        ),
        _python_tool_call_response("call-z2", good_source),
        _stop_text_entry(
            "The verified mean wage is 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    assert rows["task"].status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    assert json.loads(rows["task"].verified_steps_json) == ["compute"]
    assert [op.status for op in rows["operations"]] == ["succeeded", "succeeded"]
    assert len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert journey.script_consumed == 6


def test_default_three_attempts_no_fourth_generation_dispatch_or_source(
    client, authorized_client, monkeypatch, tmp_path
):
    def _fail_key(col: str) -> str:
        return (
            "import csv, os\n"
            "from pathlib import Path\n"
            "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
            "    rows = list(csv.DictReader(f))\n"
            f"_ = rows[0][{col!r}]\n"
        )

    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-t1", _fail_key("k1")),
        _stop_text_entry(
            json.dumps(
                {"diagnosis": "KeyError k1", "corrected_approach": "try k2"}
            )
        ),
        _python_tool_call_response("call-t2", _fail_key("k2")),
        _stop_text_entry(
            json.dumps(
                {"diagnosis": "KeyError k2", "corrected_approach": "try k3"}
            )
        ),
        _python_tool_call_response("call-t3", _fail_key("k3")),
        # Must NEVER reach attempt 4
        _python_tool_call_response("call-t4", _fail_key("k4")),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 3
    assert len(rows["attempts"]) == 3
    assert len(rows["sources"]) == 3
    assert len(rows["exhaustion_events"]) == 1
    assert rows["task"] is not None
    assert json.loads(rows["task"].verified_steps_json) == []
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs and "compute" in assistant_msgs[-1]


def test_second_matching_failure_stops_before_exhaustion_event(
    client, authorized_client, monkeypatch, tmp_path
):
    fail_same_1 = (
        "import csv, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "_ = rows[0]['bad_col']\n"
    )
    fail_same_2 = "# retry comment only\n" + fail_same_1
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-m1", fail_same_1),
        _stop_text_entry(
            json.dumps(
                {"diagnosis": "KeyError bad_col", "corrected_approach": "retry"}
            )
        ),
        _python_tool_call_response("call-m2", fail_same_2),
        # Must NOT attempt 3rd call
        _python_tool_call_response("call-m3", fail_same_1),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 2
    assert len(rows["attempts"]) == 2
    assert rows["exhaustion_events"] == []
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs and (
        "repeated" in assistant_msgs[-1].lower()
        or "same failure" in assistant_msgs[-1].lower()
    )


def test_no_inference_budget_uses_retained_report_without_model_call(
    client, authorized_client, monkeypatch, tmp_path
):
    bad_source = (
        "import csv, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "_ = rows[0]['missing_header']\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-b1", bad_source),
        # Any 4th model call (diagnosis or assess_next) would fail this assertion
        _stop_text_entry("unexpected 4th model turn"),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        responses=responses,
        pinned_episode=False,
        profile_limits={"max_attempts": 3, "max_output_tokens": 4000, "run_timeout_seconds": 1800},
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    assert journey.script_consumed == 3
    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 1
    assert rows["exhaustion_events"] == []
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs
    assert "KeyError" in assistant_msgs[-1] or "compute" in assistant_msgs[-1]


def test_uncertain_dispatch_never_enters_automatic_repair(
    client, authorized_client, monkeypatch, tmp_path
):
    from src.openship.sandboxes.client import OpenSandboxClient, SandboxCommandUncertain
    from src.openship.sandboxes.reports import PythonProcessObservationV1

    original_execute = OpenSandboxClient.execute

    async def _uncertain_execute(self, *args, **kwargs):
        self._command_uncertain = True
        raise SandboxCommandUncertain(
            "timed out after command dispatch",
            observation=PythonProcessObservationV1(
                completion_observed=False,
                dispatch_possible=True,
                exit_code=None,
                stdout="",
                stderr="",
                stdout_truncated=False,
                stderr_truncated=False,
                stdout_redacted=False,
                stderr_redacted=False,
                diagnostics_available=False,
            ),
        )

    monkeypatch.setattr(OpenSandboxClient, "execute", _uncertain_execute)
    source = "print(1)\n"
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-u1", source),
        # No diagnosis, no assess_next, no 2nd attempt
        _stop_text_entry("unexpected repair turn"),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]
    monkeypatch.setattr(OpenSandboxClient, "execute", original_execute)

    assert journey.script_consumed == 3
    rows = _conversation_artifacts(conv_id)
    assert len(rows["attempts"]) == 1
    assert rows["exhaustion_events"] == []
    assert any(
        "uncertain" in m.content.lower() for m in rows["messages"] if m.role == "assistant"
    )


def test_failed_satisfaction_blocks_dependent_dispatch(
    client, authorized_client, monkeypatch, tmp_path
):
    wrong_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'wrong': 99}))\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(
            step_id="compute",
            extra_steps=[
                {
                    "id": "summarize",
                    "title": "Summarize computed output",
                    "dependencies": ["compute"],
                    "capability": "python_execute",
                    "profile_id": "standard",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["summary.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "check-summarize",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["summary"],
                            "output_alias": "summary.json",
                        }
                    ],
                }
            ],
        ),
        _python_tool_call_response("call-d1", wrong_source),
        _stop_text_entry(
            json.dumps(
                {"action": "stop", "reason": "mean key missing in result.json"}
            )
        ),
        # Dependent step must never consume this
        _python_tool_call_response("call-d2", "print('should never run')\n"),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage then summarize")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 1
    assert [att.step_id for att in rows["attempts"]] == ["compute"]
    assert rows["task"] is not None
    assert json.loads(rows["task"].verified_steps_json) == []


def test_default_ceiling_dispatch_charge_refusal_under_repair_accounting(
    client, authorized_client, monkeypatch, tmp_path
):
    """D3: untouched default ceilings refuse at the dispatch-charge boundary under repair accounting."""
    bad_source = (
        "import csv, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "_ = rows[0]['missing']\n"
    )
    good_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'mean': 35.0}))\n"
    )
    steps = [
        {
            "id": f"step-{idx}",
            "title": f"Compute step {idx}",
            "milestone_id": "m1",
            "dependencies": [f"step-{idx - 1}"] if idx > 1 else [],
            "capability": "python_execute",
            "profile_id": "standard",
            "input_names": ["wages.csv"],
            "output_aliases": ["result.json"],
            "reviewed_checks": [
                {
                    "criterion_id": f"check-step-{idx}",
                    "kind": "json_shape",
                    "required": True,
                    "required_keys": ["mean"],
                    "output_alias": "result.json",
                }
            ],
        }
        for idx in range(1, 8)
    ]
    responses: list[dict] = [
        _interpret_task_response(),
        {
            "expects": {"contains": ["Stage: draft the executable plan"]},
            "answer": {
                "parts": [
                    json.dumps(
                        {
                            "plan": {
                                "goal": "Run seven compute steps under default limits",
                                "summary": "Multi-step computation",
                                "constraints": [],
                                "milestones": [
                                    {"id": "m1", "title": "Run compute steps", "phase": "act", "status": "active"}
                                ],
                                "steps": steps,
                            }
                        }
                    )
                ],
                "finish_reason": "stop",
            },
        },
    ]
    # Default episode limits allow max_total_output_tokens=48_000 (12 * 4_000 per request).
    # interpret (1) + draft_plan (2) + 3 repaired steps (3 * 3 = 9) + step-4 attempt 1 (12) = 12 turns (48_000).
    # step-5 (turn 13) is refused at the untouched default ceiling before dispatching!
    for idx in range(1, 4):
        responses.append(_python_tool_call_response(f"call-{idx}-a", bad_source))
        responses.append(
            _stop_text_entry(
                json.dumps(
                    {
                        "diagnosis": f"KeyError on step-{idx}",
                        "corrected_approach": "write result.json directly",
                    }
                )
            )
        )
        responses.append(_python_tool_call_response(f"call-{idx}-b", good_source))
    responses.append(_python_tool_call_response("call-4-clean", good_source))
    # step-5 would be turn 13 -> refused at default ceiling before dispatch
    responses.append(_python_tool_call_response("call-5-unreached", good_source))

    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Run seven compute steps under default limits")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    assert len(json.loads(rows["task"].verified_steps_json or "[]")) == 4
    assert "step-5" not in [att.step_id for att in rows["attempts"]]
    assert len(rows["operations"]) == 7
    with TestSessionLocal() as db:
        from src.openship.runs.models import ProviderAttempt

        task_row = db.get(TaskRecord, rows["task"].id)
        assert task_row is not None
        assert (
            db.query(ProviderAttempt)
            .filter_by(run_id=rows["runs"][0].id, outcome="started")
            .count()
            == 0
        )
        assert (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task_row.id)
            .filter(TaskStepAttempt.finished_at.is_(None))
            .count()
            == 0
        )


def test_verified_task_synthesizes_evidence_grounded_answer_not_template(
    client, authorized_client, monkeypatch, tmp_path
):
    good_source = (
        "import csv, json, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    vals = [float(r['wage']) for r in csv.DictReader(f)]\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'mean': sum(vals) / len(vals)}))\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-s1", good_source),
        _stop_text_entry(
            "Computed from wages.csv: mean wage equals 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None and rows["task"].status == "completed"
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert "35.0" in assistant_msgs[0]
    assert not assistant_msgs[0].startswith("The plan ran and verified:")
    assert journey.script_consumed == 4


def test_unverified_stop_reports_exact_completion_stop_v6_criterion(
    client, authorized_client, monkeypatch, tmp_path
):
    wrong_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text("
        "json.dumps({'other': 1.0}))\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(required_keys=["mean"]),
        _python_tool_call_response("call-c1", wrong_source),
        _stop_text_entry(
            json.dumps(
                {"action": "stop", "reason": "required key mean absent"}
            )
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    msg = assistant_msgs[0]
    assert "compute" in msg
    assert "check-compute" in msg or "mean" in msg


# ---------------------------------------------------------------------------
# Slice 5C-1 — Connected G3 & J02 (product-created repair + autonomous re-plan)
# ---------------------------------------------------------------------------

def _decoded_png_dimensions(data: bytes) -> tuple[int, int]:
    """Read the IHDR width/height from a PNG byte string (the product's own chart)."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG signature"
    assert data[12:16] == b"IHDR", "IHDR chunk must lead"
    return struct.unpack(">II", data[16:24])


def test_connected_keyerror_repair_same_step(
    client, authorized_client, monkeypatch, tmp_path
):
    """G3 (connected): one product-created worker repairs a KeyError on the
    SAME logical step, and that step's verification covers BOTH a numeric JSON
    product AND a real PNG chart decoded through the ``ImageStructureCriterion``.

    Zero task/plan/verdict rows are seeded: the upload door, real inbox
    admission, the durable queue and the real worker mint and version them. The
    first attempt raises a KeyError, the product diagnoses it, then retries the
    corrected source on the same step and verifies it. Both completion
    criteria (json_shape over result.json and image_structure over chart.png)
    must pass for the step to land verified, so a verified ``compute`` step is
    the product's own proof that the PNG it published decodes at the reviewed
    dimensions - never a test-side verifier call.
    """
    bad_source = (
        "import csv, json, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "vals = [float(r['salary']) for r in rows]\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
        "    json.dumps({'mean': sum(vals) / len(vals)}))\n"
    )
    good_source = (
        "import csv, json, os, struct, zlib\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "vals = [float(r['wage']) for r in rows]\n"
        "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
        "(out / 'result.json').write_text(json.dumps({'mean': sum(vals) / len(vals)}))\n"
        "w, h = 4, 4\n"
        "ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)\n"
        "raw = b''.join(b'\\x00' + b'\\x1f\\x8b\\x23' * w for _ in range(h))\n"
        "idat = zlib.compress(raw)\n"
        "def _chunk(t, d):\n"
        "    body = t + d\n"
        "    return struct.pack('>I', len(d)) + body + struct.pack('>I', zlib.crc32(body) & 0xFFFFFFFF)\n"
        "png = (b'\\x89PNG\\r\\n\\x1a\\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', idat) + _chunk(b'IEND', b''))\n"
        "(out / 'chart.png').write_bytes(png)\n"
    )
    responses = [
        _interpret_task_response(),
        {
            "expects": {"contains": ["Stage: draft the executable plan"]},
            "answer": {
                "parts": [
                    json.dumps(
                        {
                            "plan": {
                                "goal": "Compute the mean wage and draw a wage chart",
                                "summary": "Publish result.json and a chart.png",
                                "constraints": [],
                                "milestones": [
                                    {"id": "m1", "title": "Compute and chart", "phase": "act", "status": "active"}
                                ],
                                "steps": [
                                    {
                                        "id": "compute",
                                        "title": "Compute the mean wage and draw a wage chart",
                                        "milestone_id": "m1",
                                        "capability": "python_execute",
                                        "profile_id": "standard",
                                        "input_names": ["wages.csv"],
                                        "output_aliases": ["result.json", "chart.png"],
                                        "reviewed_checks": [
                                            {
                                                "criterion_id": "check-mean",
                                                "kind": "json_shape",
                                                "required": True,
                                                "required_keys": ["mean"],
                                                "output_alias": "result.json",
                                            },
                                            {
                                                "criterion_id": "check-chart",
                                                "kind": "image_structure",
                                                "required": True,
                                                "minimum_width": 2,
                                                "minimum_height": 2,
                                                "output_alias": "chart.png",
                                            },
                                        ],
                                    }
                                ],
                            }
                        }
                    )
                ],
                "finish_reason": "stop",
            },
        },
        _python_tool_call_response("call-g1", bad_source),
        _stop_text_entry(
            json.dumps(
                {
                    "diagnosis": "KeyError on column 'salary'; the header is 'wage'",
                    "corrected_approach": "Read r['wage'] and also publish a chart.png",
                }
            ),
            contains=["Stage: diagnose settled failure"],
        ),
        {
            "expects": {"tools_include": ["python_execute"]},
            "answer": {
                "tool_call": {
                    "name": "python_execute",
                    "arguments": {
                        "profile_id": "standard",
                        "source": good_source,
                        "input_ids": {"wages.csv": "@upload:0"},
                        "output_media": {
                            "result.json": "application/json",
                            "chart.png": "image/png",
                        },
                    },
                },
                "finish_reason": "tool_calls",
            },
        },
        _stop_text_entry(
            "The verified mean wage across wages.csv is 35.0, charted at 4x4.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage and draw a wage chart")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    assert rows["task"].status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    # A verified step means BOTH required criteria passed (json_shape mean AND
    # image_structure over the published PNG) - the product's own verdict.
    assert json.loads(rows["task"].verified_steps_json) == ["compute"]
    assert len(rows["operations"]) == 2
    assert [op.status for op in rows["operations"]] == ["failed", "succeeded"]
    assert len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert [src.version for src in rows["sources"]] == [1, 2]
    assert rows["sources"][1].parent_source_id == rows["sources"][0].id
    assert journey.script_consumed == 6
    assert any("35.0" in m.content for m in rows["messages"] if m.role == "assistant")

    # The published chart is a real PNG at the reviewed dimensions, read back
    # from the product's own store - the same bytes the ImageStructureCriterion
    # decoded to land the passing verdict above.
    from src.openship.artifacts.models import Artifact

    succeeded = rows["operations"][1]
    with TestSessionLocal() as db:
        published_chart = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == succeeded.id,
                Artifact.display_name == "chart.png",
            )
            .one()
        )
    chart_bytes = (journey.store.root / published_chart.relative_storage_key).read_bytes()
    width, height = _decoded_png_dimensions(chart_bytes)
    assert width >= 2 and height >= 2


def test_connected_wrong_result_zero_exit_unverified_repairs(
    client, authorized_client, monkeypatch, tmp_path
):
    """G3 (connected): a zero-exit program that computes the WRONG value under
    the reviewed key stays unverified (the product's numeric_value criterion
    bounds the mean), and the product repairs the same logical step to a value
    that lands verified - no seeded rows, the verdict comes from the stored
    product bytes."""
    wrong_source = (
        "import json, os\n"
        "from pathlib import Path\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
        "    json.dumps({'stats': {'mean': 35.0}}))\n"
    )
    good_source = (
        "import csv, json, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "vals = [float(r['wage']) for r in rows]\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
        "    json.dumps({'mean': sum(vals) / len(vals)}))\n"
    )
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(required_keys=["mean"]),
        _python_tool_call_response("call-w1", wrong_source),
        _stop_text_entry(
            json.dumps(
                {"action": "repair", "reason": "result.json has no top-level mean key"}
            ),
            contains=["Stage: assess next step outcome"],
        ),
        _python_tool_call_response("call-w2", good_source),
        _stop_text_entry(
            "The verified mean wage is 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    assert rows["task"].status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    assert json.loads(rows["task"].verified_steps_json) == ["compute"]
    # Both attempts exit cleanly; the WRONG value left the step unverified, so
    # the product repaired it - the ledger shows two succeeded operations.
    assert [op.status for op in rows["operations"]] == ["succeeded", "succeeded"]
    assert len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert [src.version for src in rows["sources"]] == [1, 2]
    assert journey.script_consumed == 6


def _fail_key(col: str) -> str:
    return (
        "import csv, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        f"_ = rows[0][{col!r}]\n"
    )


def test_connected_repeated_failure_pair_stops(
    client, authorized_client, monkeypatch, tmp_path
):
    """G3 (connected): the SAME failure twice is a no-progress pair - the product
    stops before exhausting and never dispatches a third attempt, with no
    exhaustion event published."""
    fail_same_1 = _fail_key("bad_col")
    fail_same_2 = "# retry comment only\n" + fail_same_1
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-p1", fail_same_1),
        _stop_text_entry(
            json.dumps({"diagnosis": "KeyError bad_col", "corrected_approach": "retry"})
        ),
        _python_tool_call_response("call-p2", fail_same_2),
        # Must NOT dispatch a third attempt
        _python_tool_call_response("call-p3", fail_same_1),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 2
    assert len(rows["attempts"]) == 2
    assert rows["exhaustion_events"] == []
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs and (
        "repeated" in assistant_msgs[-1].lower()
        or "same failure" in assistant_msgs[-1].lower()
    )


def test_connected_repair_exhaustion_emits_event(
    client, authorized_client, monkeypatch, tmp_path
):
    """G3 (connected): three DISTINCT failures reach the default per-step ceiling
    - the product dispatches no fourth attempt and publishes exactly one
    ``task.repair_exhausted`` event, leaving the step unverified."""
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-t1", _fail_key("k1")),
        _stop_text_entry(json.dumps({"diagnosis": "KeyError k1", "corrected_approach": "try k2"})),
        _python_tool_call_response("call-t2", _fail_key("k2")),
        _stop_text_entry(json.dumps({"diagnosis": "KeyError k2", "corrected_approach": "try k3"})),
        _python_tool_call_response("call-t3", _fail_key("k3")),
        # Must NEVER reach attempt 4
        _python_tool_call_response("call-t4", _fail_key("k4")),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch, client, authorized_client, tmp_path, responses=responses
    )
    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert len(rows["operations"]) == 3
    assert len(rows["attempts"]) == 3
    assert len(rows["sources"]) == 3
    assert len(rows["exhaustion_events"]) == 1
    assert rows["task"] is not None
    assert json.loads(rows["task"].verified_steps_json) == []
    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs and "compute" in assistant_msgs[-1]


def test_connected_discovery_automatically_revises_plan_and_synthesizes_answer(
    client, authorized_client, monkeypatch, tmp_path
):
    """J02 (connected CF leg): the product discovers exact data with a
    workspace-read step, then ``assess_next`` AUTOMATICALLY re-plans at
    ``revision=2`` to add a compute step, keeps the unaffected Step 1 verified,
    binds the discovered artifact via ``bind_workspace_reads_for_step`` and
    executes ``python_execute``, verifies independently, and ``synthesize_answer``
    grounds the final answer in the persisted evidence. Zero seeded rows."""
    from src.openship.runs.tasks.models import TaskPlanRecord

    read_plan = {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Read the saved wages.csv and compute the mean wage",
                            "summary": "A workspace read discovers the wages data first",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Read and compute", "phase": "act", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "read",
                                    "title": "Read the saved wages.csv",
                                    "milestone_id": "m1",
                                    "intent": "discover the wages data in the workspace",
                                    "capability": "workspace_read",
                                    "input_names": ["wages.csv"],
                                    "output_aliases": ["workspace-read.json"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "read-keys",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": [
                                                "path",
                                                "start_line",
                                                "end_line",
                                                "total_lines",
                                                "sha256",
                                                "content",
                                            ],
                                            "output_alias": "workspace-read.json",
                                        }
                                    ],
                                },
                                {
                                    "id": "compute",
                                    "title": "Compute the mean wage into result.json",
                                    "milestone_id": "m1",
                                    "capability": "python_execute",
                                    "profile_id": "standard",
                                    "output_aliases": ["result.json"],
                                    "dependencies": ["read"],
                                    "input_selectors": [
                                        {"step_id": "read", "alias": "workspace-read.json"}
                                    ],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "compute-partial",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": ["interim"],
                                            "output_alias": "result.json",
                                        }
                                    ],
                                },
                            ],
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }
    revised_plan = {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Read the saved wages.csv and compute the mean wage",
                            "summary": "A workspace read discovers the wages data first",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Read and compute", "phase": "act", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "read",
                                    "title": "Read the saved wages.csv",
                                    "milestone_id": "m1",
                                    "intent": "discover the wages data in the workspace",
                                    "capability": "workspace_read",
                                    "input_names": ["wages.csv"],
                                    "output_aliases": ["workspace-read.json"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "read-keys",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": [
                                                "path",
                                                "start_line",
                                                "end_line",
                                                "total_lines",
                                                "sha256",
                                                "content",
                                            ],
                                            "output_alias": "workspace-read.json",
                                        }
                                    ],
                                },
                                {
                                    "id": "compute",
                                    "title": "Compute the mean wage into result.json",
                                    "milestone_id": "m1",
                                    "capability": "python_execute",
                                    "profile_id": "standard",
                                    "output_aliases": ["result.json"],
                                    "dependencies": ["read"],
                                    "input_selectors": [
                                        {"step_id": "read", "alias": "workspace-read.json"}
                                    ],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "mean-wage",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": ["mean"],
                                            "output_alias": "result.json",
                                        }
                                    ],
                                },
                            ],
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }
    compute_source = (
        "import csv, json, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "vals = [float(r['wage']) for r in rows]\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
        "    json.dumps({'mean': sum(vals) / len(vals)}))\n"
    )
    responses = [
        _interpret_task_response(),
        read_plan,
        {
            "expects": {"tools_include": ["workspace_read"]},
            "answer": {
                "tool_call": {
                    "name": "workspace_read",
                    "arguments": {
                        "operation": "read_file",
                        "path": "wages.csv",
                        "max_bytes": 4096,
                    },
                },
                "finish_reason": "tool_calls",
            },
        },
        _stop_text_entry(
            json.dumps(
                {
                    "action": "revise",
                    "reason": "the read discovered wages; add a compute step over them",
                }
            ),
            contains=["Stage: assess next step outcome"],
        ),
        revised_plan,
        _python_tool_call_response("call-j2", compute_source),
        _stop_text_entry(
            "The verified read and compute published result.json with mean wage 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conv_id = _repair_journey(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        responses=responses,
        pinned_episode=True,
    )
    journey.enable_workspace()
    journey.seed_workspace_file("wages.csv", _REPAIR_WAGES_CSV)
    assert journey.submit("Read the saved wages.csv and compute the mean wage")[
        "status_code"
    ] == 202
    assert journey.drain() == [True]

    rows = _conversation_artifacts(conv_id)
    assert rows["task"] is not None
    task = rows["task"]
    assert task.status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    # The product re-planned: two durable plan revisions, the current one is 2.
    assert task.current_revision == 2
    with TestSessionLocal() as db:
        plan_rows = (
            db.query(TaskPlanRecord).filter_by(task_id=task.id).order_by(TaskPlanRecord.revision).all()
        )
    assert [row.revision for row in plan_rows] == [1, 2]

    # The unaffected Step 1 stays verified across the re-plan, and the new Step 2
    # verifies independently - both land in the persisted verified set.
    assert set(json.loads(task.verified_steps_json)) == {"read", "compute"}

    # Step attempts: one per logical step across the two revisions.
    assert [att.step_id for att in rows["attempts"]] == ["read", "compute"]
    assert journey.script_consumed == 7

    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert "35.0" in assistant_msgs[0]


def test_validate_optional_citations_raises_valid_provider_error_on_unadmitted_token():
    """Unadmitted citation tokens must raise ProviderError('invalid_response'), not ValueError."""
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.nodes.repair import validate_optional_citations
    from src.openship.runs.sessions.evidence import EvidenceCatalog, _catalog_digest

    payload = {
        "session_id": uuid.uuid4(),
        "run_id": uuid.uuid4(),
        "admitted_message_ids": (),
        "message_refs": (),
        "artifact_refs": (),
        "result_refs": (),
    }
    catalog = EvidenceCatalog(**payload, digest=_catalog_digest(payload))
    with pytest.raises(ProviderError) as caught:
        validate_optional_citations(catalog, "bad ref message:00000000-0000-0000-0000-000000000000")
    assert caught.value.code == "invalid_response"


def _seed_non_python_failed_step(
    monkeypatch,
    tmp_path,
    *,
    error_code: str | None,
    result_json: str | None,
):
    from src.openship.runs.tasks.models import TaskPlanRecord
    from src.openship.runs.tasks.v6_contracts import canonical_plan_bytes

    lane = _lane(
        monkeypatch,
        tmp_path,
        with_upload=False,
        content="Search for refurbished Dell laptops",
    )
    task_id = uuid.uuid4()
    op_id = uuid.uuid4()
    cap_ref = _cap_ref("brave_web_search")
    plan = _v2_plan(
        task_id=task_id,
        goal="Search for refurbished Dell laptops",
        steps=(
            TaskStepV2(
                id="search",
                title="Search web for Dell laptops",
                capability=cap_ref,
                dependencies=(),
                output_aliases=(),
                completion_criteria=(),
            ),
        ),
    )
    plan_bytes = canonical_plan_bytes(plan)
    plan_digest = hashlib.sha256(plan_bytes).hexdigest()

    with TestSessionLocal() as db:
        db.add(
            TaskRecord(
                id=task_id,
                run_id=lane["run_id"],
                conversation_id=lane["conversation_id"],
                project_id=lane["project_id"],
                initiator_id=lane["user_id"],
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=1,
                status="running",
                digest=plan_digest,
            )
        )
        db.add(
            TaskPlanRecord(
                task_id=task_id,
                run_id=lane["run_id"],
                revision=1,
                digest=plan_digest,
                status="validated",
                plan_json=plan_bytes.decode("utf-8"),
            )
        )
        db.add(
            ToolOperation(
                id=op_id,
                run_id=lane["run_id"],
                conversation_id=lane["conversation_id"],
                project_id=lane["project_id"],
                principal_id=lane["user_id"],
                logical_call_id="search:1:1",
                capability_id="brave_web_search",
                capability_version=cap_ref.version,
                manifest_digest=cap_ref.manifest_digest,
                arguments_json='{"query":"refurbished Dell laptop"}',
                arguments_digest=_digest("args"),
                request_digest=_digest("req"),
                configuration_revision="rev-1",
                execution_bundle_digest=_digest("bundle"),
                status="failed",
                error_code=error_code,
                result_json=result_json,
            )
        )
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=lane["run_id"],
                plan_revision=1,
                step_id="search",
                ordinal=1,
                graph_version=6,
                cycle_id=uuid.uuid4(),
                cycle_ordinal=1,
                operation_id=op_id,
                status="failed",
                diagnostic_artifact_id=None,
                diagnostic_digest=None,
                finished_at=datetime.now(UTC),
            )
        )
        db.commit()
    return lane, task_id, op_id


def test_non_python_tool_failure_diagnoses_via_tool_failure_report(monkeypatch, tmp_path):
    """Non-Python steps without diag_artifact project ToolFailureReportV1 in diagnose_failure."""
    from src.openship.runs.nodes.repair import build_nodes as build_repair_nodes

    lane, task_id, op_id = _seed_non_python_failed_step(
        monkeypatch,
        tmp_path,
        error_code="rate_limited",
        result_json=json.dumps({"message": "429 Too Many Requests"}),
    )
    captured_requests = []

    class Clients:
        last_attempt_id = None

        @staticmethod
        def diagnose_failure(req):
            captured_requests.append(req)
            return ProviderTurnResult(
                text=json.dumps(
                    {
                        "diagnosis": "Search provider rate limited the request.",
                        "corrected_approach": "Retry search with a narrower query.",
                    }
                ),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=lane["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=Clients(),
        run_id=lane["run_id"],
    )
    repair_nodes = build_repair_nodes(runtime_factory=lambda: runtime)
    entries = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(
                kind="message", record_id=lane["message_id"], run_id=lane["run_id"]
            ),
            message={"role": "user", "content": "Search for refurbished Dell laptops"},
        ).model_dump(mode="json")
    ]
    out = repair_nodes["diagnose_failure"](
        {
            "task_id": str(task_id),
            "entries": entries,
            "task_cursor": {"step_id": "search", "attempt": 1, "operation_id": str(op_id)},
        }
    )
    assert out["cursor"]["stage"] == "prepare_repair"
    assert "stopped" not in out["task_cursor"]
    assert out["task_cursor"]["repair_step_id"] == "search"
    assert "Search provider rate limited" in out["task_cursor"]["repair_diagnosis"]
    assert out["task_cursor"]["failure_fingerprint"]
    assert len(captured_requests) == 1
    prompt_text = captured_requests[0].messages[-1].content
    assert "Capability: brave_web_search; error_code=rate_limited; retryable=True" in prompt_text
    assert "Summary: 429 Too Many Requests" in prompt_text


def test_diagnose_failure_missing_diagnostic_report_guard(monkeypatch, tmp_path):
    """missing_diagnostic_report still fires when neither diag_artifact nor op error/result exists."""
    from src.openship.runs.nodes.repair import build_nodes as build_repair_nodes

    lane, task_id, op_id = _seed_non_python_failed_step(
        monkeypatch,
        tmp_path,
        error_code=None,
        result_json=None,
    )
    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=lane["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=SimpleNamespace(last_attempt_id=None),
        run_id=lane["run_id"],
    )
    repair_nodes = build_repair_nodes(runtime_factory=lambda: runtime)
    entries = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(
                kind="message", record_id=lane["message_id"], run_id=lane["run_id"]
            ),
            message={"role": "user", "content": "Search for refurbished Dell laptops"},
        ).model_dump(mode="json")
    ]
    out = repair_nodes["diagnose_failure"](
        {
            "task_id": str(task_id),
            "entries": entries,
            "task_cursor": {"step_id": "search", "attempt": 1, "operation_id": str(op_id)},
        }
    )
    assert out["task_cursor"]["stopped"] == "missing_diagnostic_report"
    assert out["cursor"]["stage"] == "repair_stop"


def test_python_output_invalid_triggers_assess_next_and_diagnose_failure(
    monkeypatch, tmp_path
):
    """Regression for cf9f6d83: python_output_invalid with missing:<alias> findings must
    decode cleanly, trigger auto-repair instead of missing_diagnostic_report, and
    surface findings + stdout to diagnose_failure."""
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.config import settings
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.python_publication import _diagnostic_body
    from src.openship.runs.nodes.reasoning import build_nodes as build_reasoning_nodes
    from src.openship.runs.nodes.repair import build_nodes as build_repair_nodes
    from src.openship.runs.tasks.allowances import TaskAllowanceRecord
    from src.openship.runs.tasks.models import TaskPlanRecord
    from src.openship.runs.tasks.v6_contracts import canonical_plan_bytes

    store_root = tmp_path / "artifact-store"
    storage_id = uuid.uuid4()
    LocalArtifactStore(store_root, storage_id).initialize()
    monkeypatch.setattr(settings, "artifact_root", str(store_root))
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    goal = "Plot AAPL weekly chart"
    lane = _lane(monkeypatch, tmp_path, with_upload=False, content=goal)
    task_id = uuid.uuid4()
    op_id = uuid.uuid4()
    plan_rev_id = uuid.uuid4()
    diag_id = uuid.uuid4()
    py_ref = _cap_ref("python_execute")
    plan = _v2_plan(
        task_id=task_id,
        goal=goal,
        steps=(
            TaskStepV2(
                id="chart",
                title="Generate weekly chart",
                capability=py_ref,
                dependencies=(),
                output_aliases=("chart_png",),
                completion_criteria=(),
            ),
        ),
    )
    plan_bytes = canonical_plan_bytes(plan)
    plan_digest = hashlib.sha256(plan_bytes).hexdigest()
    report = PythonExecutionReportV1(
        schema_version=1,
        operation_id=op_id,
        run_id=lane["run_id"],
        task_id=task_id,
        plan_revision_id=plan_rev_id,
        step_id="chart",
        attempt=1,
        source_artifact_id=uuid.uuid4(),
        source_digest="a" * 64,
        outcome="output_invalid",
        completion_observed=True,
        exit_code=0,
        findings=("missing:chart_png", "unexpected output file"),
        diagnostics=DiagnosticSummaryV1(
            stdout="261 weekly candles written",
            stderr="",
            diagnostics_available=True,
        ),
    )
    body = _diagnostic_body(report)
    report_digest = hashlib.sha256(body).hexdigest()
    result_envelope = {
        "schema_version": 1,
        "operation_id": str(op_id),
        "run_id": str(lane["run_id"]),
        "task_id": str(task_id),
        "plan_revision_id": str(plan_rev_id),
        "step_id": "chart",
        "attempt": 1,
        "source_artifact_id": str(report.source_artifact_id),
        "source_digest": report.source_digest,
        "outcome": "output_invalid",
        "error_code": "python_output_invalid",
        "completion_observed": True,
        "exit_code": 0,
        "findings": ["missing:chart_png", "unexpected output file"],
        "diagnostic_artifact_id": str(diag_id),
        "diagnostic_digest": report_digest,
        "report_digest": report_digest,
        "diagnostics_available": True,
        "diagnostic_excerpt": "",
        "evidence_refs": [f"artifact:{diag_id}:{report_digest}"],
    }

    with TestSessionLocal() as db:
        db.add(
            TaskRecord(
                id=task_id,
                run_id=lane["run_id"],
                conversation_id=lane["conversation_id"],
                project_id=lane["project_id"],
                initiator_id=lane["user_id"],
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=1,
                status="running",
                digest=plan_digest,
            )
        )
        db.add(
            TaskPlanRecord(
                id=plan_rev_id,
                task_id=task_id,
                run_id=lane["run_id"],
                revision=1,
                digest=plan_digest,
                status="validated",
                plan_json=plan_bytes.decode("utf-8"),
            )
        )
        db.add(
            TaskAllowanceRecord(
                task_id=task_id,
                base_json=json.dumps(
                    {
                        "steps": 16,
                        "model_turns": 32,
                        "generation_attempts": 64,
                        "output_tokens": 48000,
                        "tool_calls": 16,
                        "active_ms": 600000,
                    }
                ),
                consumed_json="{}",
                reserved_json="{}",
                usage_json="{}",
            )
        )
        db.add(
            TaskRepairCycle(
                id=uuid.uuid4(),
                task_id=task_id,
                ordinal=1,
                total_attempts=3,
                status="active",
            )
        )
        db.add(
            ToolOperation(
                id=op_id,
                run_id=lane["run_id"],
                conversation_id=lane["conversation_id"],
                project_id=lane["project_id"],
                principal_id=lane["user_id"],
                logical_call_id="chart:1:1",
                capability_id="python_execute",
                capability_version=py_ref.version,
                manifest_digest=py_ref.manifest_digest,
                arguments_json="{}",
                arguments_digest=_digest("args"),
                request_digest=_digest("req"),
                configuration_revision="rev-1",
                execution_bundle_digest=_digest("bundle"),
                status="failed",
                error_code="python_output_invalid",
                result_json=json.dumps(result_envelope),
                result_digest=hashlib.sha256(
                    json.dumps(result_envelope).encode("utf-8")
                ).hexdigest(),
            )
        )
        diag_key = (
            f"projects/{lane['project_id']}/conversations/{lane['conversation_id']}"
            f"/artifacts/{diag_id}/content"
        )
        diag_row = Artifact(
            id=diag_id,
            project_id=lane["project_id"],
            conversation_id=lane["conversation_id"],
            originating_run_id=lane["run_id"],
            originating_operation_id=op_id,
            kind="upload",
            media_type="application/json",
            display_name=f"python-report-{op_id}.json",
            sha256=report_digest,
            size_bytes=len(body),
            relative_storage_key=diag_key,
            status="ready",
            mutability="immutable",
            source="generated",
        )
        db.add(diag_row)
        target = store_root / diag_key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=lane["run_id"],
                plan_revision=1,
                step_id="chart",
                ordinal=1,
                graph_version=6,
                operation_id=op_id,
                status="failed",
                diagnostic_artifact_id=diag_id,
                diagnostic_digest=report_digest,
                input_digest=_digest("chart-in"),
                result_digest=_digest("chart-res"),
                finished_at=datetime.now(UTC),
            )
        )
        db.commit()

    captured_requests = []

    class Clients:
        last_attempt_id = None

        @staticmethod
        def diagnose_failure(req):
            captured_requests.append(req)
            return ProviderTurnResult(
                text=json.dumps(
                    {
                        "diagnosis": "Matplotlib appended .png so chart_png was missing.",
                        "corrected_approach": "Save directly to OPENSHIP_OUTPUT_DIR/chart_png using format='png'.",
                    }
                ),
                selected_profile_id="primary",
                finish_reason="stop",
            )

    runtime = SessionRuntime(
        owner=None,
        claim=lane["claim"],
        execution=lane["execution"],
        model_config=RunModelConfig.model_construct(
            schema_version=1,
            primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
            fallbacks=(),
            limits=RunLimits(),
        ),
        session_factory=TestSessionLocal,
        clients=Clients(),
        run_id=lane["run_id"],
    )
    entries = [
        ConversationEntry(
            id=uuid.uuid4(),
            sequence=0,
            provenance=EntryProvenance(
                kind="message", record_id=lane["message_id"], run_id=lane["run_id"]
            ),
            message={"role": "user", "content": goal},
        ).model_dump(mode="json")
    ]
    reasoning_nodes = build_reasoning_nodes(runtime_factory=lambda: runtime)
    repair_nodes = build_repair_nodes(runtime_factory=lambda: runtime)
    state = {
        "task_id": str(task_id),
        "plan": json.loads(plan.model_dump_json()),
        "entries": entries,
        "task_cursor": {
            "step_id": "chart",
            "attempt": 1,
            "operation_id": str(op_id),
            "verification_passed": False,
        },
    }
    assess_out = reasoning_nodes["assess_next"](state)
    assert assess_out["cursor"]["stage"] == "diagnose_failure"

    diag_out = repair_nodes["diagnose_failure"](
        {**state, "task_cursor": assess_out["task_cursor"]}
    )
    assert diag_out["cursor"]["stage"] == "prepare_repair", diag_out
    assert diag_out["task_cursor"]["repair_step_id"] == "chart"
    assert "format='png'" in diag_out["task_cursor"]["repair_diagnosis"]
    prompt_text = captured_requests[0].messages[-1].content
    assert "missing:chart_png" in prompt_text
    assert "unexpected output file" in prompt_text
    assert "261 weekly candles written" in prompt_text



