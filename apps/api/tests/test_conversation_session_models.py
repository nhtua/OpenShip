import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def _parents(db):
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation
    from src.openship.workspace.models import Project

    user = User(username="session-test", email="session@example.com", password_hash="hash")
    db.add(user)
    db.flush()
    project = Project(name="Session test", owner_user_id=user.id)
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="Test")
    db.add(conversation)
    db.flush()
    return user, project, conversation


def test_session_is_not_run_identity():
    from src.openship.database.models import Base
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        _, project, conversation = _parents(db)
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
        )
        db.add(session)
        db.flush()
        runs = [
            Run(conversation_id=conversation.id, project_id=project.id, session_id=session.id, fence=fence)
            for fence in (1, 2)
        ]
        db.add_all(runs)
        db.flush()
        assert runs[0].id != runs[1].id
        assert runs[0].session_id == runs[1].session_id == session.id
        assert runs[0].fence != runs[1].fence
        assert session.thread_id == session.id


def test_session_cleanup_does_not_delete_thread(monkeypatch):
    from src.openship.database.models import Base
    from src.openship.events import retention
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.models import ConversationSession

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    deleted = []

    class Saver:
        def delete_thread(self, thread_id):
            deleted.append(thread_id)

    class Checkpointer:
        def __enter__(self):
            return Saver()

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(retention, "get_checkpointer", Checkpointer, raising=False)
    monkeypatch.setattr("src.openship.runs.checkpoints.get_checkpointer", Checkpointer)
    with Session(engine) as db:
        _, project, conversation = _parents(db)
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
        )
        db.add(session)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="completed",
            ended_at=datetime.now(UTC) - timedelta(days=60),
        )
        db.add(run)
        db.commit()
        retention.run_retention(db, event_retention_days=30, checkpoint_retention_days=30)
    assert deleted == []


def test_upgrade_preserves_legacy_rows():
    """A real SQLite downgrade/upgrade preserves bytes in legacy run snapshots."""
    from src.openship.runs.models import Run

    from .conftest import TestSessionLocal, _test_dir

    with TestSessionLocal() as db:
        _, project, conversation = _parents(db)
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            execution_configuration='{"legacy":"exact"}',
            usage='{"input_tokens":7}',
        )
        db.add(run)
        db.commit()
        run_id = run.id
        snapshot = (
            run.execution_configuration.encode(),
            run.usage.encode(),
        )

    ini_path = Path(_test_dir) / "alembic_test.ini"
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "ALEMBIC_CONFIG": str(ini_path),
    }
    with TestSessionLocal() as db:
        from src.openship.runs.tasks.models import TaskInputBinding

        pinned_inputs = db.query(TaskInputBinding).filter(
            TaskInputBinding.plan_id.is_not(None)
        ).count()
    revisions = ("inbox038", "head") if pinned_inputs == 0 else ("inbox038",)
    for revision in revisions:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini_path),
             "downgrade" if revision == "inbox038" else "upgrade", revision],
            capture_output=True,
            text=True,
            env=env,
            cwd=Path(__file__).parents[1],
            timeout=30,
            check=False,
        )
        if pinned_inputs:
            assert result.returncode != 0
            assert "cannot downgrade while plan/session identity pins exist" in (
                result.stderr.lower()
            )
        else:
            assert result.returncode == 0, result.stderr

    with TestSessionLocal() as db:
        run = db.get(Run, run_id)
        assert (run.execution_configuration.encode(), run.usage.encode()) == snapshot
        assert run.session_id is None
