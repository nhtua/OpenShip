"""Versioned durable records for task-owned v6 decisions and grants.

Legacy schema-1 rows keep their meaning byte-identically: the ``schema_version``
discriminator defaults to 1 and the v6 widenings (new kinds/actions, task-level
open-request uniqueness, the grant ledger) bind only ``schema_version = 2`` rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run
from src.openship.runs.tasks.models import (
    DECISION_KINDS,
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
)
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal


def _constraint_sql(table, name: str) -> str:
    for constraint in table.constraints:
        if constraint.name == name:
            return str(constraint.sqltext)
    raise AssertionError(f"missing constraint {name} on {table.name}")


def _index_sql(table, name: str):
    for index in table.indexes:
        if index.name == name:
            return index
    raise AssertionError(f"missing index {name} on {table.name}")


def _identity(db) -> TaskRecord:
    """Seed one v6 identity chain and return its durable task record."""
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"continuation_{suffix}",
        email=f"continuation_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"continuation {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="continuation"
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
    db.commit()
    return task


def test_grant_record_carries_pinned_increments_only():
    table = TaskGrantRecord.__table__
    assert {column.name for column in table.columns} == {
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
    # The grant ledger's only numeric allowance carrier is the pinned JSON map;
    # no per-dimension column (model turns/generation attempts) may exist on it.
    assert {"model_turns", "generation_attempts"}.isdisjoint(
        column.name for column in table.columns
    )
    integer_columns = {
        column.name
        for column in table.columns
        if column.type.__class__.__name__ == "Integer"
    }
    assert integer_columns == {"cycle_ordinal", "allowance_revision"}
    assert table.c.increments_json.type.__class__.__name__ == "Text"
    assert {
        (tuple(column.key for column in fk.constraint.columns), str(element))
        for fk in table.foreign_keys
        for element in fk.constraint.elements
    } == {
        (("task_id",), "ForeignKey('task_records.id')"),
        (("origin_run_id",), "ForeignKey('runs.id')"),
        (("decision_id",), "ForeignKey('task_decisions.id')"),
    }
    assert _constraint_sql(table, "ck_task_grants_kind") == (
        "kind IN ('execution_continuation', 'repair_cycle')"
    )
    assert _constraint_sql(table, "ck_task_grants_state") == (
        "state IN ('open', 'consumed')"
    )


def test_v6_open_request_unique_per_task_legacy_untouched():
    table = TaskDecisionRecord.__table__
    legacy_index = _index_sql(table, "uq_task_decisions_open_run")
    assert legacy_index.unique is True
    assert [column.key for column in legacy_index.columns] == ["run_id"]
    assert str(legacy_index.dialect_options["sqlite"]["where"]) == "state = 'open'"
    assert str(legacy_index.dialect_options["postgresql"]["where"]) == "state = 'open'"
    v6_index = _index_sql(table, "uq_task_decisions_open_task")
    assert v6_index.unique is True
    assert [column.key for column in v6_index.columns] == ["task_id"]
    assert str(v6_index.dialect_options["sqlite"]["where"]) == (
        "state = 'open' AND schema_version = 2"
    )
    assert str(v6_index.dialect_options["postgresql"]["where"]) == (
        "state = 'open' AND schema_version = 2"
    )
    legacy_kind_sql = ", ".join(repr(kind) for kind in DECISION_KINDS)
    legacy_kind_predicate = f"kind IN ({legacy_kind_sql})"
    assert _constraint_sql(table, "ck_task_decisions_kind") == (
        f"{legacy_kind_predicate} OR (schema_version = 2 AND "
        "kind IN ('execution_continuation', 'repair_cycle', "
        "'combined_continuation'))"
    )
    assert _constraint_sql(table, "ck_task_decisions_state") == (
        "state IN ('open', 'confirmed', 'rejected', 'answered', 'expired', 'cancelled')"
    )
    assert _constraint_sql(table, "ck_task_decisions_resuming_run") == (
        "resuming_run_id IS NULL OR schema_version = 2"
    )
    assert {
        (
            tuple(column.key for column in fk.constraint.columns),
            tuple(str(element) for element in fk.constraint.elements),
        )
        for fk in table.foreign_keys
    } == {
        (("task_id",), ("ForeignKey('task_records.id')",)),
        (("run_id",), ("ForeignKey('runs.id')",)),
        (("actor_id",), ("ForeignKey('users.id')",)),
        (("resuming_run_id",), ("ForeignKey('runs.id')",)),
    }
    commands = TaskDecisionCommandRecord.__table__
    legacy_actions_sql = ", ".join(
        repr(action)
        for action in (
            "confirm",
            "reject",
            "answer",
            "resume_configuration",
            "abort",
            "repeat_step",
            "continue_next",
        )
    )
    legacy_action_predicate = f"action IN ({legacy_actions_sql})"
    assert _constraint_sql(commands, "ck_task_decision_commands_action") == (
        f"{legacy_action_predicate} OR (schema_version = 2 AND "
        "action IN ('continue_execution', 'authorize_repair_cycle', "
        "'continue_and_repair', 'stop_task', 'provide_guidance'))"
    )


def test_legacy_decision_rows_default_to_schema_one():
    # The seed decision stays inside its expiry window on the shared SQLite
    # lane: this module's committed rows must not become expiry candidates a
    # maintained v5 decisions module could sweep (its assertions count
    # candidates DB-globally). The schema-version pins asserted below are
    # unchanged.
    with TestSessionLocal() as db:
        task = _identity(db)
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=task.run_id,
            request_id=uuid.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
        db.add(decision)
        db.commit()
        persisted = db.query(TaskDecisionRecord).filter_by(id=decision.id).one()
        assert persisted.schema_version == 1
        assert persisted.resuming_run_id is None
        # A schema-1 row never gains v6 kind meaning: the widened CHECK still
        # refuses a v6 kind while schema_version defaults to 1.
        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=task.run_id,
                request_id=uuid.uuid4(),
                kind="execution_continuation",
                plan_revision=1,
                expected_digest="b" * 64,
                expires_at=datetime(2027, 1, 1, tzinfo=UTC),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
