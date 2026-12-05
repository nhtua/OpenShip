from datetime import UTC, datetime, timedelta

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


def test_upgrade_preserves_legacy_rows(tmp_path):
    """A real SQLite downgrade/upgrade preserves bytes in legacy run snapshots.

    Era-reflected for planning048 (rewrite-current, Task 1): the byte proof
    runs a full chain on the test's OWN SQLite database through the maintained
    scoped leg, so it never depends on which rows other modules left in the
    shared per-process database. The shared database keeps the refusal
    contract: a downgrade that cannot preserve durable data is refused with
    its coded reason - plan/session identity pins since planning047, and the
    native state_version 2 sessions since planning048 - never a silent
    rewrite. The legacy snapshot bytes themselves stay the retained claim.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from src.openship.runs.models import Run
    from tests.fixtures.planning_v2.pg_scope import migrate_scope

    # The chain proof: own database, one real downgrade and one real upgrade.
    chain_url = f"sqlite:///{tmp_path / 'era-chain.db'}"
    built = migrate_scope(chain_url, workdir=tmp_path, command="upgrade", revision="head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(chain_url)) as db:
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
    downgraded = migrate_scope(
        chain_url, workdir=tmp_path, command="downgrade", revision="inbox038"
    )
    assert downgraded.returncode == 0, downgraded.stderr
    upgraded = migrate_scope(chain_url, workdir=tmp_path, command="upgrade", revision="head")
    assert upgraded.returncode == 0, upgraded.stderr
    with Session(create_engine(chain_url)) as db:
        run = db.get(Run, run_id)
        assert (run.execution_configuration.encode(), run.usage.encode()) == snapshot
        assert run.session_id is None

    # The shared per-process database stays out of this proof entirely: under
    # the one-graph runtime other modules legitimately leave native rows in it,
    # and a chain leg there would answer for their data, not this claim. The
    # refusal half of this era contract has its own named case below.


def test_downgrade_is_refused_while_native_sessions_exist(tmp_path):
    """planning048's downgrade refuses a schema holding native sessions.

    A session at state_version 2 cannot be narrowed to the older era's CHECK
    without rewriting durable data, so planning048's downgrade refuses with its
    coded reason instead. The seeds are the product's own durable shapes: one
    older-era session and one native session on their own SQLite database.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from src.openship.runs.sessions.models import ConversationSession
    from tests.fixtures.planning_v2.pg_scope import migrate_scope

    url = f"sqlite:///{tmp_path / 'native-guard.db'}"
    built = migrate_scope(url, workdir=tmp_path, command="upgrade", revision="head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _, project, conversation = _parents(db)
        conversation_id = conversation.id
        db.add(
            ConversationSession(
                conversation_id=conversation_id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="active",
            )
        )
        db.add(
            ConversationSession(
                conversation_id=conversation_id,
                project_id=project.id,
                epoch=2,
                graph_version=6,
                state_version=2,
                status="active",
            )
        )
        db.commit()
    refused = migrate_scope(url, workdir=tmp_path, command="downgrade", revision="inbox038")
    assert refused.returncode != 0, "the era guard must refuse, not rewrite"
    assert "planning048_cannot_downgrade_native_sessions" in refused.stderr.lower()
    with Session(create_engine(url)) as db:
        held = (
            db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .all()
        )
        assert sorted(session.state_version for session in held) == [1, 2], (
            "the refusal moved no row: the native session is neither narrowed "
            "nor deleted"
        )
        assert (
            db.query(ConversationSession)
            .filter(ConversationSession.epoch == 1)
            .count()
            >= 1
        ), "the older-era session stayed under its own epoch"
