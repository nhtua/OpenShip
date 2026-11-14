"""Bind durable v6 tasks across runs and pin input/repair-cycle identities."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning040"
down_revision: str | None = "planning039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("task_records") as batch:
        batch.drop_constraint("ck_task_records_graph_version", type_="check")
        batch.create_check_constraint(
            "ck_task_records_graph_version", "graph_version IN (5, 6)"
        )

    with op.batch_alter_table("task_plans") as batch:
        batch.create_unique_constraint(
            "uq_task_plans_task_revision", ["task_id", "revision"]
        )

    with op.batch_alter_table("task_step_attempts") as batch:
        batch.add_column(
            sa.Column("graph_version", sa.Integer(), server_default="5", nullable=False)
        )
        batch.add_column(sa.Column("cycle_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("cycle_ordinal", sa.Integer(), nullable=True))
        batch.drop_constraint("ck_task_step_attempts_ordinal", type_="check")
        batch.create_check_constraint(
            "ck_task_step_attempts_ordinal",
            "(graph_version = 5 AND ordinal BETWEEN 1 AND 3) OR "
            "(graph_version = 6 AND ordinal >= 1)",
        )
        batch.create_check_constraint(
            "ck_task_step_attempts_graph_version", "graph_version IN (5, 6)"
        )
        batch.create_check_constraint(
            "ck_task_step_attempts_cycle",
            "(cycle_id IS NULL AND cycle_ordinal IS NULL) OR "
            "(cycle_id IS NOT NULL AND cycle_ordinal >= 1)",
        )
        batch.create_unique_constraint(
            "uq_task_step_attempts_task_cycle_identity",
            ["task_id", "plan_revision", "step_id", "cycle_id", "cycle_ordinal"],
        )

    with op.batch_alter_table("artifacts") as batch:
        batch.create_unique_constraint("uq_artifacts_id_sha256", ["id", "sha256"])

    op.create_table(
        "task_run_bindings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id", "run_id", name="uq_task_run_bindings_task_run"
        ),
        sa.UniqueConstraint("run_id", name="uq_task_run_bindings_run"),
    )
    op.create_index(
        "ix_task_run_bindings_task_id", "task_run_bindings", ["task_id"]
    )

    op.create_table(
        "task_input_bindings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("plan_revision", sa.Integer(), nullable=False),
        sa.Column("step_id", sa.String(length=64), nullable=False),
        sa.Column("artifact_id", sa.Uuid(), nullable=False),
        sa.Column("producer_run_id", sa.Uuid(), nullable=True),
        sa.Column("purpose", sa.String(length=64), nullable=False),
        sa.Column("artifact_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["artifact_id", "artifact_sha256"],
            ["artifacts.id", "artifacts.sha256"],
            ondelete="RESTRICT",
            name="fk_task_input_bindings_exact_artifact",
        ),
        sa.ForeignKeyConstraint(
            ["producer_run_id"], ["runs.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id",
            "plan_revision",
            "step_id",
            "artifact_id",
            "purpose",
            name="uq_task_input_bindings_identity",
        ),
        sa.CheckConstraint("plan_revision >= 1", name="ck_task_input_bindings_revision"),
    )
    op.create_index(
        "ix_task_input_bindings_task_id", "task_input_bindings", ["task_id"]
    )

    op.create_table(
        "task_repair_cycles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("total_attempts", sa.Integer(), nullable=False),
        sa.Column("grant_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id", "ordinal", name="uq_task_repair_cycles_task_ordinal"
        ),
        sa.CheckConstraint("ordinal >= 1", name="ck_task_repair_cycles_ordinal"),
        sa.CheckConstraint(
            "total_attempts >= 1", name="ck_task_repair_cycles_total_attempts"
        ),
        sa.CheckConstraint(
            "ordinal = 1 OR grant_id IS NOT NULL",
            name="ck_task_repair_cycles_grant",
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    v6_tasks = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_records WHERE graph_version = 6")
    ).scalar_one()
    v6_attempts = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_step_attempts WHERE graph_version = 6")
    ).scalar_one()
    input_bindings = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_input_bindings")
    ).scalar_one()
    repair_cycles = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_repair_cycles")
    ).scalar_one()
    run_bindings = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_run_bindings")
    ).scalar_one()
    if v6_tasks or v6_attempts or input_bindings or repair_cycles or run_bindings:
        raise RuntimeError(
            "refusing to downgrade: v6 task, attempt, input, repair-cycle or run-binding "
            "data would be discarded"
        )

    op.drop_table("task_repair_cycles")
    op.drop_index("ix_task_input_bindings_task_id", table_name="task_input_bindings")
    op.drop_table("task_input_bindings")
    op.drop_index("ix_task_run_bindings_task_id", table_name="task_run_bindings")
    op.drop_table("task_run_bindings")

    with op.batch_alter_table("artifacts") as batch:
        batch.drop_constraint("uq_artifacts_id_sha256", type_="unique")
    with op.batch_alter_table("task_step_attempts") as batch:
        batch.drop_constraint(
            "uq_task_step_attempts_task_cycle_identity", type_="unique"
        )
        batch.drop_constraint("ck_task_step_attempts_cycle", type_="check")
        batch.drop_constraint(
            "ck_task_step_attempts_graph_version", type_="check"
        )
        batch.drop_constraint("ck_task_step_attempts_ordinal", type_="check")
        batch.drop_column("cycle_ordinal")
        batch.drop_column("cycle_id")
        batch.drop_column("graph_version")
        batch.create_check_constraint(
            "ck_task_step_attempts_ordinal", "ordinal >= 1 AND ordinal <= 3"
        )
    with op.batch_alter_table("task_plans") as batch:
        batch.drop_constraint("uq_task_plans_task_revision", type_="unique")
    with op.batch_alter_table("task_records") as batch:
        batch.drop_constraint("ck_task_records_graph_version", type_="check")
        batch.create_check_constraint("ck_task_records_graph_version", "graph_version = 5")
