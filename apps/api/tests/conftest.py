import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import src.openship.database.session as db_session

# Use a temporary file so the in-memory DB survives across connections
_test_dir = tempfile.mkdtemp()
_test_db_path = os.path.join(_test_dir, "test.db")
_TEST_DATABASE_URL = f"sqlite:///{_test_db_path}"

# Ensure fresh database for each test session
if os.path.exists(_test_db_path):
    os.remove(_test_db_path)

# Recreate engine and session factory for the test database.
test_engine = create_engine(
    _TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def close_lane_sessions():
    """Release Lane sessions for every test module that uses the helper."""
    yield
    lane_module = sys.modules.get("tests.sandboxes.test_tool")
    if lane_module is not None:
        for session in lane_module.Lane.sessions:
            session.close()
        lane_module.Lane.sessions.clear()


# Patch the module so that get_db() uses our test engine.
db_session.engine = test_engine
db_session.SessionLocal = TestSessionLocal


@pytest.fixture(autouse=True)
def setup_db(request):
    """Set up the database schema using Alembic migrations.

    Skipped for migration integration tests that manage their own schema.
    """
    test_path = request.node.fspath.strpath
    if (
        # Native lane modules declare their owned schema explicitly with the
        # registered ``owned_planning_v2_scope`` marker: the autouse Alembic
        # subprocess must never run for them. The marker is the contract, so an
        # unmarked module still gets the global SQLite schema.
        request.node.get_closest_marker("owned_planning_v2_scope") is not None
        or
        # Planning-v2 lane selection file: its PG modules manage their own
        # scopes, so the autouse Alembic subprocess must never run for it.
        "test_planning_v2_lane_selection" in test_path
        or (
            "integration" in test_path
            and (
                "test_phase2_migration" in test_path
        or "test_run_commands_pg" in test_path
        or "test_retention_pg" in test_path
        or "test_provider_pinning" in test_path
        or "test_phase4_execution_migration" in test_path
        or "test_tool_admission_postgres" in test_path
        or "test_connector_commands_postgres" in test_path
        or "test_tool_transcript_migration" in test_path
        or "test_workspace_migration_postgres" in test_path
        or "test_project_lifecycle_postgres" in test_path
        or "test_archive_lifecycle_postgres" in test_path
        or "test_project_lifecycle_migration" in test_path
        or "test_workspace_retention_postgres" in test_path
        or "test_tool_transcript_postgres" in test_path
        or "test_agent_tool_loop_postgres" in test_path
        or "test_phase5_resources_postgres" in test_path
        or "test_cloud_observation_publication_postgres" in test_path
        or "test_connector_resume_postgres" in test_path
        or "test_messaging_migration" in test_path
        or "test_messaging_relay" in test_path
        or "test_phase7a_task_state_postgres" in test_path
        or "test_task_decisions_postgres" in test_path
        or "test_session_restore_postgres" in test_path
        or "test_planning_v2_migration_postgres" in test_path
        # Task 19A: the remaining planning-v2 PG modules manage their own
        # owned schemas; the autouse Alembic subprocess must not run for them.
        or "test_session_checkpoints_postgres" in test_path
        or "test_session_ownership_postgres" in test_path
        or "test_task_continuation_postgres" in test_path
        or "test_task_continuation_decisions_postgres" in test_path
        or "test_v6_composed_worker_postgres" in test_path
        # Task 19F: the qualification module manages its owned schema.
        or "test_planning_v2_qualification_postgres" in test_path
        # Task 19G: the JetStream planning lane manages its owned schema too.
        or "test_planning_v2_jetstream" in test_path
            )
        )
    ):
        yield
        return

    # Run Alembic migrations to set up the full schema
    import subprocess
    import sys

    # Create a temporary alembic.ini for this test run
    script_dir = Path(__file__).parents[1] / "alembic"
    ini_content = f"""[alembic]
script_location = {script_dir}
sqlalchemy.url = {_TEST_DATABASE_URL}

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
handlers =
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
    ini_path = Path(_test_dir) / "alembic_test.ini"
    ini_path.write_text(ini_content)

    env = {
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "ALEMBIC_CONFIG": str(ini_path),
    }

    # Upgrade to head (idempotent - does nothing if already at head)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini_path), "upgrade", "head"],
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(__file__).parents[1],
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"Migration failed: {result.stderr}"

    yield


@pytest.fixture(autouse=True)
def restore_transport_gates(request, setup_db):
    """Keep messaging tests from changing later tests' shared SQLite gates.

    Every test's changes to MessageTransportState active/admission_open/
    execution_open are restored after the test completes, so a test that
    closes a gate cannot leak that state into subsequent tests.
    """
    from src.openship.messaging.models import MessageTransportState

    with TestSessionLocal() as db:
        try:
            state = db.get(MessageTransportState, 1)
        except OperationalError:
            db.rollback()
            state = None
        gates = (
            (state.active, state.admission_open, state.execution_open)
            if state is not None
            else None
        )

    yield

    if gates is not None:
        with TestSessionLocal() as db:
            state = db.get(MessageTransportState, 1)
            if state is not None:
                state.active, state.admission_open, state.execution_open = gates
                db.commit()


@pytest.fixture(autouse=True)
def close_durable_backlog(setup_db):
    """Close each test's queued transport work so it cannot age into a later door.

    ``check_submission_capacity`` (messaging/outbox.py) refuses admission once a
    pending publishable Outbox row is 300 seconds old. The lane shares one SQLite
    DB per pytest process and runs no transport publisher, so a module longer than
    five minutes carries its own queued publications into the next module's doors
    and turns them into 503 ``messaging_unavailable``. The teardown closes exactly
    the rows that gate counts (publishable destinations, unpublished, scoped to a
    native runtime or unscoped); everything else on the durable ledger stays.
    """
    from sqlalchemy import or_, select

    from src.openship.chat.models import Conversation
    from src.openship.messaging.outbox import _PUBLISHABLE
    from src.openship.runs.models import Outbox
    from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION

    yield

    with TestSessionLocal() as db:
        gate = (
            Outbox.destination.in_(_PUBLISHABLE),
            Outbox.processed_at.is_(None),
            or_(
                Outbox.conversation_id.is_(None),
                Outbox.conversation_id.in_(
                    select(Conversation.id).where(
                        Conversation.agent_runtime == RUNTIME_GENERATION
                    )
                ),
            ),
        )
        try:
            db.query(Outbox).filter(*gate).delete(synchronize_session=False)
        except OperationalError:
            db.rollback()
        else:
            db.commit()


@pytest.fixture(autouse=True)
def cleanup_global_connector_fixtures(setup_db):
    """Keep installation-global Connector fixtures isolated between tests."""
    from src.openship.connectors.models import (
        Connector,
        ConnectorAvailability,
        ConnectorRequestLedger,
        ConnectorRevision,
        CredentialVersion,
        ProjectConnectorDefault,
    )

    db = TestSessionLocal()
    try:
        before = {
            row[0]
            for row in db.query(Connector.id)
            .filter(Connector.visibility == "global")
            .all()
        }
    except OperationalError:
        db.rollback()
        db.close()
        yield
        return
    db.close()

    yield

    with TestSessionLocal() as db:
        current = {
            row[0]
            for row in db.query(Connector.id)
            .filter(Connector.visibility == "global")
            .all()
        }
        created = current - before
        if not created:
            return
        db.query(ConnectorAvailability).filter(
            ConnectorAvailability.connector_id.in_(created)
        ).delete(synchronize_session=False)
        db.query(ProjectConnectorDefault).filter(
            ProjectConnectorDefault.connector_id.in_(created)
        ).delete(synchronize_session=False)
        db.query(ConnectorRequestLedger).filter(
            ConnectorRequestLedger.connector_id.in_(created)
        ).delete(synchronize_session=False)
        db.query(ConnectorRevision).filter(
            ConnectorRevision.connector_id.in_(created)
        ).delete(synchronize_session=False)
        db.query(CredentialVersion).filter(
            CredentialVersion.connector_id.in_(created)
        ).delete(synchronize_session=False)
        db.query(Connector).filter(Connector.id.in_(created)).delete(
            synchronize_session=False
        )
        db.commit()


@pytest.fixture
def client():
    """Create a FastAPI test client."""
    from src.openship.main import app

    return TestClient(app)


@pytest.fixture
def auth_token(client: TestClient, request) -> str:
    """Register a user and return an auth token."""
    # Use unique username per test to avoid conflicts
    import hashlib

    test_name = request.node.name
    short_id = hashlib.md5(test_name.encode()).hexdigest()[:8]
    username = f"tuser_{short_id}"
    email = f"tuser_{short_id}@example.com"
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": "password123",
        },
    )
    assert response.status_code == 201, f"Failed to register user: {response.text}"
    return response.json()["access_token"]


@pytest.fixture
def authorized_client(client: TestClient, auth_token: str):
    """Return headers with Bearer token for authenticated requests."""
    return {"Authorization": f"Bearer {auth_token}"}


# --- Model profile configuration helpers (non-secret; credentials stay in bindings) ---

FIXTURE_ENDPOINT = "https://fixture.provider.test/v1"  # rayloc:ignore
FIXTURE_MODEL = "fixture-model"  # rayloc:ignore
CREDENTIAL_BINDING = "TEST_PROVIDER_CREDENTIAL"  # rayloc:ignore
SENTINEL_CREDENTIAL = "sentinel-credential-value"  # rayloc:ignore


def profile_spec(
    profile_id: str,
    *,
    label: str | None = None,
    allowed_fallbacks=(),
    endpoint: str | None = None,
    credential_ref: str | None = None,
    aliases=(),
):
    """A minimal text-only profile an operator would declare.

    The destination and the credential binding can be restated because a
    profile that points somewhere else, or needs no credential at all, is a
    shape the installation can declare. So can the aliases: a provider that
    answers under a name the operator qualified is a real shape, and the
    difference between the name a run asked for and the name that answered
    is a claim the installation has to keep.
    """
    return {
        "id": profile_id,
        "label": label or f"Fixture profile {profile_id}",
        "adapter": "openai",
        "model": FIXTURE_MODEL,
        "endpoint": endpoint or FIXTURE_ENDPOINT,
        "api_version": "chat-completions",
        "credential_ref": CREDENTIAL_BINDING
        if credential_ref is None
        else credential_ref,
        "capabilities": {
            "streaming": True,
            "usage_reporting": True,
            "context_tokens": 32768,
            "max_output_tokens": 4096,
            "token_counting": False,
            "tool_calls": False,
            "structured_output": True,
            "attachment_types": [],
            "parallel_tool_calls": False,
        },
        "allowed_fallback_profile_ids": list(allowed_fallbacks),
        "qualified_model_aliases": list(aliases),
        "adapter_options": {
            "adapter": "openai",
            "output_limit_parameter": "max_tokens",
        },
    }


def configure_profiles(monkeypatch, specs, default_id: str):
    """Declare the installation's profiles for one test."""
    import json

    monkeypatch.setattr(
        "src.openship.config.settings.model_profiles_json", json.dumps(specs)
    )
    monkeypatch.setattr(
        "src.openship.config.settings.model_default_profile_id", default_id
    )
    monkeypatch.setenv(CREDENTIAL_BINDING, SENTINEL_CREDENTIAL)


def declare_two_profiles(monkeypatch) -> None:
    """Two profiles where the second is an allowed fallback of the first."""
    configure_profiles(
        monkeypatch,
        [
            profile_spec("primary-fixture", allowed_fallbacks=["secondary-fixture"]),
            profile_spec("secondary-fixture"),
        ],
        "primary-fixture",
    )


@pytest.fixture(autouse=True)
def configured_model_profiles(monkeypatch):
    """Tests declare a synthetic installation instead of relying on host settings."""
    declare_two_profiles(monkeypatch)


_LANE_CLOCK_MODULES = ("src.openship.runs.tasks.routes", "src.openship.runs.tasks.continuation")


def pin_lane_clock(monkeypatch, instant: datetime) -> None:
    """Pin the wall clock the v6 decision doors read, for one test.

    Request expiry is wall-clock by design - ``routes.py`` and ``continuation.py``
    re-read ``datetime.now(UTC)`` when they compare a request against its
    ``expires_at`` - so a fixture that parks an OPEN request and means "still
    before its expiry" has to state freshness against the clock the CODE reads.
    Freezing that clock (rather than seeding with the host's real time) keeps
    every timestamp in the test fixed, so the fixture means the same thing on
    whatever day the lane runs, and a leg that restates ``expires_at`` into the
    past still reads as expired.
    """

    class _FrozenClock(datetime):
        """The module ``datetime`` binding with ``now`` pinned to ``instant``."""

        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    for module in _LANE_CLOCK_MODULES:
        monkeypatch.setattr(f"{module}.datetime", _FrozenClock)


def execute_test_run(run_id: str) -> None:
    """Claim and execute one submitted turn with the real worker, without polling."""
    import uuid

    from src.openship.runs.models import RunJob
    from src.openship.runs.queue import claim_next
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as session:
        # Other cases may intentionally leave queued turns after asserting on
        # submission. This helper executes only the turn its caller submitted.
        session.query(RunJob).filter(RunJob.run_id != uuid.UUID(run_id)).delete()
        session.commit()
        claim = claim_next(session, worker_id="test-worker", lease_seconds=30)
    assert claim is not None and str(claim.run_id) == run_id
    worker = Worker(
        worker_id=claim.worker_id,
        session_factory=TestSessionLocal,
        checkpointer=None,
    )
    try:
        assert worker.process_job(claim), "the worker did not publish a terminal result"
    finally:
        worker.engine.dispose()
