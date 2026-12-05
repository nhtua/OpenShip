"""Add clock ownership safely after planning043 without rewriting its history.

Legacy reservations and open intervals lack enough provenance to infer their
run/fence owner. Upgrade refuses those records without changing them; operators
must resolve them explicitly before retrying this migration.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "planning044"
down_revision: str | None = "planning043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(table: str) -> set[str]:
    return {column["name"] for column in inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    allowance_columns = _columns("task_allowances")
    reservation_columns = _columns("task_work_reservations")
    open_count = 0
    add_active_run_id = "active_run_id" not in allowance_columns
    add_active_fence = "active_fence" not in allowance_columns
    add_run_id = "run_id" not in reservation_columns
    add_owner_check = not {"active_run_id", "active_fence"} <= allowance_columns
    if add_owner_check:
        open_count = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM task_allowances "
                "WHERE active_started_at IS NOT NULL OR active_deadline_at IS NOT NULL"
            )
        ).scalar_one()
    reservation_count = 0
    if add_run_id:
        reservation_count = bind.execute(
            sa.text("SELECT COUNT(*) FROM task_work_reservations")
        ).scalar_one()
    if open_count:
        raise RuntimeError(
            "planning044 refuses open active intervals with unknown run/fence provenance"
        )
    if reservation_count:
        raise RuntimeError(
            "planning044 refuses reservations with unknown run provenance; "
            "records are preserved for explicit operator resolution"
        )

    if not {"active_run_id", "active_fence"} <= allowance_columns:
        if "active_run_id" not in allowance_columns:
            op.add_column(
                "task_allowances", sa.Column("active_run_id", sa.Uuid(), nullable=True)
            )
        if "active_fence" not in allowance_columns:
            op.add_column(
                "task_allowances", sa.Column("active_fence", sa.Integer(), nullable=True)
            )
        with op.batch_alter_table("task_allowances") as batch:
            batch.create_check_constraint(
                "ck_task_allowances_active_owner_shape",
                "(active_started_at IS NULL AND active_deadline_at IS NULL "
                "AND active_run_id IS NULL AND active_fence IS NULL) OR "
                "(active_started_at IS NOT NULL AND active_deadline_at IS NOT NULL "
                "AND active_run_id IS NOT NULL AND active_fence IS NOT NULL "
                "AND active_fence >= 1)",
            )

    if "run_id" not in reservation_columns:
        op.add_column(
            "task_work_reservations", sa.Column("run_id", sa.Uuid(), nullable=True)
        )
        with op.batch_alter_table("task_work_reservations") as batch:
            batch.drop_constraint(
                "uq_task_work_reservation_key", type_="unique"
            )
            batch.alter_column(
                "run_id", existing_type=sa.Uuid(), nullable=False
            )
            batch.create_foreign_key(
                "fk_task_work_reservations_run_id",
                "runs",
                ["run_id"],
                ["id"],
                ondelete="CASCADE",
            )
            batch.create_unique_constraint(
                "uq_task_work_reservation_run_key",
                ["task_id", "run_id", "reservation_key"],
            )

    op.create_table(
        "task_allowance_migration_044",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("add_active_run_id", sa.Boolean(), nullable=False),
        sa.Column("add_active_fence", sa.Boolean(), nullable=False),
        sa.Column("add_owner_check", sa.Boolean(), nullable=False),
        sa.Column("add_run_id", sa.Boolean(), nullable=False),
    )
    op.bulk_insert(
        sa.table(
            "task_allowance_migration_044",
            sa.column("id", sa.Integer()),
            sa.column("add_active_run_id", sa.Boolean()),
            sa.column("add_active_fence", sa.Boolean()),
            sa.column("add_owner_check", sa.Boolean()),
            sa.column("add_run_id", sa.Boolean()),
        ),
        [
            {
                "id": 1,
                "add_active_run_id": add_active_run_id,
                "add_active_fence": add_active_fence,
                "add_owner_check": add_owner_check,
                "add_run_id": add_run_id,
            }
        ],
    )


def downgrade() -> None:
    bind = op.get_bind()
    marker = bind.execute(
        sa.text(
            "SELECT add_active_run_id, add_active_fence, add_owner_check, add_run_id "
            "FROM task_allowance_migration_044 WHERE id = 1"
        )
    ).one()
    if marker.add_run_id:
        reservations = bind.execute(
            sa.text("SELECT COUNT(*) FROM task_work_reservations")
        ).scalar_one()
        if reservations:
            raise RuntimeError(
                "planning044 cannot downgrade while run-scoped reservations exist"
            )
    if marker.add_active_run_id or marker.add_active_fence:
        owned_intervals = bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM task_allowances "
                "WHERE active_run_id IS NOT NULL OR active_fence IS NOT NULL"
            )
        ).scalar_one()
        if owned_intervals:
            raise RuntimeError(
                "planning044 cannot downgrade while fenced active intervals exist"
            )

    if marker.add_run_id:
        with op.batch_alter_table("task_work_reservations") as batch:
            batch.drop_constraint(
                "uq_task_work_reservation_run_key", type_="unique"
            )
            batch.drop_constraint(
                "fk_task_work_reservations_run_id", type_="foreignkey"
            )
            batch.drop_column("run_id")
            batch.create_unique_constraint(
                "uq_task_work_reservation_key", ["task_id", "reservation_key"]
            )

    if marker.add_active_run_id or marker.add_active_fence:
        with op.batch_alter_table("task_allowances") as batch:
            if marker.add_owner_check:
                batch.drop_constraint(
                    "ck_task_allowances_active_owner_shape", type_="check"
                )
            if marker.add_active_run_id:
                batch.drop_column("active_run_id")
            if marker.add_active_fence:
                batch.drop_column("active_fence")

    op.drop_table("task_allowance_migration_044")
