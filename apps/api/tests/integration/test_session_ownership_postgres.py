"""Real PostgreSQL serialization tests for v6 session admission."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.runs.models import Outbox, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import ConversationSession
from src.openship.workspace.models import Project
from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres
LANE_DATABASE = "session_ownership_lane"


def _alembic_ini(path: Path, url: str) -> Path:
    api_root = Path(__file__).parents[2]
    ini = path / "alembic.ini"
    ini.write_text(
        f"""[alembic]
script_location = {api_root / 'alembic'}
sqlalchemy.url = {url.replace('%', '%%')}
[loggers]
keys = root,sqlalchemy,alembic
[handlers]
keys = console
[formatters]
keys = generic
[logger_root]
level = WARN
handlers = console
[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine
[logger_alembic]
level = INFO
handlers = console
qualname = alembic
[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
formatter = generic
[formatter_generic]
format = %(levelname)-5.5s [%(name)s] %(message)s
datefmt = %H:%M:%S
"""
    )
    return ini


def _run_alembic(ini: Path, *args: str) -> subprocess.CompletedProcess:
    api_root = Path(__file__).parents[2]
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        cwd=api_root,
        env={"PYTHONPATH": str(api_root / "src"), "ALEMBIC_CONFIG": str(ini)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.fixture(scope="module")
def pg_lane(tmp_path_factory):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for session ownership evidence")
    bounded = bounded_postgres_url(service_url)
    parsed = make_url(bounded)
    lane_url = parsed.set(database=LANE_DATABASE).render_as_string(hide_password=False)
    admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{LANE_DATABASE}"'))
            connection.execute(text(f'CREATE DATABASE "{LANE_DATABASE}"'))
    finally:
        admin.dispose()
    ini = _alembic_ini(tmp_path_factory.mktemp("session-ownership"), lane_url)
    upgraded = _run_alembic(ini, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    engine = create_engine(lane_url, pool_size=6, max_overflow=2)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        yield sessions, engine
    finally:
        engine.dispose()
        admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{LANE_DATABASE}"'))
        finally:
            admin.dispose()


def _identity(db, *, suffix=None, with_session=True):
    suffix = suffix or uuid.uuid4().hex
    user = User(
        username=f"session_{suffix}",
        email=f"session_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"session {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="session")
    db.add(conversation)
    db.flush()
    session = None
    if with_session:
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
    return user, project, conversation, session


def _running_claim(db, conversation, session, worker_id):
    run = Run(
        conversation_id=conversation.id,
        project_id=conversation.project_id,
        session_id=session.id,
        status="running",
        kind="chat",
        graph_version=6,
        fence=1,
    )
    db.add(run)
    db.flush()
    job = RunJob(
        run_id=run.id,
        fence=1,
        owner_id=worker_id,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
    )
    db.add(job)
    db.flush()
    return run, Claim(
        run_id=run.id,
        fence=1,
        lease_until=job.lease_until,
        worker_id=worker_id,
    )


def _queued_v6_run(db, conversation, session):
    from src.openship.messaging.models import MessageTransportState
    from src.openship.messaging.outbox import enqueue_run

    run = Run(
        conversation_id=conversation.id,
        project_id=conversation.project_id,
        session_id=session.id,
        status="queued",
        kind="chat",
        graph_version=6,
        fence=0,
    )
    db.add(run)
    db.flush()
    job = RunJob(run_id=run.id, fence=0, available_at=datetime.now(UTC))
    db.add(job)
    state = db.get(MessageTransportState, 1)
    state.active = state.execution_open = True
    db.flush()
    enqueue_run(db, run.id, job.dispatch_generation, epoch=state.transport_epoch)
    return run, job, state


def test_ownership_transfer_is_serialized_and_stale_claim_cannot_acquire(pg_lane):
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
    )

    sessions, _ = pg_lane
    with sessions() as db:
        _, _, conversation, session = _identity(db)
        first, first_claim = _running_claim(db, conversation, session, "first")
        db.commit()

    barrier = Barrier(2)

    def acquire(claim):
        with sessions() as db:
            barrier.wait(timeout=5)
            try:
                owner = acquire_session_owner(db, claim=claim)
                db.commit()
                return owner
            except SessionAdmissionError:
                db.rollback()
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        owners = list(pool.map(acquire, [first_claim, first_claim]))
    assert all(owner is not None for owner in owners)
    assert owners[0] == owners[1]

    with sessions() as db:
        stale_run = db.get(Run, first.id)
        stale_run.status = "completed"
        stale_run.fence += 1
        replacement, replacement_claim = _running_claim(
            db, conversation, session, "replacement"
        )
        db.commit()
    with sessions() as db:
        owner = acquire_session_owner(db, claim=replacement_claim)
        db.commit()
        assert owner.run_id == replacement.id
    stale = Claim(
        run_id=stale_run.id,
        fence=first_claim.fence,
        lease_until=first_claim.lease_until,
        worker_id="first",
    )
    with sessions() as db:
        with pytest.raises(SessionAdmissionError):
            acquire_session_owner(db, claim=stale)
        db.rollback()


def test_live_owner_defers_claim_then_successor_acquires_after_release(pg_lane):
    from src.openship.runs.queue import claim_run
    from src.openship.runs.sessions.admission import release_session_owner
    from src.openship.runs.sessions.ownership import SessionOwner

    sessions, _ = pg_lane
    with sessions() as db:
        _, _, conversation, session = _identity(db)
        first, first_job, transport = _queued_v6_run(db, conversation, session)
        db.commit()
        first_claimed = claim_run(
            db,
            run_id=first.id,
            generation=first_job.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="first-writer",
            lease_seconds=300,
        )
        assert first_claimed.kind == "claimed"
        owner = SessionOwner(
            session_id=session.id,
            epoch=session.epoch,
            run_id=first.id,
            fence=first_claimed.claim.fence,
        )
        run_fence, job_fence = first_claimed.claim.fence, first_claimed.claim.fence
        blocked = claim_run(
            db,
            run_id=first.id,
            generation=first_job.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="second-writer",
            lease_seconds=300,
        )
        assert blocked.kind == "defer"
        assert (db.get(Run, first.id).fence, db.query(RunJob).filter_by(run_id=first.id).one().fence) == (
            run_fence,
            job_fence,
        )
        assert session.owner_run_id == first.id
        db.commit()

        first = db.get(Run, first.id)
        first.status = "completed"
        first_job = db.query(RunJob).filter_by(run_id=first.id).one()
        first_job.lease_until = None
        release_session_owner(db, owner=owner, disposition="idle")
        session.status = "active"
        db.commit()

        successor, successor_job, transport = _queued_v6_run(
            db, conversation, session
        )
        db.commit()
        decision = claim_run(
            db,
            run_id=successor.id,
            generation=successor_job.dispatch_generation,
            epoch=transport.transport_epoch,
            worker_id="successor-writer",
            lease_seconds=300,
        )
        assert decision.kind == "claimed"
        assert session.owner_run_id == successor.id
        assert session.owner_fence == decision.claim.fence


def test_second_live_run_cannot_take_owned_session(pg_lane):
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
    )

    sessions, engine = pg_lane
    with sessions() as db:
        _, _, conversation, session = _identity(db)
        _first, first_claim = _running_claim(db, conversation, session, "owner")
        db.commit()
        owner = acquire_session_owner(db, claim=first_claim)
        db.commit()

    # The production partial unique index normally prevents two active runs in
    # one conversation. Drop it only in this isolated lane to exercise the
    # session-level fence as an independent defense; restore it in all paths.
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX ix_runs_conversation_active"))
    second_id = None
    try:
        with sessions() as db:
            second, second_claim = _running_claim(
                db, conversation, session, "contender"
            )
            second_id = second.id
            db.commit()
        with sessions() as db:
            with pytest.raises(SessionAdmissionError, match="already has a live"):
                acquire_session_owner(db, claim=second_claim)
            db.rollback()
        with sessions() as db:
            persisted = db.get(ConversationSession, session.id)
            assert (persisted.owner_run_id, persisted.owner_fence) == (
                owner.run_id,
                owner.fence,
            )
            db.get(Run, second_id).status = "completed"
            db.commit()
    finally:
        if second_id is not None:
            with sessions() as db:
                second_run = db.get(Run, second_id)
                if second_run is not None:
                    second_run.status = "completed"
                    db.commit()
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX ix_runs_conversation_active "
                    "ON runs(conversation_id) "
                    "WHERE status IN ('created', 'queued', 'running')"
                )
            )


def test_different_conversations_can_acquire_concurrently(pg_lane):
    from src.openship.runs.sessions.admission import acquire_session_owner

    sessions, _ = pg_lane
    claims = []
    with sessions() as db:
        for _ in range(2):
            _, _, conversation, session = _identity(db)
            _, claim = _running_claim(db, conversation, session, f"worker-{len(claims)}")
            claims.append((claim, session.id))
        db.commit()
    barrier = Barrier(2)

    def acquire(item):
        claim, _ = item
        with sessions() as db:
            barrier.wait(timeout=5)
            owner = acquire_session_owner(db, claim=claim)
            barrier.wait(timeout=5)
            db.commit()
            return owner

    with ThreadPoolExecutor(max_workers=2) as pool:
        owners = list(pool.map(acquire, claims))
    assert {owner.session_id for owner in owners} == {session_id for _, session_id in claims}


def test_admission_frontier_and_outbox_bindings_commit_atomically(pg_lane):
    from src.openship.runs.sessions.admission import admit_session_input

    sessions, _ = pg_lane
    with sessions() as db:
        user, _, conversation, _ = _identity(db, with_session=False)
        message = Message(
            conversation_id=conversation.id,
            run_id=None,
            role="user",
            content="first input",
        )
        db.add(message)
        db.commit()
        message_id = message.id
        conversation_id = conversation.id
        user_id = user.id
    with sessions() as db:
        # The persisted inbox sequence is the admission frontier.
        run = admit_session_input(
            db,
            user_id=user_id,
            conversation_id=conversation_id,
            message_id=message_id,
            through_sequence=1,
        )
        run_id = run.id
        db.rollback()
    with sessions() as db:
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .count()
            == 0
        )
        assert db.get(Run, run_id) is None
        assert db.query(Outbox).filter_by(run_id=run_id).count() == 0
    with sessions() as db:
        run = admit_session_input(
            db,
            user_id=user_id,
            conversation_id=conversation_id,
            message_id=message_id,
            through_sequence=1,
        )
        db.commit()
        assert db.get(ConversationSession, run.session_id).input_frontier == 1
        assert db.query(Outbox).filter_by(run_id=run.id, destination="command").count() == 1
