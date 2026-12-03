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
