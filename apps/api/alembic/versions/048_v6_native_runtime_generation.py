"""Server-assigned runtime generation marker and the widened v6 state CHECK.

The new agent runtime owns new conversations only: ``conversations.agent_runtime``
is NULL for every existing row (no server default, no UPDATE, no backfill), and
only the server-assigned ``v6-native-1`` marker makes a conversation eligible.
The session state-version CHECK is widened from exactly 1 to 1 or 2 so the
native sessions can carry 2 while every old row keeps its stored value
byte-identically.

Downgrade narrows the CHECK back to exactly 1 and drops the marker column:
a session already holding state_version 2 is refused before the narrowing so
the downgrade cannot silently rewrite native rows.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning048"
down_revision: str | None = "planning047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUNTIME_GENERATION = "v6-native-1"
_MARKER_COLUMN = "agent_runtime"
_STATE_CHECK_NAME = "ck_conversation_sessions_state_version"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # A no-op write obtains SQLite's reserved write lock before the reads.
        bind.execute(sa.text("UPDATE conversations SET id = id WHERE 0"))
    columns = {column["name"] for column in sa.inspect(bind).get_columns("conversations")}
    if _MARKER_COLUMN not in columns:
        op.add_column(
            "conversations",
            # Nullable, no server default: existing rows stay NULL and are
            # never rewritten by this revision.
            sa.Column(_MARKER_COLUMN, sa.String(32), nullable=True),
        )
    from sqlalchemy import inspect as _inspect

    names = {
        constraint["name"]
        for constraint in _inspect(bind).get_check_constraints(
            "conversation_sessions"
        )
    }
    if _STATE_CHECK_NAME in names:
        with op.batch_alter_table("conversation_sessions") as batch:
            batch.drop_constraint(_STATE_CHECK_NAME, type_="check")
            batch.create_check_constraint(
                _STATE_CHECK_NAME,
                "state_version IN (1, 2)",
            )


def downgrade() -> None:
    bind = op.get_bind()
    native_rows = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM conversation_sessions "
            "WHERE state_version = 2"
        )
    ).scalar_one()
    if native_rows:
        raise RuntimeError("planning048_cannot_downgrade_native_sessions")
    with op.batch_alter_table("conversation_sessions") as batch:
        batch.drop_constraint(_STATE_CHECK_NAME, type_="check")
        batch.create_check_constraint(
            _STATE_CHECK_NAME,
            "state_version = 1",
        )
    columns = {column["name"] for column in sa.inspect(bind).get_columns("conversations")}
    if _MARKER_COLUMN in columns:
        op.drop_column("conversations", _MARKER_COLUMN)
