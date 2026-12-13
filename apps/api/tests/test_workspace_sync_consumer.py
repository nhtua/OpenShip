"""A1 contract tests for the workspace sync consumer.

The background ``WorkspaceSyncConsumer`` turns ``artifact.created`` events
for ready ``upload`` artifacts into INDEPENDENT copies under
``<workspace_root>/workspaces/<conversation_id>/uploads/`` — never a
hardlink, never a symlink — while staying idempotent under redelivery,
collision-safe on duplicate display names, incapable of being tricked into
writing outside the uploads directory by a hostile display name, and
settling transient failures with nak and permanent ones with ack.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import posixpath
import stat
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from nats.errors import TimeoutError as NatsTimeoutError
from sqlalchemy.exc import SQLAlchemyError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import mark_artifact_ready, reserve_artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.messaging import workspace_sync_consumer as sync_module
from src.openship.messaging.models import MessageTransportState
from src.openship.messaging.worker import run_worker
from src.openship.messaging.workspace_sync_consumer import (
    WorkspaceSyncConsumer,
    _process_message,
    _sanitize_upload_filename,
)
from src.openship.runs.models import Event
from src.openship.workspace.models import Project
from src.openship.workspace.posix import _TMP_PREFIX
from src.openship.workspace.service import remove_synced_copy
from src.openship.workspace.store import ConversationWorkspaceStore, WorkspaceStoreError
from tests.conftest import TestSessionLocal

UPLOADS_SUBDIR = "workspaces"


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"sync_{suffix[:10]}",
        email=f"sync_{suffix}@example.test",
        password_hash="fixture-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Sync fixture")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="Sync fixture"
    )
    db.add(conversation)
    db.flush()
    return user, project, conversation


def _unified_storage(tmp_path):
    """One unified root: .storage-id + workspaces/ + artifacts/ (phase 2 layout)."""
    storage_id = uuid.uuid4()
    root = tmp_path / "storage"
    artifact_store = LocalArtifactStore(
        root / "artifacts", storage_id, anchor_root=root
    )
    artifact_store.initialize()
    workspace_store = ConversationWorkspaceStore(root)
    return root, artifact_store, workspace_store


def _ready_upload_artifact(db, artifact_store, conversation, content, display_name):
    """Reserve, stage, publish and ready a real upload artifact with verified bytes."""
    digest = hashlib.sha256(content).hexdigest()
    artifact = reserve_artifact(
        db,
        conversation.id,
        conversation.project_id,
        len(content),
        "upload",
        str(uuid.uuid4()),
        expected_sha256=digest,
        display_name=display_name,
        media_type="text/plain",
        source="upload",
    )
    observed = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=len(content),
        media_type=artifact.media_type,
    )
    staged = artifact_store.stage(
        artifact.id,
        (content,),
        observed,
        project_id=conversation.project_id,
        conversation_id=conversation.id,
    )
    artifact_store.publish_file(staged, artifact.relative_storage_key)
    mark_artifact_ready(db, artifact.id, observed)
    db.commit()
    return artifact


def _raw_artifact(db, conversation, *, display_name, kind="upload", status="ready", content=b"x"):
    """Insert an Artifact row directly (bypassing name validation) and publish its bytes."""
    artifact_id = uuid.uuid4()
    digest = hashlib.sha256(content).hexdigest()
    artifact = Artifact(
        id=artifact_id,
        project_id=conversation.project_id,
        conversation_id=conversation.id,
        kind=kind,
        media_type="text/plain",
        display_name=display_name,
        size_bytes=len(content),
        sha256=digest,
        relative_storage_key=(
            f"projects/{conversation.project_id}/conversations/{conversation.id}/"
            f"artifacts/{artifact_id}/content"
        ),
        status=status,
        mutability="immutable",
        source="upload",
        request_key=str(uuid.uuid4()),
        reserved_bytes=0,
    )
    db.add(artifact)
    db.flush()
    return artifact


def _publish_raw(db, artifact_store, conversation, artifact, content):
    observed = ArtifactRef(
        id=artifact.id,
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        media_type=artifact.media_type,
    )
    staged = artifact_store.stage(
        artifact.id,
        (content,),
        observed,
        project_id=conversation.project_id,
        conversation_id=conversation.id,
    )
    artifact_store.publish_file(staged, artifact.relative_storage_key)
    db.commit()
    return artifact


def _artifact_created_event(db, conversation, artifact_id, *, event_type="artifact.created", payload=None):
    """Mint the artifact.created Event row the consumer consumes, keeping sequences unique."""
    seq = conversation.next_event_sequence
    event = Event(
        id=uuid.uuid4(),
        project_id=conversation.project_id,
        conversation_id=conversation.id,
        sequence=seq,
        type=event_type,
        payload=json.dumps(
            payload
            if payload is not None
            else {"schema_version": 1, "artifact_id": str(artifact_id)}
        ),
    )
    db.add(event)
    conversation.next_event_sequence = seq + 1
    db.commit()
    return event


def _envelope(event_id):
    return json.dumps({"event_id": str(event_id)}).encode()


def _process(artifact_store, workspace_store, envelope):
    return _process_message(
        None,
        TestSessionLocal,
        lambda: artifact_store,
        lambda: workspace_store,
        envelope,
    )


def _uploads_dir(root, conversation_id):
    return root / UPLOADS_SUBDIR / str(conversation_id) / "uploads"


def _open_transport_gate():
    with TestSessionLocal() as db:
        state = db.get(MessageTransportState, 1)
        assert state is not None, "messaging state row must be seeded"
        state.active = True
        state.execution_open = True
        db.commit()


class _SyncMessage:
    def __init__(self, data):
        self.data = data
        self.acks = 0
        self.naks = []
        self.stop = None

    async def ack_sync(self, *, timeout):
        assert timeout > 0
        self.acks += 1
        if self.stop is not None:
            self.stop.set()

    async def nak(self, *, delay):
        self.naks.append(delay)
        if self.stop is not None:
            self.stop.set()


class _FakeBroker:
    def __init__(self, messages=()):
        self.is_connected = True
        self.stats = {"reconnects": 0}
        self._messages = asyncio.Queue()
        for message in messages:
            self._messages.put_nowait(message)
        self.bindings = []
        self.fetches = 0
        self.unsubscribed = []

    def jetstream(self, *, timeout):
        return self

    async def pull_subscribe_bind(self, **kwargs):
        self.bindings.append(kwargs)
        broker = self

        class Subscription:
            async def fetch(self, *, batch, timeout):
                broker.fetches += 1
                try:
                    return [await asyncio.wait_for(broker._messages.get(), timeout)]
                except TimeoutError:
                    raise NatsTimeoutError from None

            async def unsubscribe(self):
                broker.unsubscribed.append(True)

        return Subscription()


# --- A1: the happy path copies verified bytes into workspaces/<conv>/uploads ---


def test_ready_upload_event_copies_bytes_into_workspace_uploads(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"phase-2 upload payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
        artifact_id = artifact.id

    assert _process(artifact_store, workspace_store, _envelope(event_id)) == ("ack", "synced")

    dest = _uploads_dir(root, conversation_id) / "report.txt"
    assert dest.read_bytes() == content
    info = os.lstat(dest)
    assert stat.S_ISREG(info.st_mode)
    assert not stat.S_ISLNK(info.st_mode)
    # An INDEPENDENT copy: never a hardlink to the immutable artifact blob.
    assert info.st_nlink == 1

    with TestSessionLocal() as db:
        synced = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .all()
        )
        assert len(synced) == 1
        payload = json.loads(synced[0].payload)
        assert payload["artifact_id"] == str(artifact_id)
        assert payload["workspace_path"] == "uploads/report.txt"
        assert payload["sha256"] == hashlib.sha256(content).hexdigest()
        # The consumer never mints artifacts of its own.
        assert db.query(Artifact).filter_by(conversation_id=conversation_id).count() == 1


def test_workspace_copy_is_independent_of_the_artifact_source(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"independent copy\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "data.bin.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
        source = root / "artifacts" / artifact.relative_storage_key

    assert _process(artifact_store, workspace_store, _envelope(event_id)) == ("ack", "synced")
    dest = _uploads_dir(root, conversation_id) / "data.bin.txt"
    assert dest.read_bytes() == content

    # Mutating the source blob cannot change the workspace copy.
    source.write_bytes(b"c" * len(content))
    assert dest.read_bytes() == content

    # Deleting the source blob cannot change the workspace copy either.
    source.unlink()
    assert dest.read_bytes() == content
    info = os.lstat(dest)
    assert not stat.S_ISLNK(info.st_mode)
    assert info.st_nlink == 1


# --- A1: idempotency under redelivery ---


def test_redelivering_the_same_event_skips_the_copy(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"idempotent payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "same.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id

    envelope = _envelope(event_id)
    assert _process(artifact_store, workspace_store, envelope) == ("ack", "synced")
    # Same sha256 already on disk: skip the copy, no duplicate file, no second event.
    assert _process(artifact_store, workspace_store, envelope) == ("ack", "already_synced")

    uploads = sorted(entry.name for entry in _uploads_dir(root, conversation_id).iterdir())
    assert uploads == ["same.txt"]
    assert (_uploads_dir(root, conversation_id) / "same.txt").read_bytes() == content
    with TestSessionLocal() as db:
        synced = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .count()
        )
        assert synced == 1
        assert db.query(Artifact).filter_by(conversation_id=conversation_id).count() == 1


def test_sync_skips_when_the_target_matches_the_digest(tmp_path):
    """A redelivery whose target already holds the bytes copies nothing.

    The artifact's recorded sha256 is the idempotency key (review S5): the
    consumer probes the target under the conversation write lock before it
    even opens the artifact blob, so a matching target acks
    ``already_synced`` without a read of the source, a rewrite, or a second
    event — even when no sync event exists behind the copy.
    """
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"phase-2 upload payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id

    # The target already holds the artifact's bytes with no sync event behind
    # it (the event was lost with its commit, or the bytes predate the sync):
    # place them directly through the store.
    workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())

    def forbidden_artifact_factory():
        raise AssertionError("the artifact store must not be opened on a digest match")

    assert (
        _process_message(
            None,
            TestSessionLocal,
            forbidden_artifact_factory,
            lambda: workspace_store,
            _envelope(event_id),
        )
        == ("ack", "already_synced")
    )

    uploads = _uploads_dir(root, conversation_id)
    assert sorted(entry.name for entry in uploads.iterdir()) == ["report.csv"]
    assert (uploads / "report.csv").read_bytes() == content
    info = os.lstat(uploads / "report.csv")
    assert stat.S_ISREG(info.st_mode)
    assert info.st_nlink == 1
    with TestSessionLocal() as db:
        synced = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .count()
        )
        assert synced == 0
        assert db.query(Artifact).filter_by(conversation_id=conversation_id).count() == 1


def test_sync_recopies_a_corrupt_or_missing_target(tmp_path):
    """The digest idempotency key only skips a target that HOLDS the bytes.

    A missing target is (re)copied, and a target whose sha256 differs cannot
    be trusted, so the artifact's bytes land on the id-suffixed fallback leaf
    while the foreign primary stays untouched (review S5).
    """
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"verified upload bytes\n"

    # (1) The target is missing: the consumer copies the artifact's bytes.
    with TestSessionLocal() as db:
        _user, _project, conv_missing = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conv_missing, content, "report.csv")
        event = _artifact_created_event(db, conv_missing, artifact.id)
        event_id = event.id
        conversation_id = conv_missing.id
        artifact_id = artifact.id

    safe = _sanitize_upload_filename("report.csv", artifact_id)
    stem, ext = posixpath.splitext(safe)
    fallback_name = f"{stem}-{artifact_id.hex[:8]}{ext}"

    assert _process(artifact_store, workspace_store, _envelope(event_id)) == ("ack", "synced")
    uploads = _uploads_dir(root, conversation_id)
    assert (uploads / safe).read_bytes() == content
    assert not (uploads / fallback_name).exists()

    # (2) The target exists with different (corrupt) bytes: the foreign leaf
    # is preserved and the artifact's bytes are recopied on the fallback.
    with TestSessionLocal() as db:
        _user, _project, conv_corrupt = _conversation(db)
        db.commit()
        artifact_b = _ready_upload_artifact(db, artifact_store, conv_corrupt, content, "report.csv")
        event_b = _artifact_created_event(db, conv_corrupt, artifact_b.id)
        event_b_id = event_b.id
        conversation_b_id = conv_corrupt.id
        artifact_b_id = artifact_b.id

    safe_b = _sanitize_upload_filename("report.csv", artifact_b_id)
    stem_b, ext_b = posixpath.splitext(safe_b)
    fallback_b = f"{stem_b}-{artifact_b_id.hex[:8]}{ext_b}"
    corrupted = b"corrupted by a workspace writer\n"
    workspace_store.write_file(conversation_b_id, f"uploads/{safe_b}", corrupted.decode())

    assert _process(artifact_store, workspace_store, _envelope(event_b_id)) == ("ack", "synced")
    uploads_b = _uploads_dir(root, conversation_b_id)
    assert (uploads_b / safe_b).read_bytes() == corrupted
    assert (uploads_b / fallback_b).read_bytes() == content
    for name in (safe_b, fallback_b):
        info = os.lstat(uploads_b / name)
        assert stat.S_ISREG(info.st_mode)
        assert not stat.S_ISLNK(info.st_mode)
        assert info.st_nlink == 1


def test_redelivery_after_a_lost_sync_event_acks_already_synced(tmp_path, monkeypatch):
    """A sync event lost between the copy and its commit is NOT repaired.

    The target's digest is the idempotency key (review S5): when redelivery
    finds the artifact's bytes already in place, it acks ``already_synced``
    and emits nothing. The file bytes are the durable truth, the tree load is
    the UI's correlation source, and the id-based artifact-file link (Task 17)
    supersedes the event — so the old event-scan repair is gone by design.
    """
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"crash payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "crash.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
    envelope = _envelope(event_id)
    real_append = sync_module.append_event

    def append_lost(*_args, **_kwargs):
        raise SQLAlchemyError("event commit lost")

    # Delivery 1: the copy succeeds, then the event write is lost.
    monkeypatch.setattr(sync_module, "append_event", append_lost)
    assert _process(artifact_store, workspace_store, envelope) == ("nak", "SQLAlchemyError")

    dest = _uploads_dir(root, conversation_id) / "crash.txt"
    assert dest.read_bytes() == content
    with TestSessionLocal() as db:
        lost = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .count()
        )
        assert lost == 0

    # Delivery 2 (redelivery after the transport recovers): the target already
    # holds the artifact's bytes, so the digest idempotency key acks
    # ``already_synced`` — no rewrite, no re-emission of the lost event.
    monkeypatch.setattr(sync_module, "append_event", real_append)
    assert _process(artifact_store, workspace_store, envelope) == ("ack", "already_synced")
    with TestSessionLocal() as db:
        rows = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .count()
        )
        assert rows == 0
    assert sorted(p.name for p in _uploads_dir(root, conversation_id).iterdir()) == ["crash.txt"]
    assert (_uploads_dir(root, conversation_id) / "crash.txt").read_bytes() == content


def test_workspace_cap_rejections_settle_with_ack_not_endless_redelivery(tmp_path):
    """A workspace cap rejection is permanent for an immutable upload, so ack it.

    Nak keeps redelivering until ``max_deliver`` is spent and the message is
    dropped with no record: the upload can never fit, so it must settle now.
    """
    root, artifact_store, _store = _unified_storage(tmp_path)
    content = b"x" * 64 + b"\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "big.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
    envelope = _envelope(event_id)

    per_file_cap = ConversationWorkspaceStore(root, max_file_bytes=8)
    assert _process(artifact_store, per_file_cap, envelope) == ("ack", "sync_rejected")
    total_cap = ConversationWorkspaceStore(root, max_bytes=8)
    assert _process(artifact_store, total_cap, envelope) == ("ack", "sync_rejected")

    uploads = _uploads_dir(root, conversation_id)
    assert not uploads.exists() or not any(uploads.iterdir())


def test_permanent_collision_at_both_upload_leaves_settles_with_ack(tmp_path):
    """A leaf collision the workspace cannot resolve is permanent: ack it, do not burn max_deliver.

    Workspace write tools accept any relative path, ``uploads/`` included, so both
    the primary leaf and the id-suffixed fallback can already hold foreign bytes.
    Redelivery cannot change that, so the message must settle now (the fallback
    copy raising ``already_exists`` is as permanent as a cap rejection).
    """
    _root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"uploaded report\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id, conversation_id = event.id, conversation.id
        artifact_id, artifact_hex8 = artifact.id, artifact.id.hex[:8]

    safe = _sanitize_upload_filename("report.txt", artifact_id)
    stem, ext = posixpath.splitext(safe)
    primary = f"uploads/{safe}"
    fallback = f"uploads/{stem}-{artifact_hex8}{ext}"
    workspace_store.write_file(conversation_id, primary, "occupied by the model\n")
    workspace_store.write_file(conversation_id, fallback, "occupied as well\n")

    assert _process(artifact_store, workspace_store, _envelope(event_id)) == (
        "ack",
        "sync_rejected",
    )

    # The occupied leaves are untouched, and no phantom sync event was appended.
    assert workspace_store.read_file(conversation_id, primary, max_bytes=4096)["content"].endswith(
        "occupied by the model"
    )
    assert workspace_store.read_file(conversation_id, fallback, max_bytes=4096)["content"].endswith(
        "occupied as well"
    )
    with TestSessionLocal() as db:
        assert (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation_id,
                Event.type == "workspace.file_synced",
            )
            .count()
        ) == 0


# --- A1: filename collision handling ---


def test_duplicate_display_name_lands_on_id_suffixed_fallback(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content_a = b"first report\n"
    content_b = b"second report\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact_a = _ready_upload_artifact(db, artifact_store, conversation, content_a, "report.txt")
        artifact_b = _ready_upload_artifact(db, artifact_store, conversation, content_b, "report.txt")
        event_a = _artifact_created_event(db, conversation, artifact_a.id)
        event_b = _artifact_created_event(db, conversation, artifact_b.id)
        event_a_id, event_b_id = event_a.id, event_b.id
        conversation_id = conversation.id
        id_b_hex = artifact_b.id.hex

    assert _process(artifact_store, workspace_store, _envelope(event_a_id)) == ("ack", "synced")
    assert _process(artifact_store, workspace_store, _envelope(event_b_id)) == ("ack", "synced")

    uploads = _uploads_dir(root, conversation_id)
    fallback = f"report-{id_b_hex[:8]}.txt"
    assert sorted(entry.name for entry in uploads.iterdir()) == sorted(["report.txt", fallback])
    # The first upload is preserved; the colliding second lands on the id-suffixed name.
    assert (uploads / "report.txt").read_bytes() == content_a
    assert (uploads / fallback).read_bytes() == content_b
    for name in ("report.txt", fallback):
        info = os.lstat(uploads / name)
        assert stat.S_ISREG(info.st_mode)
        assert info.st_nlink == 1


# --- A1: skip rules ---


def test_consumer_skips_non_upload_non_ready_and_inactive_scopes(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    cases = {}
    with TestSessionLocal() as db:
        # (1) artifact kind is not "upload"
        _user, _project, conv_kind = _conversation(db)
        db.commit()
        artifact = _raw_artifact(db, conv_kind, display_name="note.txt", kind="analysis_output")
        _publish_raw(db, artifact_store, conv_kind, artifact, b"analysis\n")
        cases["wrong_kind"] = (
            _artifact_created_event(db, conv_kind, artifact.id).id,
            conv_kind.id,
        )

        # (2) upload artifact is not ready
        _user, _project, conv_status = _conversation(db)
        db.commit()
        artifact = _raw_artifact(db, conv_status, display_name="pending.txt", status="staging")
        _publish_raw(db, artifact_store, conv_status, artifact, b"pending\n")
        cases["not_ready"] = (
            _artifact_created_event(db, conv_status, artifact.id).id,
            conv_status.id,
        )

        # (3) archived conversation
        _user, _project, conv_archived = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conv_archived, b"archived\n", "old.txt")
        conv_row = db.get(Conversation, conv_archived.id)
        conv_row.archived_at = datetime.now(UTC)
        db.commit()
        cases["archived_conversation"] = (
            _artifact_created_event(db, db.get(Conversation, conv_archived.id), artifact.id).id,
            conv_archived.id,
        )

        # (4) archived project
        _user, project_archived, conv_proj = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conv_proj, b"archived\n", "old2.txt")
        db.get(Project, project_archived.id).archived_at = datetime.now(UTC)
        db.commit()
        cases["archived_project"] = (
            _artifact_created_event(db, db.get(Conversation, conv_proj.id), artifact.id).id,
            conv_proj.id,
        )

        # (5) event type is not artifact.created
        _user, _project, conv_type = _conversation(db)
        db.commit()
        cases["wrong_event_type"] = (
            _artifact_created_event(
                db, conv_type, uuid.uuid4(), event_type="run_started", payload={}
            ).id,
            conv_type.id,
        )

        # (6) event references a missing artifact row
        _user, _project, conv_missing = _conversation(db)
        db.commit()
        cases["missing_artifact"] = (
            _artifact_created_event(db, conv_missing, uuid.uuid4()).id,
            conv_missing.id,
        )

        # (7) event payload is not valid JSON / lacks a usable artifact_id
        _user, _project, conv_payload = _conversation(db)
        db.commit()
        cases["bad_payload_json"] = (
            _artifact_created_event(db, conv_payload, uuid.uuid4(), payload=None).id,
            conv_payload.id,
        )
        # overwrite with a truly malformed payload row
        bad = db.query(Event).filter(Event.id == cases["bad_payload_json"][0]).one()
        bad.payload = "{not json"
        db.commit()
        cases["missing_artifact_id"] = (
            _artifact_created_event(
                db, conv_payload, uuid.uuid4(), payload={"schema_version": 1}
            ).id,
            conv_payload.id,
        )
        cases["bad_artifact_id"] = (
            _artifact_created_event(
                db, conv_payload, uuid.uuid4(), payload={"artifact_id": "not-a-uuid"}
            ).id,
            conv_payload.id,
        )

    expected = {
        "wrong_kind": ("ack", "ignored_artifact"),
        "not_ready": ("ack", "ignored_artifact"),
        "archived_conversation": ("ack", "inactive_scope"),
        "archived_project": ("ack", "inactive_scope"),
        "wrong_event_type": ("ack", "ignored_event"),
        "missing_artifact": ("ack", "ignored_artifact"),
        "bad_payload_json": ("ack", "malformed_event_payload"),
        "missing_artifact_id": ("ack", "malformed_event_payload"),
        "bad_artifact_id": ("ack", "malformed_event_payload"),
    }
    for case, (event_id, conversation_id) in cases.items():
        assert _process(artifact_store, workspace_store, _envelope(event_id)) == expected[case], case
        # Nothing was written for any skipped event.
        uploads = _uploads_dir(root, conversation_id)
        assert not uploads.exists() or not any(uploads.iterdir()), case

    # Malformed envelopes are acked before any database work.
    for raw in (
        b"not-json",
        b'["not-a-dict"]',
        b'{"event_id": "not-a-uuid"}',
        b'{"no_event_id": true}',
        b"\x00\x01invalid-utf8",
    ):
        assert _process(artifact_store, workspace_store, raw) == ("ack", "malformed_payload"), raw


# --- A1 security: hostile display names cannot escape uploads/ ---


def test_sanitize_upload_filename_maps_hostile_names_to_safe_leaves():
    artifact_id = uuid.UUID("11111111-2222-3333-4444-555555555555")
    fallback = f"upload-{artifact_id.hex[:8]}"
    cases = {
        "../../etc/passwd": "passwd",
        "/etc/evil.txt": "evil.txt",
        "..\\..\\windows\\evil.txt": "evil.txt",
        "C:\\evil\\x.txt": "x.txt",
        "a\x00b.txt": "a_b.txt",
        "report final (v2).txt": "report_final__v2_.txt",
        "..": fallback,
        "....": fallback,
        ".openship-tmp-9": fallback,
        "": fallback,
        "   ": fallback,
    }
    for raw, expected in cases.items():
        safe = _sanitize_upload_filename(raw, artifact_id)
        assert safe == expected, raw
        # The sanitized name is always a single safe leaf inside uploads/.
        assert "/" not in safe and "\\" not in safe and ".." not in safe, raw


def test_hostile_display_names_cannot_escape_the_uploads_directory(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    hostile_names = (
        "../../etc/passwd",
        "/etc/evil.txt",
        "..\\..\\windows\\system.txt",
        "a\x00b.txt",
        "..",
    )
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        conversation_id = conversation.id
        envelopes = {}
        for name in hostile_names:
            content = f"payload for {name!r}\n".encode()
            artifact = _raw_artifact(db, conversation, display_name=name, content=content)
            _publish_raw(db, artifact_store, conversation, artifact, content)
            event = _artifact_created_event(db, db.get(Conversation, conversation_id), artifact.id)
            envelopes[name] = (event.id, content, artifact.id)

    for name, (event_id, content, artifact_id) in envelopes.items():
        assert _process(artifact_store, workspace_store, _envelope(event_id)) == ("ack", "synced"), name

    uploads = _uploads_dir(root, conversation_id)
    expected_names = {
        "../../etc/passwd": "passwd",
        "/etc/evil.txt": "evil.txt",
        "..\\..\\windows\\system.txt": "system.txt",
        "a\x00b.txt": "a_b.txt",
        "..": f"upload-{envelopes['..'][2].hex[:8]}",
    }
    assert sorted(entry.name for entry in uploads.iterdir()) == sorted(expected_names.values())
    for name, expected in expected_names.items():
        event_id, content, _artifact_id = envelopes[name]
        dest = uploads / expected
        assert dest.read_bytes() == content, name
        info = os.lstat(dest)
        assert stat.S_ISREG(info.st_mode)
        assert not stat.S_ISLNK(info.st_mode)
        assert info.st_nlink == 1

    # Nothing escaped: no traversal targets exist anywhere outside the uploads dir.
    assert not (tmp_path / "etc").exists()
    assert not (tmp_path / "windows").exists()
    assert not (root / "etc").exists()
    assert not (root / "windows").exists()
    # The uploads directory holds exactly the sanitized files.
    assert len(list(uploads.iterdir())) == len(expected_names)


# --- ack/nak settlement semantics ---


def test_transient_failures_nak_and_permanent_failures_ack(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"retry me\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "retry.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
        storage_key = artifact.relative_storage_key
    envelope = _envelope(event_id)

    # Transient: workspace root unavailable -> nak (message is retried).
    broken_workspace = ConversationWorkspaceStore(tmp_path / "missing-root")
    action, reason = _process(artifact_store, broken_workspace, envelope)
    assert (action, reason) == ("nak", "WorkspaceStoreError")

    # Transient: artifact store factory fails -> nak.
    def broken_factory():
        raise ArtifactStorageError("storage offline")

    action, reason = _process_message(
        None, TestSessionLocal, broken_factory, lambda: workspace_store, envelope
    )
    assert (action, reason) == ("nak", "ArtifactStorageError")

    # Transient: artifact bytes fail verification on open -> nak, no partial copy.
    source = root / "artifacts" / storage_key
    source.write_bytes(b"corrupted" + content[9:])
    action, reason = _process(artifact_store, workspace_store, envelope)
    assert (action, reason) == ("nak", "ArtifactStorageError")
    uploads = _uploads_dir(root, conversation_id)
    assert not uploads.exists() or not any(uploads.iterdir())

    # Permanent: malformed payloads are acked so redelivery cannot loop forever.
    for raw in (b"not-json", b'{"event_id": "not-a-uuid"}'):
        assert _process(artifact_store, workspace_store, raw) == ("ack", "malformed_payload")


def _make_consumer(broker, artifact_store, workspace_store, **timing):
    return WorkspaceSyncConsumer(
        broker,
        session_factory=TestSessionLocal,
        artifact_store_factory=lambda: artifact_store,
        workspace_store_factory=lambda: workspace_store,
        **{"fetch_timeout": 0.05, "retry_interval": 0.01, "ack_timeout": 1.0, **timing},
    )


@pytest.mark.asyncio
async def test_handle_settles_synced_with_ack_and_transient_failure_with_nak(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"settle me\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "settle.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id

    broker = _FakeBroker()
    consumer = _make_consumer(broker, artifact_store, workspace_store)
    consumer_broken = None
    message = _SyncMessage(_envelope(event_id))
    try:
        async with consumer._pool.reserve() as slot:
            await consumer._handle(slot, message)
        assert message.acks == 1 and message.naks == []
        dest = _uploads_dir(root, conversation_id) / "settle.txt"
        assert dest.read_bytes() == content

        broken = ConversationWorkspaceStore(tmp_path / "missing-root")
        consumer_broken = _make_consumer(broker, artifact_store, broken)
        failed = _SyncMessage(_envelope(event_id))
        async with consumer_broken._pool.reserve() as slot:
            await consumer_broken._handle(slot, failed)
        assert failed.acks == 0 and failed.naks == [1.0]
    finally:
        await consumer._pool.close()
        await consumer._metadata.close()
        if consumer_broken is not None:
            await consumer_broken._pool.close()
            await consumer_broken._metadata.close()


@pytest.mark.asyncio
async def test_run_loop_binds_workspace_sync_stream_and_acks_after_sync(monkeypatch, tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"loop payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "loop.txt")
        event = _artifact_created_event(db, conversation, artifact.id)
        event_id = event.id
        conversation_id = conversation.id
    _open_transport_gate()

    async def ready_topology(**kwargs):
        assert kwargs["apply"] is False
        return SimpleNamespace(ready=True)

    monkeypatch.setattr(sync_module, "ensure_topology", ready_topology)

    stop = asyncio.Event()
    message = _SyncMessage(_envelope(event_id))
    message.stop = stop
    broker = _FakeBroker([message])
    consumer = _make_consumer(broker, artifact_store, workspace_store)
    await asyncio.wait_for(consumer.run(stop), 5)

    assert message.acks == 1 and message.naks == []
    assert (_uploads_dir(root, conversation_id) / "loop.txt").read_bytes() == content
    assert broker.bindings == [
        {
            "stream": "OS_EVENTS",
            "consumer": "workspace-sync-v1",
            "pending_msgs_limit": 1,
            "pending_bytes_limit": 16 * 1024,
        }
    ]
    assert len(broker.unsubscribed) == 1
    assert consumer.ready is False


# --- run_worker starts BOTH consumers concurrently ---


@pytest.mark.asyncio
async def test_run_worker_starts_run_and_sync_consumers_concurrently():
    run_started = asyncio.Event()
    sync_started = asyncio.Event()
    both_running = asyncio.Event()
    closed = []

    class FakeClient:
        def jetstream(self, **kwargs):
            return object()

        async def close(self):
            closed.append(True)

    async def client_factory(**kwargs):
        return FakeClient()

    class FakeRunConsumer:
        def __init__(self, client, *, worker_id=None):
            self.worker_id = worker_id

        async def run(self, stop):
            run_started.set()
            # Only progresses once the sync consumer is also running: proves concurrency.
            await asyncio.gather(run_started.wait(), sync_started.wait())
            both_running.set()
            await stop.wait()

    class FakeSyncConsumer:
        def __init__(self, client):
            self.client = client

        async def run(self, stop):
            sync_started.set()
            await stop.wait()

    stop = asyncio.Event()
    task = asyncio.create_task(
        run_worker(
            stop,
            worker_id="worker-1",
            client_factory=client_factory,
            consumer_factory=FakeRunConsumer,
            sync_consumer_factory=FakeSyncConsumer,
        )
    )
    try:
        await asyncio.wait_for(both_running.wait(), 2)
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)
    assert run_started.is_set() and sync_started.is_set()
    assert closed == [True]


@pytest.mark.asyncio
async def test_run_worker_skips_sync_consumer_when_client_lacks_jetstream():
    ran = []
    closed = []

    class NoJetStreamClient:
        async def close(self):
            closed.append(True)

    async def client_factory(**kwargs):
        return NoJetStreamClient()

    class RunOnlyConsumer:
        def __init__(self, client, *, worker_id=None):
            pass

        async def run(self, stop):
            ran.append("run")
            await stop.wait()

    stop = asyncio.Event()
    task = asyncio.create_task(
        run_worker(
            stop,
            client_factory=client_factory,
            consumer_factory=RunOnlyConsumer,
            sync_consumer_factory=WorkspaceSyncConsumer,
        )
    )
    try:
        await asyncio.sleep(0.05)
        assert ran == ["run"]
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)
    assert closed == [True]


@pytest.mark.asyncio
async def test_run_worker_cancels_sibling_and_propagates_consumer_failure():
    sibling_started = asyncio.Event()
    cancel_seen = asyncio.Event()
    closed = []

    class FakeClient:
        async def close(self):
            closed.append(True)

    async def client_factory(**kwargs):
        return FakeClient()

    class WaiterConsumer:
        def __init__(self, client, *, worker_id=None):
            pass

        async def run(self, stop):
            sibling_started.set()
            try:
                await stop.wait()
            except asyncio.CancelledError:
                cancel_seen.set()
                raise

    class ExplodingSyncConsumer:
        def __init__(self, client):
            pass

        async def run(self, stop):
            await sibling_started.wait()
            raise RuntimeError("sync exploded")

    stop = asyncio.Event()
    with pytest.raises(RuntimeError, match="sync exploded"):
        await asyncio.wait_for(
            run_worker(
                stop,
                client_factory=client_factory,
                consumer_factory=WaiterConsumer,
                sync_consumer_factory=ExplodingSyncConsumer,
            ),
            2,
        )
    assert cancel_seen.is_set()
    assert closed == [True]


# --- E3: the synced copy is released with the artifact it mirrors ---
#
# The consumer writes `uploads/<sanitized display_name>`. `remove_synced_copy`
# is the matching release door: it resolves that same leaf for the artifact's
# own conversation under the same conversation write lock, and unlinks it only
# when the leaf's recorded sha256 is exactly the artifact's. A diverged,
# missing, unreadable, symlinked, foreign-conversation or hardlinked target is
# left alone, and a target that cannot be proven is never deleted.


def test_remove_synced_copy_deletes_the_leaf_holding_the_artifacts_digest(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"quarterly report payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / "report.csv").exists()
    # The release door unlinks the mirrored leaf only: the uploads dir survives.
    assert uploads.is_dir()


def test_remove_synced_copy_leaves_a_diverged_leaf_and_reports_no_removal(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    diverged = b"somebody else edited this file\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", diverged.decode())
        assert remove_synced_copy(workspace_store, artifact) is False

    leaf = _uploads_dir(root, conversation_id) / "report.csv"
    assert leaf.read_bytes() == diverged
    info = os.lstat(leaf)
    assert stat.S_ISREG(info.st_mode)
    assert info.st_nlink == 1


def test_remove_synced_copy_reports_no_removal_for_a_missing_target(tmp_path):
    """No synced copy: nothing to remove, and no workspace side effects."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"never copied into the workspace\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        assert remove_synced_copy(workspace_store, artifact) is False

    # The probe opens the conversation dir read-side, so an absent target does
    # not materialize the conversation dir, its lock file, or an uploads dir.
    assert not (root / UPLOADS_SUBDIR / str(conversation_id)).exists()


def test_remove_synced_copy_refuses_a_symlinked_leaf(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "keep.txt", content.decode())
        workspace_store.mkdir(conversation_id, "uploads")
        uploads = _uploads_dir(root, conversation_id)
        (uploads / "report.csv").symlink_to("../keep.txt")

        with pytest.raises(WorkspaceStoreError) as exc_info:
            remove_synced_copy(workspace_store, artifact)
        assert exc_info.value.code == "symlink_not_allowed"

    uploads = _uploads_dir(root, conversation_id)
    assert (uploads / "report.csv").is_symlink()
    assert (root / UPLOADS_SUBDIR / str(conversation_id) / "keep.txt").read_bytes() == content


def test_remove_synced_copy_refuses_a_hardlinked_leaf(tmp_path):
    """A leaf with more than one name is not the artifact's copy to remove."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"shared bytes payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        os.link(uploads / "report.csv", uploads / "keep.txt")

        assert remove_synced_copy(workspace_store, artifact) is False

    assert (uploads / "report.csv").read_bytes() == content
    assert (uploads / "keep.txt").read_bytes() == content


def test_remove_synced_copy_touches_only_the_artifacts_conversation(tmp_path):
    """Same display name, same bytes, two conversations: only the owner's copy goes."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the same payload in two conversations\n"
    with TestSessionLocal() as db:
        _user_a, _project_a, conversation_a = _conversation(db)
        _user_b, _project_b, conversation_b = _conversation(db)
        db.commit()
        artifact_a = _ready_upload_artifact(db, artifact_store, conversation_a, content, "report.csv")
        _ready_upload_artifact(db, artifact_store, conversation_b, content, "report.csv")
        workspace_store.write_file(conversation_a.id, "uploads/report.csv", content.decode())
        workspace_store.write_file(conversation_b.id, "uploads/report.csv", content.decode())
        other_leaf = root / UPLOADS_SUBDIR / str(conversation_b.id) / "uploads" / "report.csv"

        assert remove_synced_copy(workspace_store, artifact_a) is True
        assert other_leaf.read_bytes() == content

    assert not (root / UPLOADS_SUBDIR / str(conversation_a.id) / "uploads" / "report.csv").exists()
    assert other_leaf.read_bytes() == content


# --- Review wave I: the door MOVES the leaf before it deletes it (findings 1+2) ---
#
# Finding 1. The conversation write lock serializes the store's own writers and
# the API. It does NOT serialize the sandbox, which writes into the same tree
# through the bind mount without taking the lock. A check-then-unlink on the
# leaf NAME therefore removes whatever is at that name when the delete happens,
# not the bytes the door hashed. So the door: hashes the leaf, renames that
# NAME onto a reserved `.openship-tmp-*` staging name in the same directory,
# opens the staged name, and unlinks only when the inode behind it is the inode
# whose bytes it hashed. A staged inode that is not provably the artifact's
# copy is restored to its own name.
#
# Finding 2. When the primary leaf holds foreign bytes the consumer lands the
# artifact's copy on `uploads/<stem>-<artifact.id.hex[:8]>[ext]`, so the door
# probes that leaf too, with the same protocol.
#
# `staging_names()` is the invariant every outcome is checked against: a
# `.openship-tmp-*` entry left in `uploads/` is a copy that escaped the door,
# and the maintenance sweep is the only thing that reaps it.


def _staging_names(uploads: Path) -> list[str]:
    return sorted(entry.name for entry in os.scandir(uploads) if entry.name.startswith(_TMP_PREFIX))


def _sandbox_replace(uploads: Path, leaf: str, payload: bytes) -> int:
    """Replace `leaf` the way the sandbox's bind-mount writer does: publish a fresh
    inode onto the name with `os.replace`, and take no conversation lock."""
    staged = uploads / f"sandbox-{uuid.uuid4().hex}"
    fd = os.open(
        staged,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(staged, uploads / leaf)
    return os.lstat(uploads / leaf).st_ino


def _fallback_leaf_name(artifact, display_name: str) -> str:
    """The consumer's collision-fallback leaf, derived exactly as the consumer derives it."""
    stem, ext = posixpath.splitext(_sanitize_upload_filename(display_name, artifact.id))
    return f"{stem}-{artifact.id.hex[:8]}{ext}"


def test_remove_synced_copy_survives_a_leaf_the_sandbox_replaces_at_the_move(tmp_path, monkeypatch):
    """The inode the door unlinks is the inode it hashed: the replacement survives."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    foreign = b"landed through the bind mount after the door hashed the leaf\n"
    uploads = tmp_path / "unset"
    real_rename = os.rename
    replaced: list[int] = []

    def replace_at_the_move(src, dst, *, src_dir_fd=None, dst_dir_fd=None, **kwargs):
        # The out-of-band writer lands its replacement exactly in the window the
        # door leaves open between its last look at the name and its delete.
        if not replaced and src == "report.csv":
            replaced.append(_sandbox_replace(uploads, "report.csv", foreign))
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **kwargs)

    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        monkeypatch.setattr(os, "rename", replace_at_the_move)
        assert remove_synced_copy(workspace_store, artifact) is False

    leaf = uploads / "report.csv"
    assert leaf.read_bytes() == foreign
    # The replacement is the very file the writer published: same inode, same name.
    assert os.lstat(leaf).st_ino == replaced[0]
    assert _staging_names(uploads) == []


def test_remove_synced_copy_reports_no_removal_when_the_leaf_vanishes_before_the_move(
    tmp_path, monkeypatch
):
    """A leaf removed out-of-band after the hash is no removal, and no side effects."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        real_hash = ConversationWorkspaceStore._hash_fd

        def hash_then_vanish(fd: int) -> str:
            digest = real_hash(fd)
            os.unlink(uploads / "report.csv")
            return digest

        monkeypatch.setattr(workspace_store, "_hash_fd", hash_then_vanish, raising=False)
        assert remove_synced_copy(workspace_store, artifact) is False

    assert not (uploads / "report.csv").exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_restores_the_leaf_when_the_staged_unlink_fails(tmp_path, monkeypatch):
    """A failed delete is undone: the hashed inode lands back on its own name.

    The undo is a no-clobber move (`os.link` onto the free name, then unlink of
    the staged name), so the restore's own unlink is a second unlink of the same
    staged name. The injected failure is therefore one-shot: the door's delete
    fails, the undo's unlink succeeds. `leaf` is free here, so the undo leaves
    nothing behind.
    """
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        real_unlink = os.unlink
        exploded: list[str] = []

        def exploding_staged_unlink(path, *args, **kwargs):
            if isinstance(path, str) and path.startswith(_TMP_PREFIX) and not exploded:
                exploded.append(path)
                raise OSError(errno.EIO, "staged unlink refused")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", exploding_staged_unlink)
        with pytest.raises(WorkspaceStoreError) as exc_info:
            remove_synced_copy(workspace_store, artifact)
    assert exc_info.value.code == "workspace_io_error"
    assert len(exploded) == 1

    leaf = uploads / "report.csv"
    assert leaf.read_bytes() == content
    assert os.lstat(leaf).st_nlink == 1
    assert _staging_names(uploads) == []


def test_remove_synced_copy_leaves_no_staging_name_after_a_verified_removal(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / "report.csv").exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_leaves_no_staging_name_behind_a_diverged_leaf(tmp_path):
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    diverged = b"somebody else edited this file\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", diverged.decode())
        assert remove_synced_copy(workspace_store, artifact) is False

    uploads = _uploads_dir(root, conversation_id)
    assert (uploads / "report.csv").read_bytes() == diverged
    assert _staging_names(uploads) == []


# --- Finding 2: the collision-fallback leaf is a real copy, so it is released too ---


def test_remove_synced_copy_removes_the_collision_fallback_leaf(tmp_path):
    """The copy landed on `uploads/<stem>-<id8><ext>`: deleting the artifact removes it."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        fallback = _fallback_leaf_name(artifact, "report.csv")
        assert fallback == f"report-{artifact.id.hex[:8]}.csv"
        workspace_store.write_file(conversation_id, f"uploads/{fallback}", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / fallback).exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_removes_the_extensionless_fallback_leaf(tmp_path):
    """A display name the sanitizer maps to `upload-<id8>` keeps the same fallback split."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"hostile display name payload\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _raw_artifact(db, conversation, display_name="..", content=content)
        _publish_raw(db, artifact_store, conversation, artifact, content)
        conversation_id = conversation.id
        primary = _sanitize_upload_filename("..", artifact.id)
        fallback = _fallback_leaf_name(artifact, "..")
        assert primary == f"upload-{artifact.id.hex[:8]}"
        assert fallback == f"upload-{artifact.id.hex[:8]}-{artifact.id.hex[:8]}"
        workspace_store.write_file(conversation_id, f"uploads/{fallback}", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / fallback).exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_removes_only_the_fallback_when_the_primary_holds_foreign_bytes(
    tmp_path,
):
    """The shape the consumer produces on a collision: only the artifact's copy goes."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    foreign = b"another upload owns this leaf\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        fallback = _fallback_leaf_name(artifact, "report.csv")
        workspace_store.write_file(conversation_id, "uploads/report.csv", foreign.decode())
        workspace_store.write_file(conversation_id, f"uploads/{fallback}", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert (uploads / "report.csv").read_bytes() == foreign
    assert not (uploads / fallback).exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_removes_both_leaves_when_both_carry_the_artifacts_bytes(tmp_path):
    """Redelivery after a collision leaves two exact copies; a delete releases both."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        fallback = _fallback_leaf_name(artifact, "report.csv")
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        workspace_store.write_file(conversation_id, f"uploads/{fallback}", content.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / "report.csv").exists()
    assert not (uploads / fallback).exists()
    assert _staging_names(uploads) == []


def test_remove_synced_copy_leaves_a_fallback_leaf_holding_foreign_bytes(tmp_path):
    """The fallback leaf is a candidate, not a target: foreign bytes survive there too."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    foreign = b"the neighbouring upload's bytes\n"
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        fallback = _fallback_leaf_name(artifact, "report.csv")
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        workspace_store.write_file(conversation_id, f"uploads/{fallback}", foreign.decode())
        assert remove_synced_copy(workspace_store, artifact) is True

    uploads = _uploads_dir(root, conversation_id)
    assert not (uploads / "report.csv").exists()
    assert (uploads / fallback).read_bytes() == foreign
    assert _staging_names(uploads) == []


# --- Review wave J: the undo is a NO-CLOBBER move onto the leaf name (BLOCKING) ---
#
# The move opens a second window the wave I tests never reach. After
# `os.rename(leaf -> staged)` the `leaf` name is FREE, and the sandbox writes
# into this same tree through the bind mount without the conversation flock: it
# can create its OWN file at `leaf` while the door holds the staged name. A
# plain rename back would replace that file — an inode the door never hashed and
# never owned. So the undo lands the staged inode on `leaf` only when the name is
# free (`os.link` with `follow_symlinks=False`, then unlink of the staged name),
# and leaves the staged name in place when `os.link` reports `EEXIST`. A staged
# name the undo leaves behind is reaped by the age-bounded `prune_stale_tmp`
# sweep, which is why the sweep reaches nested directories (asserted below).


def test_remove_synced_copy_does_not_clobber_a_leaf_created_after_the_move(tmp_path, monkeypatch):
    """The window between the move and the unlink: the sandbox's leaf survives the undo."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    foreign = b"the sandbox created this leaf while the door held the staged name\n"
    uploads = tmp_path / "unset"
    real_unlink = os.unlink
    landed: list[int] = []

    def fail_the_doors_staged_unlink(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith(_TMP_PREFIX) and not landed:
            # The hashed inode is already staged, so `report.csv` is a free name:
            # the out-of-band writer lands its own fresh inode there.
            landed.append(_sandbox_replace(uploads, "report.csv", foreign))
            raise OSError(errno.EIO, "staged unlink refused")
        return real_unlink(path, *args, **kwargs)

    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        monkeypatch.setattr(os, "unlink", fail_the_doors_staged_unlink)
        with pytest.raises(WorkspaceStoreError) as exc_info:
            remove_synced_copy(workspace_store, artifact)

    assert exc_info.value.code == "workspace_io_error"
    leaf = uploads / "report.csv"
    # The replacement is the writer's own file: same inode, same name, same bytes.
    assert leaf.read_bytes() == foreign
    assert os.lstat(leaf).st_ino == landed[0]
    assert os.lstat(leaf).st_nlink == 1
    # The inode the door hashed is not destroyed: the undo leaves it at the staged name.
    staged = _staging_names(uploads)
    assert len(staged) == 1
    assert (uploads / staged[0]).read_bytes() == content
    assert os.lstat(uploads / staged[0]).st_nlink == 1


def test_remove_synced_copy_left_behind_by_the_undo_is_swept_by_the_nested_prune(
    tmp_path, monkeypatch
):
    """The coupling: an unrecoverable staged name is what the sweep reaps, leaf intact."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    from src.openship.workspace.maintenance import prune_stale_tmp

    content = b"the artifact's own bytes\n"
    foreign = b"the sandbox created this leaf while the door held the staged name\n"
    uploads = tmp_path / "unset"
    real_unlink = os.unlink
    landed: list[int] = []

    def fail_the_doors_staged_unlink(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith(_TMP_PREFIX) and not landed:
            landed.append(_sandbox_replace(uploads, "report.csv", foreign))
            raise OSError(errno.EIO, "staged unlink refused")
        return real_unlink(path, *args, **kwargs)

    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        monkeypatch.setattr(os, "unlink", fail_the_doors_staged_unlink)
        with pytest.raises(WorkspaceStoreError):
            remove_synced_copy(workspace_store, artifact)

    staged = _staging_names(uploads)
    assert len(staged) == 1
    old = time.time() - 7200
    os.utime(uploads / staged[0], (old, old))
    assert prune_stale_tmp(workspace_store, max_age_seconds=3600) == 1
    assert _staging_names(uploads) == []
    assert (uploads / "report.csv").read_bytes() == foreign


def test_remove_synced_copy_reports_no_removal_when_the_purge_takes_the_staged_name(
    tmp_path, monkeypatch
):
    """A staged name a purge stole is no removal, and the undo stays silent about it."""
    root, artifact_store, workspace_store = _unified_storage(tmp_path)
    content = b"the artifact's own bytes\n"
    uploads = tmp_path / "unset"
    staged_names: list[str] = []
    real_rename = os.rename

    def record_the_staged_name(src, dst, *, src_dir_fd=None, dst_dir_fd=None, **kwargs):
        result = real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **kwargs)
        if src == "report.csv":
            staged_names.append(dst)
        return result

    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        db.commit()
        artifact = _ready_upload_artifact(db, artifact_store, conversation, content, "report.csv")
        conversation_id = conversation.id
        workspace_store.write_file(conversation_id, "uploads/report.csv", content.decode())
        uploads = _uploads_dir(root, conversation_id)
        real_hash = ConversationWorkspaceStore._hash_fd

        def hash_then_purge_takes_the_name(fd: int) -> str:
            digest = real_hash(fd)
            if staged_names:
                os.unlink(uploads / staged_names[0])
            return digest

        monkeypatch.setattr(os, "rename", record_the_staged_name)
        monkeypatch.setattr(workspace_store, "_hash_fd", hash_then_purge_takes_the_name, raising=False)
        assert remove_synced_copy(workspace_store, artifact) is False

    assert not (uploads / "report.csv").exists()
    assert _staging_names(uploads) == []