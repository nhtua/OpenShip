"""Add task-wide v6 allowance and immutable work reservation ledgers."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning043"
down_revision: str | None = "planning042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_allowances",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("base_json", sa.Text(), nullable=False),
        sa.Column("consumed_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("reserved_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("usage_json", sa.Text(), server_default="{}", nullable=False),
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column("count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("active_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active_deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active_ms", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("active_run_id", sa.Uuid(), nullable=True),
        sa.Column("active_fence", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "revision BETWEEN 1 AND 2147483647 "
            "AND count BETWEEN 1 AND 2147483647",
            name="ck_task_allowances_counts",
        ),
        sa.CheckConstraint(
            "active_ms BETWEEN 0 AND 9223372036854775807",
            name="ck_task_allowances_active_ms_bounds",
        ),
        sa.CheckConstraint(
            "(active_started_at IS NULL AND active_deadline_at IS NULL "
            "AND active_run_id IS NULL AND active_fence IS NULL) OR "
            "(active_started_at IS NOT NULL AND active_deadline_at IS NOT NULL "
            "AND active_run_id IS NOT NULL AND active_fence IS NOT NULL "
            "AND active_fence >= 1)",
            name="ck_task_allowances_active_owner_shape",
        ),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id"),
    )
    op.create_table(
        "task_work_reservations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("reservation_key", sa.String(192), nullable=False),
        sa.Column("charge_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["task_allowances.task_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id", "run_id", "reservation_key",
            name="uq_task_work_reservation_run_key",
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    allowances = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_allowances")
    ).scalar_one()
    reservations = bind.execute(
        sa.text("SELECT COUNT(*) FROM task_work_reservations")
    ).scalar_one()
    if allowances or reservations:
        raise RuntimeError(
            "refusing to downgrade: v6 task allowance or work-reservation data "
            "would be discarded"
        )

    op.drop_table("task_work_reservations")
    op.drop_table("task_allowances")
