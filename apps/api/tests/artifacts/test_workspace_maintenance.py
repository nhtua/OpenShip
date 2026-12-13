"""Explicit workspace purge and coordinated artifact restore behavior."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.openship import config
from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.maintenance import reconcile_artifacts
from src.openship.artifacts.models import Artifact, ArtifactQuota
from src.openship.artifacts.service import mark_artifact_ready, reserve_artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.database.models import Base
from src.openship.messaging.models import MessageTransportState
from src.openship.runs.models import ACTIVE_RUN_STATUSES, Outbox, Run
from src.openship.sandboxes.models import WorkflowSandbox
from src.openship.workspace.models import ConversationWorkspace, Project
from src.openship.workspace.posix import _TMP_PREFIX
from src.openship.workspace.service import ensure_workspace
from src.openship.workspace.store import ConversationWorkspaceStore


@contextmanager
def _isolated_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    try:
        with factory() as db:
            db.add(
                MessageTransportState(
                    id=1,
                    installation_id=uuid.uuid4(),
                    transport_epoch=uuid.uuid4(),
                    active=False,
                )
            )
            db.commit()
        with factory() as db:
            yield db
    finally:
        engine.dispose()


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"purge_{suffix[:10]}",
        email=f"purge_{suffix}@example.test",
        password_hash="fixture-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Retention fixture")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="Files")
    db.add(conversation)
    db.flush()
    return user, project, conversation


def _saved_artifact(db, store, project, conversation, body: bytes, name="saved.txt"):
    digest = hashlib.sha256(body).hexdigest()
    artifact = reserve_artifact(
        db,
        conversation.id,
        project.id,
        len(body),
        "upload",
        str(uuid.uuid4()),
        expected_sha256=digest,
        display_name=name,
        media_type="text/plain",
    )
    ref = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=len(body),
        media_type="text/plain",
    )
    staged = store.stage(
        artifact.id,
        [body],
        ref,
        project_id=project.id,
        conversation_id=conversation.id,
    )
    store.publish_file(staged, artifact.relative_storage_key)
    mark_artifact_ready(db, artifact.id, ref)
    db.flush()
    return artifact


def test_purge_plan_is_non_mutating_and_purge_keeps_digest_tombstone(tmp_path):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "purge-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        artifact = _saved_artifact(
            db, store, project, conversation, b"keep these bytes"
        )
        db.commit()
        digest = artifact.sha256
        key = artifact.relative_storage_key

        plan = plan_workspace_purge(db, workspace.id)
        assert plan.storage_id == str(store.storage_id)
        assert [item.artifact_id for item in plan.items] == [str(artifact.id)]
        preview = purge_workspace(db, store, plan, dry_run=True)
        db.expire_all()
        assert preview.dry_run is True
        assert preview.deleted == 0
        assert db.get(Artifact, artifact.id).status == "ready"
        assert (store.root / key).read_bytes() == b"keep these bytes"
        assert db.get(ConversationWorkspace, workspace.id).status == "available"

        report = purge_workspace(db, store, plan)
        db.expire_all()
        tombstone = db.get(Artifact, artifact.id)
        quotas = db.query(ArtifactQuota).filter_by(project_id=project.id).all()
        assert report.deleted == report.examined == 1
        assert report.failed == 0
        assert tombstone.status == "deleted"
        assert tombstone.sha256 == digest
        assert tombstone.id == artifact.id
        assert not (store.root / key).exists()
        assert all(row.committed_count == row.committed_bytes == 0 for row in quotas)
        assert db.get(ConversationWorkspace, workspace.id).status == "deleted"
        assert db.query(Outbox).filter_by(type="artifact.deleted").count() == 1


@pytest.mark.parametrize(
    "run_status",
    (
        "running",
        "waiting_connector",
        "waiting_plan",
        "waiting_input",
        "waiting_config",
    ),
)
def test_workspace_purge_refuses_an_active_run_input_pin(tmp_path, run_status):
    from src.openship.workspace.maintenance import plan_workspace_purge

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "pinned-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        artifact = _saved_artifact(db, store, project, conversation, b"pinned")
        db.add(
            Run(
                conversation_id=conversation.id,
                project_id=project.id,
                status=run_status,
                execution_configuration=json.dumps(
                    {
                        "selected_artifacts": [
                            {"id": str(artifact.id), "sha256": artifact.sha256}
                        ]
                    }
                ),
            )
        )
        db.commit()

        with pytest.raises(HTTPException) as caught:
            plan_workspace_purge(db, workspace.id)
        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == "artifact_is_pinned"
        assert db.get(Artifact, artifact.id).status == "ready"


def test_purge_interruption_leaves_recoverable_tombstone(tmp_path, monkeypatch):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "interrupted-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        artifact = _saved_artifact(db, store, project, conversation, b"interrupted")
        db.commit()
        plan = plan_workspace_purge(db, workspace.id)

        def fail_remove(_artifact):
            raise ArtifactStorageError("simulated unlink interruption")

        monkeypatch.setattr(store, "remove", fail_remove)
        report = purge_workspace(db, store, plan)
        db.expire_all()
        assert report.failed == 1
        assert db.get(Artifact, artifact.id).status == "deleting"
        assert (store.root / artifact.relative_storage_key).exists()

        monkeypatch.undo()
        recovered = reconcile_artifacts(db, store)
        db.expire_all()
        assert recovered.deleted == 1
        assert db.get(Artifact, artifact.id).status == "deleted"
        assert db.get(ConversationWorkspace, workspace.id).status == "deleted"


def test_restore_verifies_existing_bytes_and_marks_missing_or_changed_files_unavailable(
    tmp_path,
):
    from src.openship.workspace.maintenance import verify_restored_artifacts

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        original = LocalArtifactStore(tmp_path / "original", uuid.uuid4())
        original.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, original)
        good = _saved_artifact(
            db, original, project, conversation, b"restored bytes", "good.txt"
        )
        missing = _saved_artifact(
            db, original, project, conversation, b"missing", "missing.txt"
        )
        changed = _saved_artifact(
            db, original, project, conversation, b"original", "changed.txt"
        )
        ids = (good.id, missing.id, changed.id)
        key_good, key_changed = good.relative_storage_key, changed.relative_storage_key
        original_id = original.storage_id
        db.commit()

        restored = LocalArtifactStore(tmp_path / "restored", original_id)
        restored.initialize()
        for key in (key_good, key_changed):
            target = restored.root / key
            target.parent.mkdir(parents=True)
            source = original.root / key
            shutil.copyfile(source, target)
        (restored.root / key_changed).write_bytes(b"changed")
        original_file = original.root / missing.relative_storage_key
        original_file.unlink()

        # A restore verification must not spend the installation's identity or
        # fund work: capture what the ledger says before it runs.
        epoch_before = db.get(MessageTransportState, 1).transport_epoch
        roots_before = db.query(Run).count()
        commands_before = db.query(Outbox).count()

        report = verify_restored_artifacts(db, restored)
        db.expire_all()
        statuses = {
            item.id: item.status
            for item in db.query(Artifact).filter(Artifact.id.in_(ids))
        }
        assert report.storage_available is True
        assert report.verified == 1
        assert report.unavailable == 2
        assert db.get(ConversationWorkspace, workspace.id).status == "available"
        assert statuses == {
            good.id: "ready",
            missing.id: "unavailable",
            changed.id: "unavailable",
        }
        # The verifier reports the problem; it does not initialize, replace, or rewrite files.
        assert (restored.root / key_good).read_bytes() == b"restored bytes"
        assert (restored.root / key_changed).read_bytes() == b"changed"
        # Nor does it churn the installation's identity or fund queued work.
        assert db.get(MessageTransportState, 1).transport_epoch == epoch_before
        assert db.query(Run).count() == roots_before
        assert db.query(Outbox).count() == commands_before


def test_restore_audit_suspends_a_session_whose_restored_refs_are_gone(tmp_path):
    """Task 19F credential-free composition: the audit names the EXACT refs.

    The restored volume lost one artifact, so the audit reports its public
    ref, and the audit door suspends the session with one audit row; the
    execution gate then refuses it. No thread fabrication: the checkpointer
    stands in for the maintained saver (the real-saver leg lives in the
    PG-marked qualification module).
    """
    from src.openship.runs.sessions.models import (
        ConversationSession,
        SessionStageRecord,
    )
    from src.openship.runs.sessions.restore import (
        RESTORE_SUSPENSION_STAGE_KEY,
        RestoreExecutionRefusal,
        audit_restored_sessions,
        ensure_execution_allowed,
    )

    class _ThreadReader:
        def get_tuple(self, config):
            return {"checkpoint": {}}

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        original = LocalArtifactStore(tmp_path / "original", uuid.uuid4())
        original.initialize()
        ensure_workspace(db, user.id, conversation.id, original)
        good = _saved_artifact(db, original, project, conversation, b"kept bytes", "good.txt")
        lost = _saved_artifact(db, original, project, conversation, b"lost bytes", "lost.txt")
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="idle",
            accepted_checkpoint_id="ckpt-head",
        )
        db.add(session)
        db.flush()
        db.commit()

        restored = LocalArtifactStore(tmp_path / "restored", original.storage_id)
        restored.initialize()
        target = restored.root / good.relative_storage_key
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original.root / good.relative_storage_key, target)

        reports = audit_restored_sessions(db, artifact_store=restored, checkpointer=_ThreadReader())
        assert len(reports) == 1, len(reports)
        report = reports[0]
        assert not report.consistent
        assert report.report_classes == ("missing_artifact_refs",)
        assert [ref.id for ref in report.missing_artifact_refs] == [lost.id]
        with pytest.raises(RestoreExecutionRefusal) as refusal:
            ensure_execution_allowed(report)
        assert refusal.value.code == "missing_artifact_refs"

        session = db.get(ConversationSession, session.id)
        assert session.status == "blocked", session.status
        audits = db.query(SessionStageRecord).filter(
            SessionStageRecord.session_id == session.id
        ).all()
        assert len(audits) == 1, len(audits)
        assert audits[0].stage_key == RESTORE_SUSPENSION_STAGE_KEY
        assert good.id not in {ref.id for ref in report.missing_artifact_refs}


def test_restore_with_wrong_storage_identity_fails_closed_without_rebinding(tmp_path):
    from src.openship.workspace.maintenance import verify_restored_artifacts

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        bound_store = LocalArtifactStore(tmp_path / "bound", uuid.uuid4())
        bound_store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, bound_store)
        artifact = _saved_artifact(db, bound_store, project, conversation, b"bound")
        bound_id = workspace.storage_id
        db.commit()

        other_store = LocalArtifactStore(tmp_path / "other", uuid.uuid4())
        other_store.initialize()
        report = verify_restored_artifacts(db, other_store)
        db.expire_all()

        assert report.storage_available is True
        assert report.verified == 0
        assert report.unavailable == 1
        assert db.get(ConversationWorkspace, workspace.id).storage_id == bound_id
        assert db.get(ConversationWorkspace, workspace.id).status == "unavailable"
        assert db.get(Artifact, artifact.id).status == "unavailable"


def test_restore_missing_root_does_not_create_or_rebind_storage(tmp_path):
    from src.openship.workspace.maintenance import verify_restored_artifacts

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "present", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        artifact = _saved_artifact(db, store, project, conversation, b"gone")
        storage_id = workspace.storage_id
        db.commit()
        missing_store = LocalArtifactStore(tmp_path / "absent", storage_id)

        report = verify_restored_artifacts(db, missing_store)
        db.expire_all()
        assert report.storage_available is False
        assert report.unavailable == 1
        assert not missing_store.root.exists()
        assert db.get(ConversationWorkspace, workspace.id).storage_id == storage_id
        assert db.get(ConversationWorkspace, workspace.id).status == "unavailable"
        assert db.get(Artifact, artifact.id).status == "unavailable"


@pytest.mark.parametrize("run_status", ACTIVE_RUN_STATUSES)
def test_purge_workspace_refuses_active_run_with_workspace_in_use(
    tmp_path, monkeypatch, run_status
):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(config.settings, "workspace_root", ws_root)

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "active-run-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        artifact = _saved_artifact(db, store, project, conversation, b"active run")
        conv_dir = ConversationWorkspaceStore(ws_root).ensure_conversation_dir(
            conversation.id
        )
        (conv_dir / "scratch.txt").write_text("keep me", encoding="utf-8")
        db.add(
            Run(
                conversation_id=conversation.id,
                project_id=project.id,
                status=run_status,
            )
        )
        db.commit()

        plan = plan_workspace_purge(db, workspace.id)
        with pytest.raises(HTTPException) as caught:
            purge_workspace(db, store, plan)

        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == "workspace_in_use"
        db.expire_all()
        assert db.get(ConversationWorkspace, workspace.id).status == "available"
        assert db.get(Artifact, artifact.id).status == "ready"
        assert (conv_dir / "scratch.txt").read_text(encoding="utf-8") == "keep me"


@pytest.mark.parametrize("sandbox_status", ("requested", "active"))
def test_purge_workspace_refuses_active_sandbox_with_workspace_in_use(
    tmp_path, monkeypatch, sandbox_status
):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(config.settings, "workspace_root", ws_root)

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "active-sandbox-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        conv_dir = ConversationWorkspaceStore(ws_root).ensure_conversation_dir(
            conversation.id
        )
        (conv_dir / "note.txt").write_text("keep me", encoding="utf-8")
        root_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
        )
        db.add(root_run)
        db.flush()
        now = datetime.now(UTC)
        sandbox_kwargs = (
            {"requested_at": now, "intent_id": uuid.uuid4()}
            if sandbox_status == "requested"
            else {
                "sandbox_id": "sb-active-1",
                "expires_at": now + timedelta(minutes=10),
            }
        )
        db.add(
            WorkflowSandbox(
                root_run_id=root_run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                provider_id="opensandbox",
                requirements_key="req-1",
                status=sandbox_status,
                fence=1,
                **sandbox_kwargs,
            )
        )
        db.commit()

        plan = plan_workspace_purge(db, workspace.id)
        with pytest.raises(HTTPException) as caught:
            purge_workspace(db, store, plan)

        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == "workspace_in_use"
        db.expire_all()
        assert db.get(ConversationWorkspace, workspace.id).status == "available"
        assert (conv_dir / "note.txt").read_text(encoding="utf-8") == "keep me"


def _sandbox_pointer_fixture(tmp_path, monkeypatch, db, *, sandbox_kwargs):
    """Workspace + artifact + completed root run + one sandbox pointer row."""
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(config.settings, "workspace_root", ws_root)
    user, project, conversation = _conversation(db)
    store = LocalArtifactStore(tmp_path / "sandbox-guard-store", uuid.uuid4())
    store.initialize()
    workspace = ensure_workspace(db, user.id, conversation.id, store)
    artifact = _saved_artifact(db, store, project, conversation, b"sandbox guard")
    conv_dir = ConversationWorkspaceStore(ws_root).ensure_conversation_dir(
        conversation.id
    )
    (conv_dir / "note.txt").write_text("keep me", encoding="utf-8")
    root_run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
    )
    db.add(root_run)
    db.flush()
    db.add(
        WorkflowSandbox(
            root_run_id=root_run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            provider_id="opensandbox",
            requirements_key="req-1",
            fence=1,
            **sandbox_kwargs,
        )
    )
    db.commit()
    return store, workspace, artifact, conv_dir


def test_purge_allows_a_conversation_whose_sandbox_expired(tmp_path, monkeypatch):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    now = datetime.now(UTC)
    with _isolated_session() as db:
        store, workspace, artifact, conv_dir = _sandbox_pointer_fixture(
            tmp_path,
            monkeypatch,
            db,
            sandbox_kwargs={
                "status": "active",
                "sandbox_id": "sb-expired-1",
                "expires_at": now - timedelta(hours=1),
            },
        )

        plan = plan_workspace_purge(db, workspace.id)
        report = purge_workspace(db, store, plan)

        db.expire_all()
        assert report.failed == 0
        assert report.deleted == 1
        assert db.get(ConversationWorkspace, workspace.id).status == "deleted"
        assert db.get(Artifact, artifact.id).status == "deleted"
        assert not conv_dir.exists()


def test_purge_blocks_a_live_sandbox_pointer(tmp_path, monkeypatch):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    now = datetime.now(UTC)
    with _isolated_session() as db:
        store, workspace, _artifact, conv_dir = _sandbox_pointer_fixture(
            tmp_path,
            monkeypatch,
            db,
            sandbox_kwargs={
                "status": "active",
                "sandbox_id": "sb-live-1",
                "expires_at": now + timedelta(minutes=10),
            },
        )

        plan = plan_workspace_purge(db, workspace.id)
        with pytest.raises(HTTPException) as caught:
            purge_workspace(db, store, plan)

        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == "workspace_in_use"
        db.expire_all()
        assert db.get(ConversationWorkspace, workspace.id).status == "available"
        assert (conv_dir / "note.txt").read_text(encoding="utf-8") == "keep me"


def test_purge_blocks_a_fresh_create_intent(tmp_path, monkeypatch):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    now = datetime.now(UTC)
    with _isolated_session() as db:
        store, workspace, _artifact, conv_dir = _sandbox_pointer_fixture(
            tmp_path,
            monkeypatch,
            db,
            sandbox_kwargs={
                "status": "requested",
                "requested_at": now,
                "intent_id": uuid.uuid4(),
            },
        )

        plan = plan_workspace_purge(db, workspace.id)
        with pytest.raises(HTTPException) as caught:
            purge_workspace(db, store, plan)

        assert caught.value.status_code == 409
        assert caught.value.detail["error"]["code"] == "workspace_in_use"
        db.expire_all()
        assert db.get(ConversationWorkspace, workspace.id).status == "available"
        assert (conv_dir / "note.txt").read_text(encoding="utf-8") == "keep me"


def test_purge_allows_a_stale_create_intent(tmp_path, monkeypatch):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    now = datetime.now(UTC)
    with _isolated_session() as db:
        store, workspace, artifact, conv_dir = _sandbox_pointer_fixture(
            tmp_path,
            monkeypatch,
            db,
            sandbox_kwargs={
                "status": "requested",
                "requested_at": now - timedelta(hours=2),
                "intent_id": uuid.uuid4(),
            },
        )

        plan = plan_workspace_purge(db, workspace.id)
        report = purge_workspace(db, store, plan)

        db.expire_all()
        assert report.failed == 0
        assert report.deleted == 1
        assert db.get(ConversationWorkspace, workspace.id).status == "deleted"
        assert db.get(Artifact, artifact.id).status == "deleted"
        assert not conv_dir.exists()


def test_purge_workspace_deletes_conversation_workspace_dir_via_settings(
    tmp_path, monkeypatch
):
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import (
        TaskInputBinding,
        TaskPlanRecord,
        TaskRecord,
    )
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(config.settings, "workspace_root", ws_root)

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        other_conversation_id = uuid.uuid4()
        store = LocalArtifactStore(tmp_path / "ws-purge-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
        )
        db.add(run)
        db.flush()
        # One ordinary artifact is purgeable; one bound to live session lineage
        # must survive the same purge untouched.
        ordinary = _saved_artifact(db, store, project, conversation, b"purge me")
        lineage = _saved_artifact(db, store, project, conversation, b"keep lineage")
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
        )
        db.add(task)
        db.flush()
        task_plan = TaskPlanRecord(
            task_id=task.id,
            run_id=run.id,
            revision=1,
            digest="b" * 64,
            status="validated",
            plan_json="{}",
        )
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="idle",
            accepted_checkpoint_id="ckpt-head",
        )
        db.add(task_plan)
        db.add(session)
        db.flush()
        db.add(
            TaskInputBinding(
                task_id=task.id,
                plan_revision=1,
                plan_id=task_plan.id,
                plan_digest=task_plan.digest,
                session_id=session.id,
                session_epoch=1,
                step_id="lineage",
                artifact_id=lineage.id,
                purpose="source",
                artifact_sha256=lineage.sha256,
            )
        )
        db.commit()

        ws_store = ConversationWorkspaceStore(ws_root)
        ws_store.write_file(conversation.id, "nested/app.py", "print('hello')\n")
        ws_store.write_file(other_conversation_id, "keep.txt", "untouched\n")
        conv_dir = ws_store.conversation_dir(conversation.id)
        other_dir = ws_store.conversation_dir(other_conversation_id)
        assert conv_dir.is_dir()
        # Unified layout: the conversation tree sits under <root>/workspaces/.
        assert conv_dir == ws_root / "workspaces" / str(conversation.id)
        lineage_key = lineage.relative_storage_key

        plan = plan_workspace_purge(db, workspace.id)
        # Session-lineage artifacts are excluded from the purge plan up front.
        assert [item.artifact_id for item in plan.items] == [str(ordinary.id)]
        dry_report = purge_workspace(db, store, plan, dry_run=True)
        assert dry_report.dry_run is True
        assert conv_dir.is_dir()
        assert (store.root / lineage_key).read_bytes() == b"keep lineage"
        assert db.get(ConversationWorkspace, workspace.id).status == "available"

        report = purge_workspace(db, store, plan)
        db.expire_all()
        assert report.failed == 0
        assert report.deleted == 1
        assert db.get(ConversationWorkspace, workspace.id).status == "deleted"
        assert not conv_dir.exists()
        assert (other_dir / "keep.txt").read_text(encoding="utf-8") == "untouched\n"
        # Session-lineage blobs under artifacts/ are preserved across the purge.
        assert db.get(Artifact, lineage.id).status == "ready"
        assert (store.root / lineage_key).read_bytes() == b"keep lineage"
        # The ordinary artifact was tombstoned and its blob removed.
        assert db.get(Artifact, ordinary.id).status == "deleted"
        assert not (store.root / ordinary.relative_storage_key).exists()


def test_purge_preserves_python_source_version_lineage_artifact(tmp_path, monkeypatch):
    """A blob referenced by python_source_versions is session lineage and survives purge.

    ``fk_python_source_versions_exact_artifact`` is ``ON DELETE RESTRICT``: the source
    row outlives every purge, so its bytes must never enter the purge plan.
    """
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.models import TaskRecord
    from src.openship.sandboxes.source_versions import SourceSeries, SourceVersion
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(config.settings, "workspace_root", ws_root)

    with _isolated_session() as db:
        user, project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "src-purge-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
        )
        db.add(run)
        db.flush()
        # Ordinary upload: purgeable. Source snapshot: referenced by a ready
        # python_source_versions row, so it carries session lineage.
        ordinary = _saved_artifact(db, store, project, conversation, b"purge me")
        snapshot = _saved_artifact(
            db, store, project, conversation, b"keep source", "analysis_v1.py"
        )
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
        )
        db.add(task)
        db.flush()
        operation = ToolOperation(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=user.id,
            logical_call_id="model:1:call:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="succeeded",
        )
        db.add(operation)
        db.flush()
        db.add(
            SourceSeries(series_id=uuid.uuid4(), task_id=task.id, step_id="analysis")
        )
        db.flush()
        series_id = db.query(SourceSeries).filter_by(task_id=task.id).one().series_id
        db.add(
            SourceVersion(
                series_id=series_id,
                task_id=task.id,
                step_id="analysis",
                version=1,
                source_sha256=snapshot.sha256,
                capture_state="ready",
                artifact_id=snapshot.id,
                artifact_sha256=snapshot.sha256,
                artifact_size_bytes=snapshot.size_bytes,
                artifact_media_type=snapshot.media_type,
                originating_operation_id=operation.id,
                reason_digest="e" * 64,
            )
        )
        db.commit()

        ws_store = ConversationWorkspaceStore(ws_root)
        ws_store.write_file(conversation.id, "app.py", "print('hello')\n")
        snapshot_key = snapshot.relative_storage_key

        plan = plan_workspace_purge(db, workspace.id)
        # The source snapshot is excluded from the plan before any deletion.
        assert [item.artifact_id for item in plan.items] == [str(ordinary.id)]

        report = purge_workspace(db, store, plan)
        db.expire_all()
        assert report.failed == 0
        assert report.deleted == 1
        # The source snapshot keeps its row and its bytes.
        assert db.get(Artifact, snapshot.id).status == "ready"
        assert (store.root / snapshot_key).read_bytes() == b"keep source"
        assert db.get(Artifact, ordinary.id).status == "deleted"
        assert not (store.root / ordinary.relative_storage_key).exists()
        assert not ws_store.conversation_dir(conversation.id).exists()


def test_purge_workspace_ignores_missing_workspace_root_and_accepts_explicit_store(
    tmp_path, monkeypatch
):
    from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace

    missing_root = tmp_path / "never-created-workspaces"
    monkeypatch.setattr(config.settings, "workspace_root", missing_root)

    with _isolated_session() as db:
        user, _project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "missing-ws-root-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        db.commit()

        plan = plan_workspace_purge(db, workspace.id)
        report = purge_workspace(db, store, plan)
        assert report.failed == 0
        assert not missing_root.exists()

    explicit_root = tmp_path / "explicit-workspaces"
    explicit_root.mkdir()
    explicit_store = ConversationWorkspaceStore(explicit_root)

    with _isolated_session() as db:
        user, _project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "explicit-ws-store", uuid.uuid4())
        store.initialize()
        workspace = ensure_workspace(db, user.id, conversation.id, store)
        db.commit()

        explicit_store.write_file(conversation.id, "data.txt", "bye\n")
        conv_dir = explicit_store.conversation_dir(conversation.id)
        assert conv_dir == explicit_root / "workspaces" / str(conversation.id)
        assert conv_dir.is_dir()
        plan = plan_workspace_purge(db, workspace.id)
        report = purge_workspace(db, store, plan, workspace_store=explicit_store)
        assert report.failed == 0
        assert not conv_dir.exists()


def test_ensure_workspace_rows_backfills_every_conversation(tmp_path):
    """Maintenance binds the rows the read-only GET no longer creates (review E5).

    Conversations created before the eager-creation door have no workspace row,
    and only the creation door adds one, so the sweep is what makes the workspace
    readable for them. A purge tombstone is never resurrected.
    """
    from src.openship.workspace.maintenance import ensure_workspace_rows

    with _isolated_session() as db:
        store = LocalArtifactStore(tmp_path / "backfill-store", uuid.uuid4())
        store.initialize()
        unbound = [_conversation(db) for _ in range(3)]
        user, _project, purged = _conversation(db)
        ensure_workspace(db, user.id, purged.id, store)
        db.commit()
        row = db.query(ConversationWorkspace).filter_by(conversation_id=purged.id).one()
        row.status = "deleted"
        db.commit()
        assert db.query(ConversationWorkspace).count() == 1

        assert ensure_workspace_rows(db, store) == 3
        rows = db.query(ConversationWorkspace).all()
        assert {row.conversation_id for row in rows} == {
            conversation.id for _user, _project, conversation in unbound
        } | {purged.id}
        for row in rows:
            if row.conversation_id == purged.id:
                assert row.status == "deleted"
            else:
                assert row.status == "available"
                assert row.storage_id == store.storage_id
        assert ensure_workspace_rows(db, store) == 0
        assert db.query(ConversationWorkspace).count() == 4


def test_prune_stale_tmp_removes_only_stale_entries(tmp_path):
    from src.openship.workspace.maintenance import prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "real.txt", "keep\n")
    conv_dir = store.conversation_dir(conversation_id)
    stale = conv_dir / f"{_TMP_PREFIX}{os.getpid()}-stale"
    fresh = conv_dir / f"{_TMP_PREFIX}{os.getpid()}-fresh"
    stale.write_bytes(b"abandoned")
    fresh.write_bytes(b"in flight")
    old = time.time() - 7200
    os.utime(stale, (old, old))

    assert prune_stale_tmp(store, max_age_seconds=3600) == 1

    assert not stale.exists()
    assert fresh.exists()
    assert (conv_dir / "real.txt").read_bytes() == b"keep\n"


# --- Review wave J: the sweep must REACH a staged name nested under the conversation ---
#
# The move-verify-unlink release door stages the synced copy inside `uploads/`,
# and its no-clobber undo can leave that staged name in place when the leaf is
# occupied. A sweep of the conversation directory's top level alone therefore
# leaves the copy behind until the whole conversation is purged. The sweep walks
# nested directories descriptor-relative — never following symlinks, never
# materializing a directory, bounded by `_PRUNE_MAX_DEPTH` (the conversation
# directory is depth 1) — and keeps the age bound and the reserved-name rules:
# only an aged `.openship-tmp-*` regular file with one name is removed.


def _make_staged(dir_path, suffix: str, *, age_seconds: int):
    """Write a `.openship-tmp-*` entry under `dir_path` at `age_seconds` old."""
    path = dir_path / f"{_TMP_PREFIX}{os.getpid()}-{suffix}"
    path.write_bytes(b"abandoned staging name")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_prune_stale_tmp_sweeps_a_staged_name_nested_in_uploads(tmp_path):
    """The release door stages inside `uploads/`: the sweep reaps it there."""
    from src.openship.workspace.maintenance import prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "uploads/report.csv", "the synced copy\n")
    uploads = store.conversation_dir(conversation_id) / "uploads"
    staged = _make_staged(uploads, "staged", age_seconds=7200)

    assert prune_stale_tmp(store, max_age_seconds=3600) == 1

    assert not staged.exists()
    assert (uploads / "report.csv").read_bytes() == b"the synced copy\n"


def test_prune_stale_tmp_sweeps_nested_staged_names_to_its_depth_cap(tmp_path):
    """Recursion is bounded: the cap level is swept, one level past it is not."""
    from src.openship.workspace.maintenance import _PRUNE_MAX_DEPTH, prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    conv_dir = store.conversation_dir(conversation_id)
    uploads = conv_dir / "uploads"
    at_cap = uploads.joinpath(*["a"] * (_PRUNE_MAX_DEPTH - 2))
    at_cap.mkdir(parents=True, mode=0o700)
    past_cap = at_cap / "c"
    past_cap.mkdir(mode=0o700)

    swept = _make_staged(at_cap, "deep", age_seconds=7200)
    kept = _make_staged(past_cap, "deeper", age_seconds=7200)

    assert prune_stale_tmp(store, max_age_seconds=3600) == 1

    assert not swept.exists()
    assert kept.read_bytes() == b"abandoned staging name"
    # Walking the tree creates nothing: the sweep never materializes a directory.
    assert sorted(
        entry.name for entry in os.scandir(conv_dir) if entry.is_dir(follow_symlinks=False)
    ) == ["uploads"]


def test_prune_stale_tmp_keeps_a_nested_staged_name_inside_the_age_bound(tmp_path):
    """An in-flight nested staging name and its siblings are left untouched."""
    from src.openship.workspace.maintenance import prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "uploads/report.csv", "the synced copy\n")
    uploads = store.conversation_dir(conversation_id) / "uploads"
    fresh = _make_staged(uploads, "fresh", age_seconds=0)
    nested = uploads / "notes"
    nested.mkdir(mode=0o700)
    store.write_file(conversation_id, "uploads/notes/keep.txt", "nested sibling\n")
    fresh_nested = _make_staged(nested, "fresh", age_seconds=0)

    assert prune_stale_tmp(store, max_age_seconds=3600) == 0

    assert fresh.read_bytes() == b"abandoned staging name"
    assert fresh_nested.read_bytes() == b"abandoned staging name"
    assert (uploads / "report.csv").read_bytes() == b"the synced copy\n"
    assert (nested / "keep.txt").read_bytes() == b"nested sibling\n"


def test_prune_stale_tmp_keeps_nested_reserved_names_and_symlinks(tmp_path):
    """Only an aged staged regular file is swept: locks, links and dirs survive."""
    from src.openship.workspace.maintenance import prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "uploads/report.csv", "the synced copy\n")
    uploads = store.conversation_dir(conversation_id) / "uploads"
    old = time.time() - 7200

    staged = _make_staged(uploads, "staged", age_seconds=7200)
    lock = uploads / ".workspace-lock"
    lock.write_bytes(b"not the store lock\n")
    os.utime(lock, (old, old))
    link = uploads / f"{_TMP_PREFIX}link"
    link.symlink_to("report.csv")
    os.utime(link, (old, old), follow_symlinks=False)
    nested_dir = uploads / f"{_TMP_PREFIX}dir"
    nested_dir.mkdir()
    os.utime(nested_dir, (old, old))

    assert prune_stale_tmp(store, max_age_seconds=3600) == 1

    assert not staged.exists()
    assert lock.read_bytes() == b"not the store lock\n"
    assert link.is_symlink()
    assert (uploads / "report.csv").is_symlink() is False
    assert nested_dir.is_dir()
    assert (uploads / "report.csv").read_bytes() == b"the synced copy\n"


def test_prune_stale_tmp_materializes_nothing_when_there_is_no_uploads_dir(tmp_path):
    """A conversation with no nested dirs sweeps zero and gains no entries."""
    from src.openship.workspace.maintenance import prune_stale_tmp

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "real.txt", "keep\n")
    conv_dir = store.conversation_dir(conversation_id)
    before = sorted(entry.name for entry in os.scandir(conv_dir))

    assert prune_stale_tmp(store, max_age_seconds=0) == 0

    assert not (conv_dir / "uploads").exists()
    assert sorted(entry.name for entry in os.scandir(conv_dir)) == before
    assert (conv_dir / "real.txt").read_bytes() == b"keep\n"

    # No conversation at all: the sweep opens nothing and creates nothing.
    empty_root = tmp_path / "empty-workspaces"
    empty_root.mkdir(mode=0o700)
    assert prune_stale_tmp(ConversationWorkspaceStore(empty_root), max_age_seconds=0) == 0
    assert os.listdir(empty_root) == []
