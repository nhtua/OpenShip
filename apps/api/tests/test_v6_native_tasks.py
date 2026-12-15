"""§4.3's initial stage context: real admitted records, one replayed receipt.

Task 2 implements the immutable input receipt and the citation catalog every
stage shares: the planning stage replays the interpretation stage's admitted
receipt through ``build_stage_context(input_ref=...)`` - digest-checked, so a
drifted admission is refused - instead of re-deriving its own, and the
catalog carries the committed results of earlier operations so a later
stage can reuse what an earlier one published. Synthetic catalogs are not
allowed here: the identities come from the real admission doors the
connected fixture drives, and the stage requests asserted are the ones the
maintained transport actually served.
"""

from __future__ import annotations

import uuid

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run
from src.openship.runs.sessions.models import ConversationSession, SessionStageRecord
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

WAGES_CSV = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"


def test_stages_share_one_admitted_receipt_and_the_requests_they_actually_paid(
    client, authorized_client, monkeypatch, tmp_path
):
    """One admitted receipt, two real stage requests, committed-result evidence.

    The journey runs the real graph: interpretation commits its input receipt
    and planning replays exactly that admission - the ledger holds ONE input
    receipt for the turn, never one per stage. The two model requests the
    transport actually served both carry the same citation tokens over the
    same admitted message and upload identities. After the operation commits,
    the catalog names the published result as evidence a later stage could
    reuse.
    """

    from src.openship.runs.sessions.evidence import (
        build_stage_catalog,
        render_stage_prompt,
    )
    from src.openship.runs.sessions.stages import load_stage_input

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Stages")
    artifact_id = uuid.UUID(journey.upload_csv("wages.csv", WAGES_CSV))
    journey.set_agent_mode("auto")
    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True]

    # The requests this turn ACTUALLY paid, not a renderer this stage would
    # produce: the transport recorded the interpretation and planning calls,
    # and both carry the same admitted citation tokens over the same records.
    served = journey.transport.observed_requests
    assert len(served) >= 2

    with TestSessionLocal() as db:
        run = (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Run.id)
            .first()
        )
        assert run is not None
        session = db.get(ConversationSession, run.session_id)
        assert session is not None
        message = (
            db.query(Message)
            .filter(
                Message.conversation_id == uuid.UUID(conversation_id),
                Message.run_id == run.id,
            )
            .order_by(Message.created_at)
            .first()
        )
        assert message is not None
        artifact = db.get(Artifact, artifact_id)
        assert artifact is not None
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        catalog = build_stage_catalog(
            db,
            session_id=session.id,
            run_id=run.id,
            execution=execution,
        )

    assert catalog.admitted_message_ids == (message.id,)
    # Invariant 1c: the stage catalog names the run's whole run-scoped
    # context, so a bare count is the wrong claim - name every artifact the
    # run makes visible and the exact one this step consumes.
    by_name = {ref.display_name: ref for ref in catalog.artifact_refs}
    assert set(by_name) == {"compute_v1.py", "result.json", "wages.csv"}, (
        "the run-scoped ready artifacts: the admitted upload, the step's "
        "versioned python source, and the result the operation published"
    )
    consumed = by_name["wages.csv"]
    assert consumed.id == artifact.id
    assert consumed.sha256 == artifact.sha256
    for name in ("compute_v1.py", "result.json", "wages.csv"):
        assert by_name[name].availability == "metadata", (
            "the catalog names identities only: the inspected stamp belongs "
            "to the byte half, run after the read session closed"
        )
    assert catalog.message_refs[0].text == message.content

    surface = render_stage_prompt(catalog, purpose="draft_plan")
    admitted_tokens = {f"message:{message.id}", f"artifact:{artifact.id}:{artifact.sha256}"}
    assert admitted_tokens <= set(surface.citation_tokens)
    for contents in served[:2]:
        joined = "\n".join(item for item in contents if item)
        assert all(token in joined for token in admitted_tokens)

    # One shared input receipt: the ledger holds exactly one committed stage
    # input for this turn - interpretation's - and it replays with the SAME
    # evidence digest the fresh admission reads, so planning planned over
    # exactly what interpretation saw.
    def committed_inputs(rows):
        """The ledger rows whose payload IS an input receipt (results are not)."""
        found = []
        for row in rows:
            try:
                if load_stage_input(TestSessionLocal(), ref=row.stage_key) is not None:
                    found.append(row)
            except ValueError:
                continue
        return found

    with TestSessionLocal() as db:
        rows = db.query(SessionStageRecord).filter_by(session_id=run.session_id).all()
        inputs = committed_inputs(rows)
    assert len(inputs) == 2, (
        "interpret and draft_plan share one pre-execution input receipt; "
        "synthesize_answer commits a second, post-execution one over the "
        "updated catalog"
    )
    with TestSessionLocal() as db:
        receipts = [load_stage_input(db, ref=row.stage_key) for row in inputs]
    assert all(r is not None for r in receipts)
    pre = [r for r in receipts if not r.catalog.result_refs]
    post = [r for r in receipts if r.catalog.result_refs]
    assert len(pre) == 1 and len(post) == 1, (
        "one pre-execution receipt shared by interpret and draft_plan, "
        "one post-execution synthesize receipt over the updated catalog"
    )
    replayed = pre[0]
    # The replayed receipt names exactly this turn's admitted records, and
    # its evidence digest is its own receipt - the door planning replays
    # through checks these against the admission it reads at that moment.
    assert replayed.catalog.admitted_message_ids == catalog.admitted_message_ids
    # The pre-execution receipt names exactly the records admitted before the
    # step ran - the upload this admission pinned. The catalog read after the
    # operation commits ALSO names what the run published: the step's versioned
    # source and its declared result, which no pre-execution receipt could
    # have seen. Name each against the durable rows, never a bare count.
    with TestSessionLocal() as db:
        operations = (
            db.query(ToolOperation)
            .filter_by(run_id=run.id)
            .filter(ToolOperation.status == "succeeded")
            .all()
        )
        assert len(operations) == 1
        published = {
            row.display_name: row
            for row in db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operations[0].id,
                Artifact.status == "ready",
            )
            .all()
        }
    assert set(published) == {"compute_v1.py", "result.json"}, (
        "this run's operation published the step's versioned source and its "
        "declared result - both named, nothing else"
    )
    admitted_refs = {
        (ref.display_name, ref.sha256) for ref in replayed.catalog.artifact_refs
    }
    assert admitted_refs == {("wages.csv", artifact.sha256)}, (
        "the shared pre-execution receipt names exactly the upload this turn "
        "admitted"
    )
    context_refs = {(ref.display_name, ref.sha256) for ref in catalog.artifact_refs}
    assert context_refs == admitted_refs | {
        (name, published[name].sha256) for name in ("compute_v1.py", "result.json")
    }, (
        "the post-execution catalog names that same upload plus the two "
        "artifacts this run published, each at its durable identity"
    )
    assert replayed.evidence_digest == replayed.catalog.digest
    # The second receipt is the post-execution synthesize: it names the
    # result the operation this run published, which the pre-execution
    # receipt never could - so it replays over the updated catalog.
    assert len(post[0].catalog.result_refs) == 1
    assert [
        (ref.id, ref.sha256) for ref in post[0].catalog.result_refs
    ] == [(ref.id, ref.sha256) for ref in catalog.result_refs]

    # Committed-result evidence: the operation this run published lands in
    # the catalog a later stage would read, named by its result digest.
    assert len(catalog.result_refs) == 1
    result = catalog.result_refs[0]
    assert result.kind == "operation"
    assert result.id == operations[0].id
    assert result.sha256 == operations[0].result_digest
    assert result.availability == "metadata", (
        "the catalog names identities only: the inspected stamp belongs to "
        "the byte half, run after the read session closed"
    )


def test_tampered_result_bytes_never_reach_a_later_stage(
    client, authorized_client, monkeypatch, tmp_path
):
    """A record whose stored bytes no longer prove its identity is never ``inspected``.

    The catalog names a committed result as evidence a later stage may reuse,
    and its receipt marks how far the stage CHECKED the record: ``inspected``
    only when the stored bytes were actually read through the store door and
    rehashed against the recorded digest. A ready row whose stored bytes were
    swapped in after publication proves nothing about its bytes, so the
    receipt names it at most - ``metadata`` - and the projection window, the
    prompt surface and the receipt's ``require(..., inspected=True)`` door
    all agree: the swapped record's bytes never reach a later stage.
    """
    from src.openship.artifacts.models import Artifact
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.sessions.evidence import (
        EvidenceReferenceError,
        build_stage_catalog,
        read_projected_bytes,
        resolve_inspected_projection,
    )

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="native-wages", tools=True
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Tamper")
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("auto")
    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        run = (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Run.id)
            .first()
        )
        assert run is not None
        session = db.get(ConversationSession, run.session_id)
        assert session is not None
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        operation = (
            db.query(ToolOperation)
            .filter_by(run_id=run.id)
            .filter(ToolOperation.status == "succeeded")
            .one()
        )
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            )
            .one()
        )
        clean = build_stage_catalog(
            db,
            session_id=session.id,
            run_id=run.id,
            execution=execution,
        )
        clean_window = resolve_inspected_projection(db, clean, max_refs=8)
    # The read session closed above; the byte half runs with no session
    # open, and only its verdict stamps the receipt.
    clean_excerpts = read_projected_bytes(clean_window)
    clean = clean.stamp_inspection(frozenset(clean_excerpts))
    assert len(clean.result_refs) == 1
    assert clean.result_refs[0].availability == "inspected", (
        "the stored bytes read back intact, so the byte door vouches them"
    )

    # Swap the stored bytes after publication: the row still says ready, but
    # what the store hands back no longer proves the row's identity.
    stored = journey.store.root / published.relative_storage_key
    stored.write_bytes(b"tampered after publication")
    with TestSessionLocal() as db:
        tampered = build_stage_catalog(
            db,
            session_id=session.id,
            run_id=run.id,
            execution=execution,
        )
        window = resolve_inspected_projection(db, tampered, max_refs=8)
    assert len(tampered.result_refs) == 1
    assert tampered.result_refs[0].availability == "metadata", (
        "the catalog names identities only: no byte was read while the read "
        "session was open, so nothing is inspected yet"
    )
    token = tampered.result_refs[0].token
    assert token in {ref.token for ref, _row in window}, (
        "the window covers record-kind identities; whether the bytes prove "
        "them is the byte half's question, asked after the session closed"
    )
    excerpts = read_projected_bytes(window)
    assert token not in excerpts, (
        "the byte door rehashes what the store hands back and drops the "
        "swapped record: its bytes never reach a later stage"
    )
    stamped = tampered.stamp_inspection(frozenset(excerpts))
    assert stamped.result_refs[0].availability == "metadata", (
        "the stamp only covers bytes the outside-session half vouched: the "
        "swapped record stays named at most"
    )
    with pytest.raises(EvidenceReferenceError):
        stamped.require(token, inspected=True)


def test_replayed_receipt_refuses_a_reference_the_ledger_never_committed(
    client, authorized_client, monkeypatch, tmp_path
):
    """The replay door refuses before any model call, never guesses a receipt."""

    from src.openship.providers.contracts import RunModelConfig
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.sessions.context import build_stage_context
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.sessions.state import ConversationState

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    conversation_id = journey.create_conversation(title="Drift")
    journey.upload_csv("wages.csv", WAGES_CSV)
    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        run = (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Run.id)
            .first()
        )
        assert run is not None
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        state = ConversationState(
            session_id=run.session_id,
            conversation_id=uuid.UUID(conversation_id),
            project_id=run.session_id,
            epoch=1,
            graph_version=6,
            state_version=1,
            entries=(),
            input_frontier=0,
        )
        runtime = SessionRuntime(
            owner=None,
            claim=None,
            execution=execution,
            model_config=RunModelConfig.model_validate_json(run.model_configuration),
            session_factory=None,
            clients=None,
            run_id=run.id,
        )
        # A reference the ledger never committed: the stage refuses here,
        # before any model call, instead of planning over a guessed receipt.
        with pytest.raises(ProviderError) as refused:
            build_stage_context(
                db,
                state=state,
                runtime=runtime,
                purpose="plan",
                input_ref="0" * 64,
            )
        assert refused.value.code == "configuration_error"


def test_replayed_stage_context_answers_with_the_committed_receipt(
    client, authorized_client, monkeypatch, tmp_path
):
    """Replay returns the COMMITTED snapshot, and drift is refused before reuse.

    The interpretation stage committed one input receipt for this turn.
    Replayed with no drift, the door answers with exactly that committed
    snapshot - the same catalog and input digests the ledger stored, not a
    second derivation. Then a new message lands on the same run: a fresh
    derivation would name two admitted messages, so the committed receipt
    no longer matches this admission and the door refuses it - the digests
    are checked before any reuse, and a drifted receipt never reaches a
    model call.
    """
    from src.openship.chat.models import Message
    from src.openship.providers.contracts import ChatMessage, RunModelConfig
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.sessions.context import build_stage_context
    from src.openship.runs.sessions.models import SessionEntry, SessionStageRecord
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.sessions.stages import load_stage_input
    from src.openship.runs.sessions.state import (
        ConversationEntry,
        ConversationState,
        EntryProvenance,
    )

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    conversation_id = journey.create_conversation(title="Replay")
    journey.upload_csv("wages.csv", WAGES_CSV)
    assert journey.submit("Compute the mean wage and write result.json under key mean")["status_code"] == 202
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        run = (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Run.id)
            .first()
        )
        assert run is not None
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        stage_rows = db.query(SessionStageRecord).filter_by(session_id=run.session_id).all()
        refs = []
        for row in stage_rows:
            try:
                if load_stage_input(db, ref=row.stage_key) is not None:
                    refs.append(row.stage_key)
            except ValueError:
                continue
        assert len(refs) == 2, "one committed input receipt per paid stage for this turn"
        message = (
            db.query(Message)
            .filter(
                Message.conversation_id == uuid.UUID(conversation_id),
                Message.run_id == run.id,
                Message.role == "user",
            )
            .one()
        )
        current = (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == run.session_id,
                SessionEntry.stable_id == f"input:{message.id}",
            )
            .one()
        )
        # The state interpretation was shown: the admitted entry and frontier,
        # so the replayed receipt's digests are checked against the same
        # admission the committed snapshot came from.
        state = ConversationState(
            session_id=run.session_id,
            conversation_id=uuid.UUID(conversation_id),
            project_id=run.project_id,
            epoch=1,
            graph_version=6,
            state_version=1,
            entries=(
                ConversationEntry(
                    id=current.id,
                    sequence=current.sequence,
                    provenance=EntryProvenance(
                        kind="message",
                        record_id=message.id,
                        run_id=run.id,
                    ),
                    message=ChatMessage(role="user", content=message.content),
                ),
            ),
            input_frontier=execution.input_frontier,
        )
        runtime = SessionRuntime(
            owner=None,
            claim=None,
            execution=execution,
            model_config=RunModelConfig.model_validate_json(run.model_configuration),
            session_factory=None,
            clients=None,
            run_id=run.id,
        )
        committed = load_stage_input(db, ref=refs[0])
        replayed = build_stage_context(
            db,
            state=state,
            runtime=runtime,
            purpose="plan",
            input_ref=refs[0],
        )
    assert replayed.catalog.digest == committed.catalog.digest
    assert replayed.input_digest == committed.input_digest
    assert replayed.model_binding == committed.model_binding

    # A receipt whose stored REQUEST was edited in the ledger - every digest
    # left untouched - never reaches the later stage: the replay checks cover
    # the stored request itself, so a drifted prompt is refused before reuse.
    with TestSessionLocal() as db:
        receipt_row = (
            db.query(SessionStageRecord)
            .filter(
                SessionStageRecord.stage_key == refs[0],
                SessionStageRecord.digest == refs[0],
            )
            .one()
        )
        import json

        stored = json.loads(receipt_row.result_reference)
        stored["payload"]["request"]["messages"][0]["content"] = (
            "Compute the median wage and write result.json"
        )
        receipt_row.result_reference = json.dumps(stored)
        db.commit()
    with pytest.raises(ProviderError) as drifted, TestSessionLocal() as db:
        build_stage_context(
            db,
            state=state,
            runtime=runtime,
            purpose="plan",
            input_ref=refs[0],
        )
    assert drifted.value.code == "invalid_request"

    # The drift: the admitted record's durable bytes move. A fresh
    # derivation now names different evidence, so the committed receipt
    # no longer matches this admission - refused, not reused.
    with TestSessionLocal() as db:
        drifted = db.get(Message, message.id)
        drifted.content = "Drifted after the turn."
        db.commit()
    with pytest.raises(ProviderError) as refused, TestSessionLocal() as db:
        build_stage_context(
            db,
            state=state,
            runtime=runtime,
            purpose="plan",
            input_ref=refs[0],
        )
    assert refused.value.code == "invalid_request"


def test_custom_descriptor_tool_with_runtime_params_and_no_prior_read_dispatches_cleanly(
    monkeypatch, tmp_path
):
    """A custom CapabilityDescriptor with runtime_params and requires_prior_read=False
    injects Tier-2 hints/schema only for the active step and dispatches cleanly with
    zero edits to execution.py or inputs.py.
    """
    import asyncio
    import json
    from types import SimpleNamespace

    from pydantic import BaseModel, ConfigDict, Field

    from src.openship.capabilities.contracts import (
        AuthorizationContext,
        CapabilityIOTraits,
        CapabilityManifestV2,
        CapabilityRef,
        ProfileRequirement,
        ToolInvocationContext,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.contracts import (
        AdapterOptions,
        PinnedProviderConfig,
        ProviderCapabilities,
        ProviderTurnResult,
        RunLimits,
        RunModelConfig,
        ToolCall,
    )
    from src.openship.providers.control import InvocationControl
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.nodes.execution import (
        _criterion_contract_lines,
    )
    from src.openship.runs.nodes.execution import (
        build_nodes as build_execution_nodes,
    )
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from src.openship.runs.tasks.v6_contracts import (
        DateCoverageCriterion,
        EvidenceBinding,
        NumericValueCriterion,
        RowCountCriterion,
        TaskPlanV2,
        TaskStepV2,
    )
    from tests.test_v6_native_plan import _lane

    class CustomQueryArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        query: str
        mode: str
        limit: int = Field(ge=1, le=20)
        context_doc_id: uuid.UUID | None = None

    class CustomQueryResult(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        matched_query: str
        mode: str
        limit: int

    class DecoyArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        note: str

    class DecoyResult(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        ok: bool

    impl_files = ("tests/test_v6_native_tasks.py",)
    impl_digest = implementation_digest_for(impl_files)

    def _manifest(cap_id: str, arg_model, res_model, desc: str) -> CapabilityManifestV2:
        fields = {
            "schema_version": 2,
            "id": cap_id,
            "version": "1.0.0",
            "implementation_digest": impl_digest,
            "description": desc,
            "input_schema": arg_model.model_json_schema(),
            "output_schema": res_model.model_json_schema(),
            "effect": "read_only_local",
            "enablement_requirements": ("operator_enabled",),
            "limits": {"timeout_seconds": 5},
            "outputs": (),
            "connector_kinds": (),
            "operations": (),
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))

    dispatched_args: list[dict] = []

    async def _custom_handler(
        arguments: CustomQueryArgs, _context, _control
    ) -> CustomQueryResult:
        dispatched_args.append(arguments.model_dump(mode="json"))
        return CustomQueryResult(
            matched_query=arguments.query,
            mode=arguments.mode,
            limit=arguments.limit,
        )

    async def _decoy_handler(_args, _ctx, _ctl) -> DecoyResult:
        return DecoyResult(ok=True)

    custom_entry = ToolDefinitionEntry(
        manifest=_manifest(
            "custom_descriptor_query",
            CustomQueryArgs,
            CustomQueryResult,
            "Run a bounded custom query.",
        ),
        description="Run a bounded custom query.",
        argument_model=CustomQueryArgs,
        result_model=CustomQueryResult,
        handler=_custom_handler,
        input_artifact_ids=lambda args: (
            (args.context_doc_id,) if args.context_doc_id is not None else ()
        ),
        implementation_files=impl_files,
        summary="Run a bounded custom query.",
        prompt_hints="ACTIVE_STEP_HINT: pass concise query terms.",
        risk_tier="read_only_local",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(produces_artifact=False, requires_prior_read=False),
        verification_mode="execution_outcome",
    )
    decoy_entry = ToolDefinitionEntry(
        manifest=_manifest(
            "decoy_unselected_tool",
            DecoyArgs,
            DecoyResult,
            "An unselected decoy capability.",
        ),
        description="An unselected decoy capability.",
        argument_model=DecoyArgs,
        result_model=DecoyResult,
        handler=_decoy_handler,
        implementation_files=impl_files,
        summary="An unselected decoy capability.",
        prompt_hints="DECOY_HINT_MUST_NOT_APPEAR",
        risk_tier="read_only_local",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(produces_artifact=False, requires_prior_read=False),
        verification_mode="execution_outcome",
    )

    register_tool_definition(custom_entry)
    register_tool_definition(decoy_entry)
    try:
        goal = "Run the custom descriptor query"
        lane = _lane(monkeypatch, tmp_path, with_upload=True, content=goal, max_model_turns=6)
        custom_ref = CapabilityRef(
            id=custom_entry.manifest.id,
            version=custom_entry.manifest.version,
            manifest_digest=custom_entry.manifest.manifest_digest,
        )
        decoy_ref = CapabilityRef(
            id=decoy_entry.manifest.id,
            version=decoy_entry.manifest.version,
            manifest_digest=decoy_entry.manifest.manifest_digest,
        )
        execution = lane["execution"].model_copy(
            update={"allowed_capabilities": (custom_ref, decoy_ref)}
        )
        with TestSessionLocal() as db:
            run = db.get(Run, lane["run_id"])
            assert run is not None
            run.execution_configuration = execution.model_dump_json()
            upload = db.query(Artifact).filter_by(conversation_id=lane["conversation_id"]).one()
            upload_id = upload.id
            db.commit()

        task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")
        plan = TaskPlanV2(
            task_id=task_id,
            revision=1,
            goal=goal,
            summary="Execute custom_descriptor_query with pre-bound runtime_params.",
            steps=(
                TaskStepV2(
                    id="query_step",
                    title="Execute custom descriptor query",
                    capability=custom_ref,
                    runtime_params={"mode": "strict", "limit": 5},
                    output_aliases=(),
                    completion_criteria=(),
                ),
            ),
        )
        # Empty completion_criteria emits zero check instructions; non-empty renders non-file kinds too.
        assert _criterion_contract_lines(plan.steps[0]) == []
        rendered_extra = _criterion_contract_lines(
            SimpleNamespace(
                completion_criteria=(
                    RowCountCriterion(
                        criterion_id="rows",
                        kind="row_count",
                        required=True,
                        evidence_bindings=(
                            EvidenceBinding(kind="artifact", ref=upload_id),
                        ),
                        minimum=1,
                        maximum=10,
                    ),
                    DateCoverageCriterion(
                        criterion_id="dates",
                        kind="date_coverage",
                        required=True,
                        evidence_bindings=(
                            EvidenceBinding(kind="artifact", ref=upload_id),
                        ),
                        start="2026-01-01",
                        end="2026-12-31",
                    ),
                    NumericValueCriterion(
                        criterion_id="num",
                        kind="numeric_value",
                        required=True,
                        evidence_bindings=(
                            EvidenceBinding(kind="artifact", ref=upload_id),
                        ),
                        json_path=("score",),
                        target=42.0,
                    ),
                )
            )
        )
        assert any("row count between 1 and 10" in line for line in rendered_extra)
        assert any("date coverage from 2026-01-01 to 2026-12-31" in line for line in rendered_extra)
        assert any("matching target 42.0" in line for line in rendered_extra)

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
        captured_requests = []
        gateway = ToolGateway(TestSessionLocal)

        def step_turn(request):
            captured_requests.append(request)
            return ProviderTurnResult(
                text="",
                tool_calls=(
                    ToolCall(
                        provider_call_id="call_custom_0",
                        name="custom_descriptor_query",
                        arguments={
                            "query": "refurbished dell",
                            "mode": "attempted_override",
                            "context_doc_id": str(upload_id),
                        },
                    ),
                ),
                selected_profile_id="primary-fixture",
                finish_reason="tool_calls",
            )

        def dispatch_call(*, logical_call_id, ref, arguments, inputs, task_step_context=None):
            context = ToolInvocationContext(
                authorization=AuthorizationContext(
                    principal_id=lane["user_id"],
                    project_id=lane["project_id"],
                    conversation_id=lane["conversation_id"],
                    action="execute_tool",
                    target_id=str(lane["run_id"]),
                ),
                execution=execution,
                credential_resolver=lambda _name: None,
                session_factory=TestSessionLocal,
            )
            return asyncio.run(
                gateway.execute_tool(
                    claim=lane["claim"],
                    context=context,
                    logical_call_id=logical_call_id,
                    ref=ref,
                    arguments=arguments,
                    inputs=inputs,
                    task_step_context=task_step_context,
                    control=InvocationControl(),
                )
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
        clients = SimpleNamespace(step_turn=step_turn, dispatch=dispatch_call)

        def runtime_factory():
            return SessionRuntime(
                owner=SimpleNamespace(stop=lambda: False),
                claim=lane["claim"],
                execution=execution,
                model_config=model_config,
                session_factory=TestSessionLocal,
                clients=clients,
                run_id=lane["run_id"],
            )

        plan_nodes = build_planning_nodes(runtime_factory=runtime_factory)
        exec_nodes = build_execution_nodes(runtime_factory=runtime_factory)
        pub_out = plan_nodes["publish_plan"](
            {"plan": json.loads(plan.model_dump_json()), "task_id": str(task_id)}
        )
        step_out = exec_nodes["task_step"](
            {
                "entries": entries,
                "plan": pub_out["plan"],
                "task_cursor": pub_out["task_cursor"],
            }
        )
        assert step_out["cursor"]["stage"] == "dispatch"
        assert len(captured_requests) == 1
        step_prompt = captured_requests[0].messages[-1].content
        assert "ACTIVE_STEP_HINT: pass concise query terms." in step_prompt
        assert "DECOY_HINT_MUST_NOT_APPEAR" not in step_prompt
        assert json.dumps(
            custom_entry.to_descriptor().input_schema, sort_keys=True, separators=(",", ":")
        ) in step_prompt
        assert '"limit":5' in step_prompt and '"mode":"strict"' in step_prompt
        assert "Available sandbox profiles:" not in step_prompt
        assert "Required output check" not in step_prompt

        merged_args = json.loads(step_out["task_cursor"]["arguments_json"])
        assert merged_args == {
            "query": "refurbished dell",
            "mode": "strict",
            "limit": 5,
            "context_doc_id": str(upload_id),
        }

        dispatch_out = exec_nodes["dispatch"](
            {
                "entries": entries + step_out["entries"],
                "plan": pub_out["plan"],
                "task_cursor": step_out["task_cursor"],
            }
        )
        assert dispatch_out["cursor"]["stage"] == "verify"
        assert dispatched_args == [
            {
                "query": "refurbished dell",
                "mode": "strict",
                "limit": 5,
                "context_doc_id": str(upload_id),
            }
        ]
        with TestSessionLocal() as db:
            task_row = db.get(TaskRecord, task_id)
            assert task_row is not None
            attempts = db.query(TaskStepAttempt).filter_by(task_id=task_id).all()
            assert len(attempts) == 1
            assert attempts[0].status == "succeeded"

        # Invalid merged runtime_params fail schema validation before recording TaskCallBinding.
        bad_lane = _lane(monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=6)
        bad_execution = bad_lane["execution"].model_copy(
            update={"allowed_capabilities": (custom_ref,)}
        )
        with TestSessionLocal() as db:
            bad_run = db.get(Run, bad_lane["run_id"])
            assert bad_run is not None
            bad_run.execution_configuration = bad_execution.model_dump_json()
            db.commit()
        bad_task_id = uuid.uuid5(bad_lane["session_id"], f"task:{bad_lane['message_id']}")
        bad_plan = TaskPlanV2(
            task_id=bad_task_id,
            revision=1,
            goal=goal,
            summary="Invalid runtime_params must fail validation before TaskCallBinding.",
            steps=(
                TaskStepV2(
                    id="bad_query_step",
                    title="Invalid runtime_params",
                    capability=custom_ref,
                    runtime_params={"limit": 999},
                    output_aliases=(),
                    completion_criteria=(),
                ),
            ),
        )
        bad_clients = SimpleNamespace(step_turn=step_turn, dispatch=dispatch_call)

        def bad_runtime_factory():
            return SessionRuntime(
                owner=SimpleNamespace(stop=lambda: False),
                claim=bad_lane["claim"],
                execution=bad_execution,
                model_config=model_config,
                session_factory=TestSessionLocal,
                clients=bad_clients,
                run_id=bad_lane["run_id"],
            )

        bad_plan_nodes = build_planning_nodes(runtime_factory=bad_runtime_factory)
        bad_exec_nodes = build_execution_nodes(runtime_factory=bad_runtime_factory)
        bad_entries = [
            {
                "id": str(uuid.uuid4()),
                "sequence": 0,
                "provenance": {
                    "kind": "message",
                    "record_id": str(bad_lane["message_id"]),
                    "run_id": str(bad_lane["run_id"]),
                },
                "message": {"role": "user", "content": goal},
            }
        ]
        bad_pub = bad_plan_nodes["publish_plan"](
            {"plan": json.loads(bad_plan.model_dump_json()), "task_id": str(bad_task_id)}
        )
        with pytest.raises(ProviderError) as invalid_args:
            bad_exec_nodes["task_step"](
                {
                    "entries": bad_entries,
                    "plan": bad_pub["plan"],
                    "task_cursor": bad_pub["task_cursor"],
                }
            )
        assert invalid_args.value.code == "invalid_request"
        with TestSessionLocal() as db:
            refreshed = db.get(TaskRecord, bad_task_id)
            bindings = json.loads(refreshed.call_bindings_json or "[]")
            assert not any(b.get("step_id") == "bad_query_step" for b in bindings)
    finally:
        unregister_tool_definition("custom_descriptor_query")
        unregister_tool_definition("decoy_unselected_tool")


def test_python_repair_does_not_overwrite_repaired_source_with_plan_runtime_params(
    monkeypatch, tmp_path
):
    """Regression for bac4d7d4: plan-pinned runtime_params['source'] must not lock
    or overwrite repaired python_execute source on subsequent repair attempts."""
    import json
    from types import SimpleNamespace

    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.execution.models import ToolOperation
    from src.openship.providers.contracts import (
        AdapterOptions,
        PinnedProviderConfig,
        ProviderCapabilities,
        ProviderTurnResult,
        RunLimits,
        RunModelConfig,
        ToolCall,
    )
    from src.openship.runs.models import Run
    from src.openship.runs.nodes.execution import build_nodes as build_execution_nodes
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
    from tests.conftest import TestSessionLocal
    from tests.test_v6_native_plan import _lane

    goal = "Inspect uploaded CSV schema."
    lane = _lane(monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=8)
    python_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=python_manifest.id,
        version=python_manifest.version,
        manifest_digest=python_manifest.manifest_digest,
    )
    execution = lane["execution"].model_copy(
        update={"allowed_capabilities": (python_ref,)}
    )
    with TestSessionLocal() as db:
        run = db.get(Run, lane["run_id"])
        assert run is not None
        run.execution_configuration = execution.model_dump_json()
        db.commit()

    broken_source = "p = Path(inputs['data'])\n"
    fixed_source = (
        "import os, json\n"
        "from pathlib import Path\n"
        "p = Path(os.environ['OPENSHIP_INPUT_DIR']) / 'data'\n"
        "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'inspection').write_text(json.dumps({'ok': True}))\n"
    )
    task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")
    plan = TaskPlanV2(
        task_id=task_id,
        revision=1,
        goal=goal,
        summary="Inspect CSV with python_execute.",
        steps=(
            TaskStepV2(
                id="inspect",
                title="Inspect CSV",
                capability=python_ref,
                runtime_params={
                    "source": broken_source,
                    "output_media": {"inspection": "application/json"},
                },
                output_aliases=("inspection",),
                completion_criteria=(),
            ),
        ),
    )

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
    captured_requests = []
    dispatched_args = []

    def step_turn(request):
        captured_requests.append(request)
        return ProviderTurnResult(
            text="",
            tool_calls=(
                ToolCall(
                    provider_call_id="call_repair_0",
                    name="python_execute",
                    arguments={
                        "source": fixed_source,
                        "input_ids": {},
                        "output_media": {},
                    },
                ),
            ),
            selected_profile_id="primary-fixture",
            finish_reason="tool_calls",
        )

    def dispatch_call(*, logical_call_id, ref, arguments, inputs, task_step_context=None):
        dispatched_args.append(dict(arguments))
        op_id = uuid.uuid4()
        with TestSessionLocal() as db:
            db.add(
                ToolOperation(
                    id=op_id,
                    run_id=lane["run_id"],
                    project_id=lane["project_id"],
                    conversation_id=lane["conversation_id"],
                    principal_id=lane["user_id"],
                    logical_call_id=logical_call_id,
                    capability_id=ref.id,
                    capability_version=ref.version,
                    manifest_digest=ref.manifest_digest,
                    arguments_json=json.dumps(arguments),
                    arguments_digest="d" * 64,
                    request_digest="e" * 64,
                    configuration_revision="1",
                    execution_bundle_digest="f" * 64,
                    status="succeeded",
                    result_json=json.dumps({"exit_code": 0, "outputs": {}}),
                    result_digest="1" * 64,
                )
            )
            db.commit()
        return {
            "operation_id": str(op_id),
            "status": "succeeded",
            "result": {"exit_code": 0, "outputs": {}},
        }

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
    clients = SimpleNamespace(step_turn=step_turn, dispatch=dispatch_call)

    def runtime_factory():
        return SessionRuntime(
            owner=SimpleNamespace(stop=lambda: False),
            claim=lane["claim"],
            execution=execution,
            model_config=model_config,
            session_factory=TestSessionLocal,
            clients=clients,
            run_id=lane["run_id"],
        )

    plan_nodes = build_planning_nodes(runtime_factory=runtime_factory)
    exec_nodes = build_execution_nodes(runtime_factory=runtime_factory)
    pub_out = plan_nodes["publish_plan"](
        {"plan": json.loads(plan.model_dump_json()), "task_id": str(task_id)}
    )
    with TestSessionLocal() as db:
        prior_op = ToolOperation(
            run_id=lane["run_id"],
            project_id=lane["project_id"],
            conversation_id=lane["conversation_id"],
            principal_id=lane["user_id"],
            logical_call_id="prior:0:call:0",
            capability_id="python_execute",
            capability_version=python_ref.version,
            manifest_digest=python_ref.manifest_digest,
            arguments_json=json.dumps({"source": broken_source, "output_media": {"inspection": "application/json"}}),
            arguments_digest="a" * 64,
            request_digest="b" * 64,
            configuration_revision="1",
            execution_bundle_digest="c" * 64,
            status="failed",
            error_code="python_exception",
        )
        db.add(prior_op)
        db.flush()
        db.add(
            TaskStepAttempt(
                task_id=task_id,
                run_id=lane["run_id"],
                plan_revision=1,
                step_id="inspect",
                ordinal=1,
                graph_version=6,
                status="failed",
                operation_id=prior_op.id,
            )
        )
        db.commit()

    repair_cursor = {
        **pub_out["task_cursor"],
        "repair_step_id": "inspect",
        "repair_diagnosis": "Use OPENSHIP_INPUT_DIR instead of undefined inputs.",
    }
    step_out = exec_nodes["task_step"](
        {"entries": entries, "plan": pub_out["plan"], "task_cursor": repair_cursor}
    )
    step_prompt = captured_requests[0].messages[-1].content
    prebound_lines = [
        line for line in step_prompt.splitlines() if "Pre-bound runtime parameters" in line
    ]
    assert len(prebound_lines) == 1
    assert '"source"' not in prebound_lines[0]
    assert broken_source not in step_prompt
    assert '"output_media":{"inspection":"application/json"}' in step_prompt

    step_args = json.loads(step_out["task_cursor"]["arguments_json"])
    assert step_args["source"] == fixed_source
    assert step_args["output_media"] == {"inspection": "application/json"}

    exec_nodes["dispatch"](
        {
            "entries": entries + step_out["entries"],
            "plan": pub_out["plan"],
            "task_cursor": step_out["task_cursor"],
        }
    )
    assert len(dispatched_args) == 1
    assert dispatched_args[0]["source"] == fixed_source
    assert dispatched_args[0]["output_media"] == {"inspection": "application/json"}


def test_task_step_retries_invalid_tool_arguments_and_fails_fast_on_runtime_params(
    monkeypatch, tmp_path
):
    """Invalid model tool arguments trigger bounded correction retries; invalid
    pinned runtime_params fail immediately without wasting model turns."""
    import json
    from types import SimpleNamespace

    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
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
    from src.openship.runs.models import Run
    from src.openship.runs.nodes.execution import build_nodes as build_execution_nodes
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.models import TaskRecord
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
    from tests.conftest import TestSessionLocal
    from tests.test_v6_native_plan import _lane

    python_manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=python_manifest.id,
        version=python_manifest.version,
        manifest_digest=python_manifest.manifest_digest,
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

    def _setup(goal: str, runtime_params: dict, scripted_args: list[dict]):
        lane = _lane(monkeypatch, tmp_path, with_upload=False, content=goal, max_model_turns=8)
        execution = lane["execution"].model_copy(
            update={"allowed_capabilities": (python_ref,)}
        )
        with TestSessionLocal() as db:
            run = db.get(Run, lane["run_id"])
            assert run is not None
            run.execution_configuration = execution.model_dump_json()
            db.commit()
        task_id = uuid.uuid5(lane["session_id"], f"task:{lane['message_id']}")
        plan = TaskPlanV2(
            task_id=task_id,
            revision=1,
            goal=goal,
            summary="Test tool schema correction",
            steps=(
                TaskStepV2(
                    id="chart",
                    title="Render chart",
                    capability=python_ref,
                    runtime_params=runtime_params,
                    output_aliases=(),
                    completion_criteria=(),
                ),
            ),
        )
        captured_requests = []

        def step_turn(request):
            idx = len(captured_requests)
            captured_requests.append(request)
            args = scripted_args[min(idx, len(scripted_args) - 1)]
            return ProviderTurnResult(
                text="",
                tool_calls=(
                    ToolCall(
                        provider_call_id=f"call_corr_{idx}",
                        name="python_execute",
                        arguments=args,
                    ),
                ),
                selected_profile_id="primary-fixture",
                finish_reason="tool_calls",
            )

        clients = SimpleNamespace(step_turn=step_turn)

        def runtime_factory():
            return SessionRuntime(
                owner=SimpleNamespace(stop=lambda: False),
                claim=lane["claim"],
                execution=execution,
                model_config=model_config,
                session_factory=TestSessionLocal,
                clients=clients,
                run_id=lane["run_id"],
            )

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
        pub = build_planning_nodes(runtime_factory=runtime_factory)["publish_plan"](
            {"plan": json.loads(plan.model_dump_json()), "task_id": str(task_id)}
        )
        exec_nodes = build_execution_nodes(
            runtime_factory=runtime_factory, corrections=2
        )
        return task_id, entries, pub, exec_nodes, captured_requests

    # 1) Model emits bad output_media first, then corrects on retry.
    t1, e1, p1, ex1, reqs1 = _setup(
        "Create chart",
        {},
        [
            {"source": "print(1)", "output_media": {"chart_py": "text/x-python"}},
            {"source": "print(1)", "output_media": {"chart_png": "image/png"}},
        ],
    )
    out1 = ex1["task_step"]({"entries": e1, "plan": p1["plan"], "task_cursor": p1["task_cursor"]})
    assert len(reqs1) == 2
    assert "output_media" in reqs1[1].messages[-1].content
    assert "image/png" in reqs1[1].messages[-1].content
    assert json.loads(out1["task_cursor"]["arguments_json"])["output_media"] == {
        "chart_png": "image/png"
    }
    with TestSessionLocal() as db:
        bindings = json.loads(db.get(TaskRecord, t1).call_bindings_json or "[]")
        assert len(bindings) == 1

    # 2) Exhausted corrections raise invalid_request with detail and record no binding.
    t2, e2, p2, ex2, reqs2 = _setup(
        "Create chart exhaust",
        {},
        [{"source": "print(1)", "output_media": {"chart_py": "text/x-python"}}],
    )
    with pytest.raises(ProviderError) as err2:
        ex2["task_step"]({"entries": e2, "plan": p2["plan"], "task_cursor": p2["task_cursor"]})
    assert err2.value.code == "invalid_request"
    assert "output_media" in err2.value.safe_message
    assert len(reqs2) == 3
    with TestSessionLocal() as db:
        bindings = json.loads(db.get(TaskRecord, t2).call_bindings_json or "[]")
        assert bindings == []

    # 3) Plan-pinned invalid runtime_params fail immediately without correction turns.
    t3, e3, p3, ex3, reqs3 = _setup(
        "Pinned bad runtime_params",
        {"source_id": "not-a-uuid"},
        [{"input_ids": {}, "output_media": {}}],
    )
    with pytest.raises(ProviderError) as err3:
        ex3["task_step"]({"entries": e3, "plan": p3["plan"], "task_cursor": p3["task_cursor"]})
    assert err3.value.code == "invalid_request"
    assert "source_id" in err3.value.safe_message
    assert len(reqs3) == 1
    with TestSessionLocal() as db:
        bindings = json.loads(db.get(TaskRecord, t3).call_bindings_json or "[]")
        assert bindings == []

