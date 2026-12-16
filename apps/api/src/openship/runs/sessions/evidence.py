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
from datetime import UTC
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import and_, or_

from ...artifacts.models import Artifact
from ...capabilities.contracts import FrozenModel
from ...chat.models import Message
from ...execution.models import ToolOperation
from ..models import Run
from ..tasks.models import TaskStepAttempt
from ..tasks.v6_contracts import ExecutionConfigV6
from ..tasks.v6_state import task_for_run
from .models import ConversationSession


class EvidenceReferenceError(ValueError):
    """A stage asked for evidence this scope's admission did not land."""


_ZERO_SHA256 = "0" * 64


#: The only token shapes this catalog can name, as they appear inside prose.
#: A stage's answer is free text, so what it cited is decided by these shapes:
#: a capability name, a bare UUID or a truncated digest matches nothing here.
_MESSAGE_UUID_PATTERN = r"message:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_TOKEN_PATTERNS = (
    re.compile(_MESSAGE_UUID_PATTERN),
    re.compile(
        r"(?:artifact|operation|report):[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        r":[0-9a-f]{64}"
    ),
)
_MESSAGE_CITATION_RE = re.compile(
    rf"[ \t]*(?:(?:【|\[|\()[ \t]*{_MESSAGE_UUID_PATTERN}"
    rf"(?:[ \t]*[,;、][ \t]*{_MESSAGE_UUID_PATTERN})*[ \t]*(?:】|\]|\))"
    rf"|{_MESSAGE_UUID_PATTERN})[ \t]*",
    re.IGNORECASE,
)


def strip_message_citations(text: str) -> str:
    """Remove internal ``message:<uuid>`` citation tags from user-facing prose."""
    if "message:" not in text.lower():
        return text

    def _replace(match: re.Match[str]) -> str:
        start, end = match.span()
        before = text[start - 1] if start > 0 else ""
        after = text[end] if end < len(text) else ""
        if (
            before
            and after
            and not before.isspace()
            and not after.isspace()
            and after not in ".,!?;:)]}）】"
        ):
            return " "
        return ""

    return _MESSAGE_CITATION_RE.sub(_replace, text).strip()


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
    a record this scope admitted but can no longer read. ``inspected`` is
    stamped ONLY by the byte door, after the stored bytes were actually read
    and rehashed against the recorded digest - a record whose bytes are
    missing, unreadable or tampered is never more than ``metadata``.
    """

    kind: Literal["message", "artifact", "operation", "report"]
    id: UUID
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0)
    media_type: str | None = Field(default=None, max_length=64)
    display_name: str | None = Field(default=None, max_length=255)
    text: str | None = Field(default=None, max_length=8_000)
    availability: Literal["metadata", "inspected", "missing"] = "metadata"
    operation_id: UUID | None = None

    @model_validator(mode="after")
    def _artifact_identity(self):
        if self.kind in ("artifact", "report") and self.sha256 is None:
            raise ValueError("an artifact or report citation names its stored digest")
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

    def stamp_inspection(self, verified_tokens: frozenset[str]) -> EvidenceCatalog:
        """Stamp the records whose bytes the outside-session byte door vouched.

        Only the byte half - run with no SQLAlchemy session open - may call
        this: a record becomes ``inspected`` only when its stored bytes were
        actually read through the store and rehashed against the recorded
        digest, so ``verified_tokens`` is exactly the set that half vouched
        for. A record whose bytes are missing, unreadable or tampered keeps
        its ``metadata`` name and refuses ``require(..., inspected=True)``.
        """

        def stamp(ref: EvidenceRef) -> EvidenceRef:
            if ref.kind != "message" and ref.token in verified_tokens:
                return ref.model_copy(update={"availability": "inspected"})
            return ref

        payload = {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "admitted_message_ids": self.admitted_message_ids,
            "message_refs": tuple(stamp(ref) for ref in self.message_refs),
            "artifact_refs": tuple(stamp(ref) for ref in self.artifact_refs),
            "result_refs": tuple(stamp(ref) for ref in self.result_refs),
        }
        return EvidenceCatalog(**payload, digest=_catalog_digest(payload))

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


def resolve_catalog_pointers(
    db,
    *,
    session_id: UUID,
    run_id: UUID,
    execution: ExecutionConfigV6,
) -> tuple[tuple[Message, ...], list[tuple[str, ...]], list[tuple[str, ...]], tuple[EvidenceRef, ...]]:
    """The read session's half of the catalog: identities and pointers only.

    This door queries the durable rows - the admitted messages, the artifact
    rows behind the admission's pinned identities, the committed operations -
    and cross-checks each pinned identity against its row (status, digest,
    size). It reads NO bytes: what a record's bytes prove is decided by the
    byte doors, over the store and outside any session. The pointers it hands
    out are plain values, so the read session can close right here and the
    catalog itself is finished with no transaction open.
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
    if not messages:
        # A successor or resumed waiting run carries no fresh primary message
        # of its own: its evidence is the origin episode's admitted messages,
        # resolved through the task lineage (``TaskRunBinding`` -> the task's
        # own origin run) instead of crashing on a missing run-local row.
        task = task_for_run(db, run_id)
        origin_run_id = task.run_id if task is not None and task.run_id != run_id else None
        if origin_run_id is not None:
            messages = (
                db.query(Message)
                .filter(
                    Message.run_id == origin_run_id,
                    Message.role == "user",
                )
                .all()
            )
    admitted = tuple(sorted(messages, key=lambda item: str(item.id)))
    if not admitted:
        raise EvidenceReferenceError("admitted_message_missing")

    conversation_ops = sorted(
        db.query(ToolOperation)
        .join(Run, Run.id == ToolOperation.run_id)
        .filter(
            ToolOperation.conversation_id == session.conversation_id,
            Run.conversation_id == session.conversation_id,
            or_(
                ToolOperation.status == "succeeded",
                Run.session_id == session_id,
                Run.session_id.is_(None),
            ),
        )
        .all(),
        key=lambda item: str(item.id),
    )
    diagnostic_attempts = (
        db.query(
            TaskStepAttempt.diagnostic_artifact_id,
            TaskStepAttempt.diagnostic_digest,
            TaskStepAttempt.operation_id,
        )
        .join(Run, Run.id == TaskStepAttempt.run_id)
        .filter(
            Run.conversation_id == session.conversation_id,
            or_(Run.session_id == session_id, Run.session_id.is_(None)),
            TaskStepAttempt.diagnostic_artifact_id.is_not(None),
        )
        .all()
    )
    failed_op_ids = {op.id for op in conversation_ops if op.status == "failed"}
    attempt_diag_ids = {row[0] for row in diagnostic_attempts if row[0] is not None}
    diag_clauses = []
    if attempt_diag_ids:
        diag_clauses.append(Artifact.id.in_(attempt_diag_ids))
    if failed_op_ids:
        diag_clauses.append(
            and_(
                Artifact.originating_operation_id.in_(failed_op_ids),
                Artifact.display_name.like("python-report-%.json"),
            )
        )
    diagnostic_rows = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == session.conversation_id,
            Artifact.status != "staging",
            Artifact.sha256 != _ZERO_SHA256,
            or_(*diag_clauses),
        )
        .all()
        if diag_clauses
        else []
    )
    diagnostic_ids = {row.id for row in diagnostic_rows} | attempt_diag_ids

    selected: list[tuple[str, ...]] = []
    for artifact_ref in execution.selected_artifacts:
        row = db.get(Artifact, artifact_ref.id)
        if (
            row is None
            or row.conversation_id != session.conversation_id
            or row.status != "ready"
            or row.sha256 != artifact_ref.sha256
            or row.size_bytes != artifact_ref.size_bytes
        ):
            raise EvidenceReferenceError("admitted_artifact_unreadable")
        selected.append(
            (
                str(row.id),
                row.sha256,
                str(row.size_bytes),
                row.media_type,
                row.display_name,
                row.relative_storage_key,
                "metadata",
            )
        )
    # Earlier-task artifacts are shared CONTEXT, never inherited authority:
    # the admission pinned their identities into this run's snapshot, and this
    # door cross-checks each against the durable row. A drifted identity
    # refuses outright; a historical row that is missing or no longer ready
    # stays named as ``missing`` rather than aborting the stage.
    selected_ids = {item[0] for item in selected}
    selected_uuids = {ref.id for ref in execution.selected_artifacts}
    conversation: list[tuple[str, ...]] = []
    for artifact in execution.conversation_artifacts:
        if str(artifact.id) in selected_ids or artifact.id in diagnostic_ids:
            continue
        row = db.get(Artifact, artifact.id)
        if row is not None and row.conversation_id != session.conversation_id:
            raise EvidenceReferenceError("conversation_artifact_unreadable")
        if row is not None and row.status == "ready":
            if (
                row.sha256 != artifact.sha256
                or row.size_bytes != artifact.size_bytes
            ):
                raise EvidenceReferenceError("conversation_artifact_unreadable")
            conversation.append(
                (
                    str(row.id),
                    row.sha256,
                    str(row.size_bytes),
                    row.media_type,
                    row.display_name,
                    row.relative_storage_key,
                    "metadata",
                )
            )
        else:
            conversation.append(
                (
                    str(artifact.id),
                    artifact.sha256,
                    str(artifact.size_bytes),
                    artifact.media_type,
                    artifact.name,
                    "",
                    "missing",
                )
            )

    conversation_diag_ids = {
        row[0]
        for row in db.query(TaskStepAttempt.diagnostic_artifact_id)
        .join(Run, Run.id == TaskStepAttempt.run_id)
        .filter(
            Run.conversation_id == session.conversation_id,
            TaskStepAttempt.diagnostic_artifact_id.is_not(None),
        )
        .all()
        if row[0] is not None
    }
    failed_conv_op_ids = {
        row[0]
        for row in db.query(ToolOperation.id)
        .filter(
            ToolOperation.conversation_id == session.conversation_id,
            ToolOperation.status == "failed",
        )
        .all()
    }
    excluded_artifact_ids = (
        selected_uuids
        | {artifact.id for artifact in execution.conversation_artifacts}
        | diagnostic_ids
        | conversation_diag_ids
    )
    live_artifacts = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == session.conversation_id,
            Artifact.status == "ready",
            Artifact.sha256 != _ZERO_SHA256,
        )
        .order_by(Artifact.id)
        .all()
    )
    for row in live_artifacts:
        if row.id in excluded_artifact_ids:
            continue
        if (
            row.originating_operation_id in failed_conv_op_ids
            and row.display_name.startswith("python-report-")
            and row.display_name.endswith(".json")
        ):
            continue
        conversation.append(
            (
                str(row.id),
                row.sha256,
                str(row.size_bytes),
                row.media_type,
                row.display_name,
                row.relative_storage_key,
                "metadata",
            )
        )

    current_run = db.get(Run, run_id)
    result_refs: list[EvidenceRef] = []
    for operation in conversation_ops:
        if operation.status == "succeeded":
            if not operation.result_digest:
                continue
            output_ids = json.loads(operation.output_artifact_ids or "[]")
            if output_ids:
                output_rows = [db.get(Artifact, UUID(item)) for item in output_ids]
                if any(
                    row is not None and row.conversation_id != session.conversation_id
                    for row in output_rows
                ):
                    raise EvidenceReferenceError("committed_result_unreadable")
                if any(row is None or row.status != "ready" for row in output_rows):
                    if operation.run_id == run_id and (
                        current_run is None
                        or current_run.updated_at is None
                        or (
                            operation.created_at is not None
                            and operation.created_at.replace(tzinfo=None)
                            >= current_run.updated_at.replace(tzinfo=None)
                        )
                    ):
                        raise EvidenceReferenceError("committed_result_unreadable")
                    availability = "missing"
                else:
                    availability = "metadata"
            else:
                if (
                    operation.result_json is not None
                    and hashlib.sha256(operation.result_json.encode("utf-8")).hexdigest()
                    == operation.result_digest
                ):
                    availability = "metadata"
                else:
                    availability = "missing"
            result_refs.append(
                EvidenceRef(
                    kind="operation",
                    id=operation.id,
                    sha256=operation.result_digest,
                    operation_id=operation.id,
                    display_name=operation.capability_id,
                    availability=availability,
                )
            )
        elif operation.status == "failed" and operation.result_digest:
            if (
                operation.result_json is not None
                and hashlib.sha256(operation.result_json.encode("utf-8")).hexdigest()
                == operation.result_digest
            ):
                availability = "metadata"
            else:
                availability = "missing"
            result_refs.append(
                EvidenceRef(
                    kind="operation",
                    id=operation.id,
                    sha256=operation.result_digest,
                    operation_id=operation.id,
                    display_name=operation.capability_id,
                    availability=availability,
                )
            )

    seen_report_ids: set[UUID] = set()
    for row in sorted(diagnostic_rows, key=lambda item: str(item.id)):
        if row.id in selected_uuids:
            continue
        seen_report_ids.add(row.id)
        result_refs.append(
            EvidenceRef(
                kind="report",
                id=row.id,
                sha256=row.sha256,
                size_bytes=row.size_bytes,
                media_type=row.media_type,
                display_name=row.display_name,
                operation_id=row.originating_operation_id,
                availability="metadata" if row.status == "ready" else "missing",
            )
        )
    for diag_id, diag_digest, op_id in sorted(
        diagnostic_attempts, key=lambda item: str(item[0])
    ):
        if (
            diag_id is None
            or diag_id in seen_report_ids
            or diag_id in selected_uuids
            or diag_digest is None
            or diag_digest == _ZERO_SHA256
        ):
            continue
        existing_diag = db.get(Artifact, diag_id)
        if existing_diag is not None:
            if existing_diag.conversation_id != session.conversation_id:
                raise EvidenceReferenceError("diagnostic_artifact_unreadable")
            if existing_diag.status == "staging" or existing_diag.sha256 == _ZERO_SHA256:
                continue
        seen_report_ids.add(diag_id)
        result_refs.append(
            EvidenceRef(
                kind="report",
                id=diag_id,
                sha256=diag_digest,
                operation_id=op_id,
                availability="missing",
            )
        )
    return (
        admitted,
        selected,
        conversation,
        tuple(sorted(result_refs, key=lambda item: (str(item.id), item.kind))),
    )


def build_stage_catalog(
    db,
    *,
    session_id: UUID,
    run_id: UUID,
    execution: ExecutionConfigV6,
) -> EvidenceCatalog:
    """Name the records this run's admission landed, read from durable rows.

    The read session resolves only identities and pointers - rows, digests,
    sizes - and no artifact byte is read while any session is open: the
    pointers come back as plain values and the catalog is finished with
    no byte read at all: this door resolves identities and pointers ONLY,
    so no artifact byte is read while any session is open. Every record-
    kind ref is named (``metadata``) here; ``inspected`` is stamped later,
    OUTSIDE any session, by :meth:`stamp_inspection` over the byte door's
    verdict - the stored bytes actually read through the store and rehashed
    against the recorded digest. A record whose bytes are missing, unreada
    bly stored or tampered is never stamped, so the receipt's :meth:`require`
    ``inspected=True`` refuses it, the projection never reads it, and the
    prompt renders it as named, never read.
    """

    admitted, selected, conversation, result_refs = resolve_catalog_pointers(
        db,
        session_id=session_id,
        run_id=run_id,
        execution=execution,
    )
    refs: list[EvidenceRef] = []
    for item in selected + conversation:
        artifact_id, digest, size, media, name, _storage_key, availability = item
        refs.append(
            EvidenceRef(
                kind="artifact",
                id=UUID(artifact_id),
                sha256=digest,
                size_bytes=int(size),
                media_type=media,
                display_name=name,
                availability=availability,
            )
        )
    message_refs = tuple(
        # The admission read the durable row, so the message's text is the
        # landed content itself: its bytes were read, no store door rehash
        # applies to a row's own text.
        EvidenceRef(kind="message", id=item.id, text=item.content, availability="inspected")
        for item in admitted
    )
    payload = {
        "session_id": session_id,
        "run_id": run_id,
        "admitted_message_ids": tuple(item.id for item in admitted),
        "message_refs": message_refs,
        "artifact_refs": tuple(sorted(refs, key=lambda item: (str(item.id), item.kind))),
        "result_refs": result_refs,
    }
    return EvidenceCatalog(
        **payload,
        digest=_catalog_digest(payload),
    )


def _created_ts(value) -> float:
    if value is None:
        return 0.0
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC).timestamp()
    return value.timestamp()


def resolve_inspected_projection(
    db,
    catalog: EvidenceCatalog,
    *,
    max_refs: int = 24,
) -> tuple[tuple[EvidenceRef, tuple[Artifact | tuple[bytes, str], ...]], ...]:
    """Window of record-kind identities the projection will read, as pairs.

    This is the answer stage's read path in two halves. This half resolves
    WHICH records the bounded projection covers - the record-kind refs
    (artifact, report, or operation), up to ``max_refs`` of them - and names
    each one's durable artifact rows (or verified observation payload bytes).
    A record past the window is not read at all: it stays named, never
    inspected, for as far as the stage's claim is concerned. No bytes are
    touched from the store here, so the read session this runs over can close
    before any file I/O begins - and must: the byte half runs only after the
    session closed, and :meth:`stamp_inspection` marks the records whose
    bytes that half actually read and rehashed.
    """

    session = db.get(ConversationSession, catalog.session_id)
    if session is None:
        raise EvidenceReferenceError("session_unknown")

    candidates = [
        ref for ref in catalog.refs if ref.kind != "message" and ref.availability != "missing"
    ]
    if not candidates or max_refs <= 0:
        return ()

    run_row = db.get(Run, catalog.run_id)
    selected_ids: set[UUID] = set()
    if run_row is not None and run_row.execution_configuration:
        try:
            selected_ids = {
                item.id
                for item in ExecutionConfigV6.model_validate_json(
                    run_row.execution_configuration
                ).selected_artifacts
            }
        except (ValueError, TypeError):
            selected_ids = set()

    artifact_ids = {ref.id for ref in candidates if ref.kind in ("artifact", "report")}
    operation_ids = {
        ref.operation_id
        for ref in candidates
        if ref.kind == "operation" and ref.operation_id is not None
    }
    artifact_meta = (
        {
            row_id: (orig_run_id, orig_op_id, created_at)
            for row_id, orig_run_id, orig_op_id, created_at in db.query(
                Artifact.id,
                Artifact.originating_run_id,
                Artifact.originating_operation_id,
                Artifact.created_at,
            )
            .filter(Artifact.id.in_(artifact_ids))
            .all()
        }
        if artifact_ids
        else {}
    )
    op_meta = (
        {
            row_id: (op_run_id, created_at)
            for row_id, op_run_id, created_at in db.query(
                ToolOperation.id,
                ToolOperation.run_id,
                ToolOperation.created_at,
            )
            .filter(ToolOperation.id.in_(operation_ids))
            .all()
        }
        if operation_ids
        else {}
    )

    def _rank_key(ref: EvidenceRef):
        if ref.kind in ("artifact", "report"):
            orig_run_id, orig_op_id, created_at = artifact_meta.get(
                ref.id, (None, None, None)
            )
            if ref.kind == "artifact" and (
                ref.id in selected_ids or orig_run_id == catalog.run_id
            ):
                return (0, 0 if ref.id in selected_ids else 1, str(ref.id))
            if ref.kind == "report" and orig_run_id == catalog.run_id:
                return (1, 0, str(ref.id))
            tie = 0 if ref.kind == "report" else (1 if orig_op_id is not None else 2)
            return (2, -_created_ts(created_at), tie, str(ref.id))
        op_run_id, created_at = (
            op_meta.get(ref.operation_id, (None, None))
            if ref.operation_id is not None
            else (None, None)
        )
        if op_run_id == catalog.run_id:
            return (1, 0, str(ref.id))
        return (2, -_created_ts(created_at), 0, str(ref.id))

    projection: list[tuple[EvidenceRef, tuple[Artifact | tuple[bytes, str], ...]]] = []
    for ref in sorted(candidates, key=_rank_key)[:max_refs]:
        if ref.kind in ("artifact", "report"):
            row = db.get(Artifact, ref.id)
            if (
                row is None
                or row.conversation_id != session.conversation_id
                or row.status != "ready"
                or row.sha256 != ref.sha256
            ):
                raise EvidenceReferenceError("inspected_evidence_drifted")
            rows: tuple[Artifact | tuple[bytes, str], ...] = (row,)
        else:
            operation = db.get(ToolOperation, ref.operation_id)
            if (
                operation is None
                or operation.conversation_id != session.conversation_id
                or operation.status not in ("succeeded", "failed")
                or not operation.result_digest
                or operation.result_digest != ref.sha256
            ):
                raise EvidenceReferenceError("inspected_evidence_drifted")
            outputs = json.loads(operation.output_artifact_ids or "[]")
            if outputs:
                artifact_rows = tuple(db.get(Artifact, UUID(item)) for item in outputs)
                if any(
                    row is None
                    or row.conversation_id != session.conversation_id
                    or row.status != "ready"
                    for row in artifact_rows
                ):
                    raise EvidenceReferenceError("inspected_evidence_drifted")
                rows = artifact_rows
            else:
                if operation.result_json is None:
                    raise EvidenceReferenceError("inspected_evidence_drifted")
                payload_bytes = operation.result_json.encode("utf-8")
                if hashlib.sha256(payload_bytes).hexdigest() != operation.result_digest:
                    raise EvidenceReferenceError("inspected_evidence_drifted")
                rows = ((payload_bytes, operation.result_digest),)
        projection.append((ref, rows))
    return tuple(projection)


def read_projected_bytes(
    projection: tuple[tuple[EvidenceRef, tuple[Artifact | tuple[bytes, str], ...]], ...],
    *,
    max_bytes_per_ref: int = 4096,
    max_refs: int = 24,
    model_max_context_bytes: int | None = None,
) -> dict[str, tuple[bytes, int]]:
    """Read the projection's bytes over the store door, with no session open.

    The store rehashes what it reads, so bytes swapped in after publication
    never reach a stage, and a record whose stored bytes no longer prove its
    identity - any output row of a committed result included - is DROPPED
    from the projection: the byte door refuses to hand it out, the prompt
    renders it as named, never read, and a citation resting on it is refused
    by the projection rule. Each entry keeps the record's FULL size beside
    the excerpt, so a cut excerpt says ``[truncated]`` for every record kind
    - artifact and operation alike - and the stage's claim can never pass
    off a bound-limited read as the whole record.
    """

    from ..tasks.verification import _stored_bytes

    if max_refs <= 0 or max_bytes_per_ref < 0:
        return {}
    if model_max_context_bytes is not None and model_max_context_bytes <= 0:
        return {}

    remaining_budget = model_max_context_bytes
    excerpts: dict[str, tuple[bytes, int]] = {}
    for ref, rows in projection:
        if len(excerpts) >= max_refs:
            break
        if remaining_budget is not None and remaining_budget <= 0:
            break
        if rows and isinstance(rows[0], tuple):
            payload_bytes, expected_digest = rows[0]
            if hashlib.sha256(payload_bytes).hexdigest() != expected_digest:
                continue
            raw_bytes = payload_bytes
        else:
            data = _stored_bytes(rows[0])
            if data is None or any(_stored_bytes(row) is None for row in rows[1:]):
                # The byte door will not vouch for this record: one of its rows
                # no longer proves its own bytes.
                continue
            raw_bytes = data
        excerpt = raw_bytes[:max_bytes_per_ref]
        if remaining_budget is not None:
            excerpt = excerpt[:remaining_budget]
            remaining_budget -= len(excerpt)
        excerpts[ref.token] = (excerpt, len(raw_bytes))
    return excerpts


_STAGE_INSTRUCTIONS: dict[str, str] = {
    "assess": (
        "Assess settled step evidence and decide the next bounded action: "
        "execute, repair, revise, wait, finish, or stop."
    ),
    "synthesize": (
        "Synthesize an evidence-grounded final answer from committed outputs, "
        "citing only the admitted records below."
    ),
}


def render_stage_prompt(
    catalog: EvidenceCatalog,
    *,
    purpose: str,
    excerpts: dict[str, tuple[bytes, int]] | None = None,
    include_messages: bool = True,
) -> StagePrompt:
    """One catalog renders one citation surface: the same tokens every stage sees.

    Interpretation and planning cite the admitted records identically; only the
    stage's own question differs, and that question belongs to the stage, not
    to the evidence. Each line also names how far this stage checked the record
    - ``[inspected]``, ``[metadata]`` or ``[missing]`` - so a stage can never
    claim it read bytes the receipt says it only named. ``[inspected]`` is
    rendered ONLY for records whose bytes this call actually carries (plus
    admitted ``message`` rows already read from durable DB): a record the
    projection window never reached stays ``metadata`` even when the receipt
    inspected it. An excerpt cut at the projection bound says ``[truncated]``
    for every record kind - artifact and operation alike - so the markers
    describe what the provider was actually given, never what a wider read
    could have shown.
    """

    refs = (
        catalog.refs
        if include_messages
        else tuple(ref for ref in catalog.refs if ref.kind != "message")
    )
    tokens: list[str] = [ref.token for ref in refs]
    lines: list[str] = []
    include_names = excerpts is not None or purpose != "interpret the admitted conversation turn"
    for ref in refs:
        read = (excerpts or {}).get(ref.token)
        if include_names and ref.kind in ("artifact", "report") and ref.display_name:
            lines.append(
                f"Name {ref.token}: name={json.dumps(ref.display_name, ensure_ascii=False)}"
            )
        if read is None:
            # A record-kind ref whose bytes this call never carried is named, not
            # read; admitted message refs preserve [inspected] from DB text.
            availability = (
                ref.availability
                if ref.kind == "message"
                else ("metadata" if ref.availability == "inspected" else ref.availability)
            )
            line = f"{ref.token} [{availability}]"
        else:
            data, full_size = read
            line = f"{ref.token} [inspected] bytes read: {data.decode('utf-8', errors='replace')}"
            if len(data) < full_size:
                line += " [truncated]"
        lines.append(line)
    instruction = _STAGE_INSTRUCTIONS.get(purpose)
    header = (f"Stage: {purpose}.", instruction) if instruction else (f"Stage: {purpose}.",)
    if not lines:
        return StagePrompt(purpose=purpose, citation_tokens=(), prompt="\n".join(header))
    surface = "\n".join(
        (
            *header,
            (
                "Cite only these admitted records (inspected=read bytes, "
                "metadata=named only, missing=unreadable):"
            ),
            *lines,
        )
    )
    return StagePrompt(purpose=purpose, citation_tokens=tuple(tokens), prompt=surface)


def format_selected_attachments(
    catalog: EvidenceCatalog,
    selected_artifacts,
) -> str | None:
    """Name the artifacts explicitly attached to the current turn, if any."""
    selected_ids = {ref.id for ref in selected_artifacts or ()}
    if not selected_ids:
        return None
    by_id = {ref.id: ref for ref in catalog.artifact_refs}
    labels: list[str] = []
    for artifact_ref in selected_artifacts:
        ev = by_id.get(artifact_ref.id)
        if ev is None:
            labels.append(f"artifact:{artifact_ref.id}:{artifact_ref.sha256}")
        elif ev.display_name:
            labels.append(
                f"{ev.token} ({json.dumps(ev.display_name, ensure_ascii=False)})"
            )
        else:
            labels.append(ev.token)
    return "Files attached to this turn: " + ", ".join(labels)


def answer_basis(text: str) -> Literal["conversational", "artifact"] | None:
    """The answer contract's explicit basis declaration, or ``None``.

    An answer states WHAT its claim rests on: a final ``Basis:`` line naming
    either ``conversational`` - an answer over the admitted conversation
    itself, whose prose may mention a record's name without resting on its
    bytes - or ``artifact`` - a claim that rests on a record's bytes and must
    therefore cite records this turn's projection actually read. An answer
    that carries no such line declares nothing, and omission is not proof of
    either basis: the stage refuses it rather than guessing.
    """

    marker = re.search(r"(?mi)^Basis:[ \t]*(conversational|artifact)[ \t]*$", text)
    if marker is None:
        return None
    return marker.group(1).lower()


def require_citations(
    catalog: EvidenceCatalog,
    tokens: tuple[str, ...],
    *,
    projected: frozenset[str] | None = None,
) -> tuple[EvidenceRef, ...]:
    """Validate the citation tokens one stage's answer named against this receipt.

    Interpretation and planning share this door: a token the admitted records
    do not carry is refused, so a stage can never cite evidence this scope's
    admission did not land. The answer stage passes ``projected`` - the tokens
    whose bytes this turn's projection actually rendered - and the door then
    refuses every record-kind citation (artifact OR operation) that names a
    record the provider was never given: a claim may rest only on bytes this
    call carried, whatever the receipt marked. The resolution is the catalog's
    own :meth:`require` - one door, so the prompt surface and the validator
    can never drift apart.
    """

    refs = tuple(catalog.require(token) for token in tokens)
    if projected is not None:
        for ref in refs:
            if ref.kind in ("artifact", "operation", "report") and ref.token not in projected:
                raise EvidenceReferenceError("citation_not_in_projection")
    return refs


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



