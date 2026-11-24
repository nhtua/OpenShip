"""§4.3's initial stage context: real admitted records, one rendered catalog.

Task 2 implements the immutable input receipt and the citation catalog every
stage shares: the planning stage reads the SAME admitted message and upload
identities the interpretation stage saw, renders the same tokens, and the
receipt is committed once so a replay re-reads it instead of re-deriving.
Synthetic catalogs are not allowed here - the identities come from the real
admission doors the connected fixture drives.
"""

from __future__ import annotations

import hashlib
import uuid

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.runs.models import Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

WAGES_CSV = "city,wage\nAlder,10\nBirch,20\nCedar,30\nDogwood,40\nElm,50\nFir,60\n"


def test_initial_catalog_uses_real_admitted_upload_and_same_prompt_tokens(
    client, authorized_client, monkeypatch, tmp_path
):
    """The planning catalog names the real admitted upload and message only."""
    from src.openship.runs.sessions.evidence import (
        build_stage_catalog,
        commit_stage_input,
        load_stage_input,
        render_stage_prompt,
    )
    from src.openship.runs.sessions.stages import StageKey

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    conversation_id = journey.create_conversation(title="Catalog")
    artifact_id = uuid.UUID(journey.upload_csv("wages.csv", WAGES_CSV))
    submitted = journey.submit("Compute the mean wage and write result.json")
    assert submitted["status_code"] == 202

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
            .one()
        )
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

    # One catalog renders one prompt surface: interpretation and planning share
    # the same citation tokens, not two derivations of the admitted records.
    interpretation = render_stage_prompt(catalog, purpose="interpretation")
    planning = render_stage_prompt(catalog, purpose="draft_plan")
    assert interpretation.citation_tokens == planning.citation_tokens

    # The shared citation door: every token the surface names resolves against
    # the receipt, and a token the receipt never carried is refused - the same
    # refusal both stages answer to, so neither can cite beyond this admission.
    from src.openship.runs.sessions.evidence import (
        EvidenceReferenceError,
        require_citations,
    )

    assert catalog.message_refs[0].text == message.content
    resolved = require_citations(catalog, interpretation.citation_tokens)
    assert [ref.kind for ref in resolved] == ["message", "artifact"]
    import pytest

    with pytest.raises(EvidenceReferenceError):
        require_citations(
            catalog,
            (f"message:{uuid.UUID(int=0)}",),
        )

    key = StageKey(
        session_id=session.id,
        epoch=session.epoch,
        run_id=run.id,
        purpose="draft_plan",
        plan_revision=1,
        step_id="draft_plan",
        attempt=1,
        input_digest=hashlib.sha256(b"catalog").hexdigest(),
        evidence_digest=hashlib.sha256(b"catalog").hexdigest(),
        model_binding="primary:1:model",
    )
    with TestSessionLocal() as db:
        commit_stage_input(db, key=key, receipt=catalog)
        db.commit()
        replayed = load_stage_input(db, key)
    assert replayed == catalog
