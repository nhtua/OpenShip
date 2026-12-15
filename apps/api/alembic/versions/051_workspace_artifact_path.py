"""Persist the workspace path of a file registered as an artifact.

The explorer registers a workspace file as an immutable artifact through
``register_workspace_file_as_artifact``; before this revision the artifact
row carried no memory of WHICH workspace file it snapshotted, so the Files
panel could only pair an artifact with its path inside the session that
made the register call - an explorer registration left no operation record
to replay. The registration door now writes the normalized relative path
(the exact segments ``_parse_rel_path`` validated, joined with ``/``) into
``artifacts.workspace_path``; every other producer leaves it NULL, so
``ArtifactSummary.workspace_path`` is null for every artifact that did not
come through the door. The column is deliberately NOT ``provenance``: that
column carries prompt-derived text the execution publication fills, and no
such text may ever ride a list payload.

The upgrade is additive and lazy: nullable, no server default, no backfill -
every existing row stays NULL and is never rewritten. The downgrade drops
the column and nothing else.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning051"
down_revision: str | None = "planning050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "artifacts"
_COLUMN = "workspace_path"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN not in _columns():
        # Nullable, no server default: existing rows stay NULL and are never
        # rewritten by this revision.
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(1024), nullable=True))


def downgrade() -> None:
    if _COLUMN in _columns():
        op.drop_column(_TABLE, _COLUMN)