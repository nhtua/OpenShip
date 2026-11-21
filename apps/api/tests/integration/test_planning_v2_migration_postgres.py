"""Rollout/rollback safety for the planning-v2 chain at ``planning046`` (Task 18D, spec 18-D1 / P6).

Every migration leg runs BOTH ways on BOTH dialects, so the additive-replay
property is proven, not assumed:

* ``inbox038 -> planning046`` re-run GREEN on a FRESH database (the chain is
  built to ``inbox038`` from empty, then the segment is applied as one
  ``upgrade inbox038:head`` step).
* ``inbox038 -> planning046`` re-run GREEN over an ACCUMULATING v6 population
  (task records, sessions, checkpoint receipts, ``task_allowances``,
  ``TaskInputBinding``, decision rows): the segment is applied revision by
  revision and each surface the revision just made available is seeded before
  the NEXT revision runs, so every later revision applies with the earlier
  durable rows already on the DB and must leave them intact. A whole-segment
  replay against a reset stamp is NOT attempted and is recorded as unsupported:
  ``planning039``/``040``/``041``/``043`` create tables and columns
  unconditionally, so replaying them on an already-migrated schema raises
  (observed returncode 255) - the honest proof of the additive property is the
  per-revision replay over accumulating rows.
* the old revision files, ``alembic/env.py``, ``script.py.mako`` and
  ``alembic.ini`` are byte-identical to git at this unit's BASE (hash-compared,
  plus a clean ``git diff``), the revision set is unchanged and alembic still
  reports ONE head: ``planning046``.
* ``downgrade planning045`` with v6 rows present REFUSES through the pinned
  coded path in ``planning046``'s own preflight and no v6 row is lost.
* gate-off rollback (``planning_v2_enabled`` stays False in source, never
  flipped): the durable v6 rows stay READABLE through the maintained
  projection while the MAINTAINED v6 entry points refuse with their own
  coded paths - ``resolve_graph`` refuses to resolve a graph-6 chat run
  (``dispatch.py:66``, 18D review N1) and the inbox promotion door
  (``runs/inbox/promotion.py:65``) takes the legacy ``submit_turn`` branch,
  so a promoted queued turn lands as a legacy run (never the v6 admission
  branch) and no v6 row moves.

Credentials are never written: the PostgreSQL endpoint comes from
``TEST_POSTGRES_URL`` in the process environment only, and every lane database
is disposable and dropped in teardown.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid as uuid_module
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Run
from src.openship.runs.sessions.admission import (
    RESTORE_BLOCKED_REASON,
    SessionAdmissionError,
    admit_session_input,
)
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
    SessionEntry,
)
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
from src.openship.runs.tasks.v6_projections import project_task_summary_v2
from src.openship.workspace.models import Project
from tests.integration.postgres import bounded_postgres_url

pytestmark = pytest.mark.postgres

API_ROOT = Path(__file__).parents[2]
REPO_ROOT = API_ROOT.parents[1]
#: 18-D's BASE: 18-A/18-B/18-C are closed and the head is this commit.
BASE_COMMIT = "596296c"
HEAD_REVISION = "planning046"
SEGMENT_START = "inbox038"
#: The segment in order; each step is one alembic ``upgrade`` command.
SEGMENT_STEPS = (
    "planning039",
    "planning040",
    "planning041",
    "planning042",
    "planning043",
    "planning044",
    "planning045",
    "planning046",
)
#: The v6 surfaces seeded as soon as the revision that created them applies.
SEED_AFTER = {
    SEGMENT_START: "legacy",
    "planning039": "session",
    "planning040": "task",
    "planning044": "allowance",
    "planning045": "binding",
    "planning046": "decision",
}
#: Pinned coded refusal raised by ``planning046``'s own downgrade preflight
#: (alembic/versions/046_task_continuation_decisions.py:189).
DOWNGRADE_REFUSAL = "cannot downgrade while task-owned v6 decisions or grants exist"
#: The maintained refusal message for foreign/archived/other dispositions -
#: pinned so the new blocked-disposition reason did not move it.
SCOPE_REFUSAL = "session scope is foreign or archived"
#: v6-era durable tables the projection reads, each seeded before the legs run.
V6_TABLES = (
    "conversation_sessions",
    "session_entries",
    "session_checkpoint_receipts",
    "task_records",
    "task_plans",
    "task_allowances",
    "task_input_bindings",
    "task_grants",
)
BASE = datetime(2026, 10, 1, tzinfo=UTC)


def _alembic_ini(work: Path, url: str) -> Path:
    ini = work / f"alembic-{uuid_module.uuid4().hex}.ini"
    ini.write_text(
        f"[alembic]\nscript_location = {API_ROOT / 'alembic'}\n"
        f"sqlalchemy.url = {url.replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n"
        "[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers = console\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "level = NOTSET\nformatter = generic\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
        "datefmt = %H:%M:%S\n"
    )
    return ini


def _alembic(work: Path, url: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(_alembic_ini(work, url)), *args],
        cwd=API_ROOT,
        env={**os.environ, "PYTHONPATH": f"{API_ROOT / 'src'}:{API_ROOT}"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _git_bytes(*args: str) -> subprocess.CompletedProcess:
    """Byte-exact git output, so the hash compares bytes, not a decode."""
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )


def _stamped(url: str) -> str:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
    finally:
        engine.dispose()


def _row_counts(url: str) -> dict[str, int]:
    """Committed row counts for every v6-era table (and the head stamp)."""
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            counts = {}
            for table in V6_TABLES:
                counts[table] = connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one()
            return counts
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def pg_fresh_lane(tmp_path_factory):
    """One disposable PostgreSQL database, empty, for the fresh re-run legs."""
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip(
            "TEST_POSTGRES_URL is required for the PostgreSQL migration re-run"
        )
    database = f"openship_migration_{uuid_module.uuid4().hex[:12]}"
    parsed = make_url(bounded_postgres_url(service_url))
    bounded_lane = parsed.set(database=database).render_as_string(hide_password=False)
    lane_url = make_url(bounded_lane).set(query={}).render_as_string(hide_password=False)
    admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()
    work = tmp_path_factory.mktemp("planning-v2-migration-fresh")
    engine = create_engine(lane_url, pool_size=6, max_overflow=2)
    try:
        yield bounded_lane, lane_url, work, engine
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


@pytest.fixture(scope="module")
def pg_populated_lane(tmp_path_factory):
    """A second disposable database for the populated/downgrade/gate legs."""
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip(
            "TEST_POSTGRES_URL is required for the PostgreSQL migration safety legs"
        )
    database = f"openship_migration_{uuid_module.uuid4().hex[:12]}"
    parsed = make_url(bounded_postgres_url(service_url))
    bounded_lane = parsed.set(database=database).render_as_string(hide_password=False)
    lane_url = make_url(bounded_lane).set(query={}).render_as_string(hide_password=False)
    admin = create_engine(service_url).execution_options(isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()
    work = tmp_path_factory.mktemp("planning-v2-migration-populated")
    engine = create_engine(lane_url, pool_size=6, max_overflow=2)
    try:
        yield bounded_lane, lane_url, work, engine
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


def _plan_json() -> str:
    """One valid ``TaskPlanV2`` payload the durable projection can read."""
    return TaskPlanV2(
        revision=1,
        goal="prove the additive chain replay",
        summary="one step is enough to pin the durable read",
        steps=(TaskStepV2(id="inspect", title="inspect the seeded rows"),),
    ).model_dump_json()


def _seed_legacy_durable_rows(db: Session, seeded: dict) -> None:
    """Durable rows written through the ``inbox038`` surface only.

    ``Run``/``TaskDecision*`` carry head-only columns (``session_id``,
    ``schema_version``, ``resuming_run_id``) that do not exist at ``inbox038``,
    so these rows are plain table inserts over the legacy column set - the
    shape every deployment of that era really had.
    """
    suffix = uuid_module.uuid4().hex[:12]
    user = User(
        username=f"chain-{suffix}",
        email=f"chain-{suffix}@example.test",
        password_hash="seeded",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"chain {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="chain seed"
    )
    db.add(conversation)
    db.flush()
    seeded["user"], seeded["project"], seeded["conversation"] = user.id, project.id, conversation.id

    db.execute(
        insert(Run.__table__).values(
            id=(legacy_run := uuid_module.uuid4()),
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            attempt=1,
            fence=0,
            kind="chat",
            graph_version=5,
        )
    )
    db.flush()
    seeded["legacy_run"] = legacy_run
    task = TaskRecord(
        run_id=legacy_run,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=5,
        status="completed",
    )
    db.add(task)
    db.flush()
    decision_id = uuid_module.uuid4()
    db.execute(
        insert(TaskDecisionRecord.__table__).values(
            id=decision_id,
            task_id=task.id,
            run_id=legacy_run,
            request_id=(request_id := uuid_module.uuid4()),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            state="confirmed",
            expires_at=BASE,
        )
    )
    db.flush()
    db.execute(
        insert(TaskDecisionCommandRecord.__table__).values(
            id=uuid_module.uuid4(),
            task_id=task.id,
            run_id=legacy_run,
            decision_id=decision_id,
            client_request_id=uuid_module.uuid4(),
            request_id=request_id,
            action="confirm",
            plan_revision=1,
            expected_digest="a" * 64,
            answer=None,
        )
    )
    db.flush()
    seeded["legacy_task"] = task.id
    seeded["legacy_decision"] = decision_id


def _seed_session_rows(db: Session, seeded: dict) -> None:
    """Session identity, entries and checkpoint receipts (created at 039)."""
    session = ConversationSession(
        conversation_id=seeded["conversation"],
        project_id=seeded["project"],
        epoch=1,
        graph_version=6,
        state_version=1,
        status="idle",
        accepted_head_id=(head_receipt := uuid_module.uuid4()),
        accepted_checkpoint_id="ckpt-head",
        accepted_checkpoint_digest="2" * 64,
        input_frontier=0,
    )
    db.add(session)
    db.flush()
    db.add(
        SessionCheckpointReceipt(
            session_id=session.id,
            checkpoint_id="ckpt-head",
            write_digest="1" * 64,
            checkpoint_digest="2" * 64,
        )
    )
    db.add(
        SessionCheckpointReceipt(
            session_id=session.id,
            parent_checkpoint_id="ckpt-head",
            checkpoint_id="ckpt-next",
            write_digest="3" * 64,
            checkpoint_digest="4" * 64,
        )
    )
    db.add(
        SessionEntry(
            session_id=session.id,
            stable_id="chain:message:0",
            sequence=0,
            provenance="message",
            reference_type="message",
            reference_id=str(uuid_module.uuid4()),
        )
    )
    db.add(
        SessionEntry(
            session_id=session.id,
            stable_id="chain:transcript:1",
            sequence=1,
            provenance="transcript",
            reference_type="transcript",
            reference_id=str(uuid_module.uuid4()),
        )
    )
    db.flush()
    seeded["session"] = session.id
    seeded["head_receipt"] = head_receipt


def _seed_task_rows(db: Session, seeded: dict) -> None:
    """One v6 task and its origin run plus the reviewed plan revision (040)."""
    origin_run = Run(
        conversation_id=seeded["conversation"],
        project_id=seeded["project"],
        session_id=seeded["session"],
        graph_thread_id=str(uuid_module.uuid4()),
        status="completed",
        attempt=1,
        fence=0,
        kind="chat",
        graph_version=6,
        ended_at=BASE,
    )
    db.add(origin_run)
    db.flush()
    task = TaskRecord(
        run_id=origin_run.id,
        project_id=seeded["project"],
        conversation_id=seeded["conversation"],
        initiator_id=seeded["user"],
        graph_version=6,
        status="verification_pending",
    )
    db.add(task)
    db.flush()
    plan = TaskPlanRecord(
        task_id=task.id,
        run_id=origin_run.id,
        revision=1,
        digest="c" * 64,
        status="validated",
        plan_json=_plan_json(),
    )
    db.add(plan)
    db.flush()
    seeded["v6_task"] = task.id
    seeded["origin_run"] = origin_run.id
    seeded["plan"] = plan.id
    seeded["plan_digest"] = plan.digest


def _seed_allowance_rows(db: Session, seeded: dict) -> None:
    """The allowance ledger row (``task_allowances``, created at 043)."""
    db.add(
        TaskAllowanceRecord(
            task_id=seeded["v6_task"],
            base_json=json.dumps(
                {
                    "steps": 32,
                    "tool_calls": 64,
                    "model_turns": 128,
                    "generation_attempts": 256,
                    "output_tokens": 48000,
                    "active_ms": 86400000,
                }
            ),
            consumed_json=json.dumps({"steps": 1}),
            reserved_json="{}",
            usage_json="{}",
            revision=1,
            count=1,
        )
    )
    db.flush()


def _seed_binding_rows(db: Session, seeded: dict) -> None:
    """A pinned ``TaskInputBinding`` (pinned columns land at 045).

    045 also bound the artifact side of the pin, so the referenced artifact
    row has to exist before the binding that names it.
    """
    artifact = Artifact(
        id=(artifact_id := uuid_module.uuid4()),
        project_id=seeded["project"],
        conversation_id=seeded["conversation"],
        kind="upload",
        media_type="text/plain",
        display_name="chain-input.txt",
        size_bytes=12,
        sha256="d" * 64,
        relative_storage_key=f"chain/{uuid_module.uuid4()}/content",
        status="ready",
        mutability="immutable",
        source="upload",
    )
    db.add(artifact)
    db.flush()
    db.add(
        TaskInputBinding(
            task_id=seeded["v6_task"],
            plan_revision=1,
            plan_id=seeded["plan"],
            plan_digest=seeded["plan_digest"],
            session_id=seeded["session"],
            session_epoch=1,
            step_id="inspect",
            artifact_id=artifact_id,
            artifact_sha256=artifact.sha256,
            artifact_size_bytes=artifact.size_bytes,
            artifact_media_type=artifact.media_type,
            purpose="source-input",
        )
    )
    db.flush()
    seeded["binding_artifact"] = artifact_id


def _seed_decision_rows(db: Session, seeded: dict) -> None:
    """Schema-2 decision and grant rows (the surface 046 itself adds).

    ``schema_version`` and ``resuming_run_id`` are created BY 046, so a schema-2
    decision row cannot pre-date the segment; it is seeded after the last
    revision applies, and the downgrade leg then runs against it.
    """
    decision = TaskDecisionRecord(
        task_id=seeded["v6_task"],
        run_id=seeded["origin_run"],
        request_id=uuid_module.uuid4(),
        kind="repair_cycle",
        plan_revision=1,
        expected_digest="e" * 64,
        state="open",
        schema_version=2,
        expires_at=BASE + timedelta(days=7),
    )
    db.add(decision)
    db.flush()
    db.add(
        TaskGrantRecord(
            task_id=seeded["v6_task"],
            origin_run_id=seeded["origin_run"],
            decision_id=decision.id,
            kind="repair_cycle",
            cycle_ordinal=1,
            increments_json=json.dumps({"model_turns": 128}),
            allowance_revision=2,
        )
    )
    db.flush()
    seeded["v6_decision"] = decision.id
    seeded["v6_request"] = decision.request_id


def _seed_v6_population(db: Session) -> dict:
    """The full v6 durable population on a database already at head."""
    seeded: dict = {}
    _seed_legacy_durable_rows(db, seeded)
    _seed_session_rows(db, seeded)
    _seed_task_rows(db, seeded)
    _seed_allowance_rows(db, seeded)
    _seed_binding_rows(db, seeded)
    _seed_decision_rows(db, seeded)
    db.commit()
    return seeded


def _promote_queued_turn(db: Session, seeded: dict) -> Run:
    """Queue one durable turn and let the MAINTAINED promotion door promote it.

    With ``planning_v2_enabled`` False the door at ``runs/inbox/promotion.py:65``
    (``if settings.planning_v2_enabled:``) must take the ``else`` branch -
    legacy ``submit_turn`` - so the promoted run is a legacy run (graph_version
    1, the submit_turn default without a pinned ExecutionConfigV5 snapshot,
    runs/service.py:1216), never the v6 ``admit_session_input`` branch, and
    nothing in the v6 surface moves. Calling the real door, not a wrapper, is
    the pin (18-D review N1: the gate-off half is carried by maintained doors).
    """
    client_request_id = uuid_module.uuid4()
    late = Message(
        conversation_id=seeded["conversation"],
        role="user",
        content="queued turn promoted while the gate is off",
    )
    db.add(late)
    db.flush()
    db.add(
        ConversationInboxEntry(
            conversation_id=seeded["conversation"],
            message_id=late.id,
            client_request_id=str(client_request_id),
            request_digest="f" * 64,
            sequence=1,
            disposition="queued",
            status="queued",
            request_json=json.dumps(
                {
                    "content": "queued turn promoted while the gate is off",
                    "client_request_id": str(client_request_id),
                    "provider_profile_id": "primary-fixture",
                }
            ),
        )
    )
    db.flush()
    db.commit()
    promoted = promote_next_message(db, conversation_id=seeded["conversation"])
    db.commit()
    assert promoted is not None, "the queued turn must promote through the door"
    return promoted


def _assert_durable_rows_survive(url: str, rows: dict) -> None:
    """The seeded durable rows are STILL the same rows on the head schema."""
    engine = create_engine(url)
    try:
        with Session(engine) as db:
            legacy_task = db.get(TaskRecord, rows["legacy_task"])
            assert legacy_task is not None, "the legacy task row was lost"
            assert (legacy_task.graph_version, legacy_task.status) == (5, "completed")
            decision = db.get(TaskDecisionRecord, rows["legacy_decision"])
            assert decision is not None, "the legacy decision row was lost"
            assert (
                decision.schema_version,
                decision.resuming_run_id,
                decision.kind,
                decision.expected_digest,
                decision.plan_revision,
            ) == (1, None, "plan_confirmation", "a" * 64, 1)
    finally:
        engine.dispose()


def test_chain_rerun_fresh_on_postgres(pg_fresh_lane):
    """``inbox038 -> planning046`` applies GREEN on an empty PostgreSQL DB."""
    bounded_lane, lane_url, work, engine = pg_fresh_lane
    seeded = _alembic(work, bounded_lane, "upgrade", SEGMENT_START)
    assert seeded.returncode == 0, seeded.stderr
    assert _stamped(lane_url) == SEGMENT_START
    # alembic walks the stamped ``inbox038`` to head - exactly the segment.
    segment = _alembic(work, bounded_lane, "upgrade", "head")
    assert segment.returncode == 0, segment.stderr
    assert _stamped(lane_url) == HEAD_REVISION
    with engine.connect() as connection:
        for table in V6_TABLES:
            assert connection.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one() == 0


def test_chain_rerun_populated_on_postgres(pg_populated_lane):
    """The segment applies GREEN with v6 rows accumulating on PostgreSQL."""
    bounded_lane, lane_url, work, engine = pg_populated_lane
    seeded = _alembic(work, bounded_lane, "upgrade", SEGMENT_START)
    assert seeded.returncode == 0, seeded.stderr
    assert _stamped(lane_url) == SEGMENT_START
    rows: dict = {}
    with Session(engine) as db:
        _seed_legacy_durable_rows(db, rows)
        db.commit()
    for revision in SEGMENT_STEPS:
        step = _alembic(work, bounded_lane, "upgrade", revision)
        assert step.returncode == 0, step.stderr
        assert _stamped(lane_url) == revision
        stage = SEED_AFTER.get(revision)
        if stage is None:
            continue
        with Session(engine) as db:
            {"session": _seed_session_rows, "task": _seed_task_rows,
             "allowance": _seed_allowance_rows, "binding": _seed_binding_rows,
             "decision": _seed_decision_rows}[stage](db, rows)
            db.commit()
    assert _stamped(lane_url) == HEAD_REVISION
    counts = _row_counts(lane_url)
    assert counts["conversation_sessions"] == 1
    assert counts["session_entries"] == 2
    assert counts["session_checkpoint_receipts"] == 2
    assert counts["task_records"] == 2
    assert counts["task_plans"] == 1
    assert counts["task_allowances"] == 1
    assert counts["task_input_bindings"] == 1
    assert counts["task_grants"] == 1
    _assert_durable_rows_survive(lane_url, rows)
    assert _row_counts(lane_url)["task_grants"] == 1


def test_chain_rerun_fresh_on_sqlite(tmp_path):
    """``inbox038 -> planning046`` applies GREEN on an empty SQLite DB."""
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    seeded = _alembic(tmp_path, url, "upgrade", SEGMENT_START)
    assert seeded.returncode == 0, seeded.stderr
    assert _stamped(url) == SEGMENT_START
    segment = _alembic(tmp_path, url, "upgrade", "head")
    assert segment.returncode == 0, segment.stderr
    assert _stamped(url) == HEAD_REVISION
    with create_engine(url).connect() as connection:
        for table in V6_TABLES:
            assert connection.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one() == 0


def test_chain_rerun_populated_on_sqlite(tmp_path):
    """The segment applies GREEN with v6 rows accumulating on SQLite."""
    url = f"sqlite:///{tmp_path / 'populated.db'}"
    seeded = _alembic(tmp_path, url, "upgrade", SEGMENT_START)
    assert seeded.returncode == 0, seeded.stderr
    assert _stamped(url) == SEGMENT_START
    rows: dict = {}
    with Session(create_engine(url)) as db:
        _seed_legacy_durable_rows(db, rows)
        db.commit()
    for revision in SEGMENT_STEPS:
        step = _alembic(tmp_path, url, "upgrade", revision)
        assert step.returncode == 0, step.stderr
        assert _stamped(url) == revision
        stage = SEED_AFTER.get(revision)
        if stage is None:
            continue
        with Session(create_engine(url)) as db:
            {
                "session": _seed_session_rows,
                "task": _seed_task_rows,
                "allowance": _seed_allowance_rows,
                "binding": _seed_binding_rows,
                "decision": _seed_decision_rows,
            }[stage](db, rows)
            db.commit()
    assert _stamped(url) == HEAD_REVISION
    counts = _row_counts(url)
    assert counts["conversation_sessions"] == 1
    assert counts["session_checkpoint_receipts"] == 2
    assert counts["task_input_bindings"] == 1
    _assert_durable_rows_survive(url, rows)
    assert _row_counts(url)["task_grants"] == 1


def test_migration_files_untouched_and_head_single(pg_populated_lane):
    """Old revision bytes match git at BASE; alembic has exactly one head."""
    tracked = _git(
        "ls-tree",
        "-r",
        "--name-only",
        BASE_COMMIT,
        "--",
        "apps/api/alembic",
    )
    assert tracked.returncode == 0, tracked.stderr
    base_paths = [line for line in tracked.stdout.splitlines() if line.strip()]
    alembic_root = REPO_ROOT / "apps/api/alembic"
    on_disk = {
        str(entry.relative_to(REPO_ROOT))
        for entry in alembic_root.rglob("*")
        if entry.is_file() and not entry.name.endswith(".pyc")
    }
    assert set(base_paths) == on_disk, (
        f"revision-file set changed: {sorted(set(base_paths) ^ on_disk)}"
    )
    for path in base_paths:
        blob = _git_bytes("show", f"{BASE_COMMIT}:{path}")
        assert blob.returncode == 0, blob.stderr
        digest_at_base = hashlib.sha256(blob.stdout).hexdigest()
        digest_on_disk = hashlib.sha256((REPO_ROOT / path).read_bytes()).hexdigest()
        assert digest_at_base == digest_on_disk, f"{path} bytes changed vs {BASE_COMMIT}"
    # The alembic script config sits outside the script_location directory and
    # is just as load-bearing: the same byte proof applies to it.
    ini_blob = _git_bytes("show", f"{BASE_COMMIT}:apps/api/alembic.ini")
    assert ini_blob.returncode == 0, ini_blob.stderr
    assert hashlib.sha256(ini_blob.stdout).hexdigest() == hashlib.sha256(
        (REPO_ROOT / "apps/api/alembic.ini").read_bytes()
    ).hexdigest()
    # A clean git diff is the second, independent proof of the same fact.
    diff = _git("diff", "--stat", BASE_COMMIT, "--", "apps/api/alembic")
    assert diff.returncode == 0 and diff.stdout == "", diff.stdout
    status = _git("status", "--porcelain", "--", "apps/api/alembic")
    assert status.returncode == 0 and status.stdout == "", status.stdout

    _, lane_url, work, _engine = pg_populated_lane
    heads = _alembic(work, lane_url, "heads")
    assert heads.returncode == 0, heads.stderr
    assert heads.stdout.strip() == "planning046 (head)", heads.stdout
    chain = _alembic(work, lane_url, "history")
    assert chain.returncode == 0, chain.stderr
    assert len([line for line in chain.stdout.splitlines() if line.strip()]) == 46


def test_downgrade_with_v6_rows_refuses_on_postgres(pg_populated_lane):
    """``downgrade planning045`` with v6 rows refuses and loses nothing."""
    bounded_lane, lane_url, work, engine = pg_populated_lane
    _seed_v6_population_on_pg(bounded_lane, lane_url, work, engine)
    before = _row_counts(lane_url)
    refused = _alembic(work, bounded_lane, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(lane_url) == HEAD_REVISION
    assert _row_counts(lane_url) == before


def _seed_v6_population_on_pg(bounded_lane: str, lane_url: str, work: Path, engine) -> dict:
    """Bring the PostgreSQL lane to head and seed the v6 durable population."""
    built = _alembic(work, bounded_lane, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    assert _stamped(lane_url) == HEAD_REVISION
    with Session(engine) as db:
        return _seed_v6_population(db)


def test_downgrade_with_v6_rows_refuses_on_sqlite(tmp_path):
    """The same refusal, and no v6 row lost, on SQLite."""
    url = f"sqlite:///{tmp_path / 'refusal.db'}"
    built = _alembic(tmp_path, url, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _seed_v6_population(db)
    before = _row_counts(url)
    refused = _alembic(tmp_path, url, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(url) == HEAD_REVISION
    assert _row_counts(url) == before


def test_gate_off_rollout_reads_v6_and_pins_maintained_doors_on_sqlite(tmp_path):
    """Gate-off rollback: durable read works, maintained doors refuse/branch."""
    url = f"sqlite:///{tmp_path / 'rollback.db'}"
    built = _alembic(tmp_path, url, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        seeded = _seed_v6_population(db)

        # The gate value is the SOURCE value: never flipped here.
        assert settings.planning_v2_enabled is False

        # READ HALF: the maintained projection renders the durable rows.
        summary = project_task_summary_v2(db, task_id=seeded["v6_task"])
        assert summary is not None
        assert summary.disposition == "partial"
        assert summary.pending_decision_id == seeded["v6_request"]
        assert summary.source_links == (str(seeded["binding_artifact"]),)
        assert summary.allowance_lines
        assert {line.dimension for line in summary.allowance_lines} == {
            "steps",
            "tool_calls",
            "model_turns",
            "generation_attempts",
            "output_tokens",
            "active_ms",
        }
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == seeded["session"])
            .count()
            == 2
        )

        # REFUSAL HALF: the MAINTAINED v6 entry points refuse end-to-end
        # while the source gate is off - no wrapper, no invented door.
        before = _row_counts(url)

        # Door 1: the execution resolver (dispatch.py:66) refuses even to
        # resolve a graph-6 chat run while the gate is off.
        with pytest.raises(UnsupportedGraphVersion) as blocked:
            resolve_graph("chat", 6, None)
        assert blocked.value.args == ("planning v2 is disabled",)
        assert _row_counts(url) == before

        # Door 2: inbox promotion (promotion.py:65 `if settings.planning_v2_enabled`)
        # takes the ELSE branch - legacy submit_turn - never v6 admission,
        # so the promoted turn lands as a legacy run (graph_version 1: the
        # submit_turn default without a pinned ExecutionConfigV5 snapshot,
        # runs/service.py:1216), and no v6 row moves.
        promoted = _promote_queued_turn(db, seeded)
        assert promoted.graph_version == 1, "promotion must take the legacy branch"
        assert promoted.graph_version < 6, "the v6 admission branch never ran"
        assert _row_counts(url) == before, "the legacy branch moved a v6 row"
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=seeded["conversation"])
            .count()
            == 1
        )

        # The durable read survives the gate-off rollout unchanged.
        with Session(create_engine(url)) as fresh:
            again = project_task_summary_v2(fresh, task_id=seeded["v6_task"])
        assert again == summary


def test_gate_off_rollout_reads_v6_and_pins_maintained_doors_on_postgres(
    pg_populated_lane,
):
    """The same gate-off rollback proof through the same maintained doors on PG."""
    bounded_lane, lane_url, work, engine = pg_populated_lane
    seeded = _seed_v6_population_on_pg(bounded_lane, lane_url, work, engine)
    before = _row_counts(lane_url)
    with Session(engine) as db:
        assert settings.planning_v2_enabled is False
        task_rows = (
            db.query(TaskRecord.id, TaskRecord.status, TaskRecord.graph_version)
            .filter(TaskRecord.graph_version == 6)
            .all()
        )
        assert task_rows, "the durable v6 population must stay readable"
        summary = project_task_summary_v2(db, task_id=seeded["v6_task"])
        assert summary is not None
        assert summary.disposition == "partial"
        assert summary.allowance_lines
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == seeded["session"])
            .count()
            == 2
        )

        # Door 2 on PG: inbox promotion (promotion.py:65) takes the legacy
        # submit_turn branch while the gate is off; no v6 row moves.
        promoted = _promote_queued_turn(db, seeded)
        assert promoted.graph_version == 1, "promotion must take the legacy branch"
        assert promoted.graph_version < 6, "the v6 admission branch never ran"
    assert _row_counts(lane_url) == before, "the legacy branch moved a v6 row"
    # Door 1: the execution resolver refuses graph 6 before dispatch.
    with pytest.raises(UnsupportedGraphVersion) as blocked:
        resolve_graph("chat", 6, None)
    assert blocked.value.args == ("planning v2 is disabled",)


def test_restore_blocked_disposition_refuses_with_its_own_reason(tmp_path):
    """The restore audit's ``blocked`` word gets its own coded reason."""
    url = f"sqlite:///{tmp_path / 'blocked.db'}"
    built = _alembic(tmp_path, url, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        seeded = _seed_v6_population(db)
        suspended = ConversationSession(
            conversation_id=seeded["conversation"],
            project_id=seeded["project"],
            epoch=2,
            graph_version=6,
            state_version=1,
            status="blocked",
            input_frontier=0,
        )
        db.add(suspended)
        db.commit()
        late = Message(
            conversation_id=seeded["conversation"],
            role="user",
            content="input aimed at a blocked session",
        )
        db.add(late)
        db.flush()
        with pytest.raises(SessionAdmissionError) as refused:
            admit_session_input(
                db,
                user_id=seeded["user"],
                conversation_id=seeded["conversation"],
                message_id=late.id,
                through_sequence=1,
            )
        assert refused.value.args == (RESTORE_BLOCKED_REASON,)
        db.rollback()
    # The maintained door for every other disposition word is unmoved: a fresh
    # conversation whose session carries another disposition word still
    # refuses with the maintained scope/archived message.
    with Session(create_engine(url)) as db:
        other_conversation = Conversation(
            user_id=seeded["user"],
            project_id=seeded["project"],
            title="waiting lane",
        )
        db.add(other_conversation)
        db.flush()
        db.add(
            ConversationSession(
                conversation_id=other_conversation.id,
                project_id=seeded["project"],
                epoch=1,
                graph_version=6,
                state_version=1,
                status="waiting",
                input_frontier=0,
            )
        )
        db.flush()
        other = Message(
            conversation_id=other_conversation.id,
            role="user",
            content="input aimed at a waiting session",
        )
        db.add(other)
        db.flush()
        with pytest.raises(SessionAdmissionError) as refused:
            admit_session_input(
                db,
                user_id=seeded["user"],
                conversation_id=other_conversation.id,
                message_id=other.id,
                through_sequence=1,
            )
        assert refused.value.args == (SCOPE_REFUSAL,)