import base64
import hashlib
import json
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

import src.openship.artifacts.service as artifacts_service
from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import ArtifactQuota
from src.openship.artifacts.service import (
    begin_artifact_delete,
    decode_artifact_name,
    finish_artifact_delete,
    mark_artifact_ready,
    parse_sha256_digest,
    reserve_artifact,
)
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.database.session import SessionLocal
from src.openship.runs.models import Event, Run
from src.openship.workspace.models import Project
from src.openship.workspace.store import ConversationWorkspaceStore, WorkspaceStoreError


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(username=f"artifact_{suffix}", email=f"{suffix}@example.test", password_hash="hash")
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Artifact project")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="Artifacts")
    db.add(conversation)
    db.commit()
    return project, conversation


def test_digest_and_percent_encoded_name_validation():
    digest = hashlib.sha256(b"hello").digest()
    assert parse_sha256_digest("sha-256=" + base64.b64encode(digest).decode()) == digest.hex()
    assert decode_artifact_name("hello%20world.txt") == "hello world.txt"
    for invalid in ("sha-256=", "md5=abc", "sha-256=abcd"):
        with pytest.raises(ValueError):
            parse_sha256_digest(invalid)
    for invalid in ("%2e%2e", "a%2Fb", "a%5Cb", "%00", "%FF", "%GG"):
        with pytest.raises(ValueError):
            decode_artifact_name(invalid)


def test_reservation_is_caller_owned_and_digest_bound_replay(monkeypatch):
    monkeypatch.setattr(settings, "artifact_conversation_quota_bytes", 100)
    monkeypatch.setattr(settings, "artifact_project_quota_bytes", 200)
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        key = str(uuid.uuid4())
        artifact = reserve_artifact(
            db,
            conversation.id,
            project.id,
            32,
            "upload",
            key,
            expected_sha256=hashlib.sha256(b"body").hexdigest(),
            display_name="input.txt",
            media_type="text/plain",
        )
        assert artifact.status == "staging"
        assert db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).count() == 2
        with pytest.raises(HTTPException) as pending:
            reserve_artifact(
                db,
                conversation.id,
                project.id,
                32,
                "upload",
                key,
                expected_sha256=hashlib.sha256(b"body").hexdigest(),
                display_name="input.txt",
                media_type="text/plain",
            )
        assert pending.value.status_code == 409
        mark_artifact_ready(
            db,
            artifact.id,
            ArtifactRef(
                id=artifact.id,
                sha256=hashlib.sha256(b"body").hexdigest(),
                size_bytes=4,
                media_type="text/plain",
            ),
        )
        db.commit()

        replay = reserve_artifact(
            db,
            conversation.id,
            project.id,
            32,
            "upload",
            key,
            expected_sha256=hashlib.sha256(b"body").hexdigest(),
            display_name="input.txt",
            media_type="text/plain",
        )
        assert replay.id == artifact.id
        with pytest.raises(HTTPException) as changed:
            reserve_artifact(
                db,
                conversation.id,
                project.id,
                32,
                "upload",
                key,
                expected_sha256=hashlib.sha256(b"different body").hexdigest(),
                display_name="input.txt",
                media_type="text/plain",
            )
        assert changed.value.status_code == 409
    finally:
        db.close()


def test_quota_reservation_transfers_reserved_to_committed_bytes(monkeypatch):
    monkeypatch.setattr(settings, "artifact_conversation_quota_bytes", 100)
    monkeypatch.setattr(settings, "artifact_project_quota_bytes", 200)
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = reserve_artifact(
            db,
            conversation.id,
            project.id,
            32,
            "search_result",
            str(uuid.uuid4()),
            display_name="search-results.json",
            media_type="application/json",
        )
        db.commit()
        observed = ArtifactRef(
            id=artifact.id,
            sha256=hashlib.sha256(b"{}").hexdigest(),
            size_bytes=2,
            media_type="application/json",
        )
        ready = mark_artifact_ready(db, artifact.id, observed)
        db.commit()

        assert ready.status == "ready"
        assert ready.size_bytes == 2
        quotas = db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).all()
        assert sum(quota.reserved_bytes for quota in quotas) == 0
        assert len(quotas) == 2
        assert {quota.committed_bytes for quota in quotas} == {2}
    finally:
        db.close()


def test_active_run_pins_selected_artifact_from_deletion():
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        body = b"{}"
        digest = hashlib.sha256(body).hexdigest()
        artifact = reserve_artifact(
            db,
            conversation.id,
            project.id,
            32,
            "search_result",
            str(uuid.uuid4()),
            expected_sha256=digest,
            display_name="search-results.json",
            media_type="application/json",
        )
        mark_artifact_ready(
            db,
            artifact.id,
            ArtifactRef(
                id=artifact.id,
                sha256=digest,
                size_bytes=len(body),
                media_type="application/json",
            ),
        )
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            execution_configuration=json.dumps(
                {"selected_artifacts": [{"id": str(artifact.id), "sha256": digest}]}
            ),
        )
        db.add(run)
        db.commit()

        with pytest.raises(HTTPException) as pinned:
            begin_artifact_delete(db, conversation.user_id, artifact.id)

        assert pinned.value.status_code == 409
        assert db.query(type(artifact)).filter_by(id=artifact.id).one().status == "ready"
    finally:
        db.close()


def test_delete_finishes_tombstone_and_releases_both_quota_scopes():
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        body = b"{}"
        digest = hashlib.sha256(body).hexdigest()
        artifact = reserve_artifact(
            db,
            conversation.id,
            project.id,
            32,
            "search_result",
            str(uuid.uuid4()),
            expected_sha256=digest,
            display_name="search-results.json",
            media_type="application/json",
        )
        mark_artifact_ready(
            db,
            artifact.id,
            ArtifactRef(
                id=artifact.id,
                sha256=digest,
                size_bytes=len(body),
                media_type="application/json",
            ),
        )
        db.commit()

        tombstone = begin_artifact_delete(db, conversation.user_id, artifact.id)
        db.commit()
        assert tombstone.status == "deleting"
        deleted = finish_artifact_delete(db, artifact.id)
        db.commit()

        quotas = db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).all()
        assert deleted.status == "deleted"
        assert len(quotas) == 2
        assert all(row.committed_bytes == 0 and row.committed_count == 0 for row in quotas)
    finally:
        db.close()


def test_reservation_rejects_conversation_project_mismatch():
    db = SessionLocal()
    try:
        _project, conversation = _conversation(db)
        other_user = User(
            username=f"other_{uuid.uuid4().hex}",
            email=f"other_{uuid.uuid4().hex}@example.test",
            password_hash="hash",
        )
        db.add(other_user)
        db.flush()
        other_project = Project(owner_user_id=other_user.id, name="Other")
        db.add(other_project)
        db.commit()

        with pytest.raises(HTTPException) as error:
            reserve_artifact(
                db,
                conversation.id,
                other_project.id,
                10,
                "upload",
                str(uuid.uuid4()),
                display_name="x.txt",
                media_type="text/plain",
            )
        assert error.value.status_code == 404
    finally:
        db.close()


# --- Review E3: the artifact delete takes its synced workspace copy with it ---
#
# The workspace-sync consumer lands `uploads/<sanitized display_name>` beside
# the conversation. Deleting the artifact must take that copy with it, but only
# when the leaf's recorded sha256 is exactly the artifact's, and never at the
# cost of the delete: every workspace-side failure is swallowed after the row
# is tombstoned, leaving the delete's own validation, quota transfer and event
# publishing exactly as they were.

_WORKSPACE_SUBDIR = "workspaces"


def _workspace_volume(monkeypatch, tmp_path) -> Path:
    """Point the configured workspace root at an empty volume; return that root."""
    root = tmp_path / "workspace-volume"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "workspace_root", root)
    return root


def _upload_leaf(root: Path, conversation_id: uuid.UUID, name: str) -> Path:
    return root / _WORKSPACE_SUBDIR / str(conversation_id) / "uploads" / name


def _ready_upload(db, project, conversation, content: bytes, display_name: str):
    """A ready upload artifact whose recorded sha256 is the digest of `content`."""
    digest = hashlib.sha256(content).hexdigest()
    artifact = reserve_artifact(
        db,
        conversation.id,
        project.id,
        len(content),
        "upload",
        str(uuid.uuid4()),
        expected_sha256=digest,
        display_name=display_name,
        media_type="text/plain",
        source="upload",
    )
    mark_artifact_ready(
        db,
        artifact.id,
        ArtifactRef(
            id=artifact.id,
            sha256=digest,
            size_bytes=len(content),
            media_type="text/plain",
        ),
    )
    db.commit()
    return artifact


def _delete(db, user_id, artifact_id) -> str:
    """The route's service sequence: durable tombstone, then finish the delete."""
    begin_artifact_delete(db, user_id, artifact_id)
    db.commit()
    deleted = finish_artifact_delete(db, artifact_id)
    db.commit()
    return deleted.status


def test_delete_removes_the_synced_copy_and_keeps_its_own_transfers(monkeypatch, tmp_path):
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"report body\n"
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        workspace_store.write_file(conversation.id, "uploads/report.csv", content.decode())
        status = _delete(db, conversation.user_id, artifact.id)
        quotas = db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).all()
        # The route publishes `artifact.deleted`; the delete path adds no event,
        # no status value and no row of its own.
        events = db.query(Event).filter_by(conversation_id=conversation.id).count()
        conversation_id = conversation.id
    finally:
        db.close()

    assert status == "deleted"
    assert len(quotas) == 2
    assert all(row.committed_bytes == 0 and row.committed_count == 0 for row in quotas)
    assert events == 0
    assert not _upload_leaf(root, conversation_id, "report.csv").exists()


def test_delete_leaves_a_diverged_sync_copy_in_place_and_still_finishes(monkeypatch, tmp_path):
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"the artifact's own bytes\n"
    diverged = b"somebody else wrote this file\n"
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        workspace_store.write_file(conversation.id, "uploads/report.csv", diverged.decode())
        status = _delete(db, conversation.user_id, artifact.id)
        quotas = db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).all()
        conversation_id = conversation.id
    finally:
        db.close()

    assert status == "deleted"
    assert all(row.committed_bytes == 0 and row.committed_count == 0 for row in quotas)
    assert _upload_leaf(root, conversation_id, "report.csv").read_bytes() == diverged


def test_delete_finishes_when_the_sync_copy_is_missing(monkeypatch, tmp_path):
    root = _workspace_volume(monkeypatch, tmp_path)
    content = b"never synced into the workspace\n"
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        status = _delete(db, conversation.user_id, artifact.id)
        conversation_id = conversation.id
    finally:
        db.close()

    assert status == "deleted"
    # No workspace volume traffic for a conversation that never had a copy:
    # the delete does not materialize the conversation dir.
    assert not (root / _WORKSPACE_SUBDIR / str(conversation_id)).exists()


def test_delete_finishes_and_removes_nothing_for_a_symlinked_sync_copy(monkeypatch, tmp_path):
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"the artifact's own bytes\n"
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        workspace_store.write_file(conversation.id, "keep.txt", content.decode())
        workspace_store.mkdir(conversation.id, "uploads")
        _upload_leaf(root, conversation.id, "report.csv").symlink_to("../keep.txt")
        status = _delete(db, conversation.user_id, artifact.id)
        conversation_id = conversation.id
    finally:
        db.close()

    assert status == "deleted"
    leaf = _upload_leaf(root, conversation_id, "report.csv")
    assert leaf.is_symlink()
    assert (root / _WORKSPACE_SUBDIR / str(conversation_id) / "keep.txt").read_bytes() == content


@pytest.mark.parametrize(
    "failure",
    [
        OSError("workspace volume is down"),
        WorkspaceStoreError("workspace_unavailable", "workspace root is not readable"),
        WorkspaceStoreError("invalid_path", "reserved workspace name is not writable: .openship-tmp-7-1"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "not text"),
        ValueError("workspace quota limits must be >= 1"),
    ],
)
def test_delete_swallows_every_workspace_side_failure(monkeypatch, tmp_path, caplog, failure):
    """Only the environmental and domain set the release door can actually hit."""
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"report body\n"

    def exploding_store():
        raise failure

    monkeypatch.setattr(artifacts_service, "build_workspace_store", exploding_store)
    caplog.set_level("DEBUG")
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        workspace_store.write_file(conversation.id, "uploads/report.csv", content.decode())
        status = _delete(db, conversation.user_id, artifact.id)
        quotas = db.query(ArtifactQuota).filter(ArtifactQuota.project_id == project.id).all()
        conversation_id = conversation.id
    finally:
        db.close()

    assert status == "deleted"
    assert all(row.committed_bytes == 0 and row.committed_count == 0 for row in quotas)
    assert _upload_leaf(root, conversation_id, "report.csv").read_bytes() == content
    assert any(record.levelname == "DEBUG" for record in caplog.records)


@pytest.mark.parametrize(
    "defect",
    [
        TypeError("display_name is not a str"),
        AttributeError("'NoneType' object has no attribute 'replace'"),
    ],
)
def test_delete_propagates_a_programming_defect_in_the_release_door(
    monkeypatch, tmp_path, caplog, defect
):
    """A typo is not an I/O condition: swallowing it hides the bug and the copy."""
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"report body\n"

    def exploding_store():
        raise defect

    monkeypatch.setattr(artifacts_service, "build_workspace_store", exploding_store)
    caplog.set_level("DEBUG")
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = _ready_upload(db, project, conversation, content, "report.csv")
        workspace_store.write_file(conversation.id, "uploads/report.csv", content.decode())
        begin_artifact_delete(db, conversation.user_id, artifact.id)
        db.commit()
        with pytest.raises(type(defect)):
            finish_artifact_delete(db, artifact.id)
        db.rollback()
        conversation_id = conversation.id
    finally:
        db.close()

    assert _upload_leaf(root, conversation_id, "report.csv").read_bytes() == content
    assert "artifact_workspace_copy_release_failed" not in caplog.text


def test_delete_still_refuses_a_staging_artifact_and_leaves_its_sync_copy(monkeypatch, tmp_path):
    """The delete's own door stays shut: a refused delete removes no workspace bytes."""
    root = _workspace_volume(monkeypatch, tmp_path)
    workspace_store = ConversationWorkspaceStore(root)
    content = b"reservation only\n"
    digest = hashlib.sha256(content).hexdigest()
    db = SessionLocal()
    try:
        project, conversation = _conversation(db)
        artifact = reserve_artifact(
            db,
            conversation.id,
            project.id,
            len(content),
            "upload",
            str(uuid.uuid4()),
            expected_sha256=digest,
            display_name="report.csv",
            media_type="text/plain",
            source="upload",
        )
        db.commit()
        workspace_store.write_file(conversation.id, "uploads/report.csv", content.decode())
        with pytest.raises(HTTPException) as error:
            begin_artifact_delete(db, conversation.user_id, artifact.id)
        assert error.value.status_code == 409
        db.rollback()
        assert artifact.status == "staging"
        conversation_id = conversation.id
    finally:
        db.close()

    assert _upload_leaf(root, conversation_id, "report.csv").read_bytes() == content
