"""The one admitted-record receipt and citation catalog every v6 stage shares.

Planning and interpretation must see the same admitted message and upload
identities, not two derivations that can drift. This module owns that shared
surface: the receipt names the records real admission landed, the catalog
renders the citation tokens a stage prompt carries, and the receipt is
committed once under the maintained stage identity so a replay re-reads the
same bytes instead of re-deriving them.

Nothing here invents evidence: an identity this scope's admission did not land
is refused, and a stage that cannot name its evidence abstains rather than
guessing.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from ...artifacts.models import Artifact
from ...capabilities.contracts import FrozenModel
from ...chat.models import Message
from ..tasks.v6_contracts import ExecutionConfigV6
from .models import ConversationSession
from .stages import StageKey, StageResult, commit_stage_result, load_committed_stage


class EvidenceReferenceError(ValueError):
    """A stage asked for evidence this scope's admission did not land."""


class EvidenceRef(FrozenModel):
    """One admitted record a stage may cite: a message or an artifact."""

    kind: Literal["message", "artifact"]
    id: UUID
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0)
    media_type: str | None = Field(default=None, max_length=64)
    display_name: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _artifact_identity(self):
        if self.kind == "artifact" and self.sha256 is None:
            raise ValueError("an artifact citation names its stored digest")
        return self


class EvidenceCatalog(FrozenModel):
    """The immutable receipt of what one stage's scope admitted."""

    session_id: UUID
    run_id: UUID
    admitted_message_ids: tuple[UUID, ...] = ()
    artifact_refs: tuple[EvidenceRef, ...] = ()
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _self_digest(self):
        if self.digest != _catalog_digest(self.model_dump(mode="json", exclude={"digest"})):
            raise ValueError("the catalog digest does not name its own contents")
        return self


class StagePrompt(FrozenModel):
    """What one catalog renders for one stage purpose: tokens and the surface."""

    purpose: str
    citation_tokens: tuple[str, ...] = ()
    prompt: str = ""


def _catalog_digest(payload: dict) -> str:
    """Canonical bytes of a catalog's fields, without its own digest."""

    encoded = {
        "session_id": str(payload["session_id"]),
        "run_id": str(payload["run_id"]),
        "admitted_message_ids": [str(item) for item in payload["admitted_message_ids"]],
        "artifact_refs": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in payload["artifact_refs"]
        ],
    }
    return hashlib.sha256(
        json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def build_stage_catalog(
    db,
    *,
    session_id: UUID,
    run_id: UUID,
    execution: ExecutionConfigV6,
) -> EvidenceCatalog:
    """Name the records this run's admission landed, read from durable rows.

    The messages are the ones this run admitted; the artifacts are the ones
    admission pinned into the run's execution snapshot, each cross-checked
    against its durable record so a catalog can never cite bytes the ledger
    does not hold.
    """
    session = db.get(ConversationSession, session_id)
    if session is None:
        raise EvidenceReferenceError("session_unknown")
    messages = (
        db.query(Message)
        .filter(
            Message.run_id == run_id,
            Message.role == "user",
        )
        .all()
    )
    admitted_message_ids = tuple(sorted(str(item.id) for item in messages))
    if not admitted_message_ids:
        raise EvidenceReferenceError("admitted_message_missing")

    refs: list[EvidenceRef] = []
    for artifact_ref in execution.selected_artifacts:
        row = db.get(Artifact, artifact_ref.id)
        if (
            row is None
            or row.status != "ready"
            or row.sha256 != artifact_ref.sha256
            or row.size_bytes != artifact_ref.size_bytes
        ):
            raise EvidenceReferenceError("admitted_artifact_unreadable")
        refs.append(
            EvidenceRef(
                kind="artifact",
                id=row.id,
                sha256=row.sha256,
                size_bytes=row.size_bytes,
                media_type=row.media_type,
                display_name=row.display_name,
            )
        )
    payload = {
        "session_id": session_id,
        "run_id": run_id,
        "admitted_message_ids": tuple(UUID(item) for item in admitted_message_ids),
        "artifact_refs": tuple(sorted(refs, key=lambda item: (str(item.id), item.kind))),
    }
    return EvidenceCatalog(
        **payload,
        digest=_catalog_digest(payload),
    )


def render_stage_prompt(catalog: EvidenceCatalog, *, purpose: str) -> StagePrompt:
    """One catalog renders one citation surface: the same tokens every stage sees.

    Interpretation and planning cite the admitted records identically; only the
    stage's own question differs, and that question belongs to the stage, not
    to the evidence.
    """
    tokens: list[str] = [f"message:{item}" for item in catalog.admitted_message_ids]
    tokens.extend(
        f"artifact:{item.id}:{item.sha256}"
        for item in catalog.artifact_refs
        if item.sha256 is not None
    )
    surface = "\n".join(
        (
            f"Stage: {purpose}.",
            "Cite only these admitted records:",
            *tokens,
        )
    )
    return StagePrompt(purpose=purpose, citation_tokens=tuple(tokens), prompt=surface)


def commit_stage_input(db, *, key: StageKey, receipt: EvidenceCatalog) -> EvidenceCatalog:
    """Commit the receipt once under the maintained stage identity."""
    stored = commit_stage_result(
        db,
        key=key,
        result=StageResult(payload=json.loads(receipt.model_dump_json()), references={}),
    )
    replayed = EvidenceCatalog.model_validate_json(json.dumps(stored.payload))
    if replayed != receipt:
        raise EvidenceReferenceError("stage_input_conflict")
    return replayed


def load_stage_input(db, key: StageKey) -> EvidenceCatalog | None:
    """Re-read the committed receipt, or answer that this stage has not committed one."""
    stored = load_committed_stage(db, key)
    if stored is None:
        return None
    return EvidenceCatalog.model_validate_json(json.dumps(stored.payload))
