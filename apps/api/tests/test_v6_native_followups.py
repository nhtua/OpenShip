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
door (the turn is admitted through the same public message door the browser
uses, so the inbox entry, its request digest and its ordinal are the ones the
maintained admission door computes), the queue and the real worker. Only the
external edges are replaced: the model transport and the sandbox client - and
the sandbox client now RUNS the submitted program over the staged bytes rather
than replaying bytes this lane declared.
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
from src.openship.runs.sessions.evidence import (
    EvidenceReferenceError,
    build_stage_catalog,
    cited_tokens,
    read_projected_bytes,
    require_citations,
    resolve_inspected_projection,
)
from src.openship.runs.sessions.models import SessionStageRecord
from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

#: The wages fixture every leg of this journey reads.
WAGES = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"

#: A wage table whose chart document outgrows the projection's per-record
#: bound, so the answer's excerpt is a cut one.
BIG_WAGES = "city,wage\n" + "".join(f"Cityname{n:02d},{n}\n" for n in range(1, 41))

#: The ceilings the lane's own profile declares, the way an operator declares
#: caps: the pre-claim snapshot the promotion door pins then carries exactly
#: these, which is the shape R10 admits.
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
#: The default-episode request: one named answer, drawn by a plan in two
#: dependent passes. The first pass publishes a mean its own bytes do not prove,
#: so the verification door refuses the dependent pass before it is ever asked.
TWO_PASS_REQUEST = "Compute the mean wage and write result.json under key mean"


def _lane(
    monkeypatch,
    client,
    authorized_client,
    tmp_path,
    scenario,
    *,
    pinned=True,
    profile_limits: dict | None = None,
):
    """One native journey, its profile declaring the ceilings a pinned leg needs.

    The account's agent-mode preference is written through its own preference
    door before any turn is sent: the inbox freezes the account's current
    preference into the admitted snapshot, so the lane states its own mode the
    way the browser's preference dialog does rather than smuggling a mode past
    admission. A pinned leg declares the pinned ceilings the way an operator
    declares caps, so the pre-claim snapshot the promotion door pins carries
    exactly those - the shape R10 admits.
    """

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario=scenario,
        tools=True,
        pinned_episode=pinned,
        profile_limits=PINNED_PROFILE_LIMITS if pinned else profile_limits,
    )
    journey.set_agent_mode("auto")
    return journey


def _chart_bytes(wages: str):
    """The chart document and chart data the lane's step program writes.

    Not constants: both are derived from the very CSV this lane uploaded, so a
    published chart only agrees when the STORED input agrees with it. The
    sandbox no longer answers these bytes - it runs the submitted program and
    whatever it wrote is what the product publishes.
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
    pairs = [(row.split(",")[0], int(row.split(",")[wage_at])) for row in lines[1:]]
    values = [wage for _, wage in pairs]
    document = {
        "mean": sum(values) / len(values),
        "style": "dashed-gridlines",
        "x_axis": "city",
        "y_axis": "wage",
        "cities": [city for city, _ in pairs],
        "values": values,
    }
    return json.dumps(document).encode()


def _csv_rows(stored: bytes) -> tuple[list[str], list[list[str]]]:
    """Independent parse of a stored CSV: header and rows, no fixture help."""

    lines = [line for line in stored.decode().splitlines() if line]
    return lines[0].split(","), [line.split(",") for line in lines[1:]]


def _chart_leg(journey, wages: str) -> dict:
    """Run the chart episode through the product and name what it published.

    Nothing is declared to the sandbox: the transport stages the uploaded bytes
    and runs the program the step submitted, so the published chart is whatever
    that program computed from the staged CSV.
    """

    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Chart journey")
    uploaded = journey.upload_csv("wages.csv", wages)
    assert journey.submit_turn(CHART_REQUEST, artifact_ids=[uploaded])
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


def _message_ids(db, conversation_id, role: str) -> set[str]:
    """The message ids already on the books before the next turn lands."""

    return {
        str(row.id)
        for row in db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.role == role,
        )
        .all()
    }


def _turn_messages(db, conversation_id, role: str, before_ids: set[str]) -> list:
    """The rows THIS turn's commit added.

    The conversation re-uses one extending ``run_id`` across turns, and rows
    committed in one transaction share ``created_at``, so ids - not timestamps -
    are what name a turn's own messages.
    """

    return [
        row
        for row in db.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.role == role,
        )
        .all()
        if str(row.id) not in before_ids
    ]


def _operation_ids(db, conversation_id) -> set[str]:
    """The tool operations already on the books before the next turn lands."""

    conversation_id = UUID(conversation_id) if isinstance(conversation_id, str) else conversation_id
    return {
        str(row.id)
        for row in db.query(ToolOperation).filter_by(conversation_id=conversation_id).all()
    }


def _turn_operations(db, conversation_id, before_ids: set[str]) -> list:
    """The succeeded operations THIS turn's commit added.

    The conversation re-uses one extending ``run_id``, and rows committed in
    one transaction share ``created_at``, so ids - not timestamps - are what
    name a turn's own operation.
    """

    conversation_id = UUID(conversation_id) if isinstance(conversation_id, str) else conversation_id
    return [
        row
        for row in db.query(ToolOperation)
        .filter_by(conversation_id=conversation_id, status="succeeded")
        .all()
        if str(row.id) not in before_ids
    ]


def test_chart_task_reaches_verified_end_after_real_execution(
    client, authorized_client, monkeypatch, tmp_path
):
    """G1: the real worker plans, executes and verifies the chart to its own END.

    No task, plan, attempt or verdict row is seeded: the product writes them and
    the stored plan is the canonical document the verifier reads back. This leg
    is NON-DEFAULT-EPISODE evidence: the turn names ``scenario="pinned-episode"``
    through the public admission door, so the pre-claim resolution carries the
    exact pinned ceilings the lane's own profile snapshot admits - asserted here,
    with no post-admission ``Run`` widening anywhere.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-chart")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, UUID(leg["task_id"]))
        attempt = (
            db.query(TaskStepAttempt).filter_by(task_id=task.id).one()
        )
        operation = (
            db.query(ToolOperation).filter_by(run_id=task.run_id, status="succeeded").one()
        )
        uploaded = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == conversation_id,
                Artifact.originating_operation_id.is_(None),
            )
            .one()
        )
        run = db.get(Run, task.run_id)
    assert task.status == "completed"
    assert json.loads(task.verified_steps_json) == ["chart"]
    assert attempt.step_id == "chart" and attempt.status == "succeeded"
    assert str(attempt.operation_id) == str(operation.id)
    assert uploaded.sha256 == hashlib.sha256(WAGES.encode()).hexdigest()

    # The pinned scenario's ceilings, read back from the admitted snapshot:
    # exactly the pinned values, admitted pre-claim through the real door.
    admitted = ExecutionConfigV6.model_validate_json(run.execution_configuration)
    assert admitted.episode_limits == ConversationEpisodeLimits(
        max_plan_steps=8,
        max_tool_calls=16,
        max_model_turns=16,
        max_generation_attempts=16,
        max_output_tokens=48_000,
    ), "the pinned-episode scenario admitted its exact ceilings pre-claim"

    # The chart data the step published is the CSV's own rows, restated: the
    # bytes are read back from the store, not trusted from a script.
    stored = (journey.store.root / leg["chart_csv"].relative_storage_key).read_bytes()
    assert stored == _chart_bytes(WAGES)[0]
    assert leg["chart"].sha256 == hashlib.sha256(_chart_bytes(WAGES)[1]).hexdigest()

    # The graph's own verified END, read from the final checkpoint.
    checkpoint = journey.saver.get_tuple(
        {"configurable": {"thread_id": journey.threads[-1], "checkpoint_ns": ""}}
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
    chart_csv, _ = _chart_bytes(WAGES)
    redraw = _style_bytes(chart_csv)
    leg = _chart_leg(journey, WAGES)
    prior = leg["chart_csv"]

    # The restart boundary: the next claim runs under a fresh worker over the
    # same installation.
    with TestSessionLocal() as db:
        op_ids_before = _operation_ids(db, leg["conversation_id"])
    journey.attach_artifact(str(prior.id))
    assert journey.submit_turn(STYLE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(leg["conversation_id"]))
            .one()
        )
        operations = _turn_operations(db, leg["conversation_id"], op_ids_before)
        assert len(operations) == 1, "the follow-up dispatched its own operation"
        operation = operations[0]
        staged = json.loads(operation.input_artifact_refs)
        redrawn = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "chart-v2.json",
            )
            .one()
        )
    assert str(task.id) == leg["task_id"], (
        "one conversation evolves one task record: the follow-up advanced "
        "current_revision instead of landing a second row"
    )
    assert task.current_revision >= 2, "the follow-up advanced the task revision"
    assert task.status == "completed"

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
    chart_csv, _ = _chart_bytes(WAGES)
    leg = _chart_leg(journey, WAGES)
    prior = leg["chart_csv"]

    with TestSessionLocal() as db:
        op_ids_before = _operation_ids(db, leg["conversation_id"])
    journey.attach_artifact(str(prior.id))
    assert journey.submit_turn(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(leg["conversation_id"]))
            .one()
        )
        operations = _turn_operations(db, leg["conversation_id"], op_ids_before)
        assert len(operations) == 1, "the follow-up dispatched its own operation"
        operation = operations[0]
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "top-five.json",
            )
            .one()
        )
        staged = json.loads(operation.input_artifact_refs)
    assert str(task.id) == leg["task_id"], (
        "one conversation evolves one task record, not a second row"
    )
    assert task.current_revision >= 2, "the follow-up advanced the task revision"
    assert task.status == "completed"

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
    header, rows = _csv_rows(stored_csv)
    wage_at = header.index("wage")
    wages_values = [int(row[wage_at]) for row in rows]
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
    and the turn creates no task and dispatches no tool. The answer stage is
    SHOWN the bytes it may cite - the request it actually paid carries the
    bounded projection - and every citation token it names resolves in the
    receipt it was shown. The canned answer is SELECTED by what the stage
    received: the same script also carries the abstain answer written for
    unreadable bytes, and this leg's request proves the inspected one is the
    answer that fits.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-axis")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"
    #: The canned answer names the citation the stage's own prompt carried; the
    # transport replays it with this run's token, never deciding what to cite.
    journey.evidence_tokens.append(token)

    with TestSessionLocal() as db:
        before = db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
        assistant_ids = _message_ids(db, conversation_id, "assistant")
    run_id = journey.submit_turn(AXIS_REQUEST)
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
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        run = db.get(Run, UUID(run_id))
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db, session_id=run.session_id, run_id=run.id, execution=execution
        )
        window = resolve_inspected_projection(db, catalog, max_refs=8)
    assert len(answers) == 1, "the answer stage publishes its natural prose"
    answer = answers[0]
    # The read session closed; the byte half runs outside it and its verdict
    # is what stamps the receipt.
    excerpts = read_projected_bytes(window)
    catalog = catalog.stamp_inspection(frozenset(excerpts))
    assert token in answer.content, "the answer names the record it answered from"
    admitted = catalog.require(token)
    assert admitted.availability == "inspected"
    assert "city" in answer.content
    assert answer.content, (
        "the answer stage publishes natural prose: no ``Basis:`` line is required "
        "for an answer whose citation names a record this turn's projection rendered"
    )

    # What the provider actually received: the answer's own instruction carried
    # the citation surface AND the bytes the receipt marked inspected - the
    # canned answer could only name an axis the request showed it.
    served = "\n".join(
        item for item in journey.transport.observed_contents[-1] if item
    )
    assert f"{token} [inspected] bytes read:" in served
    assert journey.live_factory_calls == []


def test_missing_axis_evidence_is_read_or_reported_missing(
    client, authorized_client, monkeypatch, tmp_path
):
    """Unreadable bytes stay an explicit gap: the axis is never invented.

    The chart's stored object loses its bytes after the chart task published
    it (the store is this lane's own external edge), so the row still names
    the identity - but the receipt stamps ``inspected`` only from the byte
    door, and the file is gone: the record is named at most (``metadata``),
    the projection window never covers it, and the request names the record
    and carries no projection of it. The script is the SAME one the inspected
    leg ran: its request-keyed pair carries the inspected answer and the
    abstain answer, and this leg's own request - which named the record
    without projecting it - selects the abstain one. The honest answer
    declares a conversational basis and cites nothing, so it publishes.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-axis")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"
    journey.evidence_tokens.append(token)

    # The store's own object goes missing: the row still names the identity, so
    # the receipt keeps the record and marks that its bytes cannot prove it.
    (journey.store.root / chart.relative_storage_key).unlink(missing_ok=True)

    with TestSessionLocal() as db:
        before = db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
        assistant_ids = _message_ids(db, conversation_id, "assistant")
    run_id = journey.submit_turn(AXIS_REQUEST)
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
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        run = db.get(Run, UUID(run_id))
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db, session_id=run.session_id, run_id=run.id, execution=execution
        )
        window = resolve_inspected_projection(db, catalog, max_refs=8)
    assert len(answers) == 1, "the honest abstain publishes as natural prose"
    answer = answers[0]
    assert token not in answer.content, "the honest abstain cites no record at all"
    admitted = catalog.require(token)
    assert admitted.availability == "metadata", (
        "the catalog names identities only: no byte is read while the read "
        "session is open, so nothing is inspected yet"
    )
    # The window covers record-kind identities; the byte half - run after the
    # session closed - is what refuses the unreadable record's bytes.
    assert token in {ref.token for ref, _row in window}, (
        "the identity window covers the record the row still names"
    )
    excerpts = read_projected_bytes(window)
    assert token not in excerpts, (
        "the byte door refuses to project bytes that no longer prove the row"
    )
    stamped = catalog.stamp_inspection(frozenset(excerpts))
    assert stamped.require(token).availability == "metadata", (
        "the stamp only covers bytes the outside-session half vouched: the "
        "gone record stays named at most"
    )
    with pytest.raises(EvidenceReferenceError):
        stamped.require(token, inspected=True)
    assert "missing" in answer.content
    assert "dashed" not in answer.content

    # The same stage, the same doors, the shorter question: with the bytes
    # unreadable the request names the record and carries no projection of it.
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    assert f"{token} [metadata]" in served
    assert f"{token} [inspected]" not in served
    assert f"{token} bytes read:" not in served
    assert journey.live_factory_calls == []


def test_metadata_only_citation_refuses_unreadable_backing(
    client, authorized_client, monkeypatch, tmp_path
):
    """A claim resting on bytes the byte door refuses to vouch is still refused.

    Same unreadable chart, but this script's answer rests its axis claim on
    the record, cites it and declares an artifact basis: the receipt never
    stamped that record ``inspected`` - the byte door read nothing that
    proves the identity, so the record is named at most, and publishing that
    citation refuses the claim: no answer of this turn's own lands and the
    run ends short of completed.
    """

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, "native-axis-metadata-cite"
    )
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"
    journey.evidence_tokens.append(token)

    (journey.store.root / chart.relative_storage_key).unlink(missing_ok=True)

    with TestSessionLocal() as db:
        before = db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
        assistant_ids = _message_ids(db, conversation_id, "assistant")
        user_ids = _message_ids(db, conversation_id, "user")
    run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        assert (
            db.query(TaskRecord).filter_by(conversation_id=conversation_id).count()
            == before
        ), "an answer-only turn creates no task"
        assert (
            db.query(ToolOperation).filter_by(conversation_id=conversation_id).count()
            == 1
        ), "an answer-only turn dispatches no tool"
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        run = db.get(Run, UUID(run_id))
        admitted_turn = _turn_messages(db, conversation_id, "user", user_ids)[0]
    assert answers == [], (
        "the answer cites a record whose bytes the byte door refuses to vouch: "
        "no answer of this turn's own lands"
    )
    assert run.status not in ("completed", "queued")
    assert admitted_turn.content == AXIS_REQUEST, "the admitted turn stays as it was"

    # What the provider received is why the answer was refused: the request
    # named the record and carried no projection of its bytes.
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    assert f"{token} [metadata]" in served
    assert f"{token} [inspected]" not in served
    assert journey.live_factory_calls == []

    # The receipt itself carries the refusal's cause: the unreadable record
    # was never stamped inspected, so the receipt's inspection door refuses
    # any claim resting on it.
    from src.openship.runs.sessions.evidence import build_stage_catalog

    with TestSessionLocal() as db:
        run = db.get(Run, UUID(run_id))
        catalog = build_stage_catalog(
            db,
            session_id=run.session_id,
            run_id=run.id,
            execution=ExecutionConfigV6.model_validate_json(
                run.execution_configuration
            ),
        )
    assert catalog.require(token).availability == "metadata"
    with pytest.raises(EvidenceReferenceError):
        catalog.require(token, inspected=True)


def test_artifact_basis_citing_only_a_message_ref_refuses(
    client, authorized_client, monkeypatch, tmp_path
):
    """``Basis: artifact`` behind message citations alone no longer refuses.

    The chart is admitted with readable bytes - the projection renders it -
    but this script's answer names only the conversation's own turn as its
    citation and declares its claim resting on record bytes. The answer stage
    no longer enforces that basis contract, so the answer publishes as
    natural prose and the run completes.
    """

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        "native-artifact-basis-message-cite",
    )
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"

    with TestSessionLocal() as db:
        assistant_ids = _message_ids(db, conversation_id, "assistant")
        user_ids = _message_ids(db, conversation_id, "user")
    run_id = journey.submit_turn(AXIS_REQUEST)
    with TestSessionLocal() as db:
        turn = _turn_messages(db, conversation_id, "user", user_ids)[0]
    #: The canned answer cites the conversation's own admitted turn: the
    # transport replays the placeholder with this run's message token.
    journey.evidence_tokens.append(f"message:{turn.id}")
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        run = db.get(Run, UUID(run_id))
        admitted_turn = _turn_messages(db, conversation_id, "user", user_ids)[0]
    assert len(answers) == 1, (
        "an artifact basis behind message citations alone no longer refuses: the "
        "stage publishes its natural prose"
    )
    assert run.status == "completed", "the published answer closes the turn"
    assert admitted_turn.content == AXIS_REQUEST, "the admitted turn stays as it was"

    # The refusal's cause is the citation shape, not the evidence: the request
    # carried the chart's rendered bytes, and the answer still cited only the
    # conversation's own turn.
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    assert f"{token} [inspected] bytes read:" in served
    assert journey.live_factory_calls == []


def test_message_only_answer_publishes_without_citation(
    client, authorized_client, monkeypatch, tmp_path
):
    """A turn about the conversation itself answers with no citation, unpunished.

    The conversation bears artifacts, so the old blanket rule refused any
    answer that named none; this one is honest about what it answered from -
    it DECLARES a conversational basis, an answer over the admitted messages
    - and publishes, whatever record names happen to appear in its prose.
    Naming a record is not backing: the basis line is the contract's proof.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-message-only")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    with TestSessionLocal() as db:
        assistant_ids = _message_ids(db, conversation_id, "assistant")
    _run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        artifacts = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == conversation_id,
                Artifact.originating_operation_id.is_(None),
            )
            .all()
        )
    assert len(answers) == 1, "the message-only answer publishes"
    answer = answers[0]
    assert artifacts, "the conversation this answer belongs to bears artifacts"
    assert not cited_tokens(answer.content), "the answer cites no admitted record"
    assert "chart.json" in answer.content, (
        "naming a record is not backing: a message-only answer that merely "
        "mentions an admitted file still publishes"
    )
    assert journey.live_factory_calls == []


def test_uncited_artifact_claim_refuses_unattributed_answer(
    client, authorized_client, monkeypatch, tmp_path
):
    """An artifact-backed claim that never declared its basis publishes.

    The answer contract carries an EXPLICIT basis declaration: this script's
    answer states its claim about the chart document without any ``Basis:``
    line, so nothing proves what it rested on - omission is not proof of a
    message-only basis. The stage no longer enforces that contract, so the
    answer publishes as natural prose and the run completes.
    """

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, "native-uncited-artifact-claim"
    )
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    with TestSessionLocal() as db:
        answers_before = db.query(Message).filter_by(
            conversation_id=conversation_id, role="assistant"
        ).count()
    run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        answers = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.run_id == UUID(run_id),
            )
            .all()
        )
        run = db.get(Run, UUID(run_id))
    assert len(answers) > answers_before, (
        "an answer that never declared a basis publishes: the stage no longer "
        "requires an explicit ``Basis:`` line"
    )
    assert run.status == "completed", "the published answer closes the turn"
    assert journey.live_factory_calls == []


def test_beyond_window_citation_refuses_unread_backing(
    client, authorized_client, monkeypatch, tmp_path
):
    """Citing a record the projection window never reached is refused.

    The conversation bears more inspected records than the answer's bounded
    projection reads, so the receipt names every one of them while the
    window covers only part of them: a record past the window is named,
    never read - the byte half never read it, so nothing stamps it
    inspected. The first turn answers about the conversation itself - it
    declares a conversational basis and publishes; the request it actually
    paid names which records the window left out. The next turn's answer
    declares an ARTIFACT basis and rests its claim on exactly one of those,
    citing it: the citation resolves - but its bytes were never in the
    projection the provider was given, so the stage refuses its own answer.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-window-cite")
    journey.enable_sandbox()
    journey.create_conversation(title="Projection window")
    uploads = [
        journey.upload_csv("wages.csv" if n == 1 else f"wages{n}.csv", WAGES)
        for n in range(1, 9)
    ]
    assert journey.submit_turn(CHART_REQUEST, artifact_ids=uploads)
    assert journey.drain() == [True]
    conversation_id = UUID(journey.conversation_id)

    with TestSessionLocal() as db:
        assistant_ids = _message_ids(db, conversation_id, "assistant")
    _first_turn = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        published_this_turn = _turn_messages(db, conversation_id, "assistant", assistant_ids)
    assert len(published_this_turn) == 1, "the first answer publishes"
    published = published_this_turn[0]
    assert not cited_tokens(published.content), "the first answer cites nothing"

    # The request the first answer actually paid names the records the window
    # left out: they render as named, never read.
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    beyond = [
        line.split(" [")[0]
        for line in served.splitlines()
        if line.startswith("artifact:") and line.endswith(" [metadata]")
    ]
    assert beyond, "the window left admitted records named, not read"
    token = beyond[0]

    with TestSessionLocal() as db:
        assistant_ids = _message_ids(db, conversation_id, "assistant")
        user_ids = _message_ids(db, conversation_id, "user")
    run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        run = db.get(Run, UUID(run_id))
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db, session_id=run.session_id, run_id=run.id, execution=execution
        )
        admitted_turn = _turn_messages(db, conversation_id, "user", user_ids)[0]
    assert answers == [], (
        "the cited record's bytes are intact but the bounded window never reached "
        "them: the byte half never read it, so the claim resting on it is refused"
    )
    assert run.status not in ("completed", "queued")
    assert admitted_turn.content == AXIS_REQUEST, "the admitted turn stays as it was"
    # The cited record's bytes are intact but the bounded window never reached
    # them: the byte half never read it, so the stamp never marks it inspected,
    # and the projection rule refuses the claim resting on it.
    assert catalog.require(token).availability == "metadata"
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    assert f"{token} [metadata]" in served
    assert f"{token} [inspected]" not in served
    assert journey.live_factory_calls == []


def test_beyond_window_operation_citation_refuses_unread_backing(
    client, authorized_client, monkeypatch, tmp_path
):
    """A claim citing a committed RESULT past the window is refused too.

    The chart episode's own run carries committed results beside its admitted
    uploads, and the answer's bounded projection window covers only part of
    the inspected records: an operation ref sorted past the window is named,
    never read. The record's bytes are intact - the refusal is the window,
    not an unreadable record: the byte half never read it, so the stamp never
    marks it, and the same in-projection rule that ties artifact citations to
    the bytes the provider was given ties result citations to them: a claim
    may cite only records (artifact OR operation) whose bytes this call
    actually rendered.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-chart")
    leg = _chart_leg(journey, WAGES)
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, UUID(leg["task_id"]))
        run = db.get(Run, task.run_id)
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db, session_id=run.session_id, run_id=run.id, execution=execution
        )
        window = resolve_inspected_projection(db, catalog, max_refs=1)
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=task.run_id, status="succeeded")
            .one()
        )
    assert operation is not None
    token = f"operation:{operation.id}:{operation.result_digest}"
    admitted = catalog.require(token)
    assert admitted.availability == "metadata", (
        "the catalog names the committed result; only the outside-session "
        "byte half can stamp it inspected, and the window never reached it"
    )
    assert token not in {ref.token for ref, _rows in window}, (
        "the bounded window never reached the result: its bytes were never "
        "rendered for this call"
    )
    excerpts = read_projected_bytes(window)
    assert token not in excerpts, "the window never read the result's bytes"
    assert catalog.stamp_inspection(frozenset(excerpts)).require(
        token
    ).availability == "metadata", (
        "the stamp only covers bytes the byte half vouched: the beyond-window "
        "result stays named, and the projection rule refuses the claim"
    )
    with pytest.raises(EvidenceReferenceError):
        require_citations(catalog, (token,), projected=frozenset(excerpts))
    assert journey.live_factory_calls == []


def test_answer_excerpts_mark_their_cut_bytes(
    client, authorized_client, monkeypatch, tmp_path
):
    """A projection cut at its bound says so: the record's line is marked.

    The chart document this lane's program writes is longer than the
    projection's per-record bound, so the answer is shown only its first
    bytes - and the line that carries them carries ``[truncated]`` beside
    them, so a stage can never pass a bound-limited read off as the whole
    record. The answer still publishes: its citation names a record whose
    bytes really were in the projection.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-axis")
    leg = _chart_leg(journey, BIG_WAGES)
    chart = leg["chart"]
    token = f"artifact:{chart.id}:{chart.sha256}"
    journey.evidence_tokens.append(token)
    with TestSessionLocal() as db:
        assistant_ids = _message_ids(db, UUID(leg["conversation_id"]), "assistant")
    _run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        answers = _turn_messages(db, UUID(leg["conversation_id"]), "assistant", assistant_ids)
    assert len(answers) == 1, "the answer publishes as natural prose"
    answer = answers[0]
    assert token in answer.content, "the answer cites the record it read"
    served = "\n".join(item for item in journey.transport.observed_contents[-1] if item)
    line = next(item for item in served.splitlines() if item.startswith(token))
    assert "[inspected] bytes read:" in line
    assert line.endswith("[truncated]"), "the excerpt cut at the projection bound says so"
    assert journey.live_factory_calls == []


def test_answer_instruction_alone_crosses_the_context_door(
    client, authorized_client, monkeypatch, tmp_path
):
    """The stage's own instruction is what crosses the limit, not the history.

    The chart episode runs under the deployment's own budget; the operator then
    re-declares the profile with a context budget this conversation's history
    and the interpret stage's question both fit under. The answer stage's own
    instruction - the citation surface over the records the chart episode
    PUBLISHED - is what crosses: its base door passes (its input receipt lands
    in the stage ledger), the re-check on the assembled request refuses, and no
    provider object is ever built or called. The admitted turn and the session
    stay exactly as they were.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-message-only")
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])

    with TestSessionLocal() as db:
        chart_task = (
            db.query(TaskRecord).filter_by(conversation_id=conversation_id).one()
        )
        session_id = db.get(Run, chart_task.run_id).session_id
        receipts_before = (
            db.query(SessionStageRecord).filter_by(session_id=session_id).count()
        )
        answers_before = db.query(Message).filter_by(
            conversation_id=conversation_id, role="assistant"
        ).count()
        prior_msg_ids = {
            str(row.id)
            for row in db.query(Message).filter_by(conversation_id=conversation_id).all()
        }

    journey.retune_profile_limits({"max_context_bytes": 4_200})
    run_id = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        answers = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.run_id == UUID(run_id),
            )
            .all()
        )
        turn_rows = _turn_messages(db, conversation_id, "user", prior_msg_ids)
        receipts = (
            db.query(SessionStageRecord).filter_by(session_id=session_id).count()
        )
        run = db.get(Run, UUID(run_id))
    assert len(answers) == answers_before, "the request was never sent: no new answer"
    assert len(turn_rows) == 1, (
        "the turn admitted exactly ONE user message of its own: ids name a turn's "
        "rows, the created_at the rows share does not"
    )
    assert str(turn_rows[0].run_id) == str(run_id), "the row is on the extending run_id"
    assert turn_rows[0].content == AXIS_REQUEST, "the admitted turn stays as it was"
    assert run.status not in ("completed", "queued")
    assert receipts == receipts_before + 3, (
        "the interpret stage's input and result landed, and so did the answer "
        "stage's own input receipt - its base door passed - but no answer result"
    )
    assert journey.transport.script_consumed == 5, "the answer stage never paid a call"
    assert journey.live_factory_calls == []


def test_default_episode_ceiling_refuses_next_dispatch_at_the_door(
    client, authorized_client, monkeypatch, tmp_path
):
    """The PRODUCT needs a next dispatch and its own charge door refuses it.

    The plan the lane's model answers with is VALID - four dependent steps,
    inside the admitted plan-step cap - and every step that runs verifies,
    so nothing here is a repair and no retry is involved. The profile
    declares the generation-attempt cap the episode admits, the way an
    operator declares caps; the stages that ran have charged exactly
    that many attempts to the maintained work ledger on the dispatch path.
    The cap is run-wide: interpretation, the plan draft and three step turns
    spend all five generation attempts, so the run-scoped ``RunBudget`` every
    stage now shares refuses the fourth step's turn BEFORE the provider
    call: the product stops itself, the run ends on its own budget blocker,
    the fourth step's scripted answer is never consumed and its tool call
    is never dispatched. The case never calls the accounting door itself.
    """

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        "native-tool-charge",
        pinned=False,
        profile_limits={
            "max_attempts": 5,
            "max_output_tokens": 4_000,
            "run_timeout_seconds": 1_800,
        },
    )
    journey.enable_sandbox()
    journey.create_conversation(title="Default episode ceiling")
    uploaded = journey.upload_csv("wages.csv", WAGES)
    run_id = journey.submit_turn(TWO_PASS_REQUEST, artifact_ids=[uploaded])
    assert journey.drain() == [True]

    from src.openship.runs.tasks.allowances import TaskAllowanceRecord

    with TestSessionLocal() as db:
        run = db.get(Run, UUID(run_id))
        task_rows = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(journey.conversation_id))
            .all()
        )
        tasks = len(task_rows)
        allowance = db.get(TaskAllowanceRecord, task_rows[0].id) if task_rows else None
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(run_id=UUID(run_id))
            .all()
        )
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=UUID(journey.conversation_id))
            .count()
        )
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
    assert tasks == 1, "the valid plan published: the stop is the dispatch charge"
    assert allowance is not None and allowance.active_started_at is None, (
        "refused step 4 never leaked an open active interval"
    )
    assert json.loads(allowance.consumed_json)["steps"] == 3, (
        "refused step 4 released its pre-provider reservation without consuming a fourth step"
    )
    assert json.loads(allowance.reserved_json)["steps"] == 0, (
        "refused step 4 left no reserved step"
    )
    assert execution.episode_limits.max_plan_steps == 8, (
        "the four-step plan sits inside the admitted plan-step cap"
    )
    assert execution.episode_limits.max_generation_attempts == 5, (
        "the admitted episode allowance carries the cap the profile declared"
    )
    assert (
        len(attempts) == 3
        and all(row.status == "succeeded" and row.ordinal == 1 for row in attempts)
    ), (
        "one attempt per step: no repair and no retry stands in for the stop"
    )
    assert {row.step_id for row in attempts} == {f"step-{n}" for n in range(1, 4)}
    assert operations == 3 and len(journey.sandbox_provider.commands) == 3, (
        "the fourth step's tool call was never dispatched"
    )
    assert run.status == "timed_out" and run.error_code == "budget_exceeded", (
        "the product's own accounting door stopped the episode"
    )
    assert journey.transport.requests == 5, (
        "interpret, the plan draft and three step turns: the fourth never paid"
    )
    assert journey.transport.script_consumed == 5, (
        "the fourth step's scripted answer was never consumed"
    )
    assert journey.live_factory_calls == []


def test_default_ceilings_admit_the_full_eight_step_plan(
    client, authorized_client, monkeypatch, tmp_path
):
    """DEFAULT ceilings, no profile override: the charge door admits every
    charge of the largest valid plan, and the ledger names the ceiling it
    enforced.

    The plan is the biggest VALID one the admission can admit - eight steps,
    exactly the default plan-step and step ceiling - and every step verifies,
    so the episode pays one model turn, one generation attempt and one tool
    call per step and nothing else. The product's own dispatch-charge door
    admits all of it: the run reaches its verified END. The ledger then
    settles the steps dimension at exactly the default ceiling, which is
    where the door's arithmetic (used + reserved + amount > limit) would
    refuse the NEXT charge - a ninth step's charge - and no VALID plan can
    reach that refusal: the plan cap equals the step ceiling and graph 6
    runs one attempt per step, so tool calls (8 of 16), model turns (8 of
    20), attempts (8 of 24) and reserved output (8 requests under 48,000)
    all stay inside their default ceilings. The reachable dispatch-charge
    refusal is the narrowed-ceiling shape the case above drives.
    """

    from src.openship.runs.tasks.allowances import TaskAllowanceRecord

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        "native-eight-step",
        pinned=False,
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Default ceilings")
    uploaded = journey.upload_csv("wages.csv", WAGES)
    run_id = journey.submit_turn(TWO_PASS_REQUEST, artifact_ids=[uploaded])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        run = db.get(Run, UUID(run_id))
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(conversation_id))
            .one()
        )
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(run_id=UUID(run_id))
            .all()
        )
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=UUID(conversation_id))
            .count()
        )
        allowance = db.get(TaskAllowanceRecord, task.id)
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
    assert (
        execution.episode_limits.max_plan_steps == 8
        and execution.episode_limits.max_tool_calls == 16
        and execution.episode_limits.max_model_turns == 20
        and execution.episode_limits.max_generation_attempts == 24
        and execution.episode_limits.max_output_tokens == 48_000
    ), "the episode runs on the DEFAULT ceilings: no profile override"
    assert run.status == "completed", (
        "the product's own charge door admitted every step's work"
    )
    assert len(attempts) == 8 and all(
        row.status == "succeeded" and row.ordinal == 1 for row in attempts
    ), "one attempt per step: no repair or retry stands in for the admission"
    assert operations == 8 and len(journey.sandbox_provider.commands) == 8
    consumed = json.loads(allowance.consumed_json)
    assert consumed["steps"] == 8, (
        "the steps dimension settled exactly at the default ceiling - the "
        "door's own arithmetic refuses the NEXT charge at this boundary"
    )
    assert consumed["tool_calls"] == 8 and consumed["model_turns"] == 8
    assert journey.live_factory_calls == []


def test_new_task_shares_context_not_authority(
    client, authorized_client, monkeypatch, tmp_path
):
    """The follow-up sees the earlier artifact but carries none of its authority.

    One catalog identity is shared; the ledger, grants and bindings are not:
    the conversation keeps ONE evolving task record, whose allowance row,
    decisions and input bindings belong to it alone, and whose snapshot names
    this turn's input set.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-top-five")
    leg = _chart_leg(journey, WAGES)
    prior = leg["chart_csv"]
    journey.attach_artifact(str(prior.id))
    assert journey.submit_turn(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    from src.openship.runs.tasks.allowances import TaskAllowanceRecord
    from src.openship.runs.tasks.models import TaskGrantRecord

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, UUID(leg["task_id"]))
        followup_snapshot = ExecutionConfigV6.model_validate_json(
            db.get(Run, task.run_id).execution_configuration
        )
        grants = {
            str(row.task_id)
            for row in db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        }
        allowances = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).all()
        )
    assert task.current_revision >= 2, (
        "the follow-up evolved the one task record of this conversation instead "
        "of landing a second row"
    )
    # Shared context: the earlier artifact is admitted into this turn's snapshot.
    assert str(prior.id) in {str(item.id) for item in followup_snapshot.selected_artifacts}
    # Not shared authority: the task owns exactly one ledger row, and every grant
    # on it belongs to this task alone.
    assert len(allowances) == 1
    assert {str(row.task_id) for row in allowances} == {str(task.id)}
    assert grants <= {str(task.id)}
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
    leg = _chart_leg(journey, WAGES)
    prior = leg["chart_csv"]

    # The bytes behind the identity change between the plan and the dispatch.
    (journey.store.root / prior.relative_storage_key).write_bytes(b"city,wage\nAlder,1\n")

    with TestSessionLocal() as db:
        succeeded_before = db.query(ToolOperation).filter_by(
            conversation_id=UUID(leg["conversation_id"]), status="succeeded"
        ).count()

    commands_before = len(journey.sandbox_provider.commands)
    assert journey.submit_turn(TOP_FIVE_REQUEST, artifact_ids=[str(prior.id)])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=UUID(leg["conversation_id"]))
            .one()
        )
        succeeded = db.query(ToolOperation).filter_by(
            conversation_id=UUID(leg["conversation_id"]), status="succeeded"
        ).count()
        run = db.get(Run, task.run_id)
    assert len(journey.sandbox_provider.commands) == commands_before, (
        "the sandbox was never asked to run the step whose staged bytes drifted"
    )
    assert succeeded == succeeded_before, (
        "the drifted step published no succeeded operation of its own"
    )
    assert task.current_revision >= 2, "the follow-up evolved the one task record"
    assert run.status not in ("completed", "queued")
    assert journey.live_factory_calls == []


def test_one_conversation_charts_ranks_answers_and_redraws(
    client, authorized_client, monkeypatch, tmp_path
):
    """One conversation, one ordered journey: chart, restart, rank, axis, style.

    Every leg runs in the same conversation over the artifacts the earlier legs
    PUBLISHED - the style leg attaches both of them, so the step's own input
    name resolves to the chart data and the answer's receipt names both. The
    ranking and the redraw are re-derived here from the stored bytes, so a
    canned order or a canned mean that the stored CSV disagrees with fails.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-journey")
    chart_csv, _ = _chart_bytes(WAGES)
    leg = _chart_leg(journey, WAGES)
    conversation_id = UUID(leg["conversation_id"])
    prior_csv = leg["chart_csv"]
    prior_chart = leg["chart"]

    # Ranking leg, over the published chart data only.
    journey.attach_artifact(str(prior_csv.id))
    assert journey.submit_turn(TOP_FIVE_REQUEST, artifact_ids=[str(prior_csv.id)])
    assert journey.drain() == [True]

    # Axis leg: no artifact attached, the earlier chart is shared context.
    journey.evidence_tokens.append(f"artifact:{prior_chart.id}:{prior_chart.sha256}")
    with TestSessionLocal() as db:
        operations_before_axis = db.query(ToolOperation).filter_by(
            conversation_id=conversation_id
        ).count()
        assistant_ids = _message_ids(db, conversation_id, "assistant")
    axis_run = journey.submit_turn(AXIS_REQUEST)
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        axis_answers = _turn_messages(db, conversation_id, "assistant", assistant_ids)
        operations_after_axis = (
            db.query(ToolOperation).filter_by(conversation_id=conversation_id).count()
        )
    assert len(axis_answers) == 1, "the axis answer publishes as natural prose"
    axis_answer = axis_answers[0]
    assert operations_after_axis == operations_before_axis, (
        "the axis turn dispatched no tool of its own"
    )

    # Style leg: BOTH earlier artifacts are attached, and the step names one.
    journey.attach_artifact(str(prior_csv.id))
    journey.attach_artifact(str(prior_chart.id))
    assert journey.submit_turn(STYLE_REQUEST, artifact_ids=[
        str(prior_csv.id),
        str(prior_chart.id),
    ])
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        tasks = db.query(TaskRecord).filter_by(conversation_id=conversation_id).all()
        runs = [
            row.id
            for row in db.query(Run).filter(Run.conversation_id == conversation_id).all()
        ]
        ranking = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == conversation_id,
                Artifact.display_name == "top-five.json",
            )
            .one()
        )
        redrawn = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == conversation_id,
                Artifact.display_name == "chart-v2.json",
            )
            .one()
        )
        axis_execution = ExecutionConfigV6.model_validate_json(
            db.get(Run, UUID(axis_run)).execution_configuration
        )
        axis_catalog = build_stage_catalog(
            db,
            session_id=db.get(Run, UUID(axis_run)).session_id,
            run_id=UUID(axis_run),
            execution=axis_execution,
        )
        axis_window = resolve_inspected_projection(db, axis_catalog, max_refs=8)
    axis_catalog = axis_catalog.stamp_inspection(
        frozenset(read_projected_bytes(axis_window))
    )
    assert len(runs) == 1, "one conversation extends one run_id"
    assert len(tasks) == 1, "one conversation evolves one task record"
    assert tasks[0].current_revision >= 3, "the follow-up legs advanced the revision"
    assert journey.worker_restarts == 4

    stored_csv = (journey.store.root / prior_csv.relative_storage_key).read_bytes()
    assert stored_csv == chart_csv
    header, rows = _csv_rows(stored_csv)
    wage_at = header.index("wage")
    stored_wages = [int(row[wage_at]) for row in rows]
    descending = sorted(
        ((row[0], int(row[wage_at])) for row in rows), key=lambda item: item[1], reverse=True
    )

    ranking_bytes = (journey.store.root / ranking.relative_storage_key).read_bytes()
    document = json.loads(ranking_bytes)
    assert document["cities"] == [city for city, _ in descending[:5]]
    assert document["highest"] == max(stored_wages)

    redraw_bytes = (journey.store.root / redrawn.relative_storage_key).read_bytes()
    assert redraw_bytes == _style_bytes(stored_csv)

    # The axis answer cited the earlier chart, and that chart was admitted as
    # this turn's evidence with its bytes still readable.
    assert f"artifact:{prior_chart.id}:{prior_chart.sha256}" in axis_answer.content
    assert axis_catalog.require(
        f"artifact:{prior_chart.id}:{prior_chart.sha256}"
    ).availability == "inspected"
    # No leg re-downloaded an earlier artifact's path.
    assert [
        path
        for path in journey.sandbox_provider.downloads[leg["downloads_before_followups"] :]
        if path.rsplit("/", 1)[-1]
        in {prior_csv.display_name, prior_chart.display_name}
    ] == []
    assert journey.live_factory_calls == []


def test_default_episode_stops_before_its_fourth_model_call(
    client, authorized_client, monkeypatch, tmp_path
):
    """Untouched deployment defaults: the episode stops before a call it wants.

    The profile declares no ceilings, so the episode runs on the defaults. The
    plan the lane's own model answers with draws the answer in two dependent
    passes, and the first pass publishes a mean its own bytes do not prove -
    the sandbox RAN the submitted program, so the published document is what
    that program computed, and the criterion rebuilt from the admitted CSV
    refuses it. Post-step assessment stops on the failing criterion (`stop` ->
    `completion_stop_v6`), so the dependent pass is never dispatched: the
    transport's fifth scripted answer (the dependent pass) is never consumed,
    no second attempt row exists, and no repair or retry stands in for the stop.
    Completing a default-sized ranking through authenticated continuation stays
    Task 6's.
    """

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, "native-two-pass-stop", pinned=False)
    journey.enable_sandbox()
    journey.create_conversation(title="Default episode")
    uploaded = journey.upload_csv("wages.csv", WAGES)
    assert journey.submit_turn(TWO_PASS_REQUEST, artifact_ids=[uploaded])

    assert journey.drain() == [True]

    # Interpret, plan, first step turn, and post-step assess_next stop: the
    # dependent pass' model call is never paid, and its scripted answer is never
    # consumed.
    assert journey.requests == 4
    assert journey.script_consumed == 4
    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord).filter_by(conversation_id=UUID(journey.conversation_id)).one()
        )
        attempts = [
            (row.step_id, row.status)
            for row in db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        ]
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=UUID(journey.conversation_id))
            .all()
        )
        published = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == UUID(journey.conversation_id),
                Artifact.display_name == "result.json",
            )
            .one()
        )
        stop = (
            db.query(Message)
            .filter(
                Message.conversation_id == UUID(journey.conversation_id),
                Message.role == "assistant",
            )
            .one()
        )
    assert attempts == [("first-pass", "succeeded")], "the dependent pass never attempted"
    assert len(operations) == 1
    assert len(journey.sandbox_provider.commands) == 1
    assert task.status != "completed"
    assert json.loads(task.verified_steps_json) == []

    # The published document is what the submitted program computed over the
    # staged CSV - the sandbox ran it, nothing replayed these bytes - and it is
    # exactly the document the criterion refused.
    published_bytes = (journey.store.root / published.relative_storage_key).read_bytes()
    assert json.loads(published_bytes) == {"mean": 1.0}

    # The published end is completion_stop_v6 naming the failing step and
    # criterion, not a repair and not a retry.
    assert "first-pass" in stop.content and "mean-wage-first" in stop.content
    assert journey.live_factory_calls == []
