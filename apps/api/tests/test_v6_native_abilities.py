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

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import ACTIVE_RUN_STATUSES, Event, Run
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
#: One row per SDK request the maintained AWS read double is expected to make:
#: the STS assume-role, the STS caller-identity check and the S3 read itself.
AWS_REQUESTS_CSV = "bucket,request\nsynthetic,1\nsynthetic,2\nsynthetic,3\n"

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
    "brave_web_search": "Count the returned results and write wages_survey.json under key returned_count",
    "tavily_web_search": "Count the returned results and write wages_survey.json under key returned_count",
    "workspace_list_files": "List the saved files in this conversation",
    "workspace_read_file": "Sum bytes and write workspace-read.json under key size_bytes",
    "download_file": "Compute the mean wage and write answer.json under key mean",
    "python_execute": "Compute the mean wage and write result.json under key mean",
    "aws_read_catalog": "List the AWS read operations available for this connector",
    "aws_read": "Count the request entries and write aws-read-observation.json under key request_count",
}

#: The admitted request binds one (operation, column, output, key) triple;
#: these are the triples the backend rebuilds, kept next to the CSVs so a
#: leg can never drift its criterion away from the question it asked.
_CRITERION = {
    "brave_web_search": ("count", "returned", "wages_survey.json", "returned_count"),
    "tavily_web_search": ("count", "returned", "wages_survey.json", "returned_count"),
    "workspace_read_file": ("sum", "bytes", "workspace-read.json", "size_bytes"),
    "download_file": ("mean", "wage", "answer.json", "mean"),
    "python_execute": ("mean", "wage", "result.json", "mean"),
    "aws_read": ("count", "request", "aws-read-observation.json", "request_count"),
}

#: The CSV each leg uploads: the criterion's expectation is recomputed from
#: these stored bytes, and the payload's reported value must agree with it.
_SEARCH_ROWS_CSV = "returned\n1\n1\n1\n"
_READ_BYTES_CSV = "file,bytes\nwages.csv,62\n"
_UPLOADS = {
    "brave_web_search": (("search-rows.csv", _SEARCH_ROWS_CSV),),
    "tavily_web_search": (("search-rows.csv", _SEARCH_ROWS_CSV),),
    "workspace_list_files": (("wages.csv", WAGES_CSV),),
    "workspace_read_file": (("wages.csv", WAGES_CSV), ("read-bytes.csv", _READ_BYTES_CSV)),
    "download_file": (("wages.csv", WAGES_CSV),),
    "python_execute": (("wages.csv", WAGES_CSV),),
    "aws_read_catalog": (("wages.csv", WAGES_CSV),),
    "aws_read": (("aws-requests.csv", AWS_REQUESTS_CSV),),
}

#: The CSV the leg's criterion measures, and the evidence the criterion cites:
#: the published artifact when the capability publishes one, otherwise the
#: operation's own committed observation payload.
_CRITERION_INPUT = {
    "brave_web_search": "search-rows.csv",
    "tavily_web_search": "search-rows.csv",
    "workspace_read_file": "read-bytes.csv",
    "download_file": "wages.csv",
    "python_execute": "wages.csv",
    "aws_read": "aws-requests.csv",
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

#: Every capability whose committed result the request-to-plan compiler can
#: express a passing reviewed criterion for now earns an evidence-backed
#: witness: stored artifact bytes where the capability publishes an artifact,
#: or the operation's committed observation payload (resolved by the
#: maintained verifier door) otherwise. The expectation is recomputed from
#: the stored CSV bytes, never scripted. The two observation-only legs whose
#: committed payload carries no top-level numeric field stay honest
#: abstentions: this stage's compiler only rebuilds numeric criteria bound
#: to the request's own (operation, column, output, key) triple, and neither
#: payload names such a key - see the report's boundary note.
SUPPORTED_WITNESS = frozenset(_CRITERION)
ABSTAINING = frozenset(MODEL_SELECTABLE) - SUPPORTED_WITNESS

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
    for name, data in _UPLOADS[capability_id]:
        journey.upload_csv(name, data)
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


@pytest.mark.parametrize("capability_id", sorted(_PUBLISHED_NAME))
def test_capability_result_publishes_evidence_token_and_is_citable(
    capability_id, client, authorized_client, monkeypatch, tmp_path
):
    """A later stage's admitted catalog carries the published evidence token.

    One leg per capability whose result publishes an artifact row - the
    evidence form the catalog cites. Observation-only capabilities publish no
    artifact and are covered by the operation-payload witness instead.
    """
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, capability_id
    )
    _task, operations, _ = _conversation_rows(conversation_id)
    assert len(operations) == 1
    operation = operations[0]
    with TestSessionLocal() as db:
        published = _published_artifact(db, operation, capability_id)
    assert published is not None, "the leg's capability publishes no artifact row"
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
    """Every model-selectable result kind earns a real, evidence-backed witness.

    The criterion is the one the admitted request bound, the expectation is
    recomputed here from the STORED CSV bytes the lane uploaded, and the value
    is the one the verifier judged: the published artifact's bytes where the
    capability publishes an artifact, otherwise the operation's own committed
    observation payload. The verdict RECORD the product wrote - its criterion
    IDs and evidence refs - is checked against the stored plan's criterion
    bindings and the digests the backend recorded for them. The two legs the
    request-to-plan compiler cannot express a passing criterion over (their
    committed payload names no numeric key) keep the honest-unverified shape:
    no verdict event, empty verified ledger, and the settled operation is
    never counted as a witness.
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

    if capability_id in ABSTAINING:
        assert capability_id not in SUPPORTED_WITNESS
        assert verdict_events == [], (
            f"the {capability_id} leg recorded a verdict no criterion earned"
        )
        assert json.loads(task.verified_steps_json or "[]") == [], (
            "an unverified step entered the verified ledger"
        )
        assert published is None, "the leg's capability publishes an artifact row"
        assert journey.live_factory_calls == []
        return

    uploaded = None
    with TestSessionLocal() as db:
        uploaded = (
            db.query(Artifact)
            .filter(
                Artifact.conversation_id == uuid.UUID(conversation_id),
                Artifact.display_name == _CRITERION_INPUT[capability_id],
            )
            .one()
        )
    assert capability_id in SUPPORTED_WITNESS
    assert len(verdict_events) == 1, "the supported result kind recorded no verdict"
    verdict = json.loads(verdict_events[0].payload)
    assert verdict["status"] == "passed"
    assert json.loads(task.verified_steps_json) == [attempts[0].step_id]

    # The stored plan carries the criterion the request bound, and its
    # bindings name the evidence the verifier judged with the digests it
    # recorded for them.
    plan = TaskPlanV2.model_validate_json(plan_row.plan_json)
    (criterion,) = plan.steps[0].completion_criteria
    asked_operation, column, _output_alias, key = _CRITERION[capability_id]
    assert criterion.kind == "numeric_value"
    assert criterion.csv_operation == asked_operation
    assert criterion.csv_column == column
    assert criterion.json_path == (key,)
    assert criterion.csv_artifact_ref == uploaded.id
    stored = _stored_bytes(journey, uploaded)
    assert hashlib.sha256(stored).hexdigest() == uploaded.sha256

    evidence = _evidence_bytes(journey, operation, published)
    evidence_id = published.id if published is not None else operation.id
    (step_binding,) = [
        binding for binding in criterion.evidence_bindings if binding.kind == "step_output"
    ]
    (csv_binding,) = [
        binding for binding in criterion.evidence_bindings if binding.kind == "artifact"
    ]
    assert step_binding.ref is None, (
        f"the plan pre-resolved the {capability_id} result to an identity"
    )
    assert step_binding.selector.step_id == attempts[0].step_id
    assert step_binding.selector.alias == _output_alias
    assert csv_binding.ref == uploaded.id
    stored_digest = hashlib.sha256(stored).hexdigest()
    assert csv_binding.expected_sha256 == stored_digest == uploaded.sha256, (
        "the criterion's CSV binding does not match the stored bytes"
    )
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

    # The independently expected value: recomputed from the stored CSV bytes,
    # never from a scripted constant, and the judged payload must agree.
    expected = _csv_aggregate(stored, column=column, operation=asked_operation)
    actual = _reported_number(json.loads(evidence), key)
    assert actual == expected, (
        f"the {capability_id} payload reports {actual} for {key}, "
        f"the stored CSV says {expected}"
    )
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
    """The real manual door plus a native chat: one outcome joins, once.

    The lane lands a model-free tool run through the maintained manual API
    door (``POST /api/runs/{conversation_id}/tools``) on the new
    conversation, then runs a native chat turn on the SAME conversation.
    The maintained import door is driven under that turn's LIVE claim: the
    duplicate delivery of one committed outcome adds one normalized
    evidence entry and nothing else, and a second real manual outcome
    landed in ANOTHER conversation is refused because it belongs to that
    other session - the door decides, the lane only hands it records.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        import_manual_outcome,
    )
    from src.openship.runs.sessions.models import ConversationSession, SessionEntry

    journey = _lane(
        monkeypatch, client, authorized_client, tmp_path, scenario="ability-workspace-list"
    )
    conversation_id = journey.create_conversation(title="Manual join")
    journey.enable_workspace()
    for name, data in _UPLOADS["workspace_list_files"]:
        journey.upload_csv(name, data)
    journey.set_agent_mode("auto")
    journey.close_transport_gates()
    landed = journey.manual_tool_command(
        _manual_command("workspace_list_files", {"limit": 20})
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
    assert journey.submit(_REQUEST["workspace_list_files"])["status_code"] == 202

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
    assert writer is not None, "the queued chat run leaves a live writer to own"
    with TestSessionLocal() as db:
        owner = acquire_session_owner(db, claim=writer)
        db.commit()
    assert (owner.run_id, owner.fence) == (writer.run_id, writer.fence), (
        "the native writer never owned the session"
    )

    joined: list[tuple[str, int]] = []
    for _ in range(2):
        with TestSessionLocal() as db:
            entry = import_manual_outcome(
                db,
                session_id=session_id,
                claim=writer,
                outcome_id=uuid.UUID(manual_run_id),
            )
            db.commit()
            joined.append((str(entry.id), entry.sequence))
    assert joined[0] == joined[1], "the duplicate delivery wrote a second entry"

    # The foreign outcome: a second real manual run landed in ANOTHER
    # conversation, refused under this session's live owner.
    journey.create_conversation(title="Foreign outcome")
    foreign_landed = journey.manual_tool_command(
        _manual_command("workspace_list_files", {"limit": 20})
    )
    assert foreign_landed["status_code"] == 202, "the foreign manual door refused"
    assert journey.drain_tool_runs() == [True], "the foreign door landed one run"
    foreign_run_id = foreign_landed["body"]["id"]
    refused: list[str] = []
    with TestSessionLocal() as db:
        with pytest.raises(SessionAdmissionError) as raised:
            import_manual_outcome(
                db,
                session_id=session_id,
                claim=writer,
                outcome_id=uuid.UUID(foreign_run_id),
            )
        refused.append(str(raised.value))
        db.rollback()
    assert refused == ["manual outcome is not committed under this run"], (
        "a foreign committed outcome joined this session's history"
    )

    assert journey.settle_live_writer(writer) is True

    with TestSessionLocal() as db:
        entries = (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == session_id,
                SessionEntry.stable_id == f"manual-outcome:{manual_run_id}",
            )
            .all()
        )
        session = db.get(ConversationSession, session_id)
    assert len(entries) == 1, "the joined outcome serialized more than once"
    assert entries[0].provenance == "operation"
    assert entries[0].reference_id == str(manual_operation.id), (
        "the joined entry names something other than the committed operation"
    )
    assert (session.owner_run_id, session.owner_fence) == (
        writer.run_id,
        writer.fence,
    ), "the session owner names something other than the writer that just settled"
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
    for name, data in _UPLOADS["workspace_list_files"]:
        journey.upload_csv(name, data)
    journey.set_agent_mode("auto")

    # The real manual outcome lands first: the maintained manual API door,
    # the real worker, the committed succeeded operation.
    journey.close_transport_gates()
    landed = journey.manual_tool_command(
        _manual_command("workspace_list_files", {"limit": 20})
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

    assert journey.submit(_REQUEST["workspace_list_files"])["status_code"] == 202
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
        _manual_command("workspace_list_files", {"limit": 20})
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
        writer.run_id,
        writer.fence,
    ), "the session owner names something other than the writer that just settled"
    assert settled.status not in ACTIVE_RUN_STATUSES, (
        "settling left a writer holding the session"
    )
    assert journey.live_factory_calls == []


def test_observation_only_capability_cannot_fabricate_verified_deliverables(
    client, authorized_client, monkeypatch, tmp_path
):
    """A settled observation earns no verdict and never a verified deliverable.

    The observation-only boundary leg (its committed payload names no numeric
    key this stage's compiler can bind) settles its operation but records no
    verdict event and no verified step: the witness covers the result, it
    does not invent an output the capability never published.
    """
    journey, conversation_id = _matrix_lane(
        monkeypatch, client, authorized_client, tmp_path, "workspace_list_files"
    )
    task, operations, _attempts = _conversation_rows(conversation_id)
    assert len(operations) == 1
    assert json.loads(task.verified_outputs_json or "[]") == [], (
        "a settled observation entered the verified-output ledger"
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
    assert verdicts == [], "the boundary leg recorded a verdict no criterion earned"
    assert json.loads(task.verified_steps_json or "[]") == []
    assert journey.live_factory_calls == []
