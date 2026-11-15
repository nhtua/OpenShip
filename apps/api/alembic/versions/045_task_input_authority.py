"""Pin task inputs to validated plans and conversation sessions.

Legacy bindings remain explicitly incomplete; this migration never derives
authority from mutable task or session rows.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "planning045"
down_revision: str | None = "planning044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_PIN_COLUMNS = ("plan_id", "plan_digest", "session_id", "session_epoch")


def upgrade() -> None:
    existing = {
        column["name"]
        for column in inspect(op.get_bind()).get_columns("task_input_bindings")
    }
    if "plan_id" not in existing:
        op.add_column(
            "task_input_bindings", sa.Column("plan_id", sa.Uuid(), nullable=True)
        )
    if "plan_digest" not in existing:
        op.add_column(
            "task_input_bindings",
            sa.Column("plan_digest", sa.String(64), nullable=True),
        )
    if "session_id" not in existing:
        op.add_column(
            "task_input_bindings", sa.Column("session_id", sa.Uuid(), nullable=True)
        )
    if "session_epoch" not in existing:
        op.add_column(
            "task_input_bindings",
            sa.Column("session_epoch", sa.Integer(), nullable=True),
        )

    constraints = inspect(op.get_bind()).get_check_constraints("task_input_bindings")
    names = {constraint["name"] for constraint in constraints}
    with op.batch_alter_table("task_input_bindings") as batch:
        if "ck_task_input_bindings_authority_shape" not in names:
            batch.create_check_constraint(
                "ck_task_input_bindings_authority_shape",
                "(plan_id IS NULL AND plan_digest IS NULL AND session_id IS NULL "
                "AND session_epoch IS NULL) OR "
                "(plan_id IS NOT NULL AND plan_digest IS NOT NULL AND session_id IS NOT NULL "
                "AND session_epoch IS NOT NULL AND session_epoch >= 1)",
            )
        if "ck_task_input_bindings_artifact_shape" not in names:
            batch.create_check_constraint(
                "ck_task_input_bindings_artifact_shape",
                "(artifact_size_bytes IS NULL AND artifact_media_type IS NULL) OR "
                "(artifact_size_bytes IS NOT NULL AND artifact_size_bytes >= 0 "
                "AND artifact_media_type IS NOT NULL)",
            )
    foreign_keys = inspect(op.get_bind()).get_foreign_keys("task_input_bindings")
    referred = {
        (tuple(fk["constrained_columns"]), fk["referred_table"]) for fk in foreign_keys
    }
    with op.batch_alter_table("task_input_bindings") as batch:
        if (("plan_id",), "task_plans") not in referred:
            batch.create_foreign_key(
                "fk_task_input_bindings_plan_id",
                "task_plans",
                ["plan_id"],
                ["id"],
                ondelete="RESTRICT",
            )
        if (("session_id",), "conversation_sessions") not in referred:
            batch.create_foreign_key(
                "fk_task_input_bindings_session_id",
                "conversation_sessions",
                ["session_id"],
                ["id"],
                ondelete="RESTRICT",
            )
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute(
            """
            CREATE TRIGGER ck_task_input_bindings_identity_immutable
            BEFORE UPDATE ON task_input_bindings
            WHEN OLD.plan_id IS NOT NEW.plan_id
              OR OLD.plan_digest IS NOT NEW.plan_digest
              OR OLD.session_id IS NOT NEW.session_id
              OR OLD.session_epoch IS NOT NEW.session_epoch
            BEGIN SELECT RAISE(ABORT, 'task input authority pins are immutable'); END
            """
        )
    elif dialect == "postgresql":
        op.execute(
            """
            CREATE FUNCTION reject_task_input_authority_pin_update()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              IF OLD.plan_id IS DISTINCT FROM NEW.plan_id
                 OR OLD.plan_digest IS DISTINCT FROM NEW.plan_digest
                 OR OLD.session_id IS DISTINCT FROM NEW.session_id
                 OR OLD.session_epoch IS DISTINCT FROM NEW.session_epoch THEN
                RAISE EXCEPTION 'task input authority pins are immutable';
              END IF;
              RETURN NEW;
            END;
            $$
            """
        )
        op.execute(
            """
            CREATE TRIGGER ck_task_input_bindings_identity_immutable
            BEFORE UPDATE ON task_input_bindings
            FOR EACH ROW EXECUTE FUNCTION reject_task_input_authority_pin_update()
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    pins = " OR ".join(f"{column} IS NOT NULL" for column in _PIN_COLUMNS)
    pinned_rows = bind.execute(
        sa.text(f"SELECT COUNT(*) FROM task_input_bindings WHERE {pins}")
    ).scalar_one()
    if pinned_rows:
        raise RuntimeError(
            "planning045 cannot downgrade while task input authority pins exist"
        )
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER ck_task_input_bindings_identity_immutable")
    elif bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER ck_task_input_bindings_identity_immutable ON task_input_bindings"
        )
        op.execute("DROP FUNCTION reject_task_input_authority_pin_update()")
    with op.batch_alter_table("task_input_bindings") as batch:
        batch.drop_constraint("fk_task_input_bindings_session_id", type_="foreignkey")
        batch.drop_constraint("fk_task_input_bindings_plan_id", type_="foreignkey")
        batch.drop_constraint("ck_task_input_bindings_artifact_shape", type_="check")
        batch.drop_constraint("ck_task_input_bindings_authority_shape", type_="check")
        for column in reversed(_PIN_COLUMNS):
            batch.drop_column(column)
