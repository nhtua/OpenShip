"""PostgreSQL qualification of the planning046 continuation-decision records.

Three legs, mirroring the 045 module's PostgreSQL patterns: a fresh schema
upgrades to ``planning045`` and then to the current head ``planning051``; a
schema stamped at the real inbox038 surface carrying v5 decision rows upgrades
through the whole chain with those rows intact; and a downgrade refuses while
v6 decisions and grants exist - PostgreSQL runs the multi-revision walk in ONE
transaction, so ``planning046``'s coded refusal unwinds the whole
``planning051 -> planning045`` attempt and the head stays ``planning051`` with
every row intact.
Credentials are never written: the endpoint comes from the process environment
only.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import MetaData, Table, create_engine, insert, text
from sqlalchemy.orm import Session

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
)
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    migrate_scope,
    open_pg_scope,
    require_lane,
)

pytestmark = pytest.mark.postgres

#: The installed Alembic head and the revision-file count of the installed
#: chain (planning051, the workspace artifact path addition over the
#: workspace-layout drop planning050 over the single-run
#: planning049 over Task 1's additive planning048 over planning047): the same pin
#: as ``test_planning_v2_migration_postgres.py``. The chain, preservation and
#: refusal claims below are about behavior at head, not these literals.
INSTALLED_HEAD_REVISION = "planning051"
INSTALLED_REVISION_COUNT = 51


def _run_alembic(api_root: Path, tmp_path: Path, url: str, *args: str):
    """One maintained Alembic leg; the scoped URL stays in the child env."""
    return migrate_scope(url, workdir=tmp_path, revision=args[-1], command=args[0])


@pytest.fixture
def owned_schema(tmp_path):
    """One owned schema inside ``openship_test`` for the decision-record legs."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    with open_pg_scope(
        os.environ.get("TEST_POSTGRES_URL", ""), workdir=tmp_path, revision=None
    ) as scope:  # owned but UNMIGRATED: each leg replays its own chain
        yield scope.schema, scope.sql_url, scope.engine


def _seed_inbox038_schema(api_root: Path, tmp_path: Path, url: str) -> None:
    """Stamp the schema with the committed inbox038 surface, built by alembic."""
    seeded = _run_alembic(api_root, tmp_path, url, "upgrade", "inbox038")
    assert seeded.returncode == 0, seeded.stderr
    with create_engine(url).connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "inbox038"
        )


def _seed_legacy_v5_rows(db: Session) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Insert one v5 decision/command pair through the inbox038 surface only."""
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"v5-{suffix}",
        email=f"v5-{suffix}@example.test",
        password_hash="seeded",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"v5 {suffix}")
    db.add(project)
    db.flush()
    #: The inbox038-era schema has no ``agent_runtime`` column, so the head
    #: ORM's marker default would reference a column the era lacks (the
    #: ``50e3e2c`` leak precedent): this row lands through the live schema's
    #: own reflection, which can only name columns that exist at inbox038.
    era_conversation = Table("conversations", MetaData(), autoload_with=db.get_bind())
    assert "agent_runtime" not in era_conversation.c
    conversation_id = uuid.uuid4()
    db.execute(
        insert(era_conversation).values(
            id=conversation_id,
            user_id=user.id,
            project_id=project.id,
            title="v5 seed",
        )
    )
    db.flush()
    # ``Run``/``TaskDecisionRecord`` models carry head-only columns (session_id,
    # resuming_run_id, schema_version) absent at inbox038, so those rows are
    # written as plain table inserts over the legacy column set.
    db.execute(
        insert(Run.__table__).values(
            id=(run_id := uuid.uuid4()),
            conversation_id=conversation_id,
            project_id=project.id,
            status="completed",
            attempt=1,
            fence=0,
            kind="chat",
            graph_version=5,
        )
    )
    task = TaskRecord(
        run_id=run_id,
        project_id=project.id,
        conversation_id=conversation_id,
        initiator_id=user.id,
        graph_version=5,
    )
    db.add(task)
    db.flush()
    decision_id = uuid.uuid4()
    db.execute(
        insert(TaskDecisionRecord.__table__).values(
            id=decision_id,
            task_id=task.id,
            run_id=run_id,
            request_id=(request_id := uuid.uuid4()),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            state="confirmed",
            expires_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    command_id = uuid.uuid4()
    db.execute(
        insert(TaskDecisionCommandRecord.__table__).values(
            id=command_id,
            task_id=task.id,
            run_id=run_id,
            decision_id=decision_id,
            client_request_id=uuid.uuid4(),
            request_id=request_id,
            action="confirm",
            plan_revision=1,
            expected_digest="a" * 64,
            answer=None,
        )
    )
    return run_id, decision_id, command_id


def test_fresh_schema_upgrades_to_planning045_then_046(owned_schema, tmp_path):
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    assert (
        len(list((api_root / "alembic" / "versions").glob("[0-9]*.py")))
        == INSTALLED_REVISION_COUNT
    )
    to_045 = _run_alembic(api_root, tmp_path, url, "upgrade", "planning045")
    assert to_045.returncode == 0, to_045.stderr
    with create_engine(url).connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning045"
        )
    to_head = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert to_head.returncode == 0, to_head.stderr
    with create_engine(url).connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == INSTALLED_HEAD_REVISION
        )
        grant_columns = {
            item["name"]
            for item in connection.dialect.get_columns(connection, "task_grants")
        }
        assert grant_columns == {
            "id",
            "task_id",
            "origin_run_id",
            "decision_id",
            "kind",
            "cycle_ordinal",
            "increments_json",
            "allowance_revision",
            "state",
            "created_at",
            "consumed_at",
        }
        decision_columns = {
            item["name"]: item
            for item in connection.dialect.get_columns(connection, "task_decisions")
        }
        assert decision_columns["schema_version"]["nullable"] is True
        assert decision_columns["resuming_run_id"]["nullable"] is True
        decision_indexes = {
            item["name"]
            for item in connection.dialect.get_indexes(connection, "task_decisions")
        }
        assert {
            "uq_task_decisions_open_run",
            "uq_task_decisions_open_task",
        } <= decision_indexes
        grant_indexes = {
            item["name"]
            for item in connection.dialect.get_indexes(connection, "task_grants")
        }
        assert "uq_task_grants_repair_cycle" in grant_indexes
        decision_checks = {
            item["name"]
            for item in connection.dialect.get_check_constraints(
                connection, "task_decisions"
            )
        }
        assert "ck_task_decisions_resuming_run" in decision_checks
        grant_checks = {
            item["name"]
            for item in connection.dialect.get_check_constraints(
                connection, "task_grants"
            )
        }
        assert {"ck_task_grants_kind", "ck_task_grants_state"} <= grant_checks


def test_populated_upgrade_from_inbox038_preserves_v5_decisions(owned_schema, tmp_path):
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    _seed_inbox038_schema(api_root, tmp_path, url)
    engine = create_engine(url)
    with Session(engine) as db:
        _, decision_id, command_id = _seed_legacy_v5_rows(db)
        db.commit()
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == INSTALLED_HEAD_REVISION
        )
        assert connection.execute(
            text(
                "SELECT schema_version, resuming_run_id, kind, expected_digest, "
                "plan_revision FROM task_decisions WHERE id=:id"
            ),
            {"id": decision_id},
        ).one() == (1, None, "plan_confirmation", "a" * 64, 1)
        assert connection.execute(
            text(
                "SELECT schema_version, action, expected_digest, answer "
                "FROM task_decision_commands WHERE id=:id"
            ),
            {"id": command_id},
        ).one() == (1, "confirm", "a" * 64, None)
    engine.dispose()


def test_downgrade_refuses_when_v6_decisions_exist(owned_schema, tmp_path):
    _, url, _ = owned_schema
    api_root = Path(__file__).parents[2]
    upgraded = _run_alembic(api_root, tmp_path, url, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    engine = create_engine(url)
    with Session(engine) as db:
        suffix = uuid.uuid4().hex[:12]
        user = User(
            username=f"refusal-{suffix}",
            email=f"refusal-{suffix}@example.test",
            password_hash="seeded",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"refusal {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="refusal"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            kind="chat",
            graph_version=6,
        )
        db.add(run)
        db.flush()
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
        )
        db.add(task)
        db.flush()
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind="execution_continuation",
            plan_revision=1,
            expected_digest="c" * 64,
            schema_version=2,
            expires_at=datetime(2026, 1, 25, tzinfo=UTC),
        )
        db.add(decision)
        db.flush()
        db.add(
            TaskGrantRecord(
                task_id=task.id,
                origin_run_id=run.id,
                decision_id=decision.id,
                kind="execution_continuation",
                increments_json='{"model_turns": 128}',
                allowance_revision=2,
            )
        )
        db.commit()
    refused = _run_alembic(api_root, tmp_path, url, "downgrade", "planning045")
    assert refused.returncode != 0
    assert (
        "cannot downgrade while task-owned v6 decisions or grants exist"
        in refused.stderr
    )
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == INSTALLED_HEAD_REVISION
        )
        assert (
            connection.execute(text("SELECT COUNT(*) FROM task_grants")).scalar_one()
            == 1
        )
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM task_decisions WHERE schema_version = 2")
            ).scalar_one()
            == 1
        )
    engine.dispose()
