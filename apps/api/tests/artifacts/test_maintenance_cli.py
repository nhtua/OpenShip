import json
import uuid
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.maintenance import main
from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.database.models import Base
from src.openship.runs.sessions.models import ConversationSession
from src.openship.workspace.models import Project


def test_artifact_init_cli_explicitly_creates_configured_storage(tmp_path, monkeypatch, capsys):
    root = tmp_path / "artifact-volume"
    storage_id = uuid.uuid4()
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)

    assert not root.exists()
    assert main(["init"]) == 0
    output = json.loads(capsys.readouterr().out)

    assert output == {"initialized": True, "storage_id": str(storage_id)}
    assert (root / ".storage-id").read_text().strip() == str(storage_id)


def test_verify_restored_cli_exits_two_when_the_audit_blocks_a_session(
    tmp_path, monkeypatch, capsys
):
    """The audit runs BEFORE reconciliation and its blocks drive exit 2.

    The lane is seeded with one restored session whose thread row was lost
    with the restore; the CLI's audit (a stub saver here - the real-saver leg
    lives in the PG-marked qualification module) suspends it, so the command
    exits 2 and the aggregate names the class with JSON-safe public ids.
    """
    lane_db = tmp_path / "lane.db"
    lane_url = f"sqlite:///{lane_db}"
    engine = create_engine(lane_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        user = User(username="cli_audit", email="cli_audit@example.test", password_hash="h")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="cli audit")
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="lane")
        db.add(conversation)
        db.flush()
        db.add(
            ConversationSession(
                conversation_id=conversation.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="idle",
                accepted_checkpoint_id="ckpt-head",
            )
        )
        db.commit()
    engine.dispose()

    root = tmp_path / "restored-volume"
    storage_id = uuid.uuid4()
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    monkeypatch.setattr(settings, "database_url", lane_url)

    class _LostThread:
        def get_tuple(self, config):
            return None

    def _stub_checkpointer(database_url, *, require_tables: bool = True):
        saver = _LostThread()

        def frames():
            yield saver

        return contextmanager(frames)()

    monkeypatch.setattr(
        "src.openship.artifacts.maintenance.get_checkpointer", _stub_checkpointer
    )

    assert main(["verify-restored"]) == 2
    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"report", "sessions", "blocked_sessions"}
    assert output["blocked_sessions"] == 1
    assert len(output["sessions"]) == 1
    audit = output["sessions"][0]
    assert audit["consistent"] is False
    assert audit["report_classes"] == ["missing_checkpoint_refs"]
    assert isinstance(audit["session_id"], str)

    seeded = sessionmaker(bind=create_engine(lane_url))()
    try:
        blocked = seeded.query(ConversationSession).one()
        assert blocked.status == "blocked"
    finally:
        seeded.close()
        engine.dispose()


def test_verify_restored_cli_exits_two_without_a_report_when_the_checkpointer_is_unavailable(
    tmp_path, monkeypatch, capsys
):
    """Task 19F honesty: no successful audit is claimed for an unavailable saver.

    The maintained checkpointer itself refuses, so the audit never runs: the
    command exits non-zero, prints NO JSON report at all (the aggregate must
    not pretend success), and the seeded session stays untouched - no
    suspension, no audit claim.
    """
    lane_db = tmp_path / "cli_honesty.db"
    lane_url = f"sqlite:///{lane_db}"
    engine = create_engine(lane_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        user = User(username="cli_honesty", email="cli_honesty@example.test", password_hash="h")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="cli honesty")
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="lane")
        db.add(conversation)
        db.flush()
        db.add(
            ConversationSession(
                conversation_id=conversation.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="idle",
                accepted_checkpoint_id="ckpt-head",
            )
        )
        db.commit()
    engine.dispose()

    root = tmp_path / "restored-volume"
    storage_id = uuid.uuid4()
    monkeypatch.setattr(settings, "artifact_root", root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    monkeypatch.setattr(settings, "database_url", lane_url)

    def _unavailable_checkpointer(database_url, *, require_tables: bool = True):
        raise ConnectionError("the restore checkpointer is unavailable")

    monkeypatch.setattr(
        "src.openship.artifacts.maintenance.get_checkpointer", _unavailable_checkpointer
    )

    assert main(["verify-restored"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "", "an unavailable audit must not print a report"
    assert "failed due to" in captured.err, captured.err

    seeded = sessionmaker(bind=create_engine(lane_url))()
    try:
        session = seeded.query(ConversationSession).one()
        assert session.status == "idle", "nothing was audited, nothing was blocked"
    finally:
        seeded.close()
        engine.dispose()
