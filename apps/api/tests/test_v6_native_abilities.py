"""G2: the connected ability matrix over the one plan/execution/verification path.

Every leg enters through the application exactly as the connected spine does:
real HTTP auth, the conversation creation door, real inbox admission, the
durable queue and the real :class:`Worker`. Capability doubles replace only
external I/O (search/download HTTP, the AWS role exchange and SDK client, the
sandbox process); admission, the graph, plan validation, gateway dispatch,
publication and verification always answer unchanged.

The matrix's witnesses:

* every model-selectable capability is selectable by a plan step, dispatched
  through the maintained gateway exactly once and published as evidence a
  later stage can cite;
* every capability's declared result kind is judged by an actually supported
  reviewed criterion where one exists over its committed bytes (an
  independently expected value over stored artifact bytes or the exact
  committed observation payload), and every capability whose observation-only
  result kind has no supported criterion abstains honestly - a settled
  operation is never a verification witness;
* operator/manual abilities stay out of plan selection and reachable through
  their maintained doors.
"""

from __future__ import annotations

import json
import uuid

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Event, Run
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import TaskPlanV2
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

MODEL_SELECTABLE = (
    "brave_web_search",
    "tavily_web_search",
    "workspace_list_files",
    "workspace_read_file",
    "download_file",
    "python_execute",
    "aws_read_catalog",
    "aws_read",
)

OPERATOR_ONLY = (
    "sandbox_analysis",
    "aws_check_connection",
    "aws_s3_bucket_metadata",
    "aws_s3_bucket_storage",
)

WAGES_CSV = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"
#: One row per SDK request the maintained AWS read double is expected to make.
AWS_REQUESTS_CSV = "bucket,request\nsynthetic,1\n"

#: The scenario each capability's connected matrix leg runs under.
_SCENARIO = {
    "brave_web_search": "ability-brave",
    "tavily_web_search": "ability-tavily",
    "workspace_list_files": "ability-workspace-list",
    "workspace_read_file": "ability-workspace-read",
    "download_file": "ability-download",
    "python_execute": "native-wages",
    "aws_read_catalog": "ability-aws-catalog",
    "aws_read": "ability-aws-read",
}

_REQUEST = {
    "brave_web_search": "Search the web for wages survey",
    "tavily_web_search": "Search the web for wages survey",
    "workspace_list_files": "List the saved files in this conversation",
    "workspace_read_file": "Read the saved wages file in this conversation",
    "download_file": "Compute the mean wage and write answer.json under key mean",
    "python_execute": "Compute the mean wage and write result.json under key mean",
    "aws_read_catalog": "List the AWS read operations available for this connector",
    "aws_read": "Count the request entries and write aws-read-observation.json under key request_count",
}

#: Capabilities whose committed result kind carries an actually supported
#: reviewed criterion in this credential-free lane: the numeric expectation is
#: recomputed here from the STORED CSV bytes and must agree with the published
#: artifact. The rest publish observation payloads no reviewed criterion of
#: this stage admits, and their verdicts must abstain.
SUPPORTED_WITNESS = {"python_execute", "download_file", "aws_read"}
ABSTAINING = set(MODEL_SELECTABLE) - SUPPORTED_WITNESS


def _lane(monkeypatch, client, authorized_client, tmp_path, *, scenario, tools=True):
    return NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario=scenario, tools=tools
    )


def _enable_for(journey, capability_id):
    """Enable one capability on the lane, with its maintained external double."""
    if capability_id in {"brave_web_search", "tavily_web_search"}:
        kind = "brave" if capability_id.startswith("brave") else "tavily"
        payload = (
            {"web": {"results": []}}
            if kind == "brave"
            else {"query": "wages survey", "results": []}
        )
        journey.enable_search(kind, payload=payload)
    elif capability_id in {"workspace_list_files", "workspace_read_file"}:
        journey.enable_workspace()
    elif capability_id == "download_file":
        journey.enable_download_http(content=json.dumps({"mean": 35.0}).encode())
    elif capability_id == "aws_read_catalog":
        journey.enable_aws(responses={})
    elif capability_id == "aws_read":
        journey.enable_aws(
            responses={("s3", "list_buckets"): {"Buckets": [{"Bucket": "synthetic"}]}}
        )


def _matrix_lane(monkeypatch, client, authorized_client, tmp_path, capability_id):
    """One connected journey whose plan step names ``capability_id``."""
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario=_SCENARIO[capability_id],
    )
    conversation_id = journey.create_conversation(title=f"Ability {capability_id}")
    if capability_id == "python_execute":
        journey.enable_sandbox()
    else:
        _enable_for(journey, capability_id)
    if capability_id == "aws_read":
        journey.upload_csv("aws-requests.csv", AWS_REQUESTS_CSV)
    else:
        journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit(_REQUEST[capability_id])["status_code"] == 202
    assert journey.drain() == [True]
    return journey, conversation_id


def _conversation_rows(conversation_id):
    with TestSessionLocal() as db:
        task = (
            db.query(TaskRecord)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one_or_none()
        )
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
        attempts = (
            db.query(TaskStepAttempt).filter(
                TaskStepAttempt.task_id.in_([task.id] if task else [])
            ).all()
        )
    return task, operations, attempts


# --- the model-selectable matrix: plan selection ---


@pytest.mark.parametrize("capability_id", MODEL_SELECTABLE)
def test_each_model_selectable_capability_is_plan_selectable(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """A plan step names every model-selectable admitted capability by ID.

    The stored plan step carries the capability reference the backend rebuilt
    from the pinned snapshot - never a model-minted identity.
    """
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, capability_id
    )
    task, _, _ = _conversation_rows(conversation_id)
    assert task is not None, "the planner never landed a task for the admitted capability"
    with TestSessionLocal() as db:
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
    plan = TaskPlanV2.model_validate_json(plan_row.plan_json)
    assert len(plan.steps) == 1
    step = plan.steps[0]
    assert step.capability is not None
    assert step.capability.id == capability_id
    assert journey.live_factory_calls == []


# --- dispatch through the maintained gateway ---


@pytest.mark.parametrize("capability_id", MODEL_SELECTABLE)
def test_each_selected_capability_dispatches_through_gateway(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """The step's dispatch is one gateway operation, recorded by the ledger."""
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, capability_id
    )
    _task, operations, attempts = _conversation_rows(conversation_id)
    assert len(operations) == 1, "the step dispatched exactly one gateway operation"
    operation = operations[0]
    assert operation.capability_id == capability_id
    assert operation.status == "succeeded", (
        f"the gateway settled {capability_id} as {operation.status} "
        f"code={operation.error_code}"
    )
    assert len(attempts) == 1
    assert str(attempts[0].operation_id) == str(operation.id)
    assert journey.live_factory_calls == []


# --- published evidence is citable by a later stage ---


def test_capability_result_publishes_evidence_token_and_is_citable(
    client, authorized_client, monkeypatch, tmp_path
):
    """A later stage's admitted catalog carries the published evidence token."""
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, "download_file"
    )
    _task, operations, _ = _conversation_rows(conversation_id)
    assert len(operations) == 1
    operation = operations[0]
    with TestSessionLocal() as db:
        published = _published_artifact(db, operation, "download_file")
    assert published.sha256 is not None

    # The follow-up turn's admitted catalog carries the published evidence
    # token - the backend resolves it, the lane never scripts a UUID.
    served_before = len(journey.transport.observed_contents)
    assert journey.submit("Summarize what you just produced")["status_code"] == 202
    assert journey.drain() == [True]
    served = journey.transport.observed_contents
    assert len(served) > served_before
    later = "\n".join("\n".join(entry) for entry in served[served_before:])
    token = f"artifact:{published.id}:{published.sha256}"
    assert token in later, "the published evidence was never citable by a later stage"
    assert journey.live_factory_calls == []


# --- the declared result kind is verified or honestly abstained ---


@pytest.mark.parametrize("capability_id", MODEL_SELECTABLE)
def test_each_capability_verifies_its_declared_result_kind(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """Supported result kinds verify over an independently expected value;
    observation-only kinds abstain instead of counting as witnesses."""
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, capability_id
    )
    task, operations, attempts = _conversation_rows(conversation_id)
    assert len(operations) == 1 and len(attempts) == 1
    operation = operations[0]
    with TestSessionLocal() as db:
        verdict_events = (
            db.query(Event)
            .filter(
                Event.conversation_id == uuid.UUID(conversation_id),
                Event.run_id == task.run_id,
                Event.type == "task.verification_recorded",
            )
            .all()
        )

    if capability_id in SUPPORTED_WITNESS:
        assert len(verdict_events) == 1, "the supported result kind recorded no verdict"
        verdict = json.loads(verdict_events[0].payload)
        assert verdict["status"] == "passed"
        assert json.loads(task.verified_steps_json) == [attempts[0].step_id]
        with TestSessionLocal() as db:
            uploaded = (
                db.query(Artifact)
                .filter(
                    Artifact.conversation_id == uuid.UUID(conversation_id),
                    Artifact.display_name
                    == ("aws-requests.csv" if capability_id == "aws_read" else "wages.csv"),
                )
                .one()
            )
            published = _published_artifact(db, operation, capability_id)
        # The independently expected value: recomputed from the STORED CSV
        # bytes the lane uploaded, never from a scripted constant.
        stored = _stored_bytes(journey, uploaded)
        expected = _csv_mean_or_count(stored, capability_id)
        actual = _evidence_number(journey, published)
        assert actual == expected
    else:
        assert capability_id in ABSTAINING
        assert verdict_events == [], (
            "an observation-only result kind earned a verification witness "
            "no supported criterion could give it"
        )
        assert json.loads(task.verified_steps_json) == [], (
            "a settled operation was counted as a verification witness"
        )
    assert journey.live_factory_calls == []


def _stored_bytes(journey, artifact):
    with journey.store.open_verified(artifact) as handle:
        return handle.read()


def _csv_mean_or_count(stored, capability_id):
    lines = stored.decode("utf-8").splitlines()
    header = lines[0].split(",")
    column = "request" if capability_id == "aws_read" else "wage"
    values = [float(line.split(",")[header.index(column)]) for line in lines[1:] if line]
    if capability_id == "aws_read":
        return float(len(values))
    return sum(values) / len(values)


def _evidence_number(journey, artifact):
    with journey.store.open_verified(artifact) as handle:
        payload = json.loads(handle.read())
    if artifact.display_name == "aws-read-observation.json":
        return float(payload["request_count"])
    return float(payload["mean"])


def _published_artifact(db, operation, capability_id):
    display_name = {
        "python_execute": "result.json",
        "download_file": "answer.json",
        "aws_read": "aws-read-observation.json",
    }[capability_id]
    return (
        db.query(Artifact)
        .filter(
            Artifact.originating_operation_id == operation.id,
            Artifact.conversation_id == operation.conversation_id,
            Artifact.display_name == display_name,
        )
        .one()
    )


# --- plan-time refusals ---


def test_unadmitted_capability_refused_at_plan_time(
    client, authorized_client, monkeypatch, tmp_path
):
    """A capability the run was not given cannot be planned: nothing lands."""
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="ability-refusal-unadmitted"
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Unadmitted refusal")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit("Search the web for wages survey")["status_code"] == 202
    assert journey.drain() == [True]
    task, operations, attempts = _conversation_rows(conversation_id)
    assert task is None and operations == [] and attempts == [], (
        "the draft named a capability this run was not given and still landed"
    )


def test_operator_only_capability_refused_as_plan_step(
    client, authorized_client, monkeypatch, tmp_path
):
    """An operator/manual ability is never a plan step, even when enabled."""
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-refusal-operator",
    )
    journey.enable_capabilities("sandbox_analysis")
    conversation_id = journey.create_conversation(title="Operator refusal")
    journey.set_agent_mode("auto")
    assert journey.submit("Analyze the wages file in the sandbox")["status_code"] == 202
    assert journey.drain() == [True]
    task, operations, attempts = _conversation_rows(conversation_id)
    assert task is None and operations == [] and attempts == [], (
        "an operator-only capability reached plan selection"
    )


# --- no graph node dispatches a capability handler directly ---


def test_no_graph_node_dispatches_a_handler_directly(
    client, authorized_client, monkeypatch, tmp_path
):
    """Every handler call happens inside an admitted gateway operation."""
    from src.openship.sandboxes.python_tool import python_execute

    calls = []

    async def _observed(*args, **kwargs):
        # The gateway admits the operation row BEFORE it dispatches the
        # handler: a handler reached outside the gateway sees no admission.
        from src.openship.execution.models import ToolOperation
        from tests.conftest import TestSessionLocal

        with TestSessionLocal() as db:
            admitted = (
                db.query(ToolOperation)
                .filter(ToolOperation.status.in_(("running", "succeeded")))
                .count()
            )
        calls.append(admitted > 0)
        return await python_execute(*args, **kwargs)

    monkeypatch.setitem(
        __import__("src.openship.capabilities.definitions", fromlist=["TOOL_HANDLER_OVERRIDES"]).TOOL_HANDLER_OVERRIDES,
        "python_execute",
        _observed,
    )
    journey, _ = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, "python_execute"
    )
    assert calls == [True], "a graph node dispatched the handler outside the gateway"
    assert journey.live_factory_calls == []


# --- the operator/manual doors stay maintained and reachable ---


def _manual_command(capability_id, arguments):
    """One manual tool command naming an installed capability manifest."""
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import (
        CapabilityRef,
        ToolCommandRequest,
    )

    manifest = next(
        item for item in list_capability_manifests() if item.id == capability_id
    )
    return ToolCommandRequest(
        client_request_id=uuid.uuid4(),
        capability=CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        ),
        arguments=arguments,
    )


def test_sandbox_analysis_remains_reachable_through_manual_door(
    client, authorized_client, monkeypatch, tmp_path
):
    """The maintained manual door still lands a sandbox analysis dispatch."""
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="manual-sandbox",
    )
    conversation_id = journey.create_conversation(title="Manual sandbox")
    journey.enable_sandbox()
    journey.enable_capabilities("sandbox_analysis")
    artifact_id = journey.upload_csv("wages.csv", WAGES_CSV)
    journey.close_transport_gates()
    journey.manual_tool_run(
        _manual_command(
            "sandbox_analysis",
            {
                "source_prompt": "Read wages.csv and write report.txt.",
                "input_ids": {"wages.csv": artifact_id},
                "parameters": {},
                "output_media": {"report.txt": "text/plain"},
            },
        )
    )
    journey.open_transport_gates()
    assert journey.drain_tool_runs() == [True]
    with TestSessionLocal() as db:
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
    assert len(operations) == 1, "the manual door dispatched one gateway operation"
    operation = operations[0]
    assert operation.capability_id == "sandbox_analysis"
    assert operation.status == "succeeded", (
        f"the manual sandbox analysis settled as {operation.status} "
        f"code={operation.error_code}"
    )
    assert journey.live_factory_calls == []


def test_aws_readiness_abilities_remain_operator_only(
    client, authorized_client, monkeypatch, tmp_path
):
    """Readiness answers the operator door; the catalog keeps it unselectable."""
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.definitions import get_tool_definition

    for operator_id in ("aws_check_connection", "aws_s3_bucket_metadata", "aws_s3_bucket_storage"):
        manifest = next(
            item for item in list_capability_manifests() if item.id == operator_id
        )
        assert get_tool_definition(manifest).model_selectable is False, (
            f"{operator_id} became model-selectable at the definition door"
        )

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox"
    )
    conversation_id = journey.create_conversation(title="Operator readiness")
    from tests.fixtures.planning_v2.ability_transports import AWS_ACCOUNT_ID

    journey.enable_aws(
        responses={
            ("sts", "get_caller_identity"): {
                "Account": AWS_ACCOUNT_ID,
                "Arn": (
                    f"arn:aws:sts::{AWS_ACCOUNT_ID}:assumed-role/"
                    "openship-basic-role/lane-session"
                ),
            }
        }
    )
    journey.enable_capabilities("aws_check_connection")
    connector_id = journey.connector_selections["aws"]
    journey.close_transport_gates()
    journey.manual_tool_run(
        _manual_command("aws_check_connection", {"connector_id": connector_id})
    )
    journey.open_transport_gates()
    assert journey.drain_tool_runs() == [True]
    with TestSessionLocal() as db:
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
    assert len(operations) == 1, "the operator door dispatched one gateway operation"
    operation = operations[0]
    assert operation.capability_id == "aws_check_connection"
    assert operation.status == "succeeded", (
        f"the readiness check settled as {operation.status} code={operation.error_code}"
    )
    assert journey.live_factory_calls == []


def test_operator_observation_evidence_is_citable_when_published(
    client, authorized_client, monkeypatch, tmp_path
):
    """A later native stage's catalog cites the operator run's published bytes."""
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox"
    )
    conversation_id = journey.create_conversation(title="Operator evidence")
    journey.enable_sandbox()
    journey.enable_capabilities("sandbox_analysis")
    artifact_id = journey.upload_csv("wages.csv", WAGES_CSV)
    journey.close_transport_gates()
    journey.manual_tool_run(
        _manual_command(
            "sandbox_analysis",
            {
                "source_prompt": "Read wages.csv and write report.txt.",
                "input_ids": {"wages.csv": artifact_id},
                "parameters": {},
                "output_media": {"report.txt": "text/plain"},
            },
        )
    )
    journey.open_transport_gates()
    assert journey.drain_tool_runs() == [True]
    with TestSessionLocal() as db:
        report = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == uuid.UUID(conversation_id),
                Artifact.display_name == "report.txt",
            )
            .one()
        )
    assert report.originating_operation_id is not None

    served_before = len(journey.transport.observed_contents)
    assert journey.submit("Summarize what you just produced")["status_code"] == 202
    assert journey.drain() == [True]
    served = journey.transport.observed_contents
    assert len(served) > served_before
    later = "\n".join("\n".join(entry) for entry in served[served_before:])
    token = f"artifact:{report.id}:{report.sha256}"
    assert token in later, "the published operator evidence was never citable"
    assert journey.live_factory_calls == []


def test_manual_tool_api_keeps_maintained_gateway_path(
    client, authorized_client, monkeypatch, tmp_path
):
    """The manual door dispatches inside the same admitted gateway operation."""
    from src.openship.sandboxes.tool import analysis_execute

    calls: list[bool] = []

    async def _observed(*args, **kwargs):
        from src.openship.execution.models import ToolOperation
        from tests.conftest import TestSessionLocal

        with TestSessionLocal() as db:
            admitted = (
                db.query(ToolOperation)
                .filter(ToolOperation.status.in_(("running", "succeeded")))
                .count()
            )
        calls.append(admitted > 0)
        return await analysis_execute(*args, **kwargs)

    monkeypatch.setitem(
        __import__("src.openship.capabilities.definitions", fromlist=["TOOL_HANDLER_OVERRIDES"]).TOOL_HANDLER_OVERRIDES,
        "sandbox_analysis",
        _observed,
    )
    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox"
    )
    conversation_id = journey.create_conversation(title="Manual gateway")
    journey.enable_sandbox()
    journey.enable_capabilities("sandbox_analysis")
    artifact_id = journey.upload_csv("wages.csv", WAGES_CSV)
    journey.close_transport_gates()
    journey.manual_tool_run(
        _manual_command(
            "sandbox_analysis",
            {
                "source_prompt": "Read wages.csv and write report.txt.",
                "input_ids": {"wages.csv": artifact_id},
                "parameters": {},
                "output_media": {"report.txt": "text/plain"},
            },
        )
    )
    journey.open_transport_gates()
    assert journey.drain_tool_runs() == [True]
    assert calls == [True], "the manual door reached the handler outside a gateway admission"
    with TestSessionLocal() as db:
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
    assert len(operations) == 1, "the manual door dispatched exactly one operation"
    assert journey.live_factory_calls == []


def test_manual_outcome_joins_native_history_once_under_session_owner(
    client, authorized_client, monkeypatch, tmp_path
):
    """The maintained import door joins one outcome, once, under the owner."""
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox"
    )
    conversation_id = journey.create_conversation(title="Manual join")
    journey.set_agent_mode("auto")
    assert journey.submit("Summarize what you just produced")["status_code"] == 202
    with TestSessionLocal() as db:
        run = (
            db.query(Run)
            .filter(
                Run.conversation_id == uuid.UUID(conversation_id),
                Run.kind == "chat",
                Run.status == "queued",
            )
            .one()
        )
        # The manual writer's outcome: one committed tool message under this run.
        outcome = Message(
            conversation_id=uuid.UUID(conversation_id),
            run_id=run.id,
            role="tool",
            content='{"result":"ok"}',
        )
        db.add(outcome)
        db.commit()
        outcome_id = str(outcome.id)
    foreign_id = str(uuid.uuid4())
    journey.pending_imports.extend([outcome_id, foreign_id])
    assert journey.drain() == [True]

    assert journey.imported_outcomes == [str(outcome.id)], (
        "the outcome did not join exactly once"
    )
    assert journey.import_refusals == [
        "manual outcome is not committed under this run"
    ], "a foreign outcome was admitted or a real one refused"
    with TestSessionLocal() as db:
        entries = (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id.in_(
                    row[0]
                    for row in db.query(ConversationSession.id).filter_by(
                        conversation_id=uuid.UUID(conversation_id)
                    ).all()
                ),
                SessionEntry.stable_id == f"manual-outcome:{outcome_id}",
            )
            .all()
        )
    assert len(entries) == 1, "the joined outcome serialized more than once"
    assert entries[0].provenance == "operation"
    assert journey.live_factory_calls == []


def test_tool_disabled_chat_and_manual_import_cannot_race_native_writer(
    client, authorized_client, monkeypatch, tmp_path
):
    """A settled run's stale claim cannot import: no second session writer."""
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        import_manual_outcome,
    )
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="manual-sandbox",
        tools=False,
    )
    conversation_id = journey.create_conversation(title="No race")
    journey.set_agent_mode("auto")
    body = journey.submit("Summarize what you just produced")
    assert body["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.live_claims, "the settled run leaves its own claim to race against"
    stale = journey.live_claims[-1]

    outcome_id = uuid.uuid4()
    with TestSessionLocal() as db:
        with pytest.raises(SessionAdmissionError):
            import_manual_outcome(
                db,
                session_id=db.query(ConversationSession.id).filter_by(
                    conversation_id=uuid.UUID(conversation_id)
                ).one()[0],
                claim=stale,
                outcome_id=outcome_id,
            )
        db.rollback()
        entries = (
            db.query(SessionEntry)
            .filter(SessionEntry.stable_id == f"manual-outcome:{outcome_id}")
            .all()
        )
    assert entries == [], "a stale claim wrote a session entry"
    assert journey.live_factory_calls == []


def test_observation_only_capability_cannot_fabricate_verified_deliverables(
    client, authorized_client, monkeypatch, tmp_path
):
    """A settled observation leaves the verified-output ledger honestly empty."""
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, "brave_web_search"
    )
    task, operations, _ = _conversation_rows(conversation_id)
    assert len(operations) == 1
    assert json.loads(task.verified_outputs_json or "[]") == [], (
        "a settled observation entered the verified-output ledger"
    )
    with TestSessionLocal() as db:
        verdicts = (
            db.query(Event)
            .filter(
                Event.conversation_id == uuid.UUID(conversation_id),
                Event.run_id == task.run_id,
                Event.type == "task.verification_recorded",
            )
            .all()
        )
    assert verdicts == [], "an unsupported observation earned a verification witness"
    assert journey.live_factory_calls == []
