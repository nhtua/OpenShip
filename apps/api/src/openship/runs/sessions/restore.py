"""Audited restore of a durable conversation session (Task 18C - 18-D4, P5/P10).

A restore is a coordinated copy across THREE surfaces at once - the
application rows (``conversation_sessions``, ``session_entries``,
``session_checkpoint_receipts``), the LangGraph checkpoint thread, and the
artifact backup - so "it worked" is not observable from any one of them.
This module audits the result instead of trusting it:

* ``validate_restored_session`` is READ-ONLY. It re-reads the head trio
  (``accepted_head_id``/``accepted_checkpoint_id``/``state_version``), the
  accepted-head receipt, the inbox ``input_frontier`` authority, every ready
  artifact's bytes in the restore backup, and the claimed checkpoint in the
  thread, and returns a frozen :class:`SessionConsistencyReport`. It writes
  nothing and never repairs anything.
* Each finding is its own report class - ``missing_artifact_refs`` (the
  backup lost bytes: the report names the EXACT public ``ArtifactRef``),
  ``missing_checkpoint_refs`` (the thread does not carry the claimed
  checkpoint - the shape that would silently run from scratch on an empty
  thread), ``head_receipt_mismatch`` and ``frontier_mismatch``.
* Execution is BLOCKED for an inconsistent session: the block sets the
  maintained ``blocked`` disposition word (``release_session_owner``'s
  vocabulary) so the maintained admission door
  (``admit_session_input``) refuses the session at its own
  "session scope is foreign or archived" door, and records a
  ``session_stage_records`` audit row. Nothing runs on an empty thread.
* A rebuild/re-import is an EXPLICIT, audited operation: it records
  provenance (who authorized it, why, and exactly what the audit found) and
  never fabricates bytes or thread rows. An unauthorized caller gets a coded
  refusal with zero rows. Nothing here ever rebuilds on its own.

P10: the report and both audit payloads carry only public references - no
owner run or fence token, no receipt digests beyond the public refs, no
private continuation content.
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from ...artifacts.contracts import ArtifactRef
from ...artifacts.filesystem import ArtifactStorageError
from ...artifacts.models import Artifact
from ...capabilities.contracts import FrozenModel, StrictBool, canonical_json
from ...chat.models import Conversation
from ..inbox.models import ConversationInboxEntry
from .models import (
    ConversationSession,
    SessionCheckpointReceipt,
    SessionStageRecord,
)
from .stages import StageResult

#: Stage keys of the two explicit audited restore operations, each recorded
#: as one ``session_stage_records`` audit row (the ``bootstrap:legacy-import``
#: marker style from Task 18A).
RESTORE_SUSPENSION_STAGE_KEY = "restore:inconsistency"
RESTORE_REBUILD_STAGE_KEY = "restore:reimport"

#: Stable finding identities, in audit order. Each finding is its own class:
#: a lost backup byte, a thread that does not carry the claimed head, a head
#: trio that disagrees with the receipts, and a frontier that drifted from
#: the inbox authority are never collapsed into one another.
RESTORE_REPORT_CLASSES = (
    "missing_artifact_refs",
    "missing_checkpoint_refs",
    "head_receipt_mismatch",
    "frontier_mismatch",
)

#: The maintained disposition words are exactly ``release_session_owner``'s
#: vocabulary; the restore suspension uses ``blocked`` so the maintained
#: admission door refuses the session at its own status door.
RESTORE_SUSPENSION_DISPOSITION = "blocked"


class HeadReceiptMismatch(FrozenModel):
    """The accepted head names a receipt that disagrees with it."""

    accepted_head_id: UUID
    accepted_checkpoint_id: str
    receipt_id: UUID | None
    receipt_checkpoint_id: str | None


class FrontierMismatch(FrozenModel):
    """The session frontier disagrees with the durable inbox authority."""

    claimed_frontier: int
    durable_frontier: int


class SessionConsistencyReport(FrozenModel):
    """What one read-only audit of a restored session found.

    Public references only (P10): the identity and head trio the audit read,
    the inbox frontier, and the public artifact refs - never an owner run or
    fence, a receipt digest, or continuation content.
    """

    session_id: UUID
    conversation_id: UUID
    epoch: int
    graph_version: int
    state_version: int
    accepted_head_id: UUID | None
    accepted_checkpoint_id: str | None
    input_frontier: int
    verified_artifact_refs: tuple[ArtifactRef, ...] = ()
    missing_artifact_refs: tuple[ArtifactRef, ...] = ()
    missing_checkpoint_refs: tuple[str, ...] = ()
    head_receipt_mismatch: HeadReceiptMismatch | None = None
    frontier_mismatch: FrontierMismatch | None = None
    report_classes: tuple[str, ...] = ()
    consistent: StrictBool = True
    execution_blocked: StrictBool = False


class RestoreAuditError(RuntimeError):
    """The audit could not run against a durable session at all."""


class RestoreExecutionRefusal(RuntimeError):
    """Execution is refused for an inconsistent restored session.

    ``code`` names the report class that blocked it.
    """

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


class RestoreRebuildRefusal(RuntimeError):
    """The explicit rebuild was not authorized (or its provenance is absent)."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def _restored_session(db: Session, session_id: UUID) -> ConversationSession:
    session = db.get(ConversationSession, session_id)
    if session is None:
        raise RestoreAuditError("restored session is absent")
    if (
        db.query(Conversation.id)
        .filter(Conversation.id == session.conversation_id)
        .one_or_none()
        is None
    ):
        raise RestoreAuditError("restored session scope is absent")
    return session


def _artifact_findings(db: Session, session: ConversationSession, artifact_store):
    """Every ready artifact of the restored conversation, verified in the backup.

    ``open_verified`` re-proves the private regular file, its size and its
    digest; anything else is a lost restore byte and is named by its exact
    public ref.
    """
    verified: list[ArtifactRef] = []
    missing: list[ArtifactRef] = []
    rows = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == session.conversation_id,
            Artifact.status == "ready",
        )
        .order_by(Artifact.id)
        .all()
    )
    for artifact in rows:
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        try:
            with artifact_store.open_verified(artifact) as handle:
                handle.read()
        except ArtifactStorageError:
            missing.append(reference)
        else:
            verified.append(reference)
    return tuple(verified), tuple(missing)


def _checkpoint_findings(db: Session, session: ConversationSession, checkpointer):
    """The receipt agreement and the thread actually carrying the claimed head."""
    head_receipt = (
        db.get(SessionCheckpointReceipt, session.accepted_head_id)
        if session.accepted_head_id is not None
        else None
    )
    mismatch: HeadReceiptMismatch | None = None
    if session.accepted_head_id is not None:
        receipt_matches = (
            head_receipt is not None
            and head_receipt.session_id == session.id
            and head_receipt.checkpoint_id == session.accepted_checkpoint_id
        )
        if not receipt_matches:
            mismatch = HeadReceiptMismatch(
                accepted_head_id=session.accepted_head_id,
                accepted_checkpoint_id=session.accepted_checkpoint_id or "",
                receipt_id=(head_receipt.id if head_receipt is not None else None),
                receipt_checkpoint_id=(
                    head_receipt.checkpoint_id if head_receipt is not None else None
                ),
            )

    missing_checkpoints: tuple[str, ...] = ()
    if session.accepted_checkpoint_id is not None:
        found = checkpointer.get_tuple(
            {
                "configurable": {
                    "thread_id": str(session.id),
                    "checkpoint_ns": "",
                    "checkpoint_id": session.accepted_checkpoint_id,
                }
            }
        )
        if found is None:
            missing_checkpoints = (session.accepted_checkpoint_id,)
    return mismatch, missing_checkpoints


def _frontier_findings(db: Session, session: ConversationSession) -> FrontierMismatch | None:
    durable = (
        db.query(func.max(ConversationInboxEntry.sequence))
        .filter(ConversationInboxEntry.conversation_id == session.conversation_id)
        .scalar()
        or 0
    )
    if session.input_frontier != durable:
        return FrontierMismatch(claimed_frontier=session.input_frontier, durable_frontier=durable)
    return None


def validate_restored_session(
    db: Session,
    *,
    session_id: UUID,
    artifact_store,
    checkpointer,
) -> SessionConsistencyReport:
    """Audit one restored session; read-only, writes nothing, repairs nothing.

    Parent-bound interface (Task 18): the coordinated restore is verified
    against all three surfaces at once, and the result is a report - never a
    silent repair. A session whose head, receipts, frontier and artifact
    bytes all agree is reported consistent; every other finding is its own
    class and blocks execution.
    """
    session = _restored_session(db, session_id)
    verified_refs, missing_refs = _artifact_findings(db, session, artifact_store)
    head_mismatch, missing_checkpoint_refs = _checkpoint_findings(db, session, checkpointer)
    frontier_mismatch = _frontier_findings(db, session)

    classes: list[str] = []
    if missing_refs:
        classes.append("missing_artifact_refs")
    if missing_checkpoint_refs:
        classes.append("missing_checkpoint_refs")
    if head_mismatch is not None:
        classes.append("head_receipt_mismatch")
    if frontier_mismatch is not None:
        classes.append("frontier_mismatch")

    return SessionConsistencyReport(
        session_id=session.id,
        conversation_id=session.conversation_id,
        epoch=session.epoch,
        graph_version=session.graph_version,
        state_version=session.state_version,
        accepted_head_id=session.accepted_head_id,
        accepted_checkpoint_id=session.accepted_checkpoint_id,
        input_frontier=session.input_frontier,
        verified_artifact_refs=verified_refs,
        missing_artifact_refs=missing_refs,
        missing_checkpoint_refs=missing_checkpoint_refs,
        head_receipt_mismatch=head_mismatch,
        frontier_mismatch=frontier_mismatch,
        report_classes=tuple(classes),
        consistent=not classes,
        execution_blocked=bool(classes),
    )


def ensure_execution_allowed(report: SessionConsistencyReport) -> None:
    """Gate execution on the audit: an inconsistent restore is refused, coded.

    The caller runs the graph ONLY past this gate, so an inconsistent session
    never executes - in particular never on the empty thread its restore left.
    """
    if report.consistent:
        return
    code = report.report_classes[0]
    raise RestoreExecutionRefusal(code, f"restored session is inconsistent: {code}")


def _audit_digest(report: SessionConsistencyReport) -> str:
    return hashlib.sha256(canonical_json(report.model_dump(mode="json"))).hexdigest()


def block_inconsistent_session(
    db: Session, *, session_id: UUID, report: SessionConsistencyReport
) -> SessionStageRecord:
    """Suspend an inconsistent restored session, audited and explicit.

    Sets the maintained ``blocked`` disposition word so the maintained
    admission door (``admit_session_input``) refuses the session at its own
    "session scope is foreign or archived" door, and records one audit row
    naming the exact findings. The caller owns the transaction and must
    commit, like the maintained admission/history doors.
    """
    if report.consistent:
        raise RestoreAuditError("a consistent session is not suspended")
    session = _restored_session(db, session_id)
    session.status = RESTORE_SUSPENSION_DISPOSITION
    audit = SessionStageRecord(
        session_id=session.id,
        stage_key=RESTORE_SUSPENSION_STAGE_KEY,
        digest=_audit_digest(report),
        result_reference=StageResult(
            payload={"report": report.model_dump(mode="json")},
            references={
                "report_classes": ",".join(report.report_classes),
                "missing_artifact_refs": ",".join(
                    str(ref.id) for ref in report.missing_artifact_refs
                ),
            },
        ).model_dump_json(),
    )
    db.add(audit)
    db.flush()
    return audit


def audit_restored_sessions(
    db: Session,
    *,
    artifact_store,
    checkpointer,
) -> tuple[SessionConsistencyReport, ...]:
    """Task 19F operational audit: every durable session, then the blocks.

    One coordinated restore leaves sessions; before anything else re-reads
    them, this door audits EVERY existing session with the read-only
    validator and COMMITS a suspension (``block_inconsistent_session``) for
    every inconsistent one before returning - so the maintained admission
    door refuses the session whether or not the caller inspects the report.
    Consistent sessions keep their exact identity and stay runnable; nothing
    here fabricates, re-homes or rebuilds state (``rebuild_restored_session``
    stays an explicit, separate decision). A failure part-way through the
    audit commits the blocks already found and lets the failure travel.
    """
    reports: list[SessionConsistencyReport] = []
    for conversation_session in db.query(ConversationSession).order_by(
        ConversationSession.id
    ).all():
        report = validate_restored_session(
            db,
            session_id=conversation_session.id,
            artifact_store=artifact_store,
            checkpointer=checkpointer,
        )
        reports.append(report)
        if not report.consistent:
            block_inconsistent_session(
                db, session_id=conversation_session.id, report=report
            )
            db.commit()
    return tuple(reports)


def rebuild_restored_session(
    db: Session,
    *,
    session_id: UUID,
    report: SessionConsistencyReport,
    operator_authorization: bool,
    authorized_by: str | None = None,
    reason: str | None = None,
) -> SessionStageRecord:
    """One EXPLICIT, audited rebuild/re-import of a restored session.

    Re-import is never an automatic fallback: an unauthorized caller gets a
    coded refusal that wrote nothing, and an authorized one records
    provenance (who, why, and exactly what the audit found) without
    fabricating bytes or thread rows. Nothing in this module rebuilds on its
    own; the operator names the operation. The caller owns the transaction.
    """
    if not operator_authorization:
        raise RestoreRebuildRefusal(
            "rebuild_not_authorized",
            "a rebuild is an explicit operation; it was not authorized",
        )
    if not authorized_by or not reason:
        raise RestoreRebuildRefusal(
            "rebuild_provenance_missing",
            "an authorized rebuild must name its author and reason",
        )
    session = _restored_session(db, session_id)
    manifest: dict[str, object] = {
        "rebuild_version": 1,
        "authorized_by": authorized_by,
        "reason": reason,
        "report_classes": list(report.report_classes),
        "missing_artifact_refs": [str(ref.id) for ref in report.missing_artifact_refs],
        "missing_checkpoint_refs": list(report.missing_checkpoint_refs),
        "prior_accepted_head_id": (
            str(session.accepted_head_id) if session.accepted_head_id is not None else None
        ),
        "prior_accepted_checkpoint_id": session.accepted_checkpoint_id,
    }
    digest = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    audit = SessionStageRecord(
        session_id=session.id,
        stage_key=RESTORE_REBUILD_STAGE_KEY,
        digest=digest,
        result_reference=StageResult(
            payload=manifest,
            references={"manifest_digest": digest},
        ).model_dump_json(),
    )
    db.add(audit)
    db.flush()
    return audit
