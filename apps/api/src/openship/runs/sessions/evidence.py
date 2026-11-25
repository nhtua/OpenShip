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
import re
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from ...artifacts.models import Artifact
from ...capabilities.contracts import FrozenModel
from ...chat.models import Message
from ...execution.models import ToolOperation
from ..tasks.v6_contracts import ExecutionConfigV6
from .models import ConversationSession


class EvidenceReferenceError(ValueError):
    """A stage asked for evidence this scope's admission did not land."""


#: The only token shapes this catalog can name, as they appear inside prose.
#: A stage's answer is free text, so what it cited is decided by these shapes:
#: a capability name, a bare UUID or a truncated digest matches nothing here.
_TOKEN_PATTERNS = (
    re.compile(r"message:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
    re.compile(
        r"(?:artifact|operation|report):[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        r":[0-9a-f]{64}"
    ),
)


class EvidenceRef(FrozenModel):
    """One admitted record a stage may cite: a message, an artifact or a result.

    A message ref carries the text the admission landed, so every stage binds
    its goal and its reviewed checks to the request the user actually approved
    - not to a restatement the model invented. An artifact ref carries its
    stored digest and the name the upload door recorded, so an input name
    resolves to one admitted identity instead of a positional pairing. An
    operation ref names a committed result: the operation record's identity
    and its result digest, so a later stage can reuse what an earlier one
    already published instead of paying for it again. ``availability`` says
    how far this stage checked the record: ``inspected`` cross-checked the
    durable bytes, ``metadata`` names the identity only, ``missing`` marks
    a record this scope admitted but can no longer read.
    """

    kind: Literal["message", "artifact", "operation", "report"]
    id: UUID
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0)
    media_type: str | None = Field(default=None, max_length=64)
    display_name: str | None = Field(default=None, max_length=255)
    text: str | None = Field(default=None, max_length=8_000)
    availability: Literal["metadata", "inspected", "missing"] = "inspected"
    operation_id: UUID | None = None

    @model_validator(mode="after")
    def _artifact_identity(self):
        if self.kind == "artifact" and self.sha256 is None:
            raise ValueError("an artifact citation names its stored digest")
        if self.kind == "message" and self.text is None:
            raise ValueError("a message citation names the text its admission landed")
        if self.kind == "operation" and (
            self.sha256 is None or self.operation_id is None
        ):
            raise ValueError("an operation citation names its result digest and its record")
        return self

    @property
    def token(self) -> str:
        """The one citation token this record carries, in its kind's shape.

        The prompt surface and the validator share this door: a stage prompt
        renders exactly these tokens, and a stage answer may only cite them.
        A capability name or a bare UUID is never a token - the shapes below
        are the only ones this catalog can name.
        """

        if self.kind == "message":
            return f"message:{self.id}"
        return f"{self.kind}:{self.id}:{self.sha256}"


class EvidenceCatalog(FrozenModel):
    """The immutable receipt of what one stage's scope admitted.

    ``result_refs`` carry the committed-result evidence: the outputs the
    operations this run already committed published. A later stage's receipt
    therefore names the results an earlier one landed - the writer→executor→
    verifier journey can reuse them - and never a model-named identity.
    """

    session_id: UUID
    run_id: UUID
    admitted_message_ids: tuple[UUID, ...] = ()
    message_refs: tuple[EvidenceRef, ...] = ()
    artifact_refs: tuple[EvidenceRef, ...] = ()
    result_refs: tuple[EvidenceRef, ...] = ()
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _receipt_identity(self):
        if self.digest != _catalog_digest(
            self.model_dump(mode="json", exclude={"digest"})
        ):
            raise ValueError("the catalog digest does not name its own contents")
        if tuple(ref.id for ref in self.message_refs) != tuple(
            self.admitted_message_ids
        ):
            raise ValueError("the message receipt must name every admitted message")
        if any(ref.kind != "message" for ref in self.message_refs):
            raise ValueError("the message receipt carries only message records")
        if any(ref.kind != "artifact" for ref in self.artifact_refs):
            raise ValueError("the artifact receipt carries only artifact records")
        if any(ref.kind not in ("operation", "report") for ref in self.result_refs):
            raise ValueError("the result receipt carries only committed result records")
        return self

    @property
    def refs(self) -> tuple[EvidenceRef, ...]:
        """Every record this receipt admitted, in one ordered surface."""

        return (*self.message_refs, *self.artifact_refs, *self.result_refs)

    def require(self, token: str, *, inspected: bool = False) -> EvidenceRef:
        """Resolve one citation token against this receipt, or refuse.

        The token a stage prompt rendered is the token its validator admits:
        an unknown, malformed, foreign or changed-digest token never resolves,
        and a capability name or bare UUID is not a token this catalog can
        name. ``inspected=True`` asks the stronger question - the stage claims
        the record's BYTES prove it - so a metadata-only or missing record
        refuses there while still resolving as plain evidence.
        """

        named = {ref.token: ref for ref in self.refs}
        ref = named.get(token)
        if ref is None:
            raise EvidenceReferenceError("citation_not_admitted")
        if inspected and ref.availability != "inspected":
            raise EvidenceReferenceError("citation_not_inspected")
        return ref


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
        "message_refs": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in payload["message_refs"]
        ],
        "artifact_refs": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in payload["artifact_refs"]
        ],
        "result_refs": [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in payload["result_refs"]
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
    admitted = tuple(sorted(messages, key=lambda item: str(item.id)))
    admitted_message_ids = tuple(str(item.id) for item in admitted)
    if not admitted_message_ids:
        raise EvidenceReferenceError("admitted_message_missing")

    refs: list[EvidenceRef] = []
    selected_ids: set[UUID] = set()
    for artifact_ref in execution.selected_artifacts:
        row = db.get(Artifact, artifact_ref.id)
        if (
            row is None
            or row.status != "ready"
            or row.sha256 != artifact_ref.sha256
            or row.size_bytes != artifact_ref.size_bytes
        ):
            raise EvidenceReferenceError("admitted_artifact_unreadable")
        selected_ids.add(row.id)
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
    # Earlier-task artifacts are shared CONTEXT, never inherited authority:
    # the admission pinned their identities into this run's snapshot, and this
    # door cross-checks each against the durable row. A record whose stored
    # bytes still prove the row's identity is ``inspected`` - a later stage may
    # cite what it can actually read - while a row that lost its bytes stays
    # ``metadata``: naming a chart's existence is never proof its bytes were
    # inspected, and a foreign or drifted identity refuses outright.
    from ..tasks.verification import _stored_bytes

    for artifact in execution.conversation_artifacts:
        if artifact.id in selected_ids:
            continue
        row = db.get(Artifact, artifact.id)
        if (
            row is None
            or row.status != "ready"
            or row.sha256 != artifact.sha256
            or row.size_bytes != artifact.size_bytes
        ):
            raise EvidenceReferenceError("conversation_artifact_unreadable")
        refs.append(
            EvidenceRef(
                kind="artifact",
                id=row.id,
                sha256=row.sha256,
                size_bytes=row.size_bytes,
                media_type=row.media_type,
                display_name=row.display_name,
                availability="inspected" if _stored_bytes(row) is not None else "metadata",
            )
        )
    message_refs = tuple(
        EvidenceRef(kind="message", id=item.id, text=item.content)
        for item in admitted
    )
    # Committed-result evidence: the outputs the operations this run already
    # committed published. A later stage's receipt therefore names the results
    # an earlier one landed - the writer→executor→verifier journey reuses them
    # - and never a model-named identity. The operation's result digest is the
    # token; the output bytes are cross-checked when readable, and a record
    # this scope admitted but can no longer read stays ``metadata``.
    result_refs: list[EvidenceRef] = []
    for operation in sorted(
        db.query(ToolOperation).filter(ToolOperation.run_id == run_id).all(),
        key=lambda item: str(item.id),
    ):
        if operation.status != "succeeded" or not operation.result_digest:
            continue
        output_ids = json.loads(operation.output_artifact_ids or "[]")
        if not output_ids:
            continue
        # ``inspected`` means the bytes are really there and still prove the
        # row's identity: the maintained reader rehashes what the store hands
        # back, so a ready row whose bytes were swapped in, truncated or lost
        # stays ``metadata`` - a later stage never cites bytes it cannot read.
        from ..tasks.verification import _stored_bytes

        readable = all(
            (row := db.get(Artifact, UUID(item))) is not None
            and row.status == "ready"
            and _stored_bytes(row) is not None
            for item in output_ids
        )
        result_refs.append(
            EvidenceRef(
                kind="operation",
                id=operation.id,
                sha256=operation.result_digest,
                availability="inspected" if readable else "metadata",
                operation_id=operation.id,
            )
        )
    payload = {
        "session_id": session_id,
        "run_id": run_id,
        "admitted_message_ids": tuple(UUID(item) for item in admitted_message_ids),
        "message_refs": message_refs,
        "artifact_refs": tuple(sorted(refs, key=lambda item: (str(item.id), item.kind))),
        "result_refs": tuple(result_refs),
    }
    return EvidenceCatalog(
        **payload,
        digest=_catalog_digest(payload),
    )


def read_inspected_evidence(
    db,
    catalog: EvidenceCatalog,
    *,
    max_bytes_per_ref: int = 512,
    max_refs: int = 8,
) -> dict[str, bytes]:
    """Read a bounded projection of the evidence this receipt actually inspected.

    This is the answer stage's read path: a stage that claims a record's bytes
    prove something is shown exactly the bytes the store hands back, and only
    for records the receipt already marked ``inspected``. The store's own door
    rehashes what it reads, so bytes swapped in after publication never reach a
    stage - the receipt's identity is revalidated here, and a record that no
    longer proves it is refused rather than quietly projected.

    The projection is bounded on both sides (per record and per read) so a
    stage's question stays inside its context budget: a stage that needs more
    than this window asks for a narrower record, never for a bigger prompt.
    """

    from ..tasks.verification import _stored_bytes

    projection: dict[str, bytes] = {}
    for ref in catalog.refs:
        if ref.availability != "inspected" or ref.kind == "message":
            continue
        if len(projection) >= max_refs:
            break
        data: bytes | None = None
        if ref.kind == "artifact":
            row = db.get(Artifact, ref.id)
            if row is None or row.status != "ready" or row.sha256 != ref.sha256:
                raise EvidenceReferenceError("inspected_evidence_drifted")
            data = _stored_bytes(row)
        else:
            operation = db.get(ToolOperation, ref.operation_id)
            if operation is None or operation.status != "succeeded":
                raise EvidenceReferenceError("inspected_evidence_drifted")
            outputs = json.loads(operation.output_artifact_ids or "[]")
            if not outputs:
                raise EvidenceReferenceError("inspected_evidence_drifted")
            row = db.get(Artifact, UUID(outputs[0]))
            if row is None or row.status != "ready":
                raise EvidenceReferenceError("inspected_evidence_drifted")
            data = _stored_bytes(row)
        if data is None:
            raise EvidenceReferenceError("inspected_evidence_unreadable")
        projection[ref.token] = data[:max_bytes_per_ref]
    return projection


def render_stage_prompt(
    catalog: EvidenceCatalog,
    *,
    purpose: str,
    excerpts: dict[str, bytes] | None = None,
) -> StagePrompt:
    """One catalog renders one citation surface: the same tokens every stage sees.

    Interpretation and planning cite the admitted records identically; only the
    stage's own question differs, and that question belongs to the stage, not
    to the evidence. Each line also names how far this stage checked the record
    - ``[inspected]``, ``[metadata]`` or ``[missing]`` - so a stage can never
    claim it read bytes the receipt says it only named. When the caller hands
    over the bounded projection this door read (see :func:`read_inspected_evidence`),
    the record's line carries the actual bytes: the answer is shown the evidence
    it may cite, not only the identity of evidence it may cite. A record the
    projection window never reached stays named as ``metadata`` even when the
    receipt inspected it, and an excerpt cut at the projection bound says
    ``[truncated]`` - the markers describe what the provider was actually given,
    never what a wider read could have shown.
    """

    tokens: list[str] = [ref.token for ref in catalog.refs]
    lines: list[str] = []
    for ref in catalog.refs:
        data = (excerpts or {}).get(ref.token)
        if data is None:
            # A record the projection never carried is named, not read: past
            # the projection window an inspected identity still renders as
            # metadata, so the prompt never claims bytes the provider was not
            # actually given.
            availability = (
                "metadata"
                if excerpts is not None and ref.availability == "inspected"
                else ref.availability
            )
            line = f"{ref.token} [{availability}]"
        else:
            line = f"{ref.token} [inspected] bytes read: {data.decode('utf-8', errors='replace')}"
            if ref.size_bytes is not None and len(data) < ref.size_bytes:
                line += " [truncated]"
        lines.append(line)
    surface = "\n".join(
        (
            f"Stage: {purpose}.",
            (
                "Cite only these admitted records (inspected=read bytes, "
                "metadata=named only, missing=unreadable):"
            ),
            *lines,
        )
    )
    return StagePrompt(purpose=purpose, citation_tokens=tuple(tokens), prompt=surface)


def require_citations(catalog: EvidenceCatalog, tokens: tuple[str, ...]) -> tuple[EvidenceRef, ...]:
    """Validate the citation tokens one stage's answer named against this receipt.

    Interpretation and planning share this door: a token the admitted records
    do not carry is refused, so a stage can never cite evidence this scope's
    admission did not land. The resolution is the catalog's own :meth:`require`
    - one door, so the prompt surface and the validator can never drift apart.
    """

    return tuple(catalog.require(token) for token in tokens)


def cited_tokens(text: str) -> tuple[str, ...]:
    """Every catalog-shaped citation token one free-text answer named.

    A stage's answer is prose, so the question of what it cited is a question
    about shapes: only the token shapes this catalog can name count, and a
    capability name, a bare UUID or a drifted digest is not one of them. What
    comes back is handed straight to :func:`require_citations`, so a token the
    stage invented is refused by the same door the prompt was rendered from.
    """

    found: list[str] = []
    for pattern in _TOKEN_PATTERNS:
        for token in pattern.findall(text):
            if token not in found:
                found.append(token)
    return tuple(found)



