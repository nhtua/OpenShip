"""PostgreSQL qualification of audited session restore (Task 18C, spec 18-D4).

Every leg runs against a disposable PostgreSQL database this module creates
and drops: the coordinated restore across application rows + the checkpoint
thread + an artifact backup must keep the SAME session identity (parent name
verbatim), missing restore bytes must name the EXACT missing public ref and
block admission so nothing runs on an empty thread (parent name verbatim),
and the accepted-head vs ``session_checkpoint_receipts`` mismatch and the
``input_frontier`` mismatch each get their own report class. Credentials are
never written: the service endpoint comes from ``TEST_POSTGRES_URL`` in the
process environment only.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid as uuid_module
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.events.retention import run_retention
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Run
from src.openship.runs.sessions.admission import (
    SessionAdmissionError,
    admit_session_input,
)
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
    SessionEntry,
)
from src.openship.runs.sessions.restore import (
    RESTORE_REBUILD_STAGE_KEY,
    RESTORE_SUSPENSION_STAGE_KEY,
    RestoreExecutionRefusal,
    RestoreRebuildRefusal,
    block_inconsistent_session,
    ensure_execution_allowed,
    rebuild_restored_session,
    validate_restored_session,
)
from src.openship.runs.tasks.models import TaskRecord
from src.openship.workspace.models import Project
from tests.integration.postgres import bounded_postgres_url
from tests.integration.test_phase7a_task_state_postgres import (
    _alembic_ini,
    _run_alembic,
)

pytestmark = pytest.mark.postgres
HEAD_REVISION = "planning046"
BASE = datetime(2026, 10, 1, tzinfo=UTC)
CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
#: Bytes that must never leave a public shape: a private continuation body and
#: an opaque continuation payload (P10).
PRIVATE_BODY = b"opaque-continuation-PRIVATE-SENTINEL-BODY"
PRIVATE_CONTINUATION_WORD = "private-continuation-word"
#: The seeded receipt digests and the accepted-head digest are receipt-internal:
#: P10 requires the report and the audit provenance to carry neither.
SEEDED_RECEIPT_DIGEST = "1" * 64
SEEDED_ACCEPTED_DIGEST = "2" * 64


@pytest.fixture(scope="module")
def pg_lane(tmp_path_factory):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip(
            "TEST_POSTGRES_URL is required for the disposable PostgreSQL restore proof"
        )
    database = f"openship_restore_{uuid_module.uuid4().hex[:12]}"
    parsed = make_url(bounded_postgres_url(service_url))
    bounded_lane_url = parsed.set(database=database).render_as_string(
        hide_password=False
    )
    lane_url = make_url(bounded_lane_url).set(query={}).render_as_string(
        hide_password=False
    )
    admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()
    built = _run_alembic(
        _alembic_ini(tmp_path_factory.mktemp("session-restore"), bounded_lane_url),
        "upgrade",
        "head",
    )
    assert built.returncode == 0, built.stderr
    engine = create_engine(lane_url, pool_size=6, max_overflow=2)
    try:
        with engine.connect() as connection:
            stamped = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert stamped == HEAD_REVISION, stamped
        yield lane_url, engine
    finally:
        engine.dispose()
        admin = create_engine(service_url).execution_options(
            isolation_level="AUTOCOMMIT"
        )
        try:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
        finally:
            admin.dispose()


def _checkpoint_state(thread_id: str, value: str, checkpoint_id: str) -> dict:
    """One checkpoint payload the coordinated restore must survive intact."""
    checkpoint = empty_checkpoint()
    checkpoint.update(
        id=checkpoint_id,
        channel_values={"state": {"thread": thread_id, "value": value}},
        channel_versions={"state": "1"},
        versions_seen={},
        updated_channels=["state"],
    )
    return checkpoint


def _write_thread(lane_url: str, thread_id: str, ids: tuple[str, ...]) -> None:
    """Seed a session's checkpoint thread through the maintained saver."""
    parent: str | None = None
    with PostgresSaver.from_conn_string(lane_url) as saver:
        saver.setup()
        for index, checkpoint_id in enumerate(ids):
            configurable = {
                "thread_id": thread_id,
                "checkpoint_ns": "",
                "checkpoint_id": parent,
            }
            if parent is None:
                configurable.pop("checkpoint_id")
            saver.put(
                {"configurable": configurable},
                _checkpoint_state(thread_id, f"generation-{index}", checkpoint_id),
                {},
                {"state": "1"},
            )
            parent = checkpoint_id


def _thread_rows(lane_url: str, thread_id: str) -> dict[str, int]:
    with psycopg.connect(lane_url) as conn:
        return {
            table: conn.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = %s", (thread_id,)
            ).fetchone()[0]
            for table in CHECKPOINT_TABLES
        }


def _ledger_rows(lane_url: str, session_id: uuid_module.UUID, conversation_id: uuid_module.UUID) -> dict[str, int]:
    """Committed durable-row counts: the audit must never add to these."""
    with psycopg.connect(lane_url) as conn:
        counts = {}
        for table in ("session_entries", "session_stage_records", "session_checkpoint_receipts"):
            counts[table] = conn.execute(
                f"SELECT count(*) FROM {table} WHERE session_id = %s", (str(session_id),)
            ).fetchone()[0]
        counts["runs"] = conn.execute(
            "SELECT count(*) FROM runs WHERE conversation_id = %s",
            (str(conversation_id),),
        ).fetchone()[0]
        return counts


def _publish_artifact(
    db, store: LocalArtifactStore, project, conversation, *, name: str, body: bytes
) -> Artifact:
    """One ready artifact whose bytes really are in the restore backup."""
    digest = hashlib.sha256(body).hexdigest()
    artifact = Artifact(
        id=uuid_module.uuid4(),
        project_id=project.id,
        conversation_id=conversation.id,
        kind="upload",
        media_type="text/plain",
        display_name=name,
        size_bytes=len(body),
        sha256=digest,
        relative_storage_key=(
            f"projects/{project.id}/conversations/{conversation.id}/"
            f"artifacts/{uuid_module.uuid4()}/content"
        ),
        status="ready",
        mutability="immutable",
        source="upload",
    )
    db.add(artifact)
    db.flush()
    reference = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=len(body),
        media_type="text/plain",
    )
    staged = store.stage(
        artifact.id,
        [body],
        reference,
        project_id=project.id,
        conversation_id=conversation.id,
    )
    store.publish_file(staged, artifact.relative_storage_key)
    return artifact


def _declare_artifact_without_bytes(
    db, project, conversation, *, name: str, body: bytes
) -> Artifact:
    """A ready artifact row whose backup copy lost its bytes (restore gap)."""
    digest = hashlib.sha256(body).hexdigest()
    artifact = Artifact(
        id=uuid_module.uuid4(),
        project_id=project.id,
        conversation_id=conversation.id,
        kind="upload",
        media_type="text/plain",
        display_name=name,
        size_bytes=len(body),
        sha256=digest,
        relative_storage_key=(
            f"projects/{project.id}/conversations/{conversation.id}/"
            f"artifacts/{uuid_module.uuid4()}/content"
        ),
        status="ready",
        mutability="immutable",
        source="upload",
    )
    db.add(artifact)
    db.flush()
    return artifact


def _seed_restored_session(
    db,
    store: LocalArtifactStore,
    lane_url: str,
    *,
    head_receipt: str = "agree",
    thread: str = "intact",
    inbox_sequences: tuple[int, ...] = (1, 2),
    frontier: int | None = None,
    owner: tuple[int, int] | None = None,
    missing_artifact_names: tuple[str, ...] = (),
    private_sentinel: bool = False,
) -> dict:
    """A restored durable session: application rows + thread + artifact backup.

    ``head_receipt`` selects the accepted-head shape (``agree``: the head trio
    names a real receipt of the accepted checkpoint; ``disagree``: it names a
    receipt whose checkpoint_id is a different one; ``absent``: a dangling
    receipt ref). ``thread`` selects whether the checkpointer really carries the
    claimed checkpoints. ``missing_artifact_names`` declares ready artifact rows
    the backup lost.
    """
    suffix = uuid_module.uuid4().hex[:12]
    user = User(
        username=f"restore_{suffix}",
        email=f"restore_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"restore {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="restored session"
    )
    db.add(conversation)
    db.flush()

    messages = {}
    for sequence in inbox_sequences:
        content = (
            f"input {sequence} {PRIVATE_CONTINUATION_WORD}"
            if private_sentinel
            else f"input {sequence}"
        )
        messages[sequence] = Message(
            conversation_id=conversation.id,
            role="user",
            content=content,
            created_at=BASE + timedelta(seconds=sequence),
        )
    for message in messages.values():
        db.add(message)
    db.flush()
    for sequence in inbox_sequences:
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=messages[sequence].id,
                client_request_id=str(uuid_module.uuid4()),
                request_digest=SEEDED_RECEIPT_DIGEST,
                sequence=sequence,
                disposition="queued",
                status="promoted",
                request_json="{}",
            )
        )
    db.flush()

    claimed_frontier = frontier if frontier is not None else max(inbox_sequences, default=0)
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        status="idle",
        input_frontier=claimed_frontier,
        accepted_checkpoint_digest=SEEDED_ACCEPTED_DIGEST,
    )
    db.add(session)
    db.flush()

    head_checkpoint = "restore-head"
    next_checkpoint = "restore-next"
    receipt_head = SessionCheckpointReceipt(
        session_id=session.id,
        checkpoint_id=head_checkpoint,
        write_digest="",
        checkpoint_digest=SEEDED_RECEIPT_DIGEST,
    )
    receipt_next = SessionCheckpointReceipt(
        session_id=session.id,
        parent_checkpoint_id=head_checkpoint,
        checkpoint_id=next_checkpoint,
        write_digest="",
        checkpoint_digest=SEEDED_RECEIPT_DIGEST,
    )
    db.add(receipt_head)
    db.flush()
    if head_receipt == "agree":
        session.accepted_head_id = receipt_head.id
        session.accepted_checkpoint_id = head_checkpoint
    elif head_receipt == "disagree":
        db.add(receipt_next)
        db.flush()
        session.accepted_head_id = receipt_next.id
        session.accepted_checkpoint_id = head_checkpoint
    elif head_receipt == "absent":
        session.accepted_head_id = uuid_module.uuid4()
        session.accepted_checkpoint_id = head_checkpoint
    else:
        raise ValueError(f"unknown head shape {head_receipt!r}")
    db.flush()

    owner_run = None
    if owner is not None:
        owner_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="completed",
            kind="chat",
            graph_version=6,
            fence=owner[1],
            ended_at=BASE,
        )
        db.add(owner_run)
        db.flush()
        session.owner_run_id = owner_run.id
        session.owner_fence = owner[0]
        db.flush()

    for sequence in inbox_sequences:
        db.add(
            SessionEntry(
                session_id=session.id,
                stable_id=f"restore:message:{sequence}",
                sequence=sequence - 1,
                provenance="message",
                reference_type="message",
                reference_id=str(messages[sequence].id),
            )
        )
    db.flush()

    artifacts = {}
    for name, body in (
        ("report.txt", b"restored report bytes"),
        ("diagnostic.txt", PRIVATE_BODY),
    ):
        if name in missing_artifact_names:
            artifacts[name] = _declare_artifact_without_bytes(
                db, project, conversation, name=name, body=body
            )
        else:
            artifacts[name] = _publish_artifact(
                db, store, project, conversation, name=name, body=body
            )

    if thread not in ("intact", "empty"):
        raise ValueError(f"unknown thread shape {thread!r}")

    return {
        "user": user,
        "project": project,
        "conversation": conversation,
        "session": session,
        "receipt_head": receipt_head,
        "receipt_next": receipt_next if head_receipt == "disagree" else None,
        "head_checkpoint": head_checkpoint,
        "next_checkpoint": next_checkpoint,
        "artifacts": artifacts,
        "inbox_sequences": inbox_sequences,
        "thread": thread,
        "claimed_frontier": claimed_frontier,
        "owner": owner,
        "owner_run": owner_run,
    }


def _write_claimed_thread(lane_url: str, seeded: dict) -> None:
    """Materialize the claimed thread OUTSIDE any open application transaction.

    The checkpoint tables are an install step (``saver.setup()``), so a restore
    lane writes them only after the application rows are committed: an open
    ledger transaction must never hold a table lock the thread write needs.
    """
    if seeded["thread"] == "intact":
        _write_thread(
            lane_url,
            str(seeded["session"].id),
            (seeded["head_checkpoint"], seeded["next_checkpoint"]),
        )


def test_archive_restore_preserves_head_and_artifacts(pg_lane, tmp_path):
    """Coordinated restore keeps the same identity, head trio and artifacts."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db, store, lane_url, head_receipt="agree", thread="intact"
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        thread_id = str(session.id)
        head_trio_before = (
            session.accepted_head_id,
            session.accepted_checkpoint_id,
            session.state_version,
        )
        ledger_before = _ledger_rows(lane_url, session.id, seeded["conversation"].id)
        thread_before = _thread_rows(lane_url, thread_id)
        assert thread_before["checkpoints"] == 2, thread_before

        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
            accepted = checkpointer.get_tuple(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": seeded["head_checkpoint"],
                    }
                }
            )
        assert accepted is not None
        assert accepted.checkpoint["id"] == seeded["head_checkpoint"]
        assert accepted.checkpoint["channel_values"]["state"] == {
            "thread": thread_id,
            "value": "generation-0",
        }

        assert report.session_id == session.id
        assert (report.accepted_head_id, report.accepted_checkpoint_id, report.state_version) == head_trio_before
        assert report.input_frontier == max(seeded["inbox_sequences"])
        assert report.consistent
        assert report.report_classes == ()
        assert report.execution_blocked is False

        public_refs = tuple(
            sorted(
                (
                    ArtifactRef(
                        id=artifact.id,
                        sha256=artifact.sha256,
                        size_bytes=artifact.size_bytes,
                        media_type=artifact.media_type,
                    )
                    for artifact in seeded["artifacts"].values()
                ),
                key=lambda ref: str(ref.id),
            )
        )
        assert report.verified_artifact_refs == public_refs
        assert report.missing_artifact_refs == ()
        assert report.missing_checkpoint_refs == ()

        # The coordinated restore is byte-intact: the backup really still holds
        # the declared bytes, including the private-body artifact.
        seeded_bodies = {"report.txt": b"restored report bytes", "diagnostic.txt": PRIVATE_BODY}
        for name, artifact in seeded["artifacts"].items():
            with store.open_verified(artifact) as handle:
                assert handle.read() == seeded_bodies[name]

        ensure_execution_allowed(report)

        db.commit()
        assert _ledger_rows(lane_url, session.id, seeded["conversation"].id) == ledger_before
        assert _thread_rows(lane_url, thread_id) == thread_before
        with Session(engine, expire_on_commit=False) as fresh:
            reread = fresh.get(ConversationSession, session.id)
        assert (
            reread.accepted_head_id,
            reread.accepted_checkpoint_id,
            reread.state_version,
        ) == head_trio_before


def test_missing_restore_bytes_blocks_without_empty_thread(pg_lane, tmp_path):
    """Lost backup bytes name the exact ref and admission is refused."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db,
            store,
            lane_url,
            head_receipt="agree",
            thread="empty",
            missing_artifact_names=("diagnostic.txt",),
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        lost = seeded["artifacts"]["diagnostic.txt"]

        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
            # The thread this restore left is genuinely empty - the shape that
            # would silently execute from scratch if anything trusted the head.
            assert checkpointer.get_tuple(
                {"configurable": {"thread_id": str(session.id), "checkpoint_ns": ""}}
            ) is None

        assert report.missing_artifact_refs == (
            ArtifactRef(
                id=lost.id,
                sha256=lost.sha256,
                size_bytes=lost.size_bytes,
                media_type=lost.media_type,
            ),
        )
        assert report.missing_checkpoint_refs == (seeded["head_checkpoint"],)
        assert report.consistent is False
        assert report.execution_blocked is True

        with pytest.raises(RestoreExecutionRefusal) as refused:
            ensure_execution_allowed(report)
        assert refused.value.code == "missing_artifact_refs"

        audit = block_inconsistent_session(
            db, session_id=session.id, report=report
        )
        db.commit()
        assert audit.stage_key == RESTORE_SUSPENSION_STAGE_KEY
        ledger_after_block = _ledger_rows(lane_url, session.id, seeded["conversation"].id)

        with Session(engine, expire_on_commit=False) as fresh:
            blocked = fresh.get(ConversationSession, session.id)
        assert blocked.status == "blocked"

        # The maintained admission door refuses for the session: no execution
        # on an empty thread.
        late = Message(
            conversation_id=seeded["conversation"].id,
            role="user",
            content="input after a failed restore",
            created_at=BASE + timedelta(seconds=9),
        )
        db.add(late)
        db.flush()
        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=seeded["user"].id,
                conversation_id=seeded["conversation"].id,
                message_id=late.id,
                through_sequence=max(seeded["inbox_sequences"]) + 1,
            )
        db.rollback()

        assert _ledger_rows(lane_url, session.id, seeded["conversation"].id) == ledger_after_block
        assert _thread_rows(lane_url, str(session.id)) == dict.fromkeys(
            CHECKPOINT_TABLES, 0
        )


def test_head_receipt_mismatch_names_the_exact_conflict(pg_lane, tmp_path):
    """Accepted head vs receipts disagreement is its own report class."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db, store, lane_url, head_receipt="disagree", thread="intact"
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
        assert report.head_receipt_mismatch is not None
        assert report.head_receipt_mismatch.accepted_head_id == seeded["receipt_next"].id
        assert report.head_receipt_mismatch.accepted_checkpoint_id == seeded["head_checkpoint"]
        assert report.head_receipt_mismatch.receipt_id == seeded["receipt_next"].id
        assert report.head_receipt_mismatch.receipt_checkpoint_id == seeded["next_checkpoint"]
        assert report.report_classes == ("head_receipt_mismatch",)
        assert report.missing_artifact_refs == ()
        assert report.missing_checkpoint_refs == ()
        assert report.frontier_mismatch is None

        audit = block_inconsistent_session(db, session_id=session.id, report=report)
        db.commit()
        assert audit.stage_key == RESTORE_SUSPENSION_STAGE_KEY
        with pytest.raises(RestoreExecutionRefusal) as refused:
            ensure_execution_allowed(report)
        assert refused.value.code == "head_receipt_mismatch"


def test_input_frontier_mismatch_is_its_own_report_class(pg_lane, tmp_path):
    """A frontier that drifted from the inbox authority reports alone."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db,
            store,
            lane_url,
            head_receipt="agree",
            thread="intact",
            inbox_sequences=(1, 2, 3),
            frontier=2,
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
        assert report.frontier_mismatch is not None
        assert report.frontier_mismatch.claimed_frontier == 2
        assert report.frontier_mismatch.durable_frontier == 3
        assert report.report_classes == ("frontier_mismatch",)
        assert report.missing_artifact_refs == ()
        assert report.missing_checkpoint_refs == ()
        assert report.head_receipt_mismatch is None

        audit = block_inconsistent_session(db, session_id=session.id, report=report)
        db.commit()
        assert audit.stage_key == RESTORE_SUSPENSION_STAGE_KEY
        with pytest.raises(RestoreExecutionRefusal) as refused:
            ensure_execution_allowed(report)
        assert refused.value.code == "frontier_mismatch"


def test_rebuild_is_explicit_and_records_provenance(pg_lane, tmp_path):
    """Nothing rebuilds on its own; the audited rebuild records why."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db,
            store,
            lane_url,
            head_receipt="agree",
            thread="empty",
            missing_artifact_names=("diagnostic.txt",),
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        lost = seeded["artifacts"]["diagnostic.txt"]
        ledger_before = _ledger_rows(lane_url, session.id, seeded["conversation"].id)

        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
        # The audit fabricated nothing: the bytes and the thread stay absent.
        with pytest.raises(ArtifactStorageError):
            store.open_verified(lost).close()
        assert _thread_rows(lane_url, str(session.id)) == dict.fromkeys(
            CHECKPOINT_TABLES, 0
        )
        assert _ledger_rows(lane_url, session.id, seeded["conversation"].id) == ledger_before

        # Rebuild is opt-in: a caller that does not authorize it gets a coded
        # refusal and still writes nothing.
        with pytest.raises(RestoreRebuildRefusal) as refused:
            rebuild_restored_session(
                db,
                session_id=session.id,
                report=report,
                operator_authorization=False,
                authorized_by=None,
                reason="automatic restore path reached the audit",
            )
        assert refused.value.code == "rebuild_not_authorized"
        assert _ledger_rows(lane_url, session.id, seeded["conversation"].id) == ledger_before

        audit = rebuild_restored_session(
            db,
            session_id=session.id,
            report=report,
            operator_authorization=True,
            authorized_by=f"operator-{uuid_module.uuid4().hex[:8]}",
            reason="operator requested an explicit re-import of the lost refs",
        )
        db.commit()
        assert audit.stage_key == RESTORE_REBUILD_STAGE_KEY
        recorded = json.loads(audit.result_reference)["payload"]
        assert recorded["rebuild_version"] == 1
        assert recorded["authorized_by"].startswith("operator-")
        assert recorded["reason"].startswith("operator requested")
        assert tuple(recorded["report_classes"]) == report.report_classes
        assert recorded["missing_artifact_refs"] == [str(lost.id)]
        assert recorded["missing_checkpoint_refs"] == [seeded["head_checkpoint"]]
        assert recorded["prior_accepted_head_id"] == str(seeded["receipt_head"].id)
        assert recorded["prior_accepted_checkpoint_id"] == seeded["head_checkpoint"]
        assert len(audit.digest) == 64

        # The audited rebuild recorded provenance; it did not fabricate state.
        assert _thread_rows(lane_url, str(session.id)) == dict.fromkeys(
            CHECKPOINT_TABLES, 0
        )
        with pytest.raises(ArtifactStorageError):
            store.open_verified(lost).close()
        with Session(engine, expire_on_commit=False) as fresh:
            unchanged = fresh.get(ConversationSession, session.id)
        assert unchanged.status == "idle"
        assert unchanged.accepted_head_id == seeded["receipt_head"].id

        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            again = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
        assert again == report
        with pytest.raises(RestoreExecutionRefusal):
            ensure_execution_allowed(again)


def test_consistency_report_carries_no_private_state(pg_lane, tmp_path):
    """The report and the audits leak no owner token, receipt digest or body."""
    lane_url, engine = pg_lane
    store = LocalArtifactStore(Path(f"{tmp_path}/backup"), uuid_module.uuid4())
    store.initialize()
    with Session(engine, expire_on_commit=False) as db:
        seeded = _seed_restored_session(
            db,
            store,
            lane_url,
            head_receipt="disagree",
            thread="intact",
            inbox_sequences=(1, 2, 3),
            frontier=2,
            owner=(7, 7),
            missing_artifact_names=("diagnostic.txt",),
            private_sentinel=True,
        )
        db.commit()
        _write_claimed_thread(lane_url, seeded)
        session = seeded["session"]
        lost = seeded["artifacts"]["diagnostic.txt"]
        with PostgresSaver.from_conn_string(lane_url) as checkpointer:
            report = validate_restored_session(
                db,
                session_id=session.id,
                artifact_store=store,
                checkpointer=checkpointer,
            )
        audit = block_inconsistent_session(db, session_id=session.id, report=report)
        rebuild = rebuild_restored_session(
            db,
            session_id=session.id,
            report=report,
            operator_authorization=True,
            authorized_by=f"operator-{uuid_module.uuid4().hex[:8]}",
            reason="operator requested re-import",
        )
        db.commit()

        shapes = {
            "report": report.model_dump(mode="json"),
            "suspension": json.loads(audit.result_reference),
            "rebuild": json.loads(rebuild.result_reference),
        }
        dumped = {name: json.dumps(shape, sort_keys=True) for name, shape in shapes.items()}

        forbidden = (
            "owner_run_id",
            "owner_fence",
            "fence",
            "owner",
            "accepted_checkpoint_digest",
            "checkpoint_digest",
            "write_digest",
            "continuation",
            SEEDED_RECEIPT_DIGEST,
            SEEDED_ACCEPTED_DIGEST,
            PRIVATE_BODY.decode(),
            str(seeded["owner_run"].id),
        )
        for name, payload in dumped.items():
            leaked = [token for token in forbidden if token and token in payload]
            assert leaked == [], f"{name} leaked {leaked}"

        # The public refs are still exact - blocking must not hide the cause.
        assert report.missing_artifact_refs == (
            ArtifactRef(
                id=lost.id,
                sha256=lost.sha256,
                size_bytes=lost.size_bytes,
                media_type=lost.media_type,
            ),
        )
        assert shapes["report"]["session_id"] == str(session.id)
        assert shapes["report"]["state_version"] == 1


def test_v6_task_origin_checkpoint_thread_survives_pg_retention(pg_lane, monkeypatch):
    """The v6 task-origin run's thread survives the real PostgresSaver sweep.

    ``run_retention`` calls ``get_checkpointer()`` without its required ``database_url``
    argument (events/retention.py:472), so on a real service that loop raises and is
    logged rather deleting anything; the lane injects a working saver over its own
    database so ``saver.delete_thread`` is genuinely exercised on PostgreSQL. No
    source is changed here.
    """
    lane_url, engine = pg_lane
    origin_thread = f"origin-{uuid_module.uuid4().hex[:8]}"
    decoy_thread = f"decoy-{uuid_module.uuid4().hex[:8]}"

    @contextmanager
    def lane_checkpointer(database_url: str = lane_url, *, require_tables: bool = True):
        with PostgresSaver.from_conn_string(lane_url) as saver:
            saver.setup()
            yield saver

    monkeypatch.setattr(
        "src.openship.runs.checkpoints.get_checkpointer", lane_checkpointer
    )

    with Session(engine, expire_on_commit=False) as db:
        suffix = uuid_module.uuid4().hex[:12]
        user = User(
            username=f"retention_{suffix}",
            email=f"retention_{suffix}@example.test",
            password_hash="hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"retention {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="retention"
        )
        db.add(conversation)
        db.flush()
        # The shape 18B-N2 proved on FK-enforced SQLite: a terminal old v6 task
        # origin run whose session link was SET NULL by a session delete.
        origin_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=None,
            graph_thread_id=origin_thread,
            status="completed",
            kind="chat",
            graph_version=6,
            ended_at=BASE,
        )
        decoy_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=None,
            graph_thread_id=decoy_thread,
            status="completed",
            kind="chat",
            graph_version=5,
            ended_at=BASE,
        )
        db.add(origin_run)
        db.add(decoy_run)
        db.flush()
        db.add(
            TaskRecord(
                run_id=origin_run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                graph_version=6,
                status="completed",
            )
        )
        db.flush()
        db.commit()
    _write_thread(lane_url, origin_thread, ("origin-ckpt",))
    _write_thread(lane_url, decoy_thread, ("decoy-ckpt",))

    with Session(engine, expire_on_commit=False) as db:
        metrics = run_retention(
            db, event_retention_days=30, checkpoint_retention_days=30, dry_run=False
        )
    assert metrics["pruned_checkpoints"] == 1, metrics["pruned_checkpoints"]
    assert _thread_rows(lane_url, origin_thread) == {
        "checkpoints": 1,
        "checkpoint_blobs": 1,
        "checkpoint_writes": 0,
    }
    assert _thread_rows(lane_url, decoy_thread) == dict.fromkeys(CHECKPOINT_TABLES, 0)
    with Session(engine, expire_on_commit=False) as db:
        assert db.query(TaskRecord.id).count() == 1
