"""Persist versioned task-owned decision and grant records.

Legacy schema-1 rows keep their existing constraints byte-identically; the
``kind``/``action`` widenings bind only ``schema_version = 2`` rows, and the
grant ledger plus the origin-to-successor association are additive columns
and a new table. Downgrade refuses when it would discard v6 decision or
grant data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "planning046"
down_revision: str | None = "planning045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_LEGACY_DECISION_KIND = (
    "kind IN ('plan_confirmation', 'clarification', 'configuration', 'recovery')"
)
_DECISION_KIND = (
    _LEGACY_DECISION_KIND
    + " OR (schema_version = 2 AND kind IN ('execution_continuation', "
    "'repair_cycle', 'combined_continuation'))"
)
_LEGACY_COMMAND_ACTION = (
    "action IN ('confirm', 'reject', 'answer', 'resume_configuration', "
    "'abort', 'repeat_step', 'continue_next')"
)
_COMMAND_ACTION = (
    _LEGACY_COMMAND_ACTION
    + " OR (schema_version = 2 AND action IN ('continue_execution', "
    "'authorize_repair_cycle', 'continue_and_repair', 'stop_task', "
    "'provide_guidance'))"
)


def _columns(table: str) -> set[str]:
    return {column["name"] for column in inspect(op.get_bind()).get_columns(table)}


def _check_names(table: str) -> set[str]:
    return {
        constraint["name"]
        for constraint in inspect(op.get_bind()).get_check_constraints(table)
    }


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    decision_columns = _columns("task_decisions")
    if "schema_version" not in decision_columns:
        op.add_column(
            "task_decisions",
            sa.Column(
                "schema_version", sa.Integer(), nullable=True, server_default="1"
            ),
        )
    if "resuming_run_id" not in decision_columns:
        op.add_column(
            "task_decisions", sa.Column("resuming_run_id", sa.Uuid(), nullable=True)
        )
    if "schema_version" not in _columns("task_decision_commands"):
        op.add_column(
            "task_decision_commands",
            sa.Column(
                "schema_version", sa.Integer(), nullable=True, server_default="1"
            ),
        )

    decision_constraints = _check_names("task_decisions")
    foreign_keys = inspect(op.get_bind()).get_foreign_keys("task_decisions")
    referred = {
        (tuple(fk["constrained_columns"]), fk["referred_table"]) for fk in foreign_keys
    }
    with op.batch_alter_table("task_decisions") as batch:
        if (("resuming_run_id",), "runs") not in referred:
            batch.create_foreign_key(
                "fk_task_decisions_resuming_run_id",
                "runs",
                ["resuming_run_id"],
                ["id"],
                ondelete="SET NULL",
            )
        if "ck_task_decisions_kind" in decision_constraints:
            batch.drop_constraint("ck_task_decisions_kind", type_="check")
        batch.create_check_constraint("ck_task_decisions_kind", _DECISION_KIND)
        if "ck_task_decisions_resuming_run" not in decision_constraints:
            batch.create_check_constraint(
                "ck_task_decisions_resuming_run",
                "resuming_run_id IS NULL OR schema_version = 2",
            )

    command_constraints = _check_names("task_decision_commands")
    with op.batch_alter_table("task_decision_commands") as batch:
        if "ck_task_decision_commands_action" in command_constraints:
            batch.drop_constraint("ck_task_decision_commands_action", type_="check")
        batch.create_check_constraint(
            "ck_task_decision_commands_action", _COMMAND_ACTION
        )

    if "uq_task_decisions_open_task" not in _index_names("task_decisions"):
        op.create_index(
            "uq_task_decisions_open_task",
            "task_decisions",
            ["task_id"],
            unique=True,
            postgresql_where=sa.text("state = 'open' AND schema_version = 2"),
            sqlite_where=sa.text("state = 'open' AND schema_version = 2"),
        )

    op.create_table(
        "task_grants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("origin_run_id", sa.Uuid(), nullable=False),
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("cycle_ordinal", sa.Integer(), nullable=True),
        sa.Column("increments_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("allowance_revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), server_default="open", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["origin_run_id"], ["runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["decision_id"], ["task_decisions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id",
            "decision_id",
            "kind",
            name="uq_task_grants_task_decision_kind",
        ),
        sa.CheckConstraint(
            "kind IN ('execution_continuation', 'repair_cycle')",
            name="ck_task_grants_kind",
        ),
        sa.CheckConstraint(
            "state IN ('open', 'consumed')", name="ck_task_grants_state"
        ),
    )
    op.create_index(
        "uq_task_grants_repair_cycle",
        "task_grants",
        ["task_id", "cycle_ordinal"],
        unique=True,
        postgresql_where=sa.text("kind = 'repair_cycle' AND cycle_ordinal IS NOT NULL"),
        sqlite_where=sa.text("kind = 'repair_cycle' AND cycle_ordinal IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(
            sa.text(
                "LOCK TABLE task_decisions, task_decision_commands, task_grants "
                "IN ACCESS EXCLUSIVE MODE"
            )
        )
    elif bind.dialect.name == "sqlite":
        # A no-op write obtains SQLite's reserved write lock before the preflight.
        bind.execute(sa.text("UPDATE task_decisions SET id = id WHERE 0"))
        bind.execute(sa.text("UPDATE task_grants SET id = id WHERE 0"))
    v6_decisions = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_decisions WHERE schema_version = 2")
    ).scalar_one()
    resumed_decisions = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_decisions WHERE resuming_run_id IS NOT NULL")
    ).scalar_one()
    grants = bind.execute(sa.text("SELECT COUNT(*) FROM task_grants")).scalar_one()
    if v6_decisions or resumed_decisions or grants:
        raise RuntimeError(
            "planning046 cannot downgrade while task-owned v6 decisions or grants exist"
        )

    op.drop_index("uq_task_grants_repair_cycle", table_name="task_grants")
    op.drop_table("task_grants")
    op.drop_index("uq_task_decisions_open_task", table_name="task_decisions")
    with op.batch_alter_table("task_decision_commands") as batch:
        batch.drop_constraint("ck_task_decision_commands_action", type_="check")
        batch.create_check_constraint(
            "ck_task_decision_commands_action", _LEGACY_COMMAND_ACTION
        )
        batch.drop_column("schema_version")
    with op.batch_alter_table("task_decisions") as batch:
        batch.drop_constraint("fk_task_decisions_resuming_run_id", type_="foreignkey")
        batch.drop_constraint("ck_task_decisions_resuming_run", type_="check")
        batch.drop_constraint("ck_task_decisions_kind", type_="check")
        batch.create_check_constraint("ck_task_decisions_kind", _LEGACY_DECISION_KIND)
        batch.drop_column("resuming_run_id")
        batch.drop_column("schema_version")
