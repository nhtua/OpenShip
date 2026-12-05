"""Persist stable conversation session identity and checkpoint receipts."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "planning039"
down_revision: str | None = "inbox038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "conversation_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("conversation_id", UUID(as_uuid=True), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", UUID(as_uuid=True), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("graph_version", sa.Integer(), nullable=False),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("accepted_head_id", UUID(as_uuid=True)),
        sa.Column("accepted_checkpoint_id", sa.String(255)),
        sa.Column("accepted_checkpoint_digest", sa.String(64)),
        sa.Column("input_frontier", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(24), nullable=False, server_default="active"),
        sa.Column("owner_run_id", UUID(as_uuid=True), sa.ForeignKey("runs.id", ondelete="SET NULL")),
        sa.Column("owner_fence", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("conversation_id", "epoch", name="uq_conversation_session_epoch"),
        sa.CheckConstraint("epoch >= 1", name="ck_conversation_sessions_epoch"),
        sa.CheckConstraint("graph_version = 6", name="ck_conversation_sessions_graph_version"),
        sa.CheckConstraint("state_version = 1", name="ck_conversation_sessions_state_version"),
        sa.CheckConstraint("input_frontier >= 0", name="ck_conversation_sessions_input_frontier"),
    )
    op.create_index("ix_conversation_sessions_project_id", "conversation_sessions", ["project_id"])
    op.create_table(
        "session_checkpoint_receipts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("parent_checkpoint_id", sa.String(255)),
        sa.Column("checkpoint_id", sa.String(255), nullable=False),
        sa.Column("write_digest", sa.String(64), nullable=False),
        sa.Column("checkpoint_digest", sa.String(64), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("session_id", "parent_checkpoint_id", "checkpoint_id", "write_digest", name="uq_session_checkpoint_receipt_identity"),
    )
    op.create_index("ix_session_checkpoint_receipts_session", "session_checkpoint_receipts", ["session_id"])
    op.create_table(
        "session_entries",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stable_id", sa.String(255), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("provenance", sa.String(64), nullable=False),
        sa.Column("reference_type", sa.String(64)),
        sa.Column("reference_id", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("session_id", "stable_id", name="uq_session_entries_stable_id"),
        sa.UniqueConstraint("session_id", "sequence", name="uq_session_entries_sequence"),
        sa.CheckConstraint("sequence >= 0", name="ck_session_entries_sequence"),
    )
    op.create_table(
        "session_stage_records",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("session_id", UUID(as_uuid=True), sa.ForeignKey("conversation_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage_key", sa.String(255), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("result_reference", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("session_id", "stage_key", "digest", name="uq_session_stage_key_digest"),
    )
    op.create_index("ix_session_stage_records_session", "session_stage_records", ["session_id"])
    with op.batch_alter_table("runs") as batch:
        batch.add_column(sa.Column("session_id", UUID(as_uuid=True), nullable=True))
        batch.create_foreign_key("fk_runs_session_id_conversation_sessions", "conversation_sessions", ["session_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_runs_session_id", ["session_id"])


def downgrade() -> None:
    bind = op.get_bind()
    sessions = bind.execute(
        sa.text("SELECT COUNT(*) FROM conversation_sessions")
    ).scalar_one()
    receipts = bind.execute(
        sa.text("SELECT COUNT(*) FROM session_checkpoint_receipts")
    ).scalar_one()
    entries = bind.execute(
        sa.text("SELECT COUNT(*) FROM session_entries")
    ).scalar_one()
    stage_records = bind.execute(
        sa.text("SELECT COUNT(*) FROM session_stage_records")
    ).scalar_one()
    if sessions or receipts or entries or stage_records:
        raise RuntimeError(
            "refusing to downgrade: v6 conversation-session, checkpoint-receipt, "
            "session-entry or stage-record data would be discarded"
        )

    with op.batch_alter_table("runs") as batch:
        batch.drop_index("ix_runs_session_id")
        batch.drop_constraint("fk_runs_session_id_conversation_sessions", type_="foreignkey")
        batch.drop_column("session_id")
    op.drop_index("ix_session_stage_records_session", table_name="session_stage_records")
    op.drop_table("session_stage_records")
    op.drop_table("session_entries")
    op.drop_index("ix_session_checkpoint_receipts_session", table_name="session_checkpoint_receipts")
    op.drop_table("session_checkpoint_receipts")
    op.drop_index("ix_conversation_sessions_project_id", table_name="conversation_sessions")
    op.drop_table("conversation_sessions")
