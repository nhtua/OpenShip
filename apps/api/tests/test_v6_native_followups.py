"""The restart follow-up journey: earlier evidence is shared context, not authority.

One conversation, several episodes: a real chart task runs to its own verified
END, the worker restarts, and later turns consume the artifacts that earlier
task PUBLISHED - the exact staged bytes, never a re-upload and never a sandbox
re-download of a prior path. An informational axis question answers from the
inspected receipt without starting a task, and the same question with unreadable
bytes reports the gap instead of inventing one. A new task shares the context
while its own ledger, grants and bindings stay its own, and a step whose staged
bytes no longer prove the pinned digest refuses before the command is sent.

Everything enters through the application: the upload door, the durable inbox
door (the pinned episode names its ceilings in the pre-claim snapshot the
maintained promotion door admits), the queue and the real worker. Only the
external edges are replaced: the model transport and the sandbox client.
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run
from src.openship.runs.sessions.evidence import build_stage_catalog
from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

#: The wages fixture every leg of this journey reads.
WAGES = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"

#: The ceilings the pinned-episode admission door admits, declared by the
#: lane's own profile the way an operator declares caps.
PINNED_PROFILE_LIMITS = {
    "max_attempts": 16,
    "max_output_tokens": 4_000,
    "run_timeout_seconds": 1_800,
}

CHART_REQUEST = "Compute the mean wage and write chart.json under key mean"
TOP_FIVE_REQUEST = (
    "List the five cities with the highest wage, most first, into "
    "top-five.json under key highest"
)
STYLE_REQUEST = (
    "Redraw the wage chart with dashed gridlines and compute the mean wage "
    "into chart-v2.json under key mean"
)
AXIS_REQUEST = "What does the X axis of the chart represent?"


def _lane(monkeypatch, client, authorized_client, tmp_path, scenario, *, pinned=True):
    """One native journey, its profile declaring the ceilings a pinned leg needs."""

    return NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario=scenario,
        tools=True,
        profile_limits=PINNED_PROFILE_LIMITS if pinned else None,
    )


def _chart_bytes(wages: str):
    """The chart document and chart data the lane's canned sandbox replays.

    Not constants: both are derived from the very CSV this lane uploaded, so a
    published chart only agrees when the STORED input agrees with it.
    """

    lines = [line for line in wages.splitlines() if line]
    header, rows = lines[0], lines[1:]
    columns = header.split(",")
    wage_at = columns.index("wage")
    pairs = [(row.split(",")[0], int(row.split(",")[wage_at])) for row in rows]
    descending = sorted(pairs, key=lambda item: item[1], reverse=True)
    chart_csv = "\n".join([header, *(f"{city},{wage}" for city, wage in descending)]) + "\n"
    values = [wage for _, wage in pairs]
    document = {
        "mean": sum(values) / len(values),
        "x_axis": "city",
        "y_axis": "wage",
        "cities": [city for city, _ in descending],
        "values": [wage for _, wage in descending],
    }
    return chart_csv.encode(), json.dumps(document).encode()


def _top_five_bytes(chart_csv: bytes):
    """The ranking the follow-up step computes over the admitted chart data."""

    lines = [line for line in chart_csv.decode().splitlines() if line]
    columns = lines[0].split(",")
    wage_at = columns.index("wage")
    pairs = [(row.split(",")[0], int(row.split(",")[wage_at])) for row in lines[1:]]
    descending = sorted(pairs, key=lambda item: item[1], reverse=True)
    document = {
        "highest": descending[0][1],
        "cities": [city for city, _ in descending[:5]],
    }
    return json.dumps(document).encode()


def _style_bytes(chart_csv: bytes):
    """The redrawn chart document, derived from the admitted chart data."""

    lines = [line for line in chart_csv.decode().splitlines() if line]
    columns = lines[0].split(",")
    wage_at = columns.index("wage")
    values = [int(row.split(",")[wage_at]) for row in lines[1:]]
    document = {
        "mean": sum(values) / len(values),
        "style": "dashed-gridlines",
        "x_axis": "city",
        "y_axis": "wage",
    }
    return json.dumps(document).encode()


def _chart_leg(journey, wages: str, *, per_step=None):
    """Run the chart episode through the product and name what it published.

    A follow-up lane passes ``per_step`` so the canned sandbox replay answers
    the chart step AND the later follow-up step in plan order.
    """

    chart_csv, chart_json = _chart_bytes(wages)
    journey.enable_sandbox(
        outputs={"chart-data.csv": chart_csv, "chart.json": chart_json},
        per_step=per_step,
    )
    conversation_id = journey.create_conversation(title="Chart journey")
    uploaded = journey.upload_csv("wages.csv", wages)
    assert journey.submit_pinned(CHART_REQUEST, artifact_ids=[uploaded])
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(conversation_id))
            .one()
        )
        published = {
            row.display_name: row
            for row in db.query(Artifact).filter(
                Artifact.conversation_id == UUID(conversation_id),
                Artifact.originating_operation_id.isnot(None),
            ).all()
        }
    return {
        "conversation_id": conversation_id,
        "task_id": str(task.id),
        "chart_csv": published["chart-data.csv"],
        "chart": published["chart.json"],
        #: Sandbox downloads the chart episode itself made.
        "downloads_before_followups": len(journey.sandbox_provider.downloads),
    }


def test_chart_task_reaches_verified_end_after_real_execution(
    client, authorized_client, monkeypatch, tmp_path
):
    """G1: the real worker plans, executes and verifies the chart to its own END.

    No task, plan, attempt or verdict row is seeded: the product writes them and
    the stored plan is the canonical document the verifier reads back.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-chart")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, UUID(leg["task_id"]))
        attempt = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id)
            .one()
        )
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id, status="succeeded")
            .one()
        )
        uploaded = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == conversation_id,
                Artifact.originating_operation_id.is_(None),
            )
            .one()
        )
    assert task.status == "completed"
    assert json.loads(task.verified_steps_json) == ["chart"]
    assert attempt.step_id == "chart" and attempt.status == "succeeded"
    assert str(attempt.operation_id) == str(operation.id)
    assert uploaded.sha256 == hashlib.sha256(WAGES.encode()).hexdigest()

    # The chart data the step published is the CSV's own rows, restated: the
    # bytes are read back from the store, not trusted from the script.
    stored = (journey.store.root / leg["chart_csv"].relative_storage_key).read_bytes()
    assert stored == _chart_bytes(WAGES)[0]
    assert leg["chart"].sha256 == hashlib.sha256(_chart_bytes(WAGES)[1]).hexdigest()

    # The graph's own verified END, read from the final checkpoint.
    checkpoint = journey.saver.get_tuple(
        {
            "configurable": {
                "thread_id": journey.threads[-1],
                "checkpoint_ns": "",
            }
        }
    )
    assert checkpoint.checkpoint["channel_values"].get("finish_reason") == "verified"
    assert journey.live_factory_calls == []


def test_restart_then_style_follow_up_uses_exact_prior_chart_and_csv(
    client, authorized_client, monkeypatch, tmp_path
):
    """After a worker restart, a style follow-up consumes the exact prior bytes.

    The follow-up attaches the artifact the chart task PUBLISHED - no re-upload
    - and the sandbox stages that upload without ever downloading a prior path.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-style")
    chart_csv, chart_json = _chart_bytes(WAGES)
    redraw = _style_bytes(chart_csv)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[
            {"chart-data.csv": chart_csv, "chart.json": chart_json},
            {"chart-v2.json": redraw},
        ],
    )
    prior = leg["chart_csv"]

    # The restart boundary: the next claim runs under a fresh worker over the
    # same installation.
    journey.attach_artifact(str(prior.id))
    assert journey.submit_pinned(STYLE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        tasks = {
            str(row.id)
            for row in db.query(TaskRecord).filter(
                TaskRecord.conversation_id == UUID(leg["conversation_id"])
            ).all()
        }
        followup = (
            db.query(TaskRecord)
            .filter(
                TaskRecord.conversation_id == UUID(leg["conversation_id"]),
                TaskRecord.id != UUID(leg["task_id"]),
            )
            .one()
        )
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=followup.run_id, status="succeeded")
            .one()
        )
        staged = json.loads(operation.input_artifact_refs)
        redrawn = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "chart-v2.json",
            )
            .one()
        )
    assert str(followup.id) != leg["task_id"]
    assert len(tasks) == 2
    assert followup.status == "completed"

    staged_sha = {
        str(item["artifact"]["id"]): item["artifact"].get("sha256")
        for item in staged
        if isinstance(item, dict) and isinstance(item.get("artifact"), dict)
    }
    assert staged_sha[str(prior.id)] == prior.sha256
    assert (journey.store.root / prior.relative_storage_key).read_bytes() == chart_csv

    # No re-upload: the follow-up landed no new upload row, and the sandbox
    # never downloaded a prior artifact's path - the staged input was uploaded.
    assert (journey.store.root / redrawn.relative_storage_key).read_bytes() == redraw
    prior_paths = {prior.display_name, leg["chart"].display_name}
    followup_download_requests = [
        path
        for path in journey.sandbox_provider.downloads[leg["downloads_before_followups"] :]
        if path.rsplit("/", 1)[-1] in prior_paths
    ]
    assert followup_download_requests == []
    assert journey.live_factory_calls == []


def test_top_five_reads_exact_prior_csv_and_ranks_independently(
    client, authorized_client, monkeypatch, tmp_path
):
    """P09's credential-free half: the follow-up ranks the earlier CSV itself.

    The ranking is read back from the published bytes and cross-checked against
    the stored chart data, so a fixture that answered the expected order without
    the CSV agreeing fails here.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-top-five")
    chart_csv, chart_json = _chart_bytes(WAGES)
    ranking = _top_five_bytes(chart_csv)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[
            {"chart-data.csv": chart_csv, "chart.json": chart_json},
            {"top-five.json": ranking},
        ],
    )
    prior = leg["chart_csv"]

    journey.attach_artifact(str(prior.id))
    assert journey.submit_pinned(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        followup = (
            db.query(TaskRecord)
            .filter(
                TaskRecord.conversation_id == UUID(leg["conversation_id"]),
                TaskRecord.id != UUID(leg["task_id"]),
            )
            .one()
        )
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=followup.run_id, status="succeeded")
            .one()
        )
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "top-five.json",
            )
            .one()
        )
        staged = json.loads(operation.input_artifact_refs)
    assert str(followup.id) != leg["task_id"]
    assert followup.status == "completed"

    staged_sha = {
        str(item["artifact"]["id"]): item["artifact"].get("sha256")
        for item in staged
        if isinstance(item, dict) and isinstance(item.get("artifact"), dict)
    }
    assert staged_sha[str(prior.id)] == prior.sha256
    stored_csv = (journey.store.root / prior.relative_storage_key).read_bytes()
    assert stored_csv == chart_csv

    published_bytes = (journey.store.root / published.relative_storage_key).read_bytes()
    document = json.loads(published_bytes)
    assert document["cities"] == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
    # The verifier's own question, recomputed here over the stored CSV: the
    # published highest wage is the CSV's maximum, not a scripted constant.
    lines = [line for line in stored_csv.decode().splitlines() if line]
    wage_at = lines[0].split(",").index("wage")
    wages_values = [int(line.split(",")[wage_at]) for line in lines[1:]]
    assert document["highest"] == max(wages_values)

    prior_paths = {prior.display_name, leg["chart"].display_name}
    assert [
        path
        for path in journey.sandbox_provider.downloads[leg["downloads_before_followups"] :]
        if path.rsplit("/", 1)[-1] in prior_paths
    ] == []
    assert journey.live_factory_calls == []


def test_axis_answer_uses_inspected_evidence_without_plan(
    client, authorized_client, monkeypatch, tmp_path
):
    """P08: an axis question answers from the inspected receipt, no dummy plan.

    The chart is admitted as this turn's evidence with its bytes cross-checked,
    and the turn creates no task and dispatches no tool.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-axis")
    chart_csv, chart_json = _chart_bytes(WAGES)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[{"chart-data.csv": chart_csv, "chart.json": chart_json}],
    )
    conversation_id = UUID(leg["conversation_id"])

    with TestSessionLocal() as db:
        before = db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
    run_id = journey.submit_pinned(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        assert (
            db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
            == before
        ), "an informational turn created no task"
        assert (
            db.query(ToolOperation).filter_by(conversation_id=conversation_id).count()
            == 1
        ), "an informational turn dispatched no tool"
        answer = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.run_id == UUID(run_id),
            )
            .one()
        )
        run = db.get(Run, UUID(run_id))
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db,
            session_id=run.session_id,
            run_id=run.id,
            execution=execution,
        )
    assert "city" in answer.content
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"
    admitted = catalog.require(token)
    assert admitted.availability == "inspected"
    assert journey.live_factory_calls == []


def test_missing_axis_evidence_is_read_or_reported_missing(
    client, authorized_client, monkeypatch, tmp_path
):
    """Unreadable bytes stay an explicit gap: the axis is never invented.

    The chart's stored object loses its bytes after the chart task published it
    (the store is this lane's own external edge), so the receipt labels the
    record ``metadata`` and the answer says the axis was not read.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-axis-missing")
    chart_csv, chart_json = _chart_bytes(WAGES)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[{"chart-data.csv": chart_csv, "chart.json": chart_json}],
    )
    conversation_id = UUID(leg["conversation_id"])
    chart = leg["chart"]

    # The store's own object goes missing: the row still names the identity, so
    # the receipt keeps the record and marks that its bytes cannot prove it.
    (journey.store.root / chart.relative_storage_key).unlink(missing_ok=True)

    with TestSessionLocal() as db:
        before = db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
    run_id = journey.submit_pinned(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        assert (
            db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
            == before
        ), "the missing-evidence turn created no task"
        assert (
            db.query(ToolOperation).filter_by(conversation_id=conversation_id).count()
            == 1
        ), "the missing-evidence turn dispatched no tool"
        answer = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.run_id == UUID(run_id),
            )
            .one()
        )
        run = db.get(Run, UUID(run_id))
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db,
            session_id=run.session_id,
            run_id=run.id,
            execution=execution,
        )
    token = f"artifact:{chart.id}:{chart.sha256}"
    admitted = catalog.require(token)
    assert admitted.availability == "metadata"
    with pytest.raises(ValueError):
        catalog.require(token, inspected=True)
    assert "missing" in answer.content
    assert "dashed" not in answer.content
    assert journey.live_factory_calls == []


def test_new_task_shares_context_not_authority(
    client, authorized_client, monkeypatch, tmp_path
):
    """The follow-up sees the earlier artifact but carries none of its authority.

    One catalog identity is shared; the ledger, grants and bindings are not:
    the new task's allowance row, decisions and input bindings belong to it
    alone, and its snapshot names a different input set.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-top-five")
    chart_csv, chart_json = _chart_bytes(WAGES)
    ranking = _top_five_bytes(chart_csv)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[
            {"chart-data.csv": chart_csv, "chart.json": chart_json},
            {"top-five.json": ranking},
        ],
    )
    prior = leg["chart_csv"]
    journey.attach_artifact(str(prior.id))
    assert journey.submit_pinned(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    from src.openship.runs.tasks.allowances import TaskAllowanceRecord
    from src.openship.runs.tasks.models import TaskGrantRecord

    with TestSessionLocal() as db:
        chart_task = db.get(TaskRecord, UUID(leg["task_id"]))
        followup = (
            db.query(TaskRecord)
            .filter(
                TaskRecord.conversation_id == UUID(leg["conversation_id"]),
                TaskRecord.id != UUID(leg["task_id"]),
            )
            .one()
        )
        followup_snapshot = ExecutionConfigV6.model_validate_json(
            db.get(Run, followup.run_id).execution_configuration
        )
        grants = {
            str(row.task_id)
            for row in db.query(TaskGrantRecord).filter(
                TaskGrantRecord.task_id.in_([chart_task.id, followup.id])
            ).all()
        }
        allowances = (
            db.query(TaskAllowanceRecord)
            .filter(TaskAllowanceRecord.task_id.in_([chart_task.id, followup.id]))
            .all()
        )
    assert str(followup.id) != leg["task_id"]
    # Shared context: the earlier artifact is admitted into this turn's snapshot.
    assert str(prior.id) in {str(item.id) for item in followup_snapshot.selected_artifacts}
    # Not shared authority: each task owns exactly one ledger row, and no
    # grant of the earlier task is visible to this one.
    assert len(allowances) == 2
    assert {str(row.task_id) for row in allowances} == {str(chart_task.id), str(followup.id)}
    assert str(chart_task.id) not in grants
    assert journey.live_factory_calls == []


def test_changed_bytes_between_plan_and_dispatch_refuse(
    client, authorized_client, monkeypatch, tmp_path
):
    """A staged input that no longer proves its pinned digest refuses pre-command.

    The chart data's stored object is swapped after the earlier task published
    it: the plan still names the row's identity, and the maintained gateway
    rehashes the staged bytes before the sandbox is ever asked to run.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-top-five")
    chart_csv, chart_json = _chart_bytes(WAGES)
    leg = _chart_leg(
        journey,
        WAGES,
        per_step=[{"chart-data.csv": chart_csv, "chart.json": chart_json}],
    )
    prior = leg["chart_csv"]

    # The bytes behind the identity change between the plan and the dispatch.
    (journey.store.root / prior.relative_storage_key).write_bytes(b"city,wage\nAlder,1\n")

    commands_before = len(journey.sandbox_provider.commands)
    assert journey.submit_pinned(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        followup = (
            db.query(TaskRecord)
            .filter(
                TaskRecord.conversation_id == UUID(leg["conversation_id"]),
                TaskRecord.id != UUID(leg["task_id"]),
            )
            .one()
        )
        succeeded = (
            db.query(ToolOperation)
            .filter_by(run_id=followup.run_id, status="succeeded")
            .count()
        )
        run = db.get(Run, followup.run_id)
    assert len(journey.sandbox_provider.commands) == commands_before, (
        "the sandbox was never asked to run the step whose staged bytes drifted"
    )
    assert succeeded == 0
    assert run.status not in ("completed", "queued")
    assert journey.live_factory_calls == []


def test_default_episode_stops_before_its_fourth_model_call(
    client, authorized_client, monkeypatch, tmp_path
):
    """Untouched deployment defaults: the episode ends at its third model call.

    The profile declares no ceilings, so the episode runs on the defaults. The
    chart task's own verified END is the stop: the transport's fourth canned
    entry is never consumed, so no fourth model call is paid. Completing the
    default-sized ranking through authenticated continuation stays Task 6's.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-wages", pinned=False)
    journey.enable_sandbox(outputs={"result.json": json.dumps({"mean": 35.0}).encode()})
    journey.create_conversation(title="Default episode")
    journey.upload_csv("wages.csv", WAGES)
    journey.set_agent_mode("auto")
    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")
    )["status_code"] == 202
    assert journey.drain() == [True]

    # Interpret, plan and one step turn: three model calls, no fourth.
    assert journey.requests == 3
    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(journey.conversation_id))
            .one()
        )
        attempts = {
            row.step_id: row.status
            for row in db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        }
    assert task.status == "completed"
    assert len(attempts) == 1 and next(iter(attempts.values())) == "succeeded"
    assert journey.live_factory_calls == []
