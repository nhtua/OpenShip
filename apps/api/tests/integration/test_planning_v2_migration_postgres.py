"""Rollout/rollback safety for the planning-v2 chain at the CURRENT head (Task 18D/19B, spec 18-D1 / P6 / 7.2).

The head moved at Task 19B: ``planning047`` adds the narrow exhaustion-identity
index (19B-N1), so every current-head leg walks the segment to
``inbox038 -> planning047``. Task 18's pinned evidence stays byte-intact below:
``planning046``'s own downgrade refusal, its revision bytes and the historical
explicit-revision legs keep naming that revision.

Every migration leg runs BOTH ways on BOTH dialects, so the additive-replay
property is proven, not assumed:

* ``inbox038 -> planning047`` re-run GREEN on a FRESH database (the chain is
  built to ``inbox038`` from empty, then the segment is applied as one
  ``upgrade inbox038:head`` step).
* ``inbox038 -> planning047`` re-run GREEN over an ACCUMULATING v6 population
  (task records, sessions, checkpoint receipts, ``task_allowances``,
  ``TaskInputBinding``, decision rows and one exhaustion moment): the segment
  is applied revision by revision and each surface the revision just made
  available is seeded before the NEXT revision runs, so every later revision
  applies with the earlier durable rows already on the DB and must leave them
  intact. A whole-segment replay against a reset stamp is NOT attempted and is
  recorded as unsupported: ``planning039``/``040``/``041``/``043`` create
  tables and columns unconditionally, so replaying them on an already-migrated
  schema raises (observed returncode 255) - the honest proof of the additive
  property is the per-revision replay over accumulating rows.
* the 46 revision files that existed at this unit's BASE, ``alembic/env.py``,
  ``script.py.mako`` and ``alembic.ini`` are byte-identical to git at BASE
  (hash-compared, plus a clean ``git diff``); the ONLY delta on disk is the
  new ``planning047`` revision file, and alembic reports exactly ONE head:
  ``planning047`` over 47 revisions.
* ``planning047``'s own upgrade refuses with its pinned coded reason when the
  populated head already carries two exhaustion moments for one
  (conversation, run) pair: the refusal lands no index, keeps every row and
  leaves the stamp at ``planning046`` - migration neither merges nor deletes
  a collision.
* ``planning047``'s index is NARROW: only the ``task.repair_exhausted`` family
  with a non-null run is constrained; other event types and NULL-run rows
  repeat freely under the same (conversation, run).
* ``downgrade planning046`` from the head succeeds and drops ONLY that index:
  every row survives and the stamp lands at ``planning046``.
* ``downgrade planning045`` with v6 rows present REFUSES through the pinned
  coded path in ``planning046``'s own preflight - walking
  ``planning047 -> planning046`` first, then stopping - and no v6 row is lost.
* two SEPARATE PROCESSES calling the maintained emitter door for one
  (conversation, run) pair land exactly ONE exhaustion event and ONE outbox
  notice, with the two observation kinds kept apart: each CHILD reports only
  its own ``Event``-side readings - the landed Event count before the door and
  after it (both children read 1 after) plus the ids and DB-clock ``created_at``
  of the landed Event rows - and only the PARENT reads the final Event AND
  Outbox counts, ``(exhaustion_events, exhaustion_notices) == (1, 1)``, through
  the maintained ``Event``/``Outbox`` rows; no second moment was minted. The
  durable ``uq_events_repair_exhausted_run`` index refuses a violating row
  outright. NOT claimed here: that the two door transactions OVERLAPPED at the
  emitter's ``for_update`` lock / landed-recheck boundary - a sequential
  schedule yields the same readings, so that contention gate is OPEN and owned
  by Task 19F's real PG race harness (Task 19F item 3 names
  ``test_concurrent_exhaustion_mints_one_notice``).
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
from sqlalchemy import (
    MetaData,
    Table,
    create_engine,
    insert,
    text,
)
from sqlalchemy import (
    inspect as schema_inspect,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Event, Outbox, Run
from src.openship.runs.sessions.admission import (
    RESTORE_BLOCKED_REASON,
    SessionAdmissionError,
    admit_session_input,
)
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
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
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    _sanitize,
    migrate_scope,
    open_pg_scope,
    require_lane,
)

pytestmark = pytest.mark.postgres

API_ROOT = Path(__file__).parents[2]
REPO_ROOT = API_ROOT.parents[1]
#: 18-D's BASE: 18-A/18-B/18-C are closed and the head is this commit.
BASE_COMMIT = "596296c"
HEAD_REVISION = "planning047"
#: The head the installed schema tree reports: Task 1's runtime-generation
#: migration added ``planning048`` over this evidence's ``planning047``, the
#: single-run step added ``planning049``, the dead workspace layout drop
#: added ``planning050``, and the workspace artifact path addition added
#: ``planning051``. Legs that walk the chain to ``head`` stamp here; legs
#: pinned to the single ``planning047`` step keep ``HEAD_REVISION``.
INSTALLED_HEAD_REVISION = "planning051"
#: Revisions the installed tree holds (47 maintained plus the runtime-generation,
#: single-run, layout-drop and workspace-path steps).
INSTALLED_REVISION_COUNT = 51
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
    "planning047",
)
#: The v6 surfaces seeded as soon as the revision that created them applies.
SEED_AFTER = {
    SEGMENT_START: "legacy",
    "planning039": "session",
    "planning040": "task",
    "planning044": "allowance",
    "planning045": "binding",
    "planning046": "decision",
    "planning047": "exhaustion",
}
#: Pinned coded refusal raised by ``planning046``'s own downgrade preflight
#: (alembic/versions/046_task_continuation_decisions.py:189).
DOWNGRADE_REFUSAL = "cannot downgrade while task-owned v6 decisions or grants exist"
#: The maintained refusal message for foreign/archived/other dispositions -
#: pinned so the new blocked-disposition reason did not move it.
SCOPE_REFUSAL = "session scope is foreign or archived"
#: Pinned coded refusal raised by ``planning047``'s own upgrade preflight
#: (alembic/versions/047_repair_exhausted_event_uniqueness.py): a populated
#: head already carrying a duplicate exhaustion pair refuses before the
#: index lands, every row survives and the stamp stays at ``planning046``.
PREFLIGHT_REFUSAL = "planning047_duplicate_repair_exhausted_events"
#: The revision delta at this unit: 46 BASE files plus the planning047 file
#: this evidence added, plus Task 1's runtime-generation step, plus this
#: generation's one-run-per-conversation step, plus the workspace layout drop.
NEW_REVISION_FILE = "apps/api/alembic/versions/047_repair_exhausted_event_uniqueness.py"
THIS_GENERATION_REVISION_FILE = "apps/api/alembic/versions/048_v6_native_runtime_generation.py"
CONTINUITY_REVISION_FILE = "apps/api/alembic/versions/049_single_run_per_conversation.py"
LAYOUT_DROP_REVISION_FILE = "apps/api/alembic/versions/050_drop_workspace_relative_root.py"
WORKSPACE_PATH_REVISION_FILE = "apps/api/alembic/versions/051_workspace_artifact_path.py"
#: The narrow identity index ``planning047`` owns (key
#: ``(conversation_id, run_id, type)``, predicate
#: ``type = 'task.repair_exhausted' AND run_id IS NOT NULL``).
EXHAUSTION_INDEX_NAME = "uq_events_repair_exhausted_run"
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


def _alembic(work: Path, url: str, *args: str) -> subprocess.CompletedProcess:
    """One maintained Alembic leg; the scoped URL stays in the child env only.

    No ini file is written anywhere: the child keeps its Alembic ``Config`` in
    memory, and refusal output stays assertable with the URL scrubbed out.
    """
    command = args[0]
    revision = args[1] if len(args) > 1 else None
    return migrate_scope(url, workdir=work, revision=revision, command=command)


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
    """Fresh semantics: one owned schema in ``openship_test``, empty of rows."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    work = tmp_path_factory.mktemp("planning-v2-migration-fresh")
    with open_pg_scope(
        os.environ.get("TEST_POSTGRES_URL", ""), workdir=work, revision=None
    ) as scope:  # owned but UNMIGRATED: the fresh legs replay the chain themselves
        yield scope.sql_url, scope.sql_url, work, scope.engine


@pytest.fixture(scope="module")
def pg_populated_lane(tmp_path_factory):
    """A second owned schema for the populated/downgrade/gate legs."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    work = tmp_path_factory.mktemp("planning-v2-migration-populated")
    with open_pg_scope(
        os.environ.get("TEST_POSTGRES_URL", ""), workdir=work, revision=None
    ) as scope:  # owned but UNMIGRATED: the fresh legs replay the chain themselves
        yield scope.sql_url, scope.sql_url, work, scope.engine


def _plan_json() -> str:
    """One valid ``TaskPlanV2`` payload the durable projection can read."""
    return TaskPlanV2(
        revision=1,
        goal="prove the additive chain replay",
        summary="one step is enough to pin the durable read",
        steps=(TaskStepV2(id="inspect", title="inspect the seeded rows"),),
    ).model_dump_json()


def _seed_legacy_durable_rows(
    db: Session, seeded: dict, *, agent_runtime: str | None = None
) -> None:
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
    # The chain legs build the schema at a pre-048 revision, where the
    # conversations table has no agent_runtime column at all: the row is
    # written over the model's own columns MINUS the generation marker -
    # the column types carry the same UUID wire the maintained reads expect,
    # and an older generation's row really carries no marker. The same
    # insert stays valid once the generation column lands: the marker
    # column is nullable and this write never names it.
    conversation_id = uuid_module.uuid4()
    pre_generation_columns = [
        column.copy()
        for column in Conversation.__table__.columns
        if column.name != "agent_runtime"
    ]
    era_values = {
        "id": conversation_id,
        "user_id": user.id,
        "project_id": project.id,
        "title": "chain seed",
    }
    if agent_runtime is not None:
        # Seeding at the installed head: this generation's own lane carries
        # the marker the creation door would have written.
        pre_generation_columns.append(
            Conversation.__table__.c.agent_runtime.copy()
        )
        era_values["agent_runtime"] = agent_runtime
    db.execute(
        insert(Table("conversations", MetaData(), *pre_generation_columns)).values(
            **era_values
        )
    )
    db.flush()
    seeded["user"], seeded["project"], seeded["conversation"] = (
        user.id,
        project.id,
        conversation_id,
    )

    db.execute(
        insert(Run.__table__).values(
            id=(legacy_run := uuid_module.uuid4()),
            conversation_id=conversation_id,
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
        conversation_id=conversation_id,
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
    # The pin landed at 045, well before the workspace path column (051,
    # nullable): the artifact row is written over the model's columns MINUS
    # the path - the shape the pinned era really had, and still valid at
    # head, where the column is nullable and this write never names it (the
    # same insert-over-legacy-columns pattern the conversations seed uses
    # for the generation marker).
    artifact_id = uuid_module.uuid4()
    pre_path_columns = [
        column.copy()
        for column in Artifact.__table__.columns
        if column.name != "workspace_path"
    ]
    db.execute(
        insert(Table("artifacts", MetaData(), *pre_path_columns)).values(
            id=artifact_id,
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
    )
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
            artifact_sha256="d" * 64,
            artifact_size_bytes=12,
            artifact_media_type="text/plain",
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


def _seed_exhaustion_rows(db: Session, seeded: dict, *, count: int = 1) -> None:
    """The exhaustion-family surface the 047 index constrains.

    Written through the ORM row, not the emission door: the chain legs seed the
    surface directly, and the narrow index the upgrade adds must ACCEPT it.
    ``count`` rows for ONE (conversation, run) pair are legal only while the
    schema is pre-047: past the index the ledger refuses the second row, which
    is what the duplicate-preflight leg pins.
    """
    moments = [
        Event(
            conversation_id=seeded["conversation"],
            project_id=seeded["project"],
            run_id=seeded["origin_run"],
            sequence=9000 + offset,
            type="task.repair_exhausted",
            payload=json.dumps({"schema_version": 2, "seeded": "by the chain leg"}),
        )
        for offset in range(count)
    ]
    db.add_all(moments)
    db.flush()
    db.add_all(
        Outbox(
            conversation_id=seeded["conversation"],
            event_id=moment.id,
            run_id=seeded["origin_run"],
            type="task.repair_exhausted",
            payload=json.dumps({"event_id": str(moment.id)}),
            destination="event",
        )
        for moment in moments
    )
    db.flush()
    seeded["exhaustion_events"] = [moment.id for moment in moments]


def _seed_v6_population(db: Session) -> dict:
    """The full v6 durable population on a database already at head.

    Head now means 048: the population's conversation carries the runtime
    marker because these rows ARE this generation's durable lane - the
    maintained doors below (promotion, admission, restore) only drive
    marked conversations, and an unmarked row stays outside them. Legs that
    rebuild at a pre-048 revision keep the row unmarked: the column does
    not exist yet, and the generation belongs to an older era.
    """
    seeded: dict = {}

    marker = (
        RUNTIME_GENERATION
        if any(
            column["name"] == "agent_runtime"
            for column in schema_inspect(db.get_bind()).get_columns("conversations")
        )
        else None
    )
    _seed_legacy_durable_rows(db, seeded, agent_runtime=marker)
    _seed_session_rows(db, seeded)
    _seed_task_rows(db, seeded)
    _seed_allowance_rows(db, seeded)
    _seed_binding_rows(db, seeded)
    _seed_decision_rows(db, seeded)
    db.commit()
    return seeded


def _promote_queued_turn(db: Session, seeded: dict) -> Run | None:
    """Queue one durable turn and let the MAINTAINED promotion door answer.

    With ``planning_v2_enabled`` False the door at ``runs/inbox/promotion.py``
    must refuse for this runtime's conversations: no ``admit_session_input``
    and - Task 1's boundary - never a legacy ``submit_turn`` fallback either.
    The entry is marked failed and the door promotes nothing. Calling the
    real door, not a wrapper, is the pin (18-D review N1: the gate-off half
    is carried by maintained doors).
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
    assert promoted is None, "the closed gate must refuse, never promote"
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
    assert _stamped(lane_url) == INSTALLED_HEAD_REVISION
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
            {
                "session": _seed_session_rows,
                "task": _seed_task_rows,
                "allowance": _seed_allowance_rows,
                "binding": _seed_binding_rows,
                "decision": _seed_decision_rows,
                "exhaustion": _seed_exhaustion_rows,
            }[stage](db, rows)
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


def _event_index_names(url: str) -> set[str]:
    """The index names the events table carries on this lane right now."""
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return {index["name"] for index in connection.dialect.get_indexes(connection, "events")}
    finally:
        engine.dispose()


def _guarded_row_contents(url: str) -> dict[str, list[tuple]]:
    """EVERY column of every guarded event/outbox row, before/after.

    Fix round 2 review Minor 1: a subset snapshot cannot support an "exact row
    content" claim, so this reads the FULL row - every column the maintained
    ``Event``/``Outbox`` models declare, in the models' own column order
    (``actor_id``, ``created_at``, ``run_id``, ``subject`` and the timestamps
    included, not just the identity fields). A refused migration that rewrote,
    merged, dropped or re-created any guarded row changes this snapshot, and
    equality means every column of every guarded row stayed put.
    """
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            snapshot: dict[str, list[tuple]] = {}
            for model in (Event, Outbox):
                table = model.__tablename__
                columns = [str(column.name) for column in model.__table__.columns]
                rows = connection.execute(
                    text(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id")
                ).fetchall()
                snapshot[table] = [tuple(row) for row in rows]
            return snapshot
    finally:
        engine.dispose()


def _row_counts_with_events(url: str) -> dict[str, int]:
    """The v6-era counts PLUS the event/outbox rows the preflight guards."""
    counts = _row_counts(url)
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            for table in ("events", "outbox"):
                counts[table] = connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one()
    finally:
        engine.dispose()
    return counts


def test_planning047_upgrade_single_on_sqlite(tmp_path):
    """One-step ``planning046 -> planning047`` lands the narrow index.

    Fresh leg: the chain builds to ``planning046``, then the brief's single
    ``upgrade planning047`` step applies GREEN, the stamp moves to 047 and
    the index is visible on the table (SQLite renders the conditional
    constraint as its own CHECK); no pre-existing row is touched.
    """
    url = f"sqlite:///{tmp_path / 'single.db'}"
    built = _alembic(tmp_path, url, "upgrade", "planning046")
    assert built.returncode == 0, built.stderr
    assert _stamped(url) == "planning046"
    single = _alembic(tmp_path, url, "upgrade", "planning047")
    assert single.returncode == 0, single.stderr
    assert _stamped(url) == HEAD_REVISION
    assert EXHAUSTION_INDEX_NAME in _event_index_names(url)


def test_planning047_upgrade_single_over_populated_on_sqlite(tmp_path):
    """The same single step over a seeded v6 population keeps every row.

    A pre-047 head already carrying ONE exhaustion moment for one
    (conversation, run) pair is not a collision, so the step lands, the
    index accepts the existing row and the counts prove no row moved.
    """
    url = f"sqlite:///{tmp_path / 'populated.db'}"
    built = _alembic(tmp_path, url, "upgrade", "planning046")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _seed_v6_population_with_exhaustion(db)
    before = _row_counts_with_events(url)
    single = _alembic(tmp_path, url, "upgrade", "planning047")
    assert single.returncode == 0, single.stderr
    assert _stamped(url) == HEAD_REVISION
    assert EXHAUSTION_INDEX_NAME in _event_index_names(url)
    assert _row_counts_with_events(url) == before


def test_planning047_duplicate_preflight_preserves_rows_and_stamp_on_sqlite(tmp_path):
    """Two moments for one pair at a pre-047 head refuse the index step.

    The refusal lands NO index, keeps every row and leaves the stamp at
    ``planning046`` - migration can neither merge nor delete a collision.
    """
    url = f"sqlite:///{tmp_path / 'duplicate.db'}"
    built = _alembic(tmp_path, url, "upgrade", "planning046")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _seed_v6_population_with_exhaustion(db, count=2)
    before = _row_counts_with_events(url)
    before_rows = _guarded_row_contents(url)
    refused = _alembic(tmp_path, url, "upgrade", "planning047")
    assert refused.returncode != 0
    assert PREFLIGHT_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(url) == "planning046"
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(url)
    assert _row_counts_with_events(url) == before
    assert _guarded_row_contents(url) == before_rows


def test_planning047_index_is_narrow_on_sqlite(tmp_path):
    """Only the exhaustion family with a non-null run is constrained.

    Two ``session.updated`` and two ``python.operation_completed`` rows for
    one (conversation, run) pair, and one exhaustion moment with a NULL
    run, all land under the head index; a SECOND exhaustion moment for the
    same pair is the only shape the index refuses.
    """
    url = f"sqlite:///{tmp_path / 'narrow.db'}"
    built = _alembic(tmp_path, url, "upgrade", HEAD_REVISION)
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        seeded = _seed_narrow_index_proof_rows(db)
    assert EXHAUSTION_INDEX_NAME in _event_index_names(url)
    with (
        pytest.raises(
            IntegrityError,
            match=r"UNIQUE constraint failed: events\.conversation_id, "
            r"events\.run_id, events\.type",
        ),
        Session(create_engine(url)) as db,
    ):
        db.add(
            Event(
                conversation_id=seeded["conversation"],
                project_id=seeded["project"],
                run_id=seeded["origin_run"],
                sequence=9400,
                type="task.repair_exhausted",
                payload=json.dumps({"schema_version": 2, "second": True}),
            )
        )
        db.commit()


def test_planning047_downgrade_drops_index_only_on_sqlite(tmp_path):
    """``downgrade planning046`` from the head: index gone, every row kept.

    047's own downgrade is one revision: it lands GREEN on SQLite, drops
    ONLY the narrow index, keeps every row and moves the stamp to
    ``planning046``. The following ``downgrade planning045`` then refuses
    through ``planning046``'s preflight with its own coded reason and leaves
    the stamp where it stands - SQLite's refusal is not the atomic whole-walk
    rollback PostgreSQL gives this walk (see the PG leg above), and that is
    exactly why the two legs pin their own dialect's outcome.
    """
    url = f"sqlite:///{tmp_path / 'index-drop.db'}"
    built = _alembic(tmp_path, url, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _seed_v6_population_with_exhaustion(db)
    before = _row_counts_with_events(url)
    back = _alembic(tmp_path, url, "downgrade", "planning046")
    assert back.returncode == 0, back.stderr
    assert _stamped(url) == "planning046"
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(url)
    assert _row_counts_with_events(url) == before
    refused = _alembic(tmp_path, url, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(url) == "planning046"
    assert _row_counts_with_events(url) == before


def test_chain_rerun_fresh_on_sqlite(tmp_path):
    """``inbox038 -> planning047`` applies GREEN on an empty SQLite DB."""
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    seeded = _alembic(tmp_path, url, "upgrade", SEGMENT_START)
    assert seeded.returncode == 0, seeded.stderr
    assert _stamped(url) == SEGMENT_START
    segment = _alembic(tmp_path, url, "upgrade", "head")
    assert segment.returncode == 0, segment.stderr
    assert _stamped(url) == INSTALLED_HEAD_REVISION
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
                "exhaustion": _seed_exhaustion_rows,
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
    """Base revision bytes match git at BASE; alembic has exactly one head."""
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
    # 19B-N3, era-updated for the continuity step: the set proof is 46 BASE
    # files PLUS the planning047 file plus the planning048 generation step
    # plus this generation's planning049 file plus the planning050 layout drop
    # plus the planning051 workspace-path addition.
    assert on_disk == set(base_paths) | {
        NEW_REVISION_FILE,
        THIS_GENERATION_REVISION_FILE,
        CONTINUITY_REVISION_FILE,
        LAYOUT_DROP_REVISION_FILE,
        WORKSPACE_PATH_REVISION_FILE,
    }, (
        f"revision-file set is not BASE plus exactly the five delta files: "
        f"{sorted(on_disk ^ (set(base_paths) | {NEW_REVISION_FILE, THIS_GENERATION_REVISION_FILE, CONTINUITY_REVISION_FILE, LAYOUT_DROP_REVISION_FILE, WORKSPACE_PATH_REVISION_FILE}))}"
    )
    base_version_files = [line for line in base_paths if "/versions/" in line]
    on_disk_version_files = [line for line in on_disk if "/versions/" in line]
    assert len(base_version_files) == 46, sorted(base_version_files)
    assert len(on_disk_version_files) == 51, sorted(on_disk_version_files)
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
    # The second, independent proof is the NAME SET of the delta: every tracked
    # change since BASE and every ADDED file under the alembic tree, compared
    # as sets of paths, must be exactly the new head revision file. (No stat-
    # format line scan and no count-only claim: real stat output shortens paths
    # and adds a summary line.) Fix round 2 review Minor 2: an added file is
    # `?? ` while untracked but `A ` once staged for the very commit this test
    # guards, so BOTH porcelain shapes for an addition are accepted here - the
    # set equality to exactly {NEW_REVISION_FILE} stays, and no other status
    # shape under this tree is silently tolerated.
    diff = _git("diff", "--name-only", BASE_COMMIT, "--", "apps/api/alembic")
    assert diff.returncode == 0, diff.stderr
    tracked_names = {line.strip() for line in diff.stdout.splitlines() if line.strip()}
    status = _git("status", "--porcelain", "--", "apps/api/alembic")
    assert status.returncode == 0, status.stderr
    status_lines = [line for line in status.stdout.splitlines() if line.strip()]
    addition_statuses = ("??", "A ", "AM")
    assert all(line[:2] in addition_statuses for line in status_lines), status.stdout
    added_names = {line[3:].strip() for line in status_lines}
    assert tracked_names | added_names == {
        NEW_REVISION_FILE,
        THIS_GENERATION_REVISION_FILE,
        CONTINUITY_REVISION_FILE,
        LAYOUT_DROP_REVISION_FILE,
        WORKSPACE_PATH_REVISION_FILE,
    }, (
        f"the tracked delta plus staged-or-untracked additions under apps/api/alembic must "
        f"be exactly the planning047, planning048, planning049, planning050 and planning051 revision files: got "
        f"{sorted(tracked_names | added_names)}"
    )

    _, lane_url, work, _engine = pg_populated_lane
    heads = _alembic(work, lane_url, "heads")
    assert heads.returncode == 0, heads.stderr
    assert heads.stdout.strip() == f"{INSTALLED_HEAD_REVISION} (head)", heads.stdout
    chain = _alembic(work, lane_url, "history")
    assert chain.returncode == 0, chain.stderr
    assert (
        len([line for line in chain.stdout.splitlines() if line.strip()])
        == INSTALLED_REVISION_COUNT
    )


def test_downgrade_with_v6_rows_refuses_on_postgres(pg_populated_lane):
    """``downgrade planning045`` from the head refuses and loses nothing.

    Alembic runs the multi-revision walk ``planning051 -> planning050 ->
    planning049 -> planning048 -> planning047 -> planning046 -> planning045``
    inside ONE PostgreSQL transaction: ``planning046``'s coded preflight refuses because
    task-owned v6 decisions and grants exist, and the refusal rolls the walk
    back ATOMICALLY
    - the stamp never leaves the head, the index the head DROPS stays dropped
    (a walk that had applied ``planning049``'s downgrade would have put it back),
    and no durable row is lost. (SQLite has no such atomic multi-revision
    downgrade; its leg below lands 046 first.)
    """
    bounded_lane, lane_url, work, engine = pg_populated_lane
    _seed_v6_population_on_pg(bounded_lane, lane_url, work, engine)
    before = _row_counts(lane_url)
    refused = _alembic(work, bounded_lane, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(lane_url) == INSTALLED_HEAD_REVISION
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(lane_url), (
        "the refused walk rolled back whole: the head drops this index, so a "
        "partial walk that had applied planning049's downgrade would put it back"
    )
    assert _row_counts(lane_url) == before


def _seed_v6_population_on_pg(bounded_lane: str, lane_url: str, work: Path, engine) -> dict:
    """Bring the PostgreSQL lane to head and seed the v6 durable population."""
    built = _alembic(work, bounded_lane, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    assert _stamped(lane_url) == INSTALLED_HEAD_REVISION
    with Session(engine) as db:
        return _seed_v6_population(db)


def _seed_v6_population_with_exhaustion(db: Session, *, count: int = 1) -> dict:
    """The v6 population plus ``count`` exhaustion moments for ONE pair."""
    seeded = _seed_v6_population(db)
    _seed_exhaustion_rows(db, seeded, count=count)
    db.commit()
    return seeded


def _seed_narrow_index_proof_rows(db: Session) -> dict:
    """The exhaustion pair plus repeating families - the narrow-index proof.

    Two ``session.updated`` and two ``python.operation_completed`` rows for
    one (conversation, run) pair, plus one exhaustion moment with a NULL
    run: none matches the index predicate, so the head accepts all of them
    alongside the one constrained row. The second same-pair exhaustion row
    is what the index refuses, asserted separately at the call site.
    """
    seeded = _seed_v6_population(db)
    _seed_exhaustion_rows(db, seeded, count=1)
    db.add_all(
        [
            Event(
                conversation_id=seeded["conversation"],
                project_id=seeded["project"],
                run_id=seeded["origin_run"],
                sequence=9100 + offset,
                type=event_type,
                payload=json.dumps({"schema_version": 1, "narrow": "proof"}),
            )
            for offset, event_type in enumerate(
                (
                    "session.updated",
                    "session.updated",
                    "python.operation_completed",
                    "python.operation_completed",
                )
            )
        ]
    )
    db.flush()
    db.add(
        Event(
            conversation_id=seeded["conversation"],
            project_id=seeded["project"],
            run_id=None,
            sequence=9104,
            type="task.repair_exhausted",
            payload=json.dumps({"schema_version": 2, "runless": True}),
        )
    )
    db.flush()
    db.commit()
    return seeded


def _spawn_exhaustion_emitter_on_pg(
    work: Path,
    lane_url: str,
    *,
    barrier: Path,
    label: str,
    sibling: str,
    task_id: uuid_module.UUID,
    run_id: uuid_module.UUID,
    conversation_id: uuid_module.UUID,
    user_id: uuid_module.UUID,
):
    """One REAL emitter child against the PostgreSQL lane, shared-start gated.

    Fix round 2 review Important 1 moved this leg to route (b): the arrival
    barrier (each child writes its own marker and waits for the sibling's
    before the call) only ensures BOTH children set out together - the barrier
    sits BEFORE either child's door transaction opens, so it does NOT establish,
    and may not be read as establishing, overlap at the emitter's ``for_update``
    lock / recheck boundary; that qualification stays OPEN and is owned by Task
    19F, whose real PG fault/race harness can drive the contested window. What
    this child establishes is narrower and DB-side only: it reads the
    (conversation, run) exhaustion landed count through the maintained
    ``Event`` rows before the door, and after the door reads the count plus the
    landed event's id and ``created_at`` (the DB's own server clock) through the
    maintained ``Event`` rows, and prints them as one JSON line the parent
    parses. The ids in the env are UUIDs - never credentials - and the scoped
    lane URL stays in the child env only.
    """
    script = (
        "import json, os, time, uuid\n"
        "from datetime import UTC, datetime, timedelta\n"
        "from types import SimpleNamespace\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
        "from src.openship.runs.models import Event\n"
        "from src.openship.runs.queue import Claim\n"
        "from src.openship.runs.task_graph import _emit_repair_exhausted\n"
        "barrier = os.environ['OPENSHIP_RACE_BARRIER']\n"
        "label = os.environ['OPENSHIP_RACE_LABEL']\n"
        "sibling = os.environ['OPENSHIP_RACE_SIBLING']\n"
        "run_id = uuid.UUID(os.environ['OPENSHIP_RACE_RUN_ID'])\n"
        "conversation_id = uuid.UUID(os.environ['OPENSHIP_RACE_CONVERSATION_ID'])\n"
        "engine = create_engine(os.environ['OPENSHIP_RACE_URL'])\n"
        "def landed_count():\n"
        "    with sessionmaker(bind=engine)() as db:\n"
        "        return db.query(Event).filter(\n"
        "            Event.conversation_id == conversation_id,\n"
        "            Event.type == 'task.repair_exhausted',\n"
        "            Event.run_id == run_id,\n"
        "        ).count()\n"
        "before = landed_count()\n"
        "open(os.path.join(barrier, label), 'w').close()\n"
        "while not os.path.exists(os.path.join(barrier, sibling)):\n"
        "    time.sleep(0.005)\n"
        "claim = Claim(\n"
        "    run_id=run_id,\n"
        "    fence=1,\n"
        "    lease_until=datetime.now(UTC) + timedelta(minutes=30),\n"
        "    worker_id='race-worker',\n"
        "    user_id=uuid.UUID(os.environ['OPENSHIP_RACE_USER_ID']),\n"
        ")\n"
        "task_id = uuid.UUID(os.environ['OPENSHIP_RACE_TASK_ID'])\n"
        "invocation = SimpleNamespace(\n"
        "    claim=claim,\n"
        "    session_factory=sessionmaker(\n"
        "        bind=create_engine(os.environ['OPENSHIP_RACE_URL']),\n"
        "        autocommit=False,\n"
        "        autoflush=False,\n"
        "        expire_on_commit=False,\n"
        "    ),\n"
        "    task_context=SimpleNamespace(task_id=task_id),\n"
        ")\n"
        "_emit_repair_exhausted(invocation, task_id)\n"
        "after = landed_count()\n"
        "with sessionmaker(bind=engine)() as db:\n"
        "    rows = db.query(Event).filter(\n"
        "        Event.conversation_id == conversation_id,\n"
        "        Event.type == 'task.repair_exhausted',\n"
        "        Event.run_id == run_id,\n"
        "    ).all()\n"
        "print(json.dumps({\n"
        "    'before': before,\n"
        "    'after': after,\n"
        "    'event_ids': sorted(str(row.id) for row in rows),\n"
        "    'created_at': sorted(row.created_at.isoformat() for row in rows),\n"
        "}))\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=work,
        env={
            "PYTHONPATH": f"{API_ROOT / 'src'}:{API_ROOT}",
            "OPENSHIP_RACE_URL": lane_url,
            "OPENSHIP_RACE_BARRIER": str(barrier),
            "OPENSHIP_RACE_LABEL": label,
            "OPENSHIP_RACE_SIBLING": sibling,
            "OPENSHIP_RACE_TASK_ID": str(task_id),
            "OPENSHIP_RACE_RUN_ID": str(run_id),
            "OPENSHIP_RACE_CONVERSATION_ID": str(conversation_id),
            "OPENSHIP_RACE_USER_ID": str(user_id),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_planning047_downgrade_drops_index_only_on_postgres(pg_populated_lane):
    """``downgrade planning046`` from the head: index gone, every row kept.

    047's own downgrade is the single-revision leg: it lands GREEN, drops
    ONLY the narrow index (the rows and their maintained constraints are
    untouched), and the stamp moves to ``planning046``. The following
    ``downgrade planning045`` then hits ``planning046``'s coded preflight
    again - this time as its own step, so the stamp stays at ``planning046``.
    """
    bounded_lane, lane_url, work, _engine = pg_populated_lane
    assert _stamped(lane_url) == INSTALLED_HEAD_REVISION
    before = _row_counts_with_events(lane_url)
    back = _alembic(work, bounded_lane, "downgrade", "planning046")
    assert back.returncode == 0, back.stderr
    assert _stamped(lane_url) == "planning046"
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(lane_url)
    assert _row_counts_with_events(lane_url) == before
    refused = _alembic(work, bounded_lane, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(lane_url) == "planning046"
    assert _row_counts_with_events(lane_url) == before


def test_planning047_upgrade_single_on_postgres(pg_populated_lane):
    """One maintained step ``planning046 -> planning047`` lands on PG.

    The downgrade walk left this lane at ``planning046`` with the
    accumulated rows of every earlier leg: the exhaustion moments they carry
    are all distinct pairs, so the preflight passes, the step lands GREEN,
    the stamp moves, the index is on the schema, and no row changed.
    """
    bounded_lane, lane_url, work, _engine = pg_populated_lane
    assert _stamped(lane_url) == "planning046"
    before = _row_counts_with_events(lane_url)
    single = _alembic(work, bounded_lane, "upgrade", "planning047")
    assert single.returncode == 0, single.stderr
    assert _stamped(lane_url) == HEAD_REVISION
    assert EXHAUSTION_INDEX_NAME in _event_index_names(lane_url)
    assert _row_counts_with_events(lane_url) == before


def test_planning047_index_is_narrow_on_postgres(pg_populated_lane):
    """The same narrow proof on PostgreSQL: repeats land, one pair refuses.

    Two ``session.updated`` and two ``python.operation_completed`` rows for
    one (conversation, run) pair and one exhaustion moment with a NULL run
    are all outside the predicate and land under the live index; the second
    exhaustion moment for the constrained pair is refused BY THE INDEX
    itself - the violation names ``uq_events_repair_exhausted_run`` - so the
    exactly-once authority is durable, not just the emitter's recheck.
    """
    _bounded_lane, lane_url, _work, _engine = pg_populated_lane
    # This leg replays the historical chain and waits at its OWN era head,
    # planning047 - the generation this node's claims are about. The
    # installed head (planning048) is pinned by the chain-replay and
    # head-single legs; asserting it here would name a stamp this era
    # never reached.
    assert _stamped(lane_url) == HEAD_REVISION
    with Session(create_engine(lane_url)) as db:
        seeded = _seed_narrow_index_proof_rows(db)
    assert EXHAUSTION_INDEX_NAME in _event_index_names(lane_url)
    with (
        pytest.raises(IntegrityError) as refused,
        Session(create_engine(lane_url)) as narrow_db,
    ):
        narrow_db.add(
            Event(
                conversation_id=seeded["conversation"],
                project_id=seeded["project"],
                run_id=seeded["origin_run"],
                sequence=9400,
                type="task.repair_exhausted",
                payload=json.dumps({"schema_version": 2, "second": True}),
            )
        )
        narrow_db.commit()
    assert EXHAUSTION_INDEX_NAME in str(refused.value), str(refused.value)


def test_two_emitter_processes_land_one_event_lock_boundary_gate_open(
    pg_populated_lane,
):
    """Two real door calls land ONE moment; lock-boundary overlap is NOT claimed.

    Fix round 2 review Important 1 narrowed this leg to what the credential-free
    lane demonstrates under that name, and fix round 3 review Important 1/2
    aligned its wording: acceptance claims matched to the open gates, and "not
    implemented in this unit" instead of any infeasibility claim. What this test
    establishes, precisely:

    * Two separate processes each drive the MAINTAINED emitter door
      (``_emit_repair_exhausted`` over its own engine/session - no fixture
      authors an Event or Outbox row) for one (conversation, run) pair, and
      the ledger resolves the pair to exactly one moment and one notice, with
      the two observation kinds kept apart:
      - each CHILD reports only its own ``Event``-side readings (the landed
        Event count before the door and after it, so each child's own after-door
        count is 1, hence ``(first.after, second.after) == (1, 1)``, plus the
        ids and DB-clock ``created_at`` (the DB's own server clock - never a
        Python clock) of the landed Event rows), and the two
        children agree: ONE shared event id and ONE shared ``created_at``.
      - only the PARENT reads the final ``(exhaustion_events, exhaustion_notices)
        == (1, 1)`` through the maintained ``Event``/``Outbox`` rows - no child
        ever reads an Outbox row. No duplicate moment was minted by the second
        door.
    * The durable backstop behind that dedup is proven by the sibling narrow-
      index test: a second violating row for the constrained pair is refused
      BY the ``uq_events_repair_exhausted_run`` index itself.

    What this test deliberately does NOT claim, and stays an OPEN qualification
    gate OWNED BY TASK 19F - whose item 3 names
    ``test_concurrent_exhaustion_mints_one_notice``: that the two door
    TRANSACTIONS overlapped AT the emitter's maintained ``for_update`` lock /
    landed-recheck boundary. That observation is NOT IMPLEMENTED IN THIS UNIT,
    and this says nothing about the property being out of reach: the candidate
    external coordination design - one real SEPARATE transaction taking the
    SAME maintained conversation-scope lock, with observable PostgreSQL waiters
    / blocking before it releases - is a plausible design whose suitability is
    unverified here, and it is deferred to 19F, the approved owner. What this
    file records is only that the emitter itself exposes no hook to extend, and
    that the arrival marker barrier sits BEFORE either child's door transaction
    opens - so a sequential schedule (child one's whole transaction, then child
    two's) produces exactly these readings too, which is why this leg must not
    be read as contention evidence and nothing here labels that gate green.
    Reproducers: this file's pytest run and ``run_selected_tests.py --full-lane``.
    """
    bounded_lane, lane_url, work, engine = pg_populated_lane
    # Same era rule: the emitter-boundary claims live on the planning047
    # era chain; the installed head 048 is pinned elsewhere.
    assert _stamped(lane_url) == HEAD_REVISION
    seeded = _seed_v6_population_on_pg(bounded_lane, lane_url, work, engine)
    barrier = work / "exhaustion-race-barrier"
    barrier.mkdir()
    first = _spawn_exhaustion_emitter_on_pg(
        work,
        lane_url,
        barrier=barrier,
        label="first",
        sibling="second",
        task_id=seeded["v6_task"],
        run_id=seeded["origin_run"],
        conversation_id=seeded["conversation"],
        user_id=seeded["user"],
    )
    second = _spawn_exhaustion_emitter_on_pg(
        work,
        lane_url,
        barrier=barrier,
        label="second",
        sibling="first",
        task_id=seeded["v6_task"],
        run_id=seeded["origin_run"],
        conversation_id=seeded["conversation"],
        user_id=seeded["user"],
    )
    first_out, first_err = first.communicate(timeout=180)
    first_code = first.returncode
    second_out, second_err = second.communicate(timeout=180)
    second_code = second.returncode
    assert (first_code, second_code) == (0, 0), (
        _sanitize(first_err, lane_url),
        _sanitize(second_err, lane_url),
    )
    first_seen = json.loads(first_out)
    second_seen = json.loads(second_out)

    # Honest observation of THIS schedule - not contention evidence (see the
    # docstring): both children's pre-door maintained reads saw no landed row.
    assert (first_seen["before"], second_seen["before"]) == (0, 0), (
        first_seen["before"],
        second_seen["before"],
    )
    # The ledger resolved the pair of door calls to one moment, per child.
    assert (first_seen["after"], second_seen["after"]) == (1, 1), (
        first_seen["after"],
        second_seen["after"],
    )
    assert len(first_seen["event_ids"]) == 1 == len(second_seen["event_ids"])
    assert first_seen["event_ids"] == second_seen["event_ids"], (
        "both children observe ONE durable moment"
    )
    assert first_seen["created_at"] == second_seen["created_at"], (
        "the single moment carries one DB-clock identity"
    )

    with Session(engine) as db:
        events = (
            db.query(Event)
            .filter(
                Event.conversation_id == seeded["conversation"],
                Event.type == "task.repair_exhausted",
                Event.run_id == seeded["origin_run"],
            )
            .count()
        )
        notices = (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == seeded["conversation"],
                Outbox.destination == "event",
                Outbox.type == "task.repair_exhausted",
            )
            .count()
        )
    assert (events, notices) == (1, 1), (events, notices)


def test_downgrade_with_v6_rows_refuses_on_sqlite(tmp_path):
    """The same walk and refusal, and no v6 row lost, on SQLite."""
    url = f"sqlite:///{tmp_path / 'refusal.db'}"
    built = _alembic(tmp_path, url, "upgrade", "head")
    assert built.returncode == 0, built.stderr
    with Session(create_engine(url)) as db:
        _seed_v6_population(db)
    before = _row_counts(url)
    refused = _alembic(tmp_path, url, "downgrade", "planning045")
    assert refused.returncode != 0
    assert DOWNGRADE_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(url) == "planning046"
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

        # Door 2: inbox promotion (``runs/inbox/promotion.py``) under a closed
        # gate never falls back to the v5 writer for this runtime's
        # conversations - the maintained door admits nothing, marks the entry
        # failed, and lands no run of any generation. No v6 row moves and the
        # seeded session stays exactly one.
        promoted = _promote_queued_turn(db, seeded)
        assert promoted is None, "the closed gate promotes nothing - never a v5 fallback"
        assert _row_counts(url) == before, "the refusal moved a v6 row"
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

        # Door 2 on PG: inbox promotion under a closed gate admits nothing for
        # this runtime's conversations and never falls back to the v5 writer;
        # the door promotes nothing and no v6 row moves.
        promoted = _promote_queued_turn(db, seeded)
        assert promoted is None, "the closed gate promotes nothing - never a v5 fallback"
    assert _row_counts(lane_url) == before, "the refusal moved a v6 row"
    # Door 1: the execution resolver refuses graph 6 before dispatch.
    with pytest.raises(UnsupportedGraphVersion) as blocked:
        resolve_graph("chat", 6, None)
    assert blocked.value.args == ("planning v2 is disabled",)


def test_planning047_duplicate_preflight_preserves_rows_and_stamp_on_postgres(
    pg_populated_lane,
):
    """The same duplicate refusal on PostgreSQL: rows kept, stamp not moved.

    Walking back to ``planning046`` (047's own downgrade drops only the
    index), seeding two moments for one fresh pair, then attempting the step
    must fail through the pinned coded reason, leave the stamp at
    ``planning046``, keep the index absent, and move no row. This is the
    last leg that consumes the populated lane, so its leftover collision is
    never replayed.
    """
    bounded_lane, lane_url, work, _engine = pg_populated_lane
    assert _stamped(lane_url) == INSTALLED_HEAD_REVISION
    back = _alembic(work, bounded_lane, "downgrade", "planning046")
    assert back.returncode == 0, back.stderr
    assert _stamped(lane_url) == "planning046"
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(lane_url)
    with Session(create_engine(lane_url)) as db:
        _seed_v6_population_with_exhaustion(db, count=2)
    before = _row_counts_with_events(lane_url)
    before_rows = _guarded_row_contents(lane_url)
    refused = _alembic(work, bounded_lane, "upgrade", "planning047")
    assert refused.returncode != 0
    assert PREFLIGHT_REFUSAL in refused.stderr, refused.stderr
    assert _stamped(lane_url) == "planning046"
    assert EXHAUSTION_INDEX_NAME not in _event_index_names(lane_url)
    assert _row_counts_with_events(lane_url) == before
    assert _guarded_row_contents(lane_url) == before_rows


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