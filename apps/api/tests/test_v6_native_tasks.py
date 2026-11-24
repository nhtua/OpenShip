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
    journey.enable_sandbox(outputs={"result.json": b'{"mean": 35.0}'})
    conversation_id = journey.create_conversation(title="Stages")
    artifact_id = uuid.UUID(journey.upload_csv("wages.csv", WAGES_CSV))
    journey.set_agent_mode("auto")
    assert journey.submit("Compute the mean wage and write result.json")["status_code"] == 202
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
    assert len(catalog.artifact_refs) == 1
    named = catalog.artifact_refs[0]
    assert named.id == artifact.id
    assert named.sha256 == artifact.sha256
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
    assert len(inputs) == 1
    with TestSessionLocal() as db:
        replayed = load_stage_input(db, ref=inputs[0].stage_key)
    assert replayed is not None
    # The replayed receipt names exactly this turn's admitted records, and
    # its evidence digest is its own receipt - the door planning replays
    # through checks these against the admission it reads at that moment.
    assert replayed.catalog.admitted_message_ids == catalog.admitted_message_ids
    assert [
        (ref.id, ref.sha256) for ref in replayed.catalog.artifact_refs
    ] == [(ref.id, ref.sha256) for ref in catalog.artifact_refs]
    assert replayed.evidence_digest == replayed.catalog.digest

    # Committed-result evidence: the operation this run published lands in
    # the catalog a later stage would read, named by its result digest.
    operations = (
        db.query(ToolOperation)
        .filter_by(run_id=run.id)
        .filter(ToolOperation.status == "succeeded")
        .all()
    )
    assert len(operations) == 1
    assert len(catalog.result_refs) == 1
    result = catalog.result_refs[0]
    assert result.kind == "operation"
    assert result.id == operations[0].id
    assert result.sha256 == operations[0].result_digest
    assert result.availability == "inspected"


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
    assert journey.submit("Compute the mean wage and write result.json")["status_code"] == 202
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
