"""Narrow identity index for the ``task.repair_exhausted`` event family.

The emitter's exactly-once authority is the ledger's, and 18F-N3 closes the
gap that left it as a read-only check with no durable backing constraint. The
index binds ONLY the exhaustion family: one ``(conversation_id, run_id)`` pair
per ``task.repair_exhausted`` moment, never any other event type and never
schema-2 events generally. A populated head already carrying duplicate
moments for the same pair is refused before the index is created, preserving
every row, so migration can neither merge nor delete the collision.

Downgrade drops only this index: the rows stay, their existing ``uq_events_conversation_sequence``
constraint and sequence identity are byte-identically the maintained shape.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "planning047"
down_revision: str | None = "planning046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REPAIR_EXHAUSTED = "task.repair_exhausted"
_INDEX_NAME = "uq_events_repair_exhausted_run"
_PREDICATE = f"type = '{_REPAIR_EXHAUSTED}' AND run_id IS NOT NULL"


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # A no-op write obtains SQLite's reserved write lock before the preflight.
        bind.execute(sa.text("UPDATE events SET id = id WHERE 0"))
    total = bind.execute(
        sa.text(f"SELECT COUNT(*) FROM events WHERE {_PREDICATE}")
    ).scalar_one()
    distinct = bind.execute(
        sa.text(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT conversation_id, run_id "
            f"FROM events WHERE {_PREDICATE}) _distinct"
        )
    ).scalar_one()
    if total != distinct:
        raise RuntimeError("planning047_duplicate_repair_exhausted_events")
    if _INDEX_NAME not in _index_names("events"):
        op.create_index(
            _INDEX_NAME,
            "events",
            ["conversation_id", "run_id", "type"],
            unique=True,
            postgresql_where=sa.text(_PREDICATE),
            sqlite_where=sa.text(_PREDICATE),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("LOCK TABLE events IN ACCESS EXCLUSIVE MODE"))
    elif bind.dialect.name == "sqlite":
        bind.execute(sa.text("UPDATE events SET id = id WHERE 0"))
    op.drop_index(_INDEX_NAME, table_name="events")
