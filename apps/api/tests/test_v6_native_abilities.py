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

import hashlib
import json
import uuid
from datetime import timedelta

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import ACTIVE_RUN_STATUSES, Event, Run
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import read_canonical_plan
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

MODEL_SELECTABLE = (
    "brave_web_search",
    "tavily_web_search",
    "workspace_list_dir",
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

#: The scenario each capability's connected matrix leg runs under.
_SCENARIO = {
    "brave_web_search": "ability-brave",
    "tavily_web_search": "ability-tavily",
    "workspace_list_dir": "ability-workspace-list",
    "workspace_read_file": "ability-workspace-read",
    "download_file": "ability-download",
    "python_execute": "native-wages",
    "aws_read_catalog": "ability-aws-catalog",
    "aws_read": "ability-aws-read",
}

_REQUEST = {
    "brave_web_search": "Search the web for wages survey",
    "tavily_web_search": "Search the web for wages survey",
    "workspace_list_dir": "List the saved files in this conversation",
    "workspace_read_file": "Read the saved wages.csv file",
    "download_file": "Download the answer JSON file",
    "python_execute": "Compute the mean wage and write result.json under key mean",
    "aws_read_catalog": "List the AWS read operations available for this connector",
    "aws_read": "List the AWS S3 buckets for this connector",
}

#: Genuine CSV-backed numeric expectations (only python_execute reads wages.csv to compute mean).
_CSV_CRITERION = {
    "python_execute": ("mean", "wage", "result.json", "mean", "wages.csv"),
}

#: Actual inputs uploaded per leg (no fake sidecar CSVs).
_UPLOADS = {
    "brave_web_search": (),
    "tavily_web_search": (),
    "workspace_list_dir": (),
    "workspace_read_file": (),
    "download_file": (),
    "python_execute": (("wages.csv", WAGES_CSV),),
    "aws_read_catalog": (),
    "aws_read": (),
}

#: Workspace files seeded into the conversation workspace per leg.
_WORKSPACE_FILES = {
    "workspace_list_dir": (("wages.csv", WAGES_CSV),),
    "workspace_read_file": (("wages.csv", WAGES_CSV),),
}

#: The artifact each publishing capability names its result in (the search
#: name is the backend's own slug of the query); observation-only
#: capabilities publish none and their committed payload lives on the operation.
_PUBLISHED_NAME = {
    "python_execute": "result.json",
    "download_file": "answer.json",
    "aws_read": "aws-read-observation.json",
    "brave_web_search": "wages_survey.json",
    "tavily_web_search": "wages_survey.json",
}

#: The output alias each capability's plan step declares for verification.
_OUTPUT_ALIAS = {
    "brave_web_search": "wages_survey.json",
    "tavily_web_search": "wages_survey.json",
    "workspace_list_dir": "workspace-list.json",
    "workspace_read_file": "workspace-read.json",
    "download_file": "answer.json",
    "python_execute": "result.json",
    "aws_read_catalog": "aws-catalog.json",
    "aws_read": "aws-read-observation.json",
}

def _lane(monkeypatch, client, authorized_client, tmp_path, *, scenario, tools=True):
    return NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario=scenario, tools=tools
    )


def _enable_for(journey, capability_id):
    """Enable one capability on the lane, with its maintained external double."""
    if capability_id in {"brave_web_search", "tavily_web_search"}:
        kind = "brave" if capability_id.startswith("brave") else "tavily"
        results = [
            {
                "title": f"Wages survey entry {index}",
                "url": f"https://example.com/wages/{index}",
            }
            for index in range(1, 7)
        ]
        payload = (
            {"web": {"results": results}}
            if kind == "brave"
            else {
                "query": "wages survey",
                "results": [
                    {**item, "content": f"Entry {index}."} for index, item in enumerate(results, start=1)
                ],
            }
        )
        journey.enable_search(kind, payload=payload)
    elif capability_id in {"workspace_list_dir", "workspace_read_file"}:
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
    for name, data in _UPLOADS[capability_id]:
        journey.upload_csv(name, data)
    for name, data in _WORKSPACE_FILES.get(capability_id, ()):
        journey.seed_workspace_file(name, data)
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
    plan = read_canonical_plan(plan_row)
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


@pytest.mark.parametrize("capability_id", MODEL_SELECTABLE)
def test_capability_result_publishes_evidence_token_and_is_citable(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """A later stage's admitted catalog carries the published evidence token.

    Covers all 8 model-selectable capabilities: the 5 artifact-publishing
    capabilities expose ``artifact:<id>:<sha256>`` and the 3 observation-only
    capabilities expose ``operation:<id>:<result_digest>`` in the follow-up
    turn's prompt.
    """
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, capability_id
    )
    _task, operations, _ = _conversation_rows(conversation_id)
    assert len(operations) == 1
    operation = operations[0]
    with TestSessionLocal() as db:
        published = _published_artifact(db, operation, capability_id)
    if capability_id in _PUBLISHED_NAME:
        assert published is not None, "the leg's capability publishes no artifact row"
        assert published.sha256 is not None
        expected_token = f"artifact:{published.id}:{published.sha256}"
    else:
        assert published is None, "observation-only capability must not publish an artifact"
        assert operation.result_digest is not None
        expected_token = f"operation:{operation.id}:{operation.result_digest}"

    # The follow-up turn's admitted catalog carries the published evidence
    # token - the backend resolves it, the lane never scripts a UUID.
    served_before = len(journey.transport.observed_contents)
    submitted = journey.submit("Summarize what you just produced")
    assert submitted["status_code"] == 202
    assert journey.drain() == [True]
    follow_up_run_id = uuid.UUID(submitted["body"]["run_id"])
    with TestSessionLocal() as db:
        follow_up_run = db.get(Run, follow_up_run_id)
    assert follow_up_run is not None and follow_up_run.status == "completed", (
        f"follow-up run settled as {getattr(follow_up_run, 'status', None)}"
    )
    served = journey.transport.observed_contents
    assert len(served) > served_before
    later = "\n".join("\n".join(entry) for entry in served[served_before:])
    assert expected_token in later, "the published evidence was never citable by a later stage"
    assert journey.live_factory_calls == []


# --- the declared result kind is verified or honestly abstained ---


@pytest.mark.parametrize("capability_id", MODEL_SELECTABLE)
def test_each_capability_verifies_its_declared_result_kind(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """Every model-selectable result kind earns a real, evidence-backed witness.

    Each capability's declared result kind is judged over its ACTUAL result
    (stored artifact bytes where the capability publishes an artifact, or the
    operation's committed observation payload otherwise) with no fake sidecar
    CSVs. The verdict RECORD the product wrote - its criterion IDs and
    evidence refs - is checked against the stored plan's criterion bindings
    and the digests the backend recorded for them, and the payload content is
    independently asserted against what the real handler/double produced.
    """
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
        published = _published_artifact(db, operation, capability_id)
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )

    assert len(verdict_events) == 1, f"{capability_id} recorded no verdict"
    verdict = json.loads(verdict_events[0].payload)
    assert verdict["status"] == "passed"
    assert json.loads(task.verified_steps_json) == [attempts[0].step_id]

    plan = read_canonical_plan(plan_row)
    (criterion,) = plan.steps[0].completion_criteria
    evidence = _evidence_bytes(journey, operation, published)
    evidence_id = published.id if published is not None else operation.id
    (step_binding,) = [
        binding for binding in criterion.evidence_bindings if binding.kind == "step_output"
    ]
    assert step_binding.ref is None, (
        f"the plan pre-resolved the {capability_id} result to an identity"
    )
    assert step_binding.selector.step_id == attempts[0].step_id
    assert step_binding.selector.alias == _OUTPUT_ALIAS[capability_id]

    evidence_digest = hashlib.sha256(evidence).hexdigest()
    if published is not None:
        assert evidence_digest == published.sha256, (
            "the judged artifact bytes do not match the published row's digest"
        )
    else:
        assert evidence_digest == operation.result_digest, (
            "the judged observation payload does not match the recorded digest"
        )
    assert verdict["criterion_ids"] == [criterion.criterion_id]
    assert verdict["evidence_refs"] == [str(evidence_id)], (
        "the verdict record does not cite the capability's own committed result"
    )

    payload = json.loads(evidence)
    if capability_id in _CSV_CRITERION:
        asked_operation, column, _output_alias, key, csv_name = _CSV_CRITERION[capability_id]
        with TestSessionLocal() as db:
            uploaded = (
                db.query(Artifact)
                .filter(
                    Artifact.conversation_id == uuid.UUID(conversation_id),
                    Artifact.display_name == csv_name,
                )
                .one()
            )
        assert criterion.kind == "numeric_value"
        assert criterion.csv_operation == asked_operation
        assert criterion.csv_column == column
        assert criterion.json_path == (key,)
        assert criterion.csv_artifact_ref == uploaded.id
        stored = _stored_bytes(journey, uploaded)
        stored_digest = hashlib.sha256(stored).hexdigest()
        assert stored_digest == uploaded.sha256
        (csv_binding,) = [
            binding for binding in criterion.evidence_bindings if binding.kind == "artifact"
        ]
        assert csv_binding.ref == uploaded.id
        assert csv_binding.expected_sha256 == stored_digest == uploaded.sha256
        expected = _csv_aggregate(stored, column=column, operation=asked_operation)
        actual = _reported_number(payload, key)
        assert actual == expected, (
            f"the {capability_id} payload reports {actual} for {key}, "
            f"the stored CSV says {expected}"
        )
    elif capability_id == "download_file":
        assert published is not None
        assert criterion.kind == "json_shape"
        assert payload == {"mean": 35.0}
    elif capability_id in {"brave_web_search", "tavily_web_search"}:
        assert criterion.kind == "json_shape"
        assert payload["query"] == "wages survey"
        assert payload["returned_count"] == len(payload["items"]) == 3
    elif capability_id == "workspace_list_dir":
        assert published is None
        assert criterion.kind == "json_shape"
        assert payload["path"] == "."
        assert any(
            item["name"] == "wages.csv" and item["type"] == "file"
            for item in payload["entries"]
        )
    elif capability_id == "workspace_read_file":
        assert published is None
        assert criterion.kind == "required_keys"
        expected_lines = "\n".join(
            f"{idx}: {line}"
            for idx, line in enumerate(WAGES_CSV.splitlines(), start=1)
        )
        assert payload["path"] == "wages.csv"
        assert payload["sha256"] == hashlib.sha256(WAGES_CSV.encode("utf-8")).hexdigest()
        assert payload["content"] == expected_lines
    elif capability_id == "aws_read_catalog":
        assert published is None
        assert criterion.kind == "json_shape"
        assert any(item["service"] == "s3" for item in payload["operations"])
    elif capability_id == "aws_read":
        assert published is not None
        assert criterion.kind == "json_shape"
        assert payload["service"] == "s3"
        assert payload["operation"] == "list_buckets"
        assert any(bucket["Name"] == "synthetic" for bucket in payload["data"]["Buckets"])
    assert journey.live_factory_calls == []


def _stored_bytes(journey, artifact):
    with journey.store.open_verified(artifact) as handle:
        return handle.read()


def _published_artifact(db, operation, capability_id):
    """The artifact row the operation published, or ``None`` for an observation.

    An observation-only capability (workspace discovery/read, AWS catalog
    discovery) publishes no artifact row: its committed payload lives on the
    operation row itself, which is what the maintained verifier judges.
    """
    display_name = _PUBLISHED_NAME.get(capability_id)
    if display_name is None:
        return None
    return (
        db.query(Artifact)
        .filter(
            Artifact.originating_operation_id == operation.id,
            Artifact.conversation_id == operation.conversation_id,
            Artifact.display_name == display_name,
        )
        .one()
    )


def _evidence_bytes(journey, operation, published):
    """The bytes the verifier judged for the step: artifact rows or the payload."""
    if published is not None:
        with journey.store.open_verified(published) as handle:
            return handle.read()
    payload = operation.result_json.encode("utf-8")
    assert operation.result_digest == hashlib.sha256(payload).hexdigest(), (
        "the committed observation payload does not match its recorded digest"
    )
    return payload


def _csv_aggregate(stored, *, column, operation):
    rows = [line.split(",") for line in stored.decode("utf-8").splitlines() if line]
    header, data = rows[0], rows[1:]
    values = [float(row[header.index(column)]) for row in data]
    if operation == "count":
        return float(len(data))
    if operation == "sum":
        return sum(values)
    return sum(values) / len(values)


def _reported_number(payload, key):
    assert key in payload, f"the committed payload carries no {key} to judge"
    value = payload[key]
    assert isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value)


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
        # The observation is tied to THIS capability's operation, so another
        # capability's admission can never stand in for it.
        from src.openship.execution.models import ToolOperation
        from tests.conftest import TestSessionLocal

        with TestSessionLocal() as db:
            admitted = (
                db.query(ToolOperation)
                .filter(
                    ToolOperation.capability_id == "python_execute",
                    ToolOperation.status.in_(("running", "succeeded")),
                )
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
    journey.enable_aws(responses={})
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


def test_aws_transport_double_cannot_bypass_real_broker_validation(
    client, authorized_client, monkeypatch, tmp_path
):
    """The canned wire lies about the caller identity; the REAL broker refuses.

    The double replaces only the STS/S3 wire: the real :class:`AwsRoleBroker`
    still runs its connector validation, role exchange and identity
    verification, so a canned GetCallerIdentity from another account is
    refused by the broker - not by the fixture - and the service client never
    dispatches. The refusal is the maintained broker's own account check.
    """
    journey = _lane(monkeypatch, client, authorized_client, tmp_path, scenario="ability-aws-read")
    conversation_id = journey.create_conversation(title="Broker refusal")
    journey.enable_aws(responses={}, identity_account="999999999999")
    journey.close_transport_gates()
    journey.manual_tool_run(
        _manual_command(
            "aws_read",
            {
                "connector_id": journey.connector_selections["aws"],
                "service": "s3",
                "operation": "list_buckets",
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
    assert len(operations) == 1, "the manual door dispatched one operation"
    operation = operations[0]
    assert operation.status == "failed", (
        f"the canned wire reached the service as {operation.status}"
    )
    assert operation.error_code == "aws_account_mismatch", (
        "the real broker refused with something other than its identity check"
    )
    assert operation.result_json is None and operation.result_digest is None
    # The canned wire served the role exchange; the real broker inspected it
    # and refused BEFORE the service client ever dispatched.
    hosts = [str(request.url.host) for request in journey.aws_requests]
    assert hosts and all(host.startswith("sts.") for host in hosts), (
        "the refusal let a service request through the broker"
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
    """Production worker imports manual outcomes (single, multi-op, failed) into StageContext once.

    The lane lands real manual runs (a ``workspace_list_dir`` run, a multi-op
    ``sandbox_analysis`` run, and a failed manual tool run with committed
    ``result_json``) plus a foreign manual run in another conversation, then
    submits a native chat turn with NO manual ``import_manual_outcome`` pre-call.
    Production ``Worker._import_v6_manual_outcomes`` imports each same-conversation
    operation once, excludes the foreign outcome, delivers them into the
    model's ``StageContext`` and captured request, and stays idempotent on
    retry/redelivery.
    """
    from src.openship.chat.models import Conversation
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.service import request_cancel
    from src.openship.runs.sessions.admission import acquire_session_owner
    from src.openship.runs.sessions.models import (
        ConversationSession,
        SessionEntry,
        SessionStageRecord,
    )
    from src.openship.runs.sessions.stages import load_stage_input

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox"
    )
    conversation_id = journey.create_conversation(title="Manual join")
    journey.enable_workspace()
    journey.enable_sandbox()
    journey.enable_capabilities("sandbox_analysis")
    journey.seed_workspace_file("wages.csv", WAGES_CSV)
    artifact_id = journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    journey.close_transport_gates()

    # 1. Single-op manual workspace_list_dir run.
    try:
        landed = journey.manual_tool_command(
            _manual_command("workspace_list_dir", {"path": ".", "limit": 20})
        )
    finally:
        journey.open_transport_gates()
    assert landed["status_code"] == 202, "the manual API door refused its own command"
    manual_run_id = landed["body"]["id"]
    assert journey.drain_tool_runs() == [True]

    # 2. Multi-op manual sandbox_analysis run (second committed op under the same tool run).
    journey.close_transport_gates()
    try:
        sandbox_landed = journey.manual_tool_command(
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
    finally:
        journey.open_transport_gates()
    assert sandbox_landed["status_code"] == 202
    multi_run_id = sandbox_landed["body"]["id"]
    assert journey.drain_tool_runs() == [True]

    with TestSessionLocal() as db:
        manual_operation = (
            db.query(ToolOperation).filter_by(run_id=uuid.UUID(manual_run_id)).one()
        )
        assert manual_operation.status == "succeeded"
        first_sandbox_op = (
            db.query(ToolOperation).filter_by(run_id=uuid.UUID(multi_run_id)).one()
        )
        assert first_sandbox_op.status == "succeeded"
        second_sandbox_op = ToolOperation(
            id=uuid.uuid4(),
            run_id=uuid.UUID(multi_run_id),
            project_id=first_sandbox_op.project_id,
            conversation_id=first_sandbox_op.conversation_id,
            principal_id=first_sandbox_op.principal_id,
            logical_call_id="sandbox:followup:call:1",
            capability_id="sandbox_analysis",
            capability_version=first_sandbox_op.capability_version,
            manifest_digest=first_sandbox_op.manifest_digest,
            arguments_json=first_sandbox_op.arguments_json,
            arguments_digest=first_sandbox_op.arguments_digest,
            request_digest=hashlib.sha256(b"multi-op-second-request").hexdigest(),
            configuration_revision=first_sandbox_op.configuration_revision,
            execution_bundle_digest=first_sandbox_op.execution_bundle_digest,
            status="succeeded",
            result_json='{"secondary_summary":"mean=35.0"}',
            result_digest=hashlib.sha256(
                b'{"secondary_summary":"mean=35.0"}'
            ).hexdigest(),
            created_at=first_sandbox_op.created_at + timedelta(seconds=1),
        )
        db.add(second_sandbox_op)

        # 3. Failed manual tool run whose operation committed result_json.
        failed_manual_run_id = uuid.uuid4()
        failed_manual_run = Run(
            id=failed_manual_run_id,
            conversation_id=uuid.UUID(conversation_id),
            project_id=first_sandbox_op.project_id,
            status="failed",
            kind="tool",
            graph_version=3,
            error_code="sandbox_failed",
        )
        db.add(failed_manual_run)
        db.flush()
        failed_result = '{"error":"exit_nonzero","exit_code":2}'
        failed_manual_op = ToolOperation(
            id=uuid.uuid4(),
            run_id=failed_manual_run_id,
            project_id=first_sandbox_op.project_id,
            conversation_id=first_sandbox_op.conversation_id,
            principal_id=first_sandbox_op.principal_id,
            logical_call_id="manual:failed:call:0",
            capability_id="sandbox_analysis",
            capability_version=first_sandbox_op.capability_version,
            manifest_digest=first_sandbox_op.manifest_digest,
            arguments_json="{}",
            arguments_digest=hashlib.sha256(b"{}").hexdigest(),
            request_digest=hashlib.sha256(b"failed-manual-op").hexdigest(),
            configuration_revision=first_sandbox_op.configuration_revision,
            execution_bundle_digest=first_sandbox_op.execution_bundle_digest,
            status="failed",
            error_code="sandbox_failed",
            result_json=failed_result,
            result_digest=hashlib.sha256(failed_result.encode("utf-8")).hexdigest(),
        )
        db.add(failed_manual_op)
        db.commit()
        manual_op_id = str(manual_operation.id)
        manual_op_result = manual_operation.result_json
        first_sandbox_op_id = str(first_sandbox_op.id)
        first_sandbox_op_result = first_sandbox_op.result_json
        second_sandbox_op_id = str(second_sandbox_op.id)
        failed_manual_op_id = str(failed_manual_op.id)

    # 4. Foreign manual outcome in another conversation must stay excluded.
    journey.create_conversation(title="Foreign outcome")
    foreign_landed = journey.manual_tool_command(
        _manual_command("workspace_list_dir", {"path": ".", "limit": 20})
    )
    assert foreign_landed["status_code"] == 202
    assert journey.drain_tool_runs() == [True]
    foreign_run_id = foreign_landed["body"]["id"]

    # Switch back to the target conversation and submit a native turn with NO
    # manual import_manual_outcome call: production worker.py must import all
    # committed outcomes and deliver them to the model.
    journey.conversation_id = conversation_id
    served_before = len(journey.transport.observed_contents)
    submitted = journey.submit("Summarize what you just produced")
    assert submitted["status_code"] == 202
    assert journey.drain() == [True]

    chat_run_id = uuid.UUID(submitted["body"]["run_id"])
    with TestSessionLocal() as db:
        chat_run = db.get(Run, chat_run_id)
        assert chat_run is not None and chat_run.status == "completed"
        session_id = chat_run.session_id
        session = db.get(ConversationSession, session_id)
        all_entries = (
            db.query(SessionEntry)
            .filter_by(session_id=session_id)
            .order_by(SessionEntry.sequence)
            .all()
        )
        stage_rows = (
            db.query(SessionStageRecord)
            .filter_by(session_id=session_id)
            .all()
        )
        stage_contexts = [
            load_stage_input(db, ref=row.stage_key)
            for row in stage_rows
            if isinstance(
                json.loads(row.result_reference or "{}").get("payload", {}).get("request"),
                dict,
            )
        ]

    expected_stable_ids = {
        f"manual-outcome:{manual_run_id}": manual_op_id,
        f"manual-outcome:{multi_run_id}": first_sandbox_op_id,
        f"manual-outcome:{multi_run_id}:{second_sandbox_op_id}": second_sandbox_op_id,
        f"manual-outcome:{failed_manual_run_id}": failed_manual_op_id,
    }
    by_stable = {}
    for row in all_entries:
        if row.stable_id.startswith("manual-outcome:"):
            by_stable.setdefault(row.stable_id, []).append(row)
    assert set(by_stable) == set(expected_stable_ids), (
        f"imported manual entries mismatch: {set(by_stable)} vs {set(expected_stable_ids)}"
    )
    assert f"manual-outcome:{foreign_run_id}" not in by_stable
    for stable_id, expected_op_id in expected_stable_ids.items():
        rows = by_stable[stable_id]
        assert len(rows) == 1, f"{stable_id} serialized more than once"
        assert rows[0].provenance == "operation"
        assert rows[0].reference_id == expected_op_id

    # Verify the imported outcomes actually reached BOTH StageContext and the
    # captured model request on the importing turn.
    assert stage_contexts, "no committed StageContext receipts found"
    stage_payload_text = "\n".join(
        msg.content
        for ctx in stage_contexts
        if ctx is not None
        for msg in ctx.request.messages
    )
    captured_text = "\n".join(
        "\n".join(turn) for turn in journey.transport.observed_contents[served_before:]
    )
    for expected_snippet in (
        manual_op_result,
        first_sandbox_op_result,
        '"secondary_summary":"mean=35.0"',
        failed_result,
    ):
        assert expected_snippet in stage_payload_text, (
            f"StageContext missed imported manual outcome {expected_snippet}"
        )
        assert expected_snippet in captured_text, (
            f"Model request missed imported manual outcome {expected_snippet}"
        )

    assert (session.owner_run_id, session.owner_fence) == (
        None,
        None,
    ), "the settled writer's session owner was not released"
    assert session.status == "idle", (
        "settling left the session in a non-idle disposition"
    )

    # Verify idempotence across retry/redelivery: a subsequent claim running
    # _import_v6_manual_outcomes twice keeps exact 1:1 SessionEntry rows.
    assert journey.submit("Summarize what you just produced")["status_code"] == 202
    retry_claim = journey.claim_live_writer()
    assert retry_claim is not None
    worker = journey.restart_worker()
    try:
        with TestSessionLocal() as db:
            acquire_session_owner(db, claim=retry_claim)
            retry_run = db.get(Run, retry_claim.run_id)
            worker._import_v6_manual_outcomes(db, claim=retry_claim, run=retry_run)
            worker._import_v6_manual_outcomes(db, claim=retry_claim, run=retry_run)
            db.commit()
            entries_after = (
                db.query(SessionEntry)
                .filter_by(session_id=session_id)
                .order_by(SessionEntry.sequence)
                .all()
            )
            after_by_stable = {
                row.stable_id: (row.id, row.sequence)
                for row in entries_after
                if row.stable_id.startswith("manual-outcome:")
            }
            principal = db.get(Conversation, uuid.UUID(conversation_id)).user_id
            request_cancel(db, user_id=principal, run_id=str(retry_claim.run_id))
            db.commit()
    finally:
        worker.engine.dispose()

    assert after_by_stable == {
        stable_id: (rows[0].id, rows[0].sequence)
        for stable_id, rows in by_stable.items()
    }
    assert journey.live_factory_calls == []


def test_tool_disabled_chat_and_manual_import_cannot_race_native_writer(
    client, authorized_client, monkeypatch, tmp_path
):
    """Two live writers, one session: the contender never takes it.

    The chat run's claim is held LIVE while the door is driven, so the race
    is between two live writers over the session - not a settled run's
    stale claim. The competing writer is a real manual tool run claimed
    through the maintained queue door and left LIVE while the native
    writer still holds its lease: both claims are live, and the session
    door decides which one may write history. The outcome the door is
    handed is the real committed manual operation, never a fabricated
    record.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        import_manual_outcome,
    )
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-workspace-list",
        tools=False,
    )
    conversation_id = journey.create_conversation(title="No race")
    journey.enable_workspace()
    journey.seed_workspace_file("wages.csv", WAGES_CSV)
    for name, data in _UPLOADS["workspace_list_dir"]:
        journey.upload_csv(name, data)
    journey.set_agent_mode("auto")

    # The real manual outcome lands first: the maintained manual API door,
    # the real worker, the committed succeeded operation.
    journey.close_transport_gates()
    landed = journey.manual_tool_command(
        _manual_command("workspace_list_dir", {"path": ".", "limit": 20})
    )
    journey.open_transport_gates()
    assert landed["status_code"] == 202, "the manual API door refused its own command"
    manual_run_id = landed["body"]["id"]
    assert journey.drain_tool_runs() == [True], "the manual door landed one run"
    with TestSessionLocal() as db:
        manual_operation = (
            db.query(ToolOperation).filter_by(run_id=uuid.UUID(manual_run_id)).one()
        )
        assert manual_operation.status == "succeeded", (
            "the manual door's committed outcome is not a succeeded operation"
        )

    assert journey.submit(_REQUEST["workspace_list_dir"])["status_code"] == 202
    with TestSessionLocal() as db:
        queued = (
            db.query(Run)
            .filter(
                Run.conversation_id == uuid.UUID(conversation_id),
                Run.kind == "chat",
                Run.status == "queued",
            )
            .one()
        )
        session_id = queued.session_id
        assert session_id is not None

    writer = journey.claim_live_writer()
    assert writer is not None, "the queued chat run leaves a live writer to race"
    assert str(writer.run_id) == str(queued.id)
    with TestSessionLocal() as db:
        owner = acquire_session_owner(db, claim=writer)
        db.commit()
    assert (owner.run_id, owner.fence) == (writer.run_id, writer.fence), (
        "the native writer never owned the session"
    )
    with TestSessionLocal() as db:
        baseline = {
            entry.stable_id
            for entry in db.query(SessionEntry)
            .filter(SessionEntry.session_id == session_id)
            .all()
        }

    # The competing live writer: a second real manual run in another
    # conversation, claimed through the maintained queue door and left
    # LIVE while the native writer still holds its lease. Both claims
    # are live; the session door decides.
    journey.create_conversation(title="Contender")
    foreign_landed = journey.manual_tool_command(
        _manual_command("workspace_list_dir", {"path": ".", "limit": 20})
    )
    assert foreign_landed["status_code"] == 202, "the foreign manual door refused"
    foreign_run_id = foreign_landed["body"]["id"]
    contender = journey.claim_live_tool_writer()
    assert contender is not None, "the foreign queued tool run leaves a live writer"

    refused: list[str] = []
    with TestSessionLocal() as db:
        with pytest.raises(SessionAdmissionError) as raised:
            import_manual_outcome(
                db,
                session_id=session_id,
                claim=contender,
                outcome_id=uuid.UUID(foreign_run_id),
            )
        refused.append(str(raised.value))
        db.rollback()
    assert refused == ["claim is not bound to a conversation session"], (
        "a competing live writer took the session or its outcome"
    )
    with TestSessionLocal() as db:
        after_contender = {
            entry.stable_id
            for entry in db.query(SessionEntry)
            .filter(SessionEntry.session_id == session_id)
            .all()
        }
    assert after_contender == baseline, (
        "the refused contender still wrote to the session history"
    )
    assert journey.settle_live_writer(contender) is True

    written: list[str] = []
    with TestSessionLocal() as db:
        for _ in range(2):
            entry = import_manual_outcome(
                db,
                session_id=session_id,
                claim=writer,
                outcome_id=uuid.UUID(manual_run_id),
            )
            db.commit()
            written.append(str(entry.id))
    assert written[0] == written[1], "duplicate deliveries serialized twice"

    assert journey.settle_live_writer(writer) is True
    with TestSessionLocal() as db:
        session = db.get(ConversationSession, session_id)
        settled = db.get(Run, writer.run_id)
        entries = (
            db.query(SessionEntry).filter(SessionEntry.session_id == session_id).all()
        )
    joined = [
        entry for entry in entries if entry.stable_id == f"manual-outcome:{manual_run_id}"
    ]
    assert len(joined) == 1, "the joined outcome serialized more than once"
    assert joined[0].provenance == "operation"
    assert joined[0].reference_id == str(manual_operation.id), (
        "the joined entry names something other than the committed operation"
    )
    added = [entry for entry in entries if entry.stable_id not in baseline]
    assert len(added) == 2, (
        "the history grew beyond the run's own message and the joined outcome"
    )
    assert all(
        entry.provenance == "message"
        for entry in added
        if entry.provenance != "operation"
    ), "a foreign authority entered the session history"
    assert (session.owner_run_id, session.owner_fence) == (
        None,
        None,
    ), "the settled writer's session owner was not released"
    assert session.status == "idle", (
        "settling left the session in a non-idle disposition"
    )
    assert settled.status not in ACTIVE_RUN_STATUSES, (
        "settling left a writer holding the session"
    )
    assert journey.live_factory_calls == []


def test_observation_only_capability_cannot_fabricate_verified_deliverables(
    client, authorized_client, monkeypatch, tmp_path
):
    """An unverified observation earns no verdict and never a verified deliverable.

    A dedicated abstaining observation-only scenario (carrying an unsupported
    semantic criterion with ``predicate=None``) settles its operation but
    records no verdict event, no verified step, and no verified output: an
    unjudged observation never invents deliverables or passing verdicts.
    """
    from tests.fixtures.planning_v2.model_transport import (
        load_script as _real_load_script,
    )

    def _aligned_abstain_script(name: str):
        entries = _real_load_script(name)
        if name != "ability-observation-abstains":
            return entries
        updated = []
        for entry in entries:
            item = json.loads(json.dumps(entry))
            expects = item.get("expects") or {}
            if "tools_include" in expects:
                expects["tools_include"] = [
                    "workspace_list_dir" if tool == "workspace_list_files" else tool
                    for tool in expects["tools_include"]
                ]
            answer = item.get("answer") or {}
            if "parts" in answer:
                answer["parts"] = [
                    part.replace("workspace_list_files", "workspace_list_dir")
                    for part in answer["parts"]
                ]
            call = answer.get("tool_call")
            if isinstance(call, dict) and call.get("name") == "workspace_list_files":
                call["name"] = "workspace_list_dir"
                call["arguments"] = {"path": ".", "limit": 20}
            updated.append(item)
        return tuple(updated)

    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        _aligned_abstain_script,
    )
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-observation-abstains",
    )
    conversation_id = journey.create_conversation(title="Observation abstains")
    journey.enable_workspace()
    journey.seed_workspace_file("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit(_REQUEST["workspace_list_dir"])["status_code"] == 202
    assert journey.drain() == [True]
    task, operations, _attempts = _conversation_rows(conversation_id)
    assert len(operations) == 1
    assert json.loads(task.verified_outputs_json or "[]") == [], (
        "an unverified observation entered the verified-output ledger"
    )
    with TestSessionLocal() as db:
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operations[0].id,
                Artifact.conversation_id == operations[0].conversation_id,
            )
            .all()
        )
        verdicts = (
            db.query(Event)
            .filter(
                Event.conversation_id == uuid.UUID(conversation_id),
                Event.run_id == task.run_id,
                Event.type == "task.verification_recorded",
            )
            .all()
        )
    assert published == [], "the observation published a deliverable to verify"
    assert verdicts == [], "the abstaining leg recorded a verdict no criterion earned"
    assert json.loads(task.verified_steps_json or "[]") == []
    assert journey.live_factory_calls == []


def test_draft_plan_supports_all_seven_criterion_families_and_abstains_unsupported(
    monkeypatch, tmp_path
):
    """D7: All 7 criterion families draft via validate_plan_draft and evaluate via verify_step_v6/evaluate_criterion."""
    import io
    from datetime import UTC, datetime, timedelta

    from PIL import Image

    from src.openship.artifacts.contracts import ArtifactRef
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.auth.models import User
    from src.openship.capabilities.catalog import (
        list_capability_manifests,
        load_aws_read_catalog,
    )
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.chat.models import Conversation, Message
    from src.openship.config import settings
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.models import RunJob
    from src.openship.runs.queue import Claim
    from src.openship.runs.sessions.evidence import build_stage_catalog
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.contracts import TaskContext
    from src.openship.runs.tasks.inference import validate_plan_draft
    from src.openship.runs.tasks.state import save_plan
    from src.openship.runs.tasks.task_context import TaskExecutionContext
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
        TaskStepV2,
        canonical_plan_bytes,
    )
    from src.openship.runs.tasks.v6_verification import verify_step_v6
    from src.openship.sandboxes.profile_schema import catalog_digest
    from src.openship.sandboxes.profiles import runtime_catalog
    from src.openship.workspace.models import Project

    root = tmp_path / "artifact-volume"
    storage_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    store = LocalArtifactStore(root, storage_id)
    store.initialize()

    wages_bytes = WAGES_CSV.encode("utf-8")
    wages_sha = hashlib.sha256(wages_bytes).hexdigest()
    png_buf = io.BytesIO()
    Image.new("RGB", (10, 12), color="blue").save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    png_sha = hashlib.sha256(png_bytes).hexdigest()

    goal = "Compute the mean wage and write result.json under key mean"
    python_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=python_manifest.id,
        version=python_manifest.version,
        manifest_digest=python_manifest.manifest_digest,
    )
    ws_manifest = next(
        item for item in list_capability_manifests() if item.id == "workspace_list_dir"
    )
    ws_ref = CapabilityRef(
        id=ws_manifest.id,
        version=ws_manifest.version,
        manifest_digest=ws_manifest.manifest_digest,
    )
    op_manifest = next(
        item for item in list_capability_manifests() if item.id == "aws_check_connection"
    )
    op_ref = CapabilityRef(
        id=op_manifest.id,
        version=op_manifest.version,
        manifest_digest=op_manifest.manifest_digest,
    )

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"d7_{suffix}", email=f"d7_{suffix}@test", password_hash="x"
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="d7-7-criteria"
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
                owner_id="d7-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        message = Message(
            conversation_id=conversation.id,
            role="user",
            content=goal,
            created_at=datetime.now(UTC),
            run_id=run.id,
        )
        db.add(message)

        wages_id = uuid.uuid4()
        wages_row = Artifact(
            id=wages_id,
            conversation_id=conversation.id,
            project_id=project.id,
            kind="upload",
            media_type="text/plain",
            display_name="wages.csv",
            size_bytes=len(wages_bytes),
            sha256=wages_sha,
            relative_storage_key=f"{wages_id}/content",
            status="ready",
            source="upload",
            originating_run_id=run.id,
        )
        db.add(wages_row)
        store.publish_file(
            store.stage(
                wages_id,
                (wages_bytes,),
                ArtifactRef(
                    id=wages_id,
                    sha256=wages_sha,
                    size_bytes=len(wages_bytes),
                    media_type="text/plain",
                ),
                project_id=project.id,
                conversation_id=conversation.id,
            ),
            f"{wages_id}/content",
        )

        png_id = uuid.uuid4()
        png_row = Artifact(
            id=png_id,
            conversation_id=conversation.id,
            project_id=project.id,
            kind="analysis_output",
            media_type="image/png",
            display_name="chart.png",
            size_bytes=len(png_bytes),
            sha256=png_sha,
            relative_storage_key=f"{png_id}/content",
            status="ready",
            source="tool",
            originating_run_id=run.id,
        )
        db.add(png_row)
        store.publish_file(
            store.stage(
                png_id,
                (png_bytes,),
                ArtifactRef(
                    id=png_id,
                    sha256=png_sha,
                    size_bytes=len(png_bytes),
                    media_type="image/png",
                ),
                project_id=project.id,
                conversation_id=conversation.id,
            ),
            f"{png_id}/content",
        )
        db.flush()

        profile_cat = runtime_catalog()
        execution = ExecutionConfigV6(
            runtime_generation="v6-native-1",
            session_id=session.id,
            session_epoch=1,
            input_frontier=1,
            allowed_capabilities=(python_ref, ws_ref),
            selected_artifacts=(
                ArtifactRef(
                    id=wages_id,
                    sha256=wages_sha,
                    size_bytes=len(wages_bytes),
                    media_type="text/plain",
                ),
                ArtifactRef(
                    id=png_id,
                    sha256=png_sha,
                    size_bytes=len(png_bytes),
                    media_type="image/png",
                ),
            ),
            connector_refs=(),
            credential_binding_refs=(),
            admitted_context_message_ids=(),
            conversation_artifacts=(),
            preferred_search_kind=None,
            aws_read_catalog_digest=load_aws_read_catalog().digest,
            profile_catalog=profile_cat,
            profile_catalog_digest=catalog_digest(profile_cat),
            task_context=TaskContext(
                root_run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                original_intent=goal,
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
        session.owner_run_id = run.id
        session.owner_fence = 1
        db.commit()

        stage_catalog = build_stage_catalog(
            db, session_id=session.id, run_id=run.id, execution=execution
        )
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="d7-worker",
            user_id=user.id,
        )
        task_id = uuid.uuid5(session.id, f"task:{message.id}")

        # 1) Operator-only capability refused even if present in execution.allowed_capabilities.
        widened = execution.model_copy(
            update={"allowed_capabilities": (python_ref, ws_ref, op_ref)}
        )
        with pytest.raises(ProviderError):
            validate_plan_draft(
                {
                    "goal": goal,
                    "summary": "Operator capability should be refused.",
                    "constraints": [],
                    "steps": [
                        {
                            "id": "bad",
                            "title": "Run operator check",
                            "capability": "aws_check_connection",
                        }
                    ],
                },
                task_id=task_id,
                revision=1,
                execution=widened,
                catalog=stage_catalog,
            )

        # 2) Draft plan covering all 7 criterion families, two step_output bindings on one
        # SemanticCriterion, step.intent (set vs omitted), and an unsupported semantic check.
        draft = {
            "goal": goal,
            "summary": "Exercise all 7 criterion families and honest semantic abstention.",
            "constraints": [],
            "steps": [
                {
                    "id": "produce-a",
                    "title": "Compute mean wage",
                    "capability": "python_execute",
                    "input_names": ["wages.csv", "chart.png"],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "shape-check",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["mean"],
                            "output_alias": "result.json",
                        },
                        {
                            "criterion_id": "keys-check",
                            "kind": "required_keys",
                            "required": True,
                            "keys": ["mean", "city"],
                            "output_alias": "result.json",
                        },
                        {
                            "criterion_id": "csv-numeric",
                            "kind": "numeric_value",
                            "required": True,
                            "csv_input": "wages.csv",
                            "csv_column": "wage",
                            "csv_operation": "mean",
                            "json_path": ["mean"],
                            "output_alias": "result.json",
                        },
                        {
                            "criterion_id": "image-check",
                            "kind": "image_structure",
                            "required": True,
                            "minimum_width": 8,
                            "minimum_height": 8,
                            "evidence_ref": "chart.png",
                        },
                        {
                            "criterion_id": "semantic-contains",
                            "kind": "semantic",
                            "required": True,
                            "question": "Does result.json name Alder?",
                            "predicate": "contains",
                            "left_path": ["city"],
                            "expected_values": ["alder"],
                            "output_alias": "result.json",
                        },
                    ],
                },
                {
                    "id": "produce-b",
                    "title": "List workspace files",
                    "intent": "Observe committed workspace files",
                    "capability": "workspace_list_dir",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["workspace-list.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "row-check",
                            "kind": "row_count",
                            "required": False,
                            "minimum": 1,
                            "maximum": 100,
                            "evidence_ref": "wages.csv",
                        },
                        {
                            "criterion_id": "date-check",
                            "kind": "date_coverage",
                            "required": False,
                            "start": "2026-01-01",
                            "end": "2026-12-31",
                            "evidence_ref": "wages.csv",
                        },
                        {
                            "criterion_id": "unsupported-semantic",
                            "kind": "semantic",
                            "required": True,
                            "question": "Is the workspace listing complete?",
                            "output_alias": "workspace-list.json",
                        },
                    ],
                },
                {
                    "id": "compare",
                    "title": "Compare two step_output bindings",
                    "dependencies": ["produce-a", "produce-b"],
                    "input_selectors": [
                        {"step_id": "produce-a", "alias": "result.json"},
                        {"step_id": "produce-b", "alias": "workspace-list.json"},
                    ],
                    "reviewed_checks": [
                        {
                            "criterion_id": "two-step-outputs",
                            "kind": "semantic",
                            "required": True,
                            "question": "Do both step outputs agree?",
                            "predicate": "numeric_agree",
                            "left_path": ["mean"],
                            "right_path": ["mean"],
                            "evidence_refs": [
                                {"step_id": "produce-a", "alias": "result.json"},
                                {"step_id": "produce-b", "alias": "workspace-list.json"},
                            ],
                        }
                    ],
                },
            ],
        }
        plan = validate_plan_draft(
            draft,
            task_id=task_id,
            revision=1,
            execution=execution,
            catalog=stage_catalog,
        )
        assert plan.steps[0].intent is None
        assert plan.steps[1].intent == "Observe committed workspace files"
        assert len(plan.steps[2].completion_criteria[0].evidence_bindings) == 2

        # Canonical bytes omit intent when None and include it when set.
        canonical = json.loads(canonical_plan_bytes(plan).decode("utf-8"))
        assert "intent" not in canonical["steps"][0]
        assert canonical["steps"][1]["intent"] == "Observe committed workspace files"
        baseline_step = TaskStepV2(
            id=plan.steps[0].id,
            title=plan.steps[0].title,
            capability=plan.steps[0].capability,
            input_bindings=plan.steps[0].input_bindings,
            output_aliases=plan.steps[0].output_aliases,
            completion_criteria=plan.steps[0].completion_criteria,
        )
        assert canonical_plan_bytes(baseline_step) == canonical_plan_bytes(plan.steps[0])

        # Persist plan and publish result.json + committed observation for produce-a & produce-b.
        save_plan(
            db,
            claim,
            plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=run.id,
                execution=execution,
                task_id=None,
                plan_revision=0,
            ),
        )
        result_bytes = b'{"mean": 35.0, "city": "Alder"}'
        result_sha = hashlib.sha256(result_bytes).hexdigest()
        res_id = uuid.uuid4()
        empty_digest = hashlib.sha256(b"{}").hexdigest()
        op_a = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=run.id,
            principal_id=user.id,
            logical_call_id="d7:call:a",
            capability_id="python_execute",
            capability_version=python_ref.version,
            manifest_digest=python_ref.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            output_artifact_ids=json.dumps([str(res_id)]),
            status="succeeded",
        )
        db.add(op_a)
        db.flush()
        res_row = Artifact(
            id=res_id,
            conversation_id=conversation.id,
            project_id=project.id,
            kind="analysis_output",
            media_type="application/json",
            display_name="result.json",
            size_bytes=len(result_bytes),
            sha256=result_sha,
            relative_storage_key=f"{res_id}/content",
            status="ready",
            source="tool",
            originating_run_id=run.id,
            originating_operation_id=op_a.id,
        )
        db.add(res_row)
        store.publish_file(
            store.stage(
                res_id,
                (result_bytes,),
                ArtifactRef(
                    id=res_id,
                    sha256=result_sha,
                    size_bytes=len(result_bytes),
                    media_type="application/json",
                ),
                project_id=project.id,
                conversation_id=conversation.id,
            ),
            f"{res_id}/content",
        )
        db.add(
            TaskStepAttempt(
                id=uuid.uuid4(),
                task_id=task_id,
                run_id=run.id,
                plan_revision=1,
                step_id="produce-a",
                ordinal=1,
                graph_version=6,
                cycle_id=uuid.uuid4(),
                cycle_ordinal=1,
                operation_id=op_a.id,
                status="succeeded",
            )
        )

        obs_bytes = b'{"path": ".", "entries": [], "truncated": false, "next_cursor": null}'
        obs_sha = hashlib.sha256(obs_bytes).hexdigest()
        op_b = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=run.id,
            principal_id=user.id,
            logical_call_id="d7:call:b",
            capability_id="workspace_list_dir",
            capability_version=ws_ref.version,
            manifest_digest=ws_ref.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="succeeded",
            result_json=obs_bytes.decode("utf-8"),
            result_digest=obs_sha,
        )
        db.add(op_b)
        db.flush()
        db.add(
            TaskStepAttempt(
                id=uuid.uuid4(),
                task_id=task_id,
                run_id=run.id,
                plan_revision=1,
                step_id="produce-b",
                ordinal=1,
                graph_version=6,
                cycle_id=uuid.uuid4(),
                cycle_ordinal=1,
                operation_id=op_b.id,
                status="succeeded",
            )
        )
        db.commit()

        report_a = verify_step_v6(db, claim=claim, task_id=task_id, step_id="produce-a")
        assert report_a.status == "passed"
        assert {o.criterion_id: o.status for o in report_a.outcomes} == {
            "shape-check": "passed",
            "keys-check": "passed",
            "csv-numeric": "passed",
            "image-check": "passed",
            "semantic-contains": "passed",
        }

        report_b = verify_step_v6(db, claim=claim, task_id=task_id, step_id="produce-b")
        assert report_b.status == "needs_input"
        assert {o.criterion_id: o.status for o in report_b.outcomes} == {
            "row-check": "needs_input",
            "date-check": "needs_input",
            "unsupported-semantic": "needs_input",
        }


def test_all_v6_stages_enforce_run_budget_and_post_prompt_context_limits(
    monkeypatch, tmp_path
):
    import inspect
    import pathlib
    import re
    from types import SimpleNamespace

    from langgraph.checkpoint.memory import InMemorySaver

    from src.openship.chat.models import Conversation
    from src.openship.config import Settings
    from src.openship.providers.attempts import DatabaseAttemptRecorder
    from src.openship.providers.contracts import (
        ProviderTurnResult,
        RunLimits,
        ToolCall,
    )
    from src.openship.providers.errors import ProviderError
    from src.openship.providers.registry import load_profiles
    from src.openship.runs.conversation_graph import build_conversation_graph
    from src.openship.runs.models import ProviderAttempt
    from src.openship.runs.nodes.execution import build_nodes as build_execution_nodes
    from src.openship.runs.nodes.interpretation import (
        build_nodes as build_interpretation_nodes,
    )
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.models import SessionStageRecord
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.sessions.stages import StageResult
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        TaskWorkReservation,
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.inference import validate_plan_draft
    from src.openship.runs.tasks.state import save_plan
    from src.openship.runs.tasks.task_context import TaskExecutionContext
    from src.openship.runs.worker import Worker
    from tests.conftest import TestSessionLocal, profile_spec
    from tests.test_v6_native_plan import _lane, _stage_catalog

    stages = ("interpret", "draft_plan", "step_turn", "answer")

    # 1. Every node reaches its model only through SessionRuntime.run_stage.
    root = pathlib.Path(__file__).resolve().parents[1] / "src/openship/runs"
    sources = "".join(
        (root / name).read_text()
        for name in (
            "nodes/interpretation.py",
            "nodes/planning.py",
            "nodes/execution.py",
            "conversation_graph.py",
        )
    )
    for stage in stages:
        assert re.search(rf'run_stage\(\s*"{stage}"', sources)
        assert not re.search(rf"clients\.{stage}\b|\b{stage}_call\(", sources)
        assert not re.search(rf'getattr\([\w.]*clients, "{stage}"', sources)

    goal = "Compute result.json"
    overflow_lane = _lane(
        monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=4
    )
    profile = profile_spec("v6-stage-limits")
    profile["capabilities"]["tool_calls"] = True
    deployment = Settings(
        _env_file=None,
        model_profiles_json=json.dumps([profile]),
        model_default_profile_id="v6-stage-limits",
    )
    tight_context_config = load_profiles(deployment).resolve_task(
        None,
        (),
        task_limits=RunLimits(
            max_attempts=16,
            max_output_tokens=4_000,
            run_timeout_seconds=1_800,
            max_context_bytes=350,
        ),
    )

    class OverflowRecorder:
        def __init__(self):
            self.requests = []
            self.last_attempt_id = None

        def __getattr__(self, stage):
            if stage not in stages:
                raise AttributeError(stage)

            def call(request):
                self.requests.append((stage, request))
                return {"text": "ok"}

            return call

    overflow_clients = OverflowRecorder()
    overflow_runtime = SessionRuntime(
        owner=None,
        claim=overflow_lane["claim"],
        execution=overflow_lane["execution"],
        model_config=tight_context_config,
        session_factory=lambda: TestSessionLocal(),
        clients=overflow_clients,
        run_id=overflow_lane["run_id"],
    )
    overflow_entries = [
        {
            "id": str(uuid.uuid4()),
            "sequence": 0,
            "provenance": {
                "kind": "message",
                "record_id": str(overflow_lane["message_id"]),
                "run_id": str(overflow_lane["run_id"]),
            },
            "message": {"role": "user", "content": goal},
        }
    ]
    overflow_task_id = uuid.uuid5(
        overflow_lane["session_id"], f"task:{overflow_lane['message_id']}"
    )
    overflow_plan = validate_plan_draft(
        {
            "goal": goal,
            "summary": "Run python_execute to write result.json.",
            "constraints": [],
            "steps": [
                {
                    "id": "compute",
                    "title": "Run python_execute",
                    "capability": "python_execute",
                    "input_names": [],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "result-shape",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["mean"],
                            "output_alias": "result.json",
                        }
                    ],
                }
            ],
        },
        task_id=overflow_task_id,
        revision=1,
        execution=overflow_lane["execution"],
        catalog=_stage_catalog(overflow_lane),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            overflow_lane["claim"],
            overflow_plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=overflow_lane["run_id"],
                execution=overflow_lane["execution"],
                task_id=None,
                plan_revision=0,
            ),
        )
        db.commit()

    overflow_interp = build_interpretation_nodes(
        runtime_factory=lambda: overflow_runtime
    )
    overflow_plan_nodes = build_planning_nodes(
        runtime_factory=lambda: overflow_runtime
    )
    overflow_exec = build_execution_nodes(runtime_factory=lambda: overflow_runtime)
    overflow_graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=lambda: overflow_runtime
    )

    # 2. All 4 real nodes pass base history admission and refuse post-prompt
    # context overflow with zero provider calls.
    with pytest.raises(ProviderError) as refused:
        overflow_interp["interpret"]({"entries": overflow_entries})
    assert refused.value.code == "context_limit_exceeded"

    with TestSessionLocal() as db:
        stage_input_row = (
            db.query(SessionStageRecord)
            .filter_by(session_id=overflow_lane["session_id"])
            .one()
        )
        stage_input_ref = stage_input_row.stage_key

    with pytest.raises(ProviderError) as refused:
        overflow_plan_nodes["draft_plan"](
            {
                "entries": overflow_entries,
                "cursor": {"stage_input_ref": stage_input_ref},
            }
        )
    assert refused.value.code == "context_limit_exceeded"

    with pytest.raises(ProviderError) as refused:
        overflow_exec["task_step"](
            {
                "entries": overflow_entries,
                "plan": json.loads(overflow_plan.model_dump_json()),
                "task_cursor": {},
            }
        )
    assert refused.value.code == "context_limit_exceeded"

    with pytest.raises(ProviderError) as refused:
        overflow_graph.nodes["answer"].invoke({"entries": overflow_entries})
    assert refused.value.code == "context_limit_exceeded"
    assert overflow_clients.requests == []

    # 3. Real Worker._v6_runtime_factory + RunBudget across the 4 real nodes:
    #    - clamps max_output_tokens on every stage
    #    - assigns 0-based model_turn_ordinal (0, 1, 2, 3)
    #    - sets logical_call_id == "model:2:call:0" on task_step
    #    - replays task_step identically from SessionStageRecord
    #    - keeps step_turn's ProviderAttempt succeeded after answer runs
    #    - refuses when RunBudget is exhausted and leaves no open interval/reservation
    #    - refuses invalid answer basis BEFORE committing SessionStageRecord
    from src.openship.capabilities.contracts import LoopLimits
    from src.openship.providers import runner

    live_lane = _lane(
        monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=4
    )
    live_execution = live_lane["execution"].model_copy(
        update={
            "loop_limits": LoopLimits(
                max_tool_calls=8,
                max_model_turns=4,
                max_generation_attempts=4,
                max_output_tokens_per_request=4_000,
                max_total_output_tokens=16_000,
            )
        }
    )
    with TestSessionLocal() as db:
        row = db.get(Run, live_lane["run_id"])
        row.execution_configuration = live_execution.model_dump_json()
        db.commit()
    model_config = load_profiles(deployment).resolve_task(
        None,
        (),
        task_limits=RunLimits(
            max_attempts=16,
            max_output_tokens=2_000,
            run_timeout_seconds=1_800,
            max_context_bytes=64_000,
        ),
    )
    cap = min(
        model_config.limits.max_output_tokens,
        live_execution.episode_limits.max_output_tokens,
        live_execution.loop_limits.max_output_tokens_per_request,
    )
    scripted = iter(
        (
            ProviderTurnResult(
                text=json.dumps(
                    {
                        "assessment": {
                            "classification": "task",
                            "explanation": "reasoning: multi-step — run python",
                            "evidence_refs": [],
                            "missing_information": [],
                            "failure": "none",
                        }
                    }
                ),
                tool_calls=(),
                selected_profile_id="v6-stage-limits",
                finish_reason="stop",
            ),
            ProviderTurnResult(
                text=json.dumps(
                    {
                        "plan": {
                            "goal": goal,
                            "summary": "Run python_execute to write result.json.",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Execute python", "phase": "act", "status": "active"}
                            ],
                            "steps": [
                                {
                                    "id": "compute",
                                    "title": "Run python_execute",
                                    "milestone_id": "m1",
                                    "capability": "python_execute",
                                    "input_names": [],
                                    "output_aliases": ["result.json"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "result-shape",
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
                tool_calls=(),
                selected_profile_id="v6-stage-limits",
                finish_reason="stop",
            ),
            ProviderTurnResult(
                text="",
                tool_calls=(
                    ToolCall(
                        provider_call_id="call_step_0",
                        name="python_execute",
                        arguments={"code": "print('ok')"},
                    ),
                ),
                selected_profile_id="v6-stage-limits",
                finish_reason="tool_calls",
            ),
            ProviderTurnResult(
                text="",
                tool_calls=(),
                selected_profile_id="v6-stage-limits",
                finish_reason="stop",
            ),
        )
    )
    calls = []

    async def spy(req, config, control, recorder, *, budget, model_turn_ordinal, **_):
        assert budget is not None
        assert req.max_output_tokens == cap
        reservation = budget.reserve_generation(
            config.primary,
            reason="initial",
            model_turn_ordinal=model_turn_ordinal,
            requested_output_tokens=req.max_output_tokens,
            reserved_tokens=None,
            reserved_cost=None,
        )
        calls.append(model_turn_ordinal)
        recorder.finish(reservation.attempt_id, "succeeded")
        recorder.last_attempt_id = reservation.attempt_id
        return next(scripted)

    monkeypatch.setattr(runner, "run_model_turn", spy)
    worker = Worker.__new__(Worker)
    worker.Session = TestSessionLocal
    worker._tool_context = lambda *a, **k: None
    with TestSessionLocal() as db:
        run_row = db.get(Run, live_lane["run_id"])
        conversation = db.get(Conversation, live_lane["conversation_id"])
        db.expunge_all()
    live_recorder = DatabaseAttemptRecorder(
        TestSessionLocal,
        live_lane["run_id"],
        live_lane["claim"].fence,
        commit_each=True,
    )
    factory = worker._v6_runtime_factory(
        claim=live_lane["claim"],
        run=run_row,
        conversation=conversation,
        execution=live_execution,
        model_config=model_config,
        deadline=10**12,
        supervision=SimpleNamespace(stop=lambda: False),
        recorder=live_recorder,
    )
    entries = [
        {
            "id": str(uuid.uuid4()),
            "sequence": 0,
            "provenance": {
                "kind": "message",
                "record_id": str(live_lane["message_id"]),
                "run_id": str(live_lane["run_id"]),
            },
            "message": {"role": "user", "content": goal},
        }
    ]
    interp_nodes = build_interpretation_nodes(runtime_factory=factory)
    plan_nodes = build_planning_nodes(runtime_factory=factory)
    exec_nodes = build_execution_nodes(runtime_factory=factory)
    conv_graph = build_conversation_graph(InMemorySaver(), runtime_factory=factory)

    interp_out = interp_nodes["interpret"]({"entries": entries})
    assert interp_out["cursor"]["stage"] == "task"

    draft_out = plan_nodes["draft_plan"](
        {"entries": entries, "cursor": interp_out["cursor"]}
    )
    assert draft_out["cursor"]["stage"] == "publish_plan"
    pub_out = plan_nodes["publish_plan"](
        {"plan": draft_out["plan"], "task_id": draft_out["task_id"]}
    )
    assert pub_out["cursor"]["stage"] == "task_step"

    step_state = {
        "entries": entries,
        "plan": pub_out["plan"],
        "task_cursor": pub_out["task_cursor"],
    }
    step_out = exec_nodes["task_step"](step_state)
    assert step_out["cursor"]["stage"] == "dispatch"
    assert step_out["task_cursor"]["logical_call_id"] == "model:2:call:0"

    # Replaying task_step on the same plan revision reconstructs the exact
    # payload from SessionStageRecord without calling the provider again.
    step_replay = exec_nodes["task_step"](step_state)
    assert step_replay["task_cursor"]["logical_call_id"] == "model:2:call:0"
    assert step_replay["task_cursor"]["arguments_json"] == step_out["task_cursor"]["arguments_json"]
    assert calls == [0, 1, 2]

    # Invalid answer basis raises ProviderError BEFORE committing SessionStageRecord,
    # AND step_turn's ProviderAttempt stays outcome="succeeded" after answer runs
    # mark_uncommitted_generation_dispositions.
    with TestSessionLocal() as db:
        stage_count_before_answer = (
            db.query(SessionStageRecord)
            .filter_by(session_id=live_lane["session_id"])
            .count()
        )
    with pytest.raises(ProviderError) as invalid_answer:
        conv_graph.nodes["answer"].invoke({"entries": entries})
    assert invalid_answer.value.code == "invalid_response"
    with TestSessionLocal() as db:
        stage_rows = (
            db.query(SessionStageRecord)
            .filter_by(session_id=live_lane["session_id"])
            .all()
        )
        # Only answer's stage-input receipt was committed, never an invalid answer result.
        assert len(stage_rows) == stage_count_before_answer + 1
        step_attempt = (
            db.query(ProviderAttempt)
            .filter_by(run_id=live_lane["run_id"], model_turn_ordinal=2)
            .one()
        )
        assert step_attempt.outcome == "succeeded"
        assert step_attempt.error_code is None
        assert any(
            StageResult.model_validate_json(row.result_reference).references.get("attempt_id")
            == str(step_attempt.id)
            for row in stage_rows
        )

    # Exhausted RunBudget (4th turn already used model_turn_ordinal 3) refuses
    # task_step pre-provider and cleans up active_started_at and TaskWorkReservation.
    step_two_plan = validate_plan_draft(
        {
            "goal": goal,
            "summary": "Revision 2 keeps compute and adds recompute.",
            "constraints": [],
            "steps": [
                {
                    "id": "compute",
                    "title": "Run python_execute",
                    "capability": "python_execute",
                    "input_names": [],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "result-shape",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["mean"],
                            "output_alias": "result.json",
                        }
                    ],
                },
                {
                    "id": "recompute",
                    "title": "Run python_execute again",
                    "capability": "python_execute",
                    "input_names": [],
                    "output_aliases": ["result2.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "result2-shape",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["mean"],
                            "output_alias": "result2.json",
                        }
                    ],
                },
            ],
        },
        task_id=uuid.UUID(draft_out["task_id"]),
        revision=2,
        execution=live_execution,
        catalog=_stage_catalog(live_lane),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            live_lane["claim"],
            step_two_plan,
            expected_revision=1,
            context=TaskExecutionContext.from_admitted(
                run_id=live_lane["run_id"],
                execution=live_execution,
                task_id=uuid.UUID(draft_out["task_id"]),
                plan_revision=1,
            ),
        )
        db.commit()
    with TestSessionLocal() as db:
        reserved_before_exhaustion = json.loads(
            db.get(TaskAllowanceRecord, uuid.UUID(draft_out["task_id"])).reserved_json
        )
    with pytest.raises(ProviderError) as exhausted:
        exec_nodes["task_step"](
            {
                "entries": entries,
                "plan": json.loads(step_two_plan.model_dump_json()),
                "task_cursor": {"verified": ["compute"]},
            }
        )
    assert exhausted.value.code == "budget_exceeded"
    with TestSessionLocal() as db:
        allowance = db.get(TaskAllowanceRecord, uuid.UUID(draft_out["task_id"]))
        open_reservations = (
            db.query(TaskWorkReservation)
            .filter_by(task_id=uuid.UUID(draft_out["task_id"]), run_id=live_lane["run_id"])
            .all()
        )
        assert allowance is not None and allowance.active_started_at is None
        assert json.loads(allowance.consumed_json).get("steps", 0) == 0
        assert json.loads(allowance.reserved_json) == reserved_before_exhaustion
        assert {row.reservation_key for row in open_reservations} == {
            dispatch_reservation_key("compute", 1, "model_turn")
        }
    assert calls == [0, 1, 2, 3]
    assert inspect.getsource(Worker._v6_runtime_factory).count("budget=budget") == 1

    # 4. Advancing run.fence (lease loss / cancel) during step_turn must NOT
    # let cleanup's HTTPException(409) mask the original ProviderError("cancelled").
    cancel_lane = _lane(
        monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=4
    )
    cancel_task_id = uuid.uuid5(
        cancel_lane["session_id"], f"task:{cancel_lane['message_id']}"
    )
    cancel_plan = validate_plan_draft(
        {
            "goal": goal,
            "summary": "Run python_execute to write result.json.",
            "constraints": [],
            "steps": [
                {
                    "id": "compute",
                    "title": "Run python_execute",
                    "capability": "python_execute",
                    "input_names": [],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "result-shape",
                            "kind": "json_shape",
                            "required": True,
                            "required_keys": ["mean"],
                            "output_alias": "result.json",
                        }
                    ],
                }
            ],
        },
        task_id=cancel_task_id,
        revision=1,
        execution=cancel_lane["execution"],
        catalog=_stage_catalog(cancel_lane),
    )
    with TestSessionLocal() as db:
        save_plan(
            db,
            cancel_lane["claim"],
            cancel_plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=cancel_lane["run_id"],
                execution=cancel_lane["execution"],
                task_id=None,
                plan_revision=0,
            ),
        )
        db.commit()

    class _CancelClients:
        last_attempt_id = None

        def step_turn(self, _request):
            with TestSessionLocal() as db:
                row = db.get(Run, cancel_lane["run_id"])
                row.fence += 1
                db.commit()
            raise ProviderError("cancelled")

    cancel_runtime = SessionRuntime(
        owner=None,
        claim=cancel_lane["claim"],
        execution=cancel_lane["execution"],
        model_config=model_config,
        session_factory=lambda: TestSessionLocal(),
        clients=_CancelClients(),
        run_id=cancel_lane["run_id"],
    )
    cancel_nodes = build_execution_nodes(runtime_factory=lambda: cancel_runtime)
    with pytest.raises(ProviderError) as cancelled:
        cancel_nodes["task_step"](
            {
                "entries": [
                    {
                        "id": str(uuid.uuid4()),
                        "sequence": 0,
                        "provenance": {
                            "kind": "message",
                            "record_id": str(cancel_lane["message_id"]),
                            "run_id": str(cancel_lane["run_id"]),
                        },
                        "message": {"role": "user", "content": goal},
                    }
                ],
                "plan": json.loads(cancel_plan.model_dump_json()),
                "task_cursor": {},
            }
        )
    assert cancelled.value.code == "cancelled"


def test_evidence_catalog_retains_prior_ops_reports_and_missing_without_16_cap(
    monkeypatch, tmp_path
):
    """D8: EvidenceCatalog removes the 16-artifact cap, surfaces prior ops/reports, projects observation ops, and renders [missing]."""
    from src.openship.artifacts.contracts import ArtifactRef
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.auth.models import User
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.messaging.models import MessageTransportState
    from src.openship.runs.inbox.admission import submit_message
    from src.openship.runs.inbox.contracts import MessageAdmissionRequest
    from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
    from src.openship.runs.sessions.evidence import (
        EvidenceReferenceError,
        build_stage_catalog,
        read_projected_bytes,
        render_stage_prompt,
        resolve_inspected_projection,
    )
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from src.openship.workspace.models import Project

    root = tmp_path / "artifact-volume"
    storage_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    from tests.conftest import configure_profiles, profile_spec

    spec = profile_spec("primary-fixture")
    spec["capabilities"].update({"tool_calls": True, "parallel_tool_calls": False})
    configure_profiles(monkeypatch, [spec], "primary-fixture")
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute,workspace_list_dir")
    store = LocalArtifactStore(root, storage_id)
    store.initialize()

    ws_manifest = next(
        item for item in list_capability_manifests() if item.id == "workspace_list_dir"
    )
    py_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    empty_digest = hashlib.sha256(b"{}").hexdigest()

    with TestSessionLocal() as db:
        transport = db.get(MessageTransportState, 1)
        if transport is not None:
            transport.active = True
            transport.execution_open = True
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"d8_{suffix}", email=f"d8_{suffix}@test", password_hash="x"
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id,
            project_id=project.id,
            title="d8-catalog",
            agent_runtime=RUNTIME_GENERATION,
        )
        db.add(conversation)
        db.flush()
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=2,
            status="idle",
            input_frontier=0,
        )
        db.add(session)
        db.flush()

        # 18 ready immutable artifacts (>16 cap)
        created_artifact_ids = []
        for idx in range(18):
            aid = uuid.uuid4()
            body = f"artifact-{idx}".encode()
            sha = hashlib.sha256(body).hexdigest()
            db.add(
                Artifact(
                    id=aid,
                    conversation_id=conversation.id,
                    project_id=project.id,
                    kind="upload",
                    media_type="text/plain",
                    display_name=f"file-{idx:02d}.txt",
                    size_bytes=len(body),
                    sha256=sha,
                    relative_storage_key=f"{aid}/content",
                    status="ready",
                    source="upload",
                )
            )
            store.publish_file(
                store.stage(
                    aid,
                    (body,),
                    ArtifactRef(
                        id=aid,
                        sha256=sha,
                        size_bytes=len(body),
                        media_type="text/plain",
                    ),
                    project_id=project.id,
                    conversation_id=conversation.id,
                ),
                f"{aid}/content",
            )
            created_artifact_ids.append(aid)

        # Prior completed run with:
        # - succeeded observation-only ToolOperation (no output artifacts)
        # - failed ToolOperation + diagnostic report artifact
        # - succeeded ToolOperation whose output artifact is missing/unavailable
        prior_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="completed",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add(prior_run)
        db.flush()

        obs_bytes = b'{"path":".","entries":[{"path":"file-00.txt","name":"file-00.txt","type":"file","size":7}],"truncated":false,"next_cursor":null}'
        obs_sha = hashlib.sha256(obs_bytes).hexdigest()
        obs_op = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=prior_run.id,
            principal_id=user.id,
            logical_call_id="model:2:call:0",
            capability_id="workspace_list_dir",
            capability_version=ws_manifest.version,
            manifest_digest=ws_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="succeeded",
            result_json=obs_bytes.decode("utf-8"),
            result_digest=obs_sha,
            output_artifact_ids="[]",
        )
        db.add(obs_op)

        diag_bytes = b'{"error":"ZeroDivisionError"}'
        diag_sha = hashlib.sha256(diag_bytes).hexdigest()
        diag_id = uuid.uuid4()
        fail_payload = json.dumps({"error_code": "python_exception", "diagnostic_artifact_id": str(diag_id)})
        fail_sha = hashlib.sha256(fail_payload.encode("utf-8")).hexdigest()
        fail_op = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=prior_run.id,
            principal_id=user.id,
            logical_call_id="model:3:call:0",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="failed",
            error_code="python_exception",
            result_json=fail_payload,
            result_digest=fail_sha,
            output_artifact_ids="[]",
        )
        db.add(fail_op)
        db.flush()
        diag_row = Artifact(
            id=diag_id,
            conversation_id=conversation.id,
            project_id=project.id,
            kind="cloud_observation",
            media_type="application/json",
            display_name=f"python-report-{fail_op.id}.json",
            size_bytes=len(diag_bytes),
            sha256=diag_sha,
            relative_storage_key=f"{diag_id}/content",
            status="ready",
            source="tool",
            request_key=str(uuid.uuid5(uuid.NAMESPACE_URL, f"python-report:{fail_op.id}")),
            originating_run_id=prior_run.id,
            originating_operation_id=fail_op.id,
        )
        db.add(diag_row)
        store.publish_file(
            store.stage(
                diag_id,
                (diag_bytes,),
                ArtifactRef(
                    id=diag_id,
                    sha256=diag_sha,
                    size_bytes=len(diag_bytes),
                    media_type="application/json",
                ),
                project_id=project.id,
                conversation_id=conversation.id,
            ),
            f"{diag_id}/content",
        )

        # Uncommitted staging diagnostic reservation with _ZERO_SHA256 must never
        # leak into EvidenceCatalog.
        staging_fail_op = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=prior_run.id,
            principal_id=user.id,
            logical_call_id="model:3b:call:0",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="failed",
            error_code="python_exception",
            result_json=None,
            result_digest=None,
            output_artifact_ids="[]",
        )
        db.add(staging_fail_op)
        db.flush()
        staging_diag_id = uuid.uuid4()
        db.add(
            Artifact(
                id=staging_diag_id,
                conversation_id=conversation.id,
                project_id=project.id,
                kind="cloud_observation",
                media_type="application/json",
                display_name=f"python-report-{staging_fail_op.id}.json",
                size_bytes=0,
                sha256="0" * 64,
                relative_storage_key=f"{staging_diag_id}/content",
                status="staging",
                source="tool",
                request_key=str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"python-report:{staging_fail_op.id}")
                ),
                originating_run_id=prior_run.id,
                originating_operation_id=staging_fail_op.id,
            )
        )
        released_diag_id = uuid.uuid4()
        db.add(
            Artifact(
                id=released_diag_id,
                conversation_id=conversation.id,
                project_id=project.id,
                kind="cloud_observation",
                media_type="application/json",
                display_name=f"python-report-{staging_fail_op.id}-released.json",
                size_bytes=0,
                sha256="0" * 64,
                relative_storage_key=f"{released_diag_id}/content",
                status="deleted",
                source="tool",
                request_key=str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, f"python-report:{staging_fail_op.id}:released"
                    )
                ),
                originating_run_id=prior_run.id,
                originating_operation_id=staging_fail_op.id,
            )
        )

        missing_output_id = uuid.uuid4()
        missing_op_payload = b'{"output_files":["gone.json"]}'
        missing_op_sha = hashlib.sha256(missing_op_payload).hexdigest()
        missing_op = ToolOperation(
            id=uuid.uuid4(),
            project_id=project.id,
            conversation_id=conversation.id,
            run_id=prior_run.id,
            principal_id=user.id,
            logical_call_id="model:4:call:0",
            capability_id="python_execute",
            capability_version=py_manifest.version,
            manifest_digest=py_manifest.manifest_digest,
            arguments_json="{}",
            arguments_digest=empty_digest,
            request_digest=empty_digest,
            configuration_revision="1",
            execution_bundle_digest=empty_digest,
            status="succeeded",
            result_json=missing_op_payload.decode("utf-8"),
            result_digest=missing_op_sha,
            output_artifact_ids=json.dumps([str(missing_output_id)]),
        )
        db.add(missing_op)
        db.commit()

        # Admit a follow-up turn through real inbox admission (exercises no-16-cap)
        res = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="Check all evidence",
                client_request_id=str(uuid.uuid4()),
                enable_tools=True,
            ),
        )
        db.commit()
        follow_run = db.get(Run, res.run_id)
        execution = ExecutionConfigV6.model_validate_json(follow_run.execution_configuration)
        assert len(execution.conversation_artifacts) >= 18

        catalog = build_stage_catalog(
            db, session_id=session.id, run_id=follow_run.id, execution=execution
        )
        assert len(catalog.artifact_refs) == 18
        assert {ref.id for ref in catalog.artifact_refs} == set(created_artifact_ids)

        result_by_id = {(ref.kind, ref.id): ref for ref in catalog.result_refs}
        assert ("operation", obs_op.id) in result_by_id
        assert result_by_id[("operation", obs_op.id)].sha256 == obs_sha
        assert ("operation", fail_op.id) in result_by_id
        assert ("report", diag_id) in result_by_id
        assert ("report", staging_diag_id) not in result_by_id
        assert ("report", released_diag_id) not in result_by_id
        assert ("operation", missing_op.id) in result_by_id
        assert result_by_id[("operation", missing_op.id)].availability == "missing"

        # Default max_refs=8 prioritizes recent results/reports over >=8 historical uploads.
        projection = resolve_inspected_projection(db, catalog)

    excerpts = read_projected_bytes(projection, max_bytes_per_ref=512)
    stamped = catalog.stamp_inspection(frozenset(excerpts))
    obs_token = f"operation:{obs_op.id}:{obs_sha}"
    missing_token = f"operation:{missing_op.id}:{missing_op_sha}"
    report_token = f"report:{diag_id}:{diag_sha}"
    assert obs_token in excerpts
    assert stamped.require(obs_token, inspected=True).availability == "inspected"
    assert stamped.require(report_token, inspected=True).availability == "inspected"
    with pytest.raises(EvidenceReferenceError):
        stamped.require(missing_token, inspected=True)

    rendered = render_stage_prompt(stamped, purpose="summarize", excerpts=excerpts)
    assert f"{obs_token} [inspected] bytes read:" in rendered.prompt
    assert f"{report_token} [inspected] bytes read:" in rendered.prompt
    assert f"{missing_token} [missing]" in rendered.prompt
    assert f"message:{stamped.message_refs[0].id} [inspected]" in rendered.prompt


def test_task_step_wrong_tool_refuses_before_committing_stage_record(
    monkeypatch, tmp_path
):
    """Mismatched or multiple tool calls refuse inside parse before SessionStageRecord commits."""

    from types import SimpleNamespace

    from src.openship.providers.contracts import (
        AdapterOptions,
        PinnedProviderConfig,
        ProviderCapabilities,
        ProviderTurnResult,
        RunLimits,
        RunModelConfig,
        ToolCall,
    )
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.nodes.execution import build_nodes as build_execution_nodes
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.evidence import build_stage_catalog
    from src.openship.runs.sessions.models import SessionStageRecord
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.inference import validate_plan_draft
    from tests.conftest import TestSessionLocal
    from tests.test_v6_native_plan import _lane

    goal = "Run python step"
    lane = _lane(monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=4)
    task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")
    entries = [
        {
            "id": str(uuid.uuid4()),
            "sequence": 0,
            "provenance": {
                "kind": "message",
                "record_id": str(lane["message_id"]),
                "run_id": str(lane["run_id"]),
            },
            "message": {"role": "user", "content": goal},
        }
    ]
    with TestSessionLocal() as db:
        catalog = build_stage_catalog(
            db,
            session_id=lane["session_id"],
            run_id=lane["run_id"],
            execution=lane["execution"],
        )
        plan = validate_plan_draft(
            {
                "goal": goal,
                "summary": "Run python_execute.",
                "constraints": [],
                "steps": [
                    {
                        "id": "compute",
                        "title": "Run python_execute",
                        "capability": "python_execute",
                        "input_names": [],
                        "output_aliases": ["result.json"],
                        "reviewed_checks": [
                            {
                                "criterion_id": "result-shape",
                                "kind": "json_shape",
                                "required": True,
                                "required_keys": ["mean"],
                                "output_alias": "result.json",
                            }
                        ],
                    }
                ],
            },
            task_id=task_id,
            revision=1,
            execution=lane["execution"],
            catalog=catalog,
        )

    wrong_turn = ProviderTurnResult(
        text="",
        tool_calls=(
            ToolCall(
                provider_call_id="call_wrong",
                name="workspace_list_dir",
                arguments={"path": "."},
            ),
        ),
        selected_profile_id="primary-fixture",
        finish_reason="tool_calls",
    )
    model_config = RunModelConfig(
        schema_version=1,
        primary=PinnedProviderConfig(
            id="primary-fixture",
            label="Primary",
            adapter="openai",
            model="gpt-5-mini",
            endpoint="https://example.invalid/v1",
            api_version="chat-completions",
            credential_ref="TEST",
            capabilities=ProviderCapabilities(
                streaming=True,
                usage_reporting=True,
                context_tokens=32_768,
                max_output_tokens=4_096,
                tool_calls=True,
            ),
            adapter_options=AdapterOptions(
                adapter="openai", output_limit_parameter="max_tokens"
            ),
            profile_revision="r" * 64,
        ),
        fallbacks=(),
        limits=RunLimits(),
    )
    clients = SimpleNamespace(step_turn=lambda _req: wrong_turn)

    def runtime_factory():
        return SessionRuntime(
            owner=SimpleNamespace(stop=lambda: False),
            claim=lane["claim"],
            execution=lane["execution"],
            model_config=model_config,
            session_factory=TestSessionLocal,
            clients=clients,
            run_id=lane["run_id"],
        )
    plan_nodes = build_planning_nodes(runtime_factory=runtime_factory)
    pub_out = plan_nodes["publish_plan"](
        {"plan": json.loads(plan.model_dump_json()), "task_id": str(task_id)}
    )
    exec_nodes = build_execution_nodes(runtime_factory=runtime_factory)
    with pytest.raises(ProviderError) as refused:
        exec_nodes["task_step"](
            {
                "entries": entries,
                "plan": pub_out["plan"],
                "task_cursor": pub_out["task_cursor"],
            }
        )
    assert refused.value.code == "unsupported_capability"
    with TestSessionLocal() as db:
        assert (
            db.query(SessionStageRecord)
            .filter_by(session_id=lane["session_id"])
            .count()
            == 0
        )

# --- slice 4C: v6 profile selection, multi-step binding, owner release ---


def test_python_execute_selects_admitted_v6_sandbox_profile(
    client, authorized_client, monkeypatch, tmp_path
):
    """The plan's sandbox profile reaches the v6 python tool through the doors.

    A v6 plan step names ``standard``: the step instruction carries that
    profile to the model, the admitted call echoes it, and the operation
    settles with the profile the run was actually given - the v6 boundary
    neither rejects a planned profile nor silently drops one.
    """
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-python-profile",
    )
    conversation_id = journey.create_conversation(title="Python profile")
    journey.enable_sandbox()
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit(_REQUEST["python_execute"])["status_code"] == 202
    assert journey.drain() == [True]

    task, operations, attempts = _conversation_rows(conversation_id)
    assert task is not None, "the planner never landed the profiled task"
    assert len(operations) == 1, "the profiled step dispatched one operation"
    operation = operations[0]
    assert operation.capability_id == "python_execute"
    assert operation.status == "succeeded", (
        f"the profiled step settled as {operation.status} code={operation.error_code}"
    )
    with TestSessionLocal() as db:
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
    plan = read_canonical_plan(plan_row)
    assert len(plan.steps) == 1
    assert plan.steps[0].profile_id == "standard", (
        "the plan step lost the profile the model selected"
    )
    assert json.loads(operation.arguments_json)["profile_id"] == "standard", (
        "the admitted call did not carry the plan's profile to the tool"
    )
    assert len(attempts) == 1
    assert journey.live_factory_calls == []


def test_python_execute_refuses_unplanned_v6_profile_override(
    client, authorized_client, monkeypatch, tmp_path
):
    """A model overriding the plan step's profile (or inventing one) is refused at admission."""
    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-python-unadmitted",
    )
    conversation_id = journey.create_conversation(title="Python unadmitted profile")
    journey.enable_sandbox()
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    submitted = journey.submit(_REQUEST["python_execute"])
    assert submitted["status_code"] == 202
    assert journey.drain() == [True]

    run_id = uuid.UUID(submitted["body"]["run_id"])
    with TestSessionLocal() as db:
        run = db.get(Run, run_id)
    assert run is not None and run.status == "failed"
    assert run.error_code == "execution_interrupted"
    task, operations, _ = _conversation_rows(conversation_id)
    assert task is not None
    assert operations == [], "unadmitted profile override must never admit a ToolOperation"
    assert journey.live_factory_calls == []


def test_multistep_workspace_read_binds_and_feeds_python_step_with_tool_pairs(
    client, authorized_client, monkeypatch, tmp_path
):
    """A prior step's published artifact feeds the next step, pairs intact.

    The plan reads the saved wages.csv and then computes over it without static
    ``input_names`` on the compute step: ``_bind_workspace_inputs_for_step``
    binds the read step's committed artifact into the python step's admitted
    inputs, and the ``compute`` step's captured model request carries the
    paired assistant tool-call and tool-result messages from step 1 (``read``).
    """
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry
    from src.openship.runs.tasks.models import TaskInputBinding

    journey = _lane(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ability-read-then-python",
    )
    conversation_id = journey.create_conversation(title="Read then python")
    journey.enable_workspace()
    journey.enable_sandbox()
    journey.seed_workspace_file("wages.csv", WAGES_CSV)
    wages_id = journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit(
        "Read the saved wages file then compute the mean wage into result.json under key mean"
    )["status_code"] == 202
    assert journey.drain() == [True]

    task, operations, attempts = _conversation_rows(conversation_id)
    assert task is not None, "the multi-step plan never landed a task"
    assert len(operations) == 2, "the two-step plan dispatched two operations"
    read_op, python_op = sorted(operations, key=lambda row: row.created_at)
    assert read_op.capability_id == "workspace_read_file"
    assert python_op.capability_id == "python_execute"
    assert read_op.status == "succeeded", f"the read step settled as {read_op.status}"
    assert python_op.status == "succeeded", (
        f"the python step settled as {python_op.status} code={python_op.error_code}"
    )
    read_payload = json.loads(read_op.result_json)
    assert read_payload["path"] == "wages.csv"
    assert read_payload["sha256"] == hashlib.sha256(WAGES_CSV.encode("utf-8")).hexdigest()
    assert wages_id in python_op.input_artifact_refs, (
        "the python step ran without the wages.csv artifact bound in"
    )
    assert any(
        item.get("pin", {}).get("step_id") == "compute"
        for item in json.loads(python_op.input_artifact_refs)
    ), "the gateway bound no verified step input into the python step"
    assert len(attempts) == 2, "each step charged its own attempt"

    with TestSessionLocal() as db:
        plan_row = (
            db.query(TaskPlanRecord)
            .filter_by(task_id=task.id, revision=task.current_revision)
            .one()
        )
        compute_bindings = (
            db.query(TaskInputBinding)
            .filter_by(task_id=task.id, step_id="compute")
            .all()
        )
        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        entries = (
            db.query(SessionEntry)
            .filter_by(session_id=session.id)
            .order_by(SessionEntry.sequence)
            .all()
        )
    plan = read_canonical_plan(plan_row)
    compute_step = next(step for step in plan.steps if step.id == "compute")
    assert not any(b.kind == "artifact" for b in compute_step.input_bindings), (
        "compute step must not statically bind wages.csv"
    )
    assert any(str(b.artifact_id) == wages_id for b in compute_bindings), (
        "wages.csv was not bound via bind_task_inputs_for_step"
    )

    calls = [row for row in entries if row.stable_id.startswith("tool-call:")]
    results = [row for row in entries if row.stable_id.startswith("tool-result:")]
    assert len(calls) == len(results) == 2, (
        "the two steps lost their paired exchange entries"
    )
    assert {row.stable_id.rsplit(":", 1)[-1] for row in calls} == {
        row.stable_id.rsplit(":", 1)[-1] for row in results
    }, "a tool call lost its result partner"

    compute_requests = [
        msgs
        for msgs, tools in zip(
            journey.transport.observed_messages,
            journey.transport.observed_tools,
            strict=True,
        )
        if "python_execute" in tools
    ]
    assert compute_requests, "no captured model request found for compute step"
    compute_msgs = compute_requests[-1]
    paired_call_ids = [
        (idx, msg["tool_calls"][0]["id"])
        for idx, msg in enumerate(compute_msgs)
        if msg["role"] == "assistant"
        and msg["tool_calls"]
        and msg["tool_calls"][0]["name"] == "workspace_read_file"
    ]
    assert len(paired_call_ids) == 1, "compute request lacked step 1 assistant tool_call"
    call_idx, call_id = paired_call_ids[0]
    tool_msg = compute_msgs[call_idx + 1]
    assert tool_msg["role"] == "tool"
    assert tool_msg["name"] == "workspace_read_file"
    assert tool_msg["tool_call_id"] == call_id
    assert str(read_op.id) in tool_msg["content"]
    assert journey.live_factory_calls == []


def test_session_owner_releases_to_idle_after_end_and_failure(
    client, authorized_client, monkeypatch, tmp_path
):
    """Every terminal path hands the session back: end, cancel, lease expiry.

    A completed episode, a cancelled run and a reconciled expired lease - in
    BOTH its branches, the terminal failure and the non-terminal re-queue -
    all end with NO owner token, so a successor claim re-acquires instead of
    deferring on a stale writer. The Copilot end leg now parks a durable
    approval wait, so its session says "waiting" instead of "idle".
    """
    from datetime import UTC, datetime

    from src.openship.chat.models import Conversation
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.queue import mark_provider_started, reconcile_expired
    from src.openship.runs.service import request_cancel
    from src.openship.runs.sessions.admission import acquire_session_owner
    from src.openship.runs.sessions.models import ConversationSession

    _LEASE_PAST = datetime(2000, 1, 1, tzinfo=UTC)

    def _session(conversation_id):
        with TestSessionLocal() as db:
            return (
                db.query(ConversationSession)
                .filter_by(conversation_id=uuid.UUID(conversation_id))
                .one()
            )

    def _released(conversation_id, label, status="idle"):
        session = _session(conversation_id)
        assert (session.status, session.owner_run_id, session.owner_fence) == (
            status,
            None,
            None,
        ), f"{label} left a writer owning the session"

    def _journey(label):
        # One lane per terminal path: each journey owns its own artifact root,
        # so its storage identity marker never meets a sibling's.
        root = tmp_path / label
        root.mkdir()
        return _lane(
            monkeypatch, client, authorized_client, root, scenario="native-wages", tools=True
        )

    # 1. terminal END: the Copilot plan parks its approval wait and releases
    #    its own writer (no owner token stays, the session says "waiting").
    end_journey = _journey("end")
    end_conversation = end_journey.create_conversation(title="Release at end")
    end_journey.enable_sandbox()
    end_journey.upload_csv("wages.csv", WAGES_CSV)
    end_journey.set_agent_mode("copilot")
    assert end_journey.submit("Compute the mean wage and write result.json under key mean")[
        "status_code"
    ] == 202
    assert end_journey.drain() == [True]
    _released(end_conversation, "the parked Copilot plan", "waiting")

    # 2. cancellation while the writer still owns the session.
    cancel_journey = _journey("cancel")
    cancel_conversation = cancel_journey.create_conversation(title="Cancel release")
    assert cancel_journey.submit("Compute the mean wage and write result.json under key mean")[
        "status_code"
    ] == 202
    writer = cancel_journey.claim_live_writer()
    assert writer is not None, "the queued turn leaves a live writer to own"
    with TestSessionLocal() as db:
        acquire_session_owner(db, claim=writer)
        db.commit()
    with TestSessionLocal() as db:
        principal = db.get(Conversation, uuid.UUID(cancel_conversation)).user_id
        cancelled = request_cancel(db, user_id=principal, run_id=str(writer.run_id))
        db.commit()
        cancelled_status = cancelled.status
    assert cancelled_status == "cancelled", "the cancel door did not settle the run"
    _released(cancel_conversation, "the cancelled run")

    # 3. an expired lease whose command never dispatched: re-queue branch.
    requeue_journey = _journey("requeue")
    requeue_conversation = requeue_journey.create_conversation(title="Requeue release")
    assert requeue_journey.submit("Compute the mean wage and write result.json under key mean")[
        "status_code"
    ] == 202
    holder = requeue_journey.claim_live_writer()
    assert holder is not None, "the queued turn leaves a live writer to own"
    with TestSessionLocal() as db:
        acquire_session_owner(db, claim=holder)
        db.commit()
    with TestSessionLocal() as db:
        db.query(RunJob).filter(RunJob.run_id == holder.run_id).one().lease_until = _LEASE_PAST
        db.commit()
        reclaimed = reconcile_expired(db)
        # Reconciliation is installation-wide: other expired leases in the
        # shared test database may be reclaimed in the same pass.
        assert reclaimed >= 1, "an expired lease is reconciled"
        own_job = db.query(RunJob).filter_by(run_id=holder.run_id).one()
        db.refresh(own_job)
        assert (own_job.owner_id, own_job.lease_until) == (None, None), (
            "this node's expired lease was not cleared"
        )
        assert own_job.fence == db.get(Run, holder.run_id).fence, (
            "the re-queue kept the lease's fence"
        )
        db.commit()
    with TestSessionLocal() as db:
        requeued = db.get(Run, holder.run_id).status
    assert requeued == "queued", (
        f"the undispatched lease was not re-queued: {requeued}"
    )
    _released(requeue_conversation, "the re-queued lease")

    # A re-queued run on an idle session can be re-claimed and transitions back to active.
    reclaimed = requeue_journey.claim_live_writer()
    assert reclaimed is not None and reclaimed.run_id == holder.run_id
    reclaimed_session = _session(requeue_conversation)
    assert reclaimed_session.status == "active"
    assert reclaimed_session.owner_run_id == holder.run_id
    assert reclaimed_session.owner_fence == reclaimed.fence
    with TestSessionLocal() as db:
        principal = db.get(Conversation, uuid.UUID(requeue_conversation)).user_id
        request_cancel(db, user_id=principal, run_id=str(holder.run_id))
        db.commit()
    _released(requeue_conversation, "the re-claimed then cancelled lease")

    # 4. an expired lease that already reached the provider: terminal failure.
    failed_journey = _journey("failed")
    failed_conversation = failed_journey.create_conversation(title="Failure release")
    assert failed_journey.submit("Compute the mean wage and write result.json under key mean")[
        "status_code"
    ] == 202
    crashed = failed_journey.claim_live_writer()
    assert crashed is not None, "the queued turn leaves a live writer to own"
    with TestSessionLocal() as db:
        acquire_session_owner(db, claim=crashed)
        db.commit()
    with TestSessionLocal() as db:
        assert mark_provider_started(db, crashed.run_id, crashed.fence), (
            "the started request is not markable"
        )
        db.query(RunJob).filter(RunJob.run_id == crashed.run_id).one().lease_until = _LEASE_PAST
        db.commit()
        reclaimed = reconcile_expired(db)
        # Reconciliation is installation-wide: other expired leases in the
        # shared test database may be reclaimed in the same pass.
        assert reclaimed >= 1, "an expired lease is reconciled"
        own_job = db.query(RunJob).filter_by(run_id=crashed.run_id).one()
        db.refresh(own_job)
        assert (own_job.owner_id, own_job.lease_until) == (None, None), (
            "this node's expired lease was not cleared"
        )
        assert own_job.fence == db.get(Run, crashed.run_id).fence, (
            "the terminal fence bump moved the lease too"
        )
        db.commit()
    with TestSessionLocal() as db:
        settled = db.get(Run, crashed.run_id)
        outcome = (settled.status, settled.error_code)
    assert outcome == ("failed", "model_interrupted"), (
        f"the billed lease ended as {outcome[0]}/{outcome[1]}"
    )
    _released(failed_conversation, "the terminal lease")

    # 5. a real worker failure (ProviderError during process_job) releases to idle.
    worker_fail_journey = _journey("worker_fail")
    worker_fail_conversation = worker_fail_journey.create_conversation(title="Worker failure release")
    worker_fail_journey.transport._responses = (
        {
            "request_keyed": True,
            "expects": {"contains": ["Stage: interpret"]},
            "answer": {"raises": "unauthorized"},
        },
    )
    submitted_fail = worker_fail_journey.submit("Compute the mean wage and write result.json under key mean")
    assert submitted_fail["status_code"] == 202
    assert worker_fail_journey.drain() == [True]
    with TestSessionLocal() as db:
        failed_worker_run = db.get(Run, uuid.UUID(submitted_fail["body"]["run_id"]))
        assert failed_worker_run is not None and failed_worker_run.status == "failed"
    _released(worker_fail_conversation, "the worker failure")

    # 6. a parked v6 wait (_park_v6_interrupt) keeps session.status == "waiting" (not idle).
    park_journey = _journey("park")
    park_conversation = park_journey.create_conversation(title="Parked wait")
    assert park_journey.submit("Compute the mean wage and write result.json under key mean")[
        "status_code"
    ] == 202
    park_claim = park_journey.claim_live_writer()
    assert park_claim is not None
    park_worker = park_journey.restart_worker()
    try:
        with TestSessionLocal() as db:
            acquire_session_owner(db, claim=park_claim)
            db.commit()
            park_run = db.get(Run, park_claim.run_id)
            park_session = db.get(ConversationSession, park_run.session_id)
            park_worker._park_v6_interrupt(db, claim=park_claim, run=park_run, session=park_session)
    finally:
        park_worker.engine.dispose()
    parked_session = _session(park_conversation)
    assert (parked_session.status, parked_session.owner_run_id, parked_session.owner_fence) == (
        "waiting",
        None,
        None,
    ), "parked interrupt must keep session status == 'waiting' with owner released"

    assert (
        end_journey.live_factory_calls
        == cancel_journey.live_factory_calls
        == requeue_journey.live_factory_calls
        == failed_journey.live_factory_calls
        == worker_fail_journey.live_factory_calls
        == park_journey.live_factory_calls
        == []
    )


def test_manual_tool_refuses_restore_blocked_or_waiting_session(
    client, authorized_client, monkeypatch, tmp_path
):
    """A durable non-writable session takes no manual tool run, restore ends it.

    The maintained manual door decides: a session parked waiting, blocked or
    archived refuses its own command envelope, and only restoring the session
    to a writable disposition lets the next command land.
    """
    from src.openship.chat.models import Conversation
    from src.openship.runs.sessions.models import ConversationSession

    journey = _lane(monkeypatch, client, authorized_client, tmp_path, scenario="manual-sandbox")
    conversation_id = journey.create_conversation(title="Manual refusal")
    journey.enable_workspace()
    assert journey.submit("List the saved files in this conversation")["status_code"] == 202
    assert journey.drain() == [True], "the lane landed its turn before the manual door"
    command = _manual_command("workspace_list_dir", {"path": ".", "limit": 5})

    def _door():
        response = journey.client.post(
            f"/api/runs/{conversation_id}/tools",
            json=json.loads(command.model_dump_json()),
            headers=journey.headers,
        )
        return response.status_code, (response.json() if response.status_code >= 400 else None)

    for disposition in ("waiting", "blocked", "archived"):
        with TestSessionLocal() as db:
            session = (
                db.query(ConversationSession)
                .filter_by(conversation_id=uuid.UUID(conversation_id))
                .one()
            )
            session.status = disposition
            db.commit()
        status_code, body = _door()
        assert status_code == 409, f"the {disposition} session's door was not refused"
        assert body["error"]["code"] == "session_not_writable", (
            "the door refused with an envelope that is not its own"
        )

    with TestSessionLocal() as db:
        principal = db.get(Conversation, uuid.UUID(conversation_id)).user_id
        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        session.status = "idle"
        db.commit()
    status_code, _body = _door()
    assert status_code == 202, "a restored session still took no manual tool run"
    assert journey.drain_tool_runs() == [True], "the restored door landed one run"
    with TestSessionLocal() as db:
        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        assert session.conversation_id == uuid.UUID(conversation_id)
        assert principal is not None
