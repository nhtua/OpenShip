"""Drop the dead ``conversation_workspaces.relative_root`` layout.

A conversation has exactly one workspace tree, ``<workspace_root>/<conversation-id>``,
and every door resolves it through ``ConversationWorkspaceStore.conversation_dir``.
The stored path in ``relative_root`` was a second identity for the same tree: the only
code that read it was the branch refusing a conversation whose stored root no longer
matched its own project and conversation id, a rebuild the layout cannot express
because the tree is derived from the conversation id, not from the string.

The downgrade restores the column for a schema that is walked back: NOT NULL,
``String(255)``, and every existing row filled with the empty string, the one value
that makes no claim about a tree path. The fill default is dropped afterwards so
the restored column keeps the shape it had before this revision dropped it.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning050"
down_revision: str | None = "planning049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_workspaces"
_COLUMN = "relative_root"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN in _columns():
        op.drop_column(_TABLE, _COLUMN)


def downgrade() -> None:
    if _COLUMN not in _columns():
        # NOT NULL over existing rows needs the fill, so the default exists only
        # for the duration of this transaction.
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.String(255), nullable=False, server_default=""),
        )
    with op.batch_alter_table(_TABLE) as batch:
        # `server_default=None` is Alembic's DROP DEFAULT: the restored column
        # carried no server default before this revision dropped it.
        batch.alter_column(_COLUMN, server_default=None)
