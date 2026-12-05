"""One native conversation owns one extending run: drop the per-run indexes.

A native v6 conversation re-queues the SAME ``run_id`` across turns and wait
resumptions, so two durable identities that assumed one run per turn no longer
hold: ``ix_messages_run_id_role`` (one primary message per run and role) and
``uq_events_repair_exhausted_run`` (one exhaustion moment per conversation and
run) are dropped.

Both drops are preflighted the same way on downgrade: restoring either UNIQUE
index over rows that already collide is refused before a row moves, so a
conversation that grew a second turn cannot be narrowed back in place.

The same revision widens the artifact media check for tool-owned rows so the
general python capability can publish CSV data; the downgrade refuses while any
CSV row exists, because narrowing the check would otherwise orphan it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision: str = "planning049"
down_revision: str | None = "planning048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PRIMARY_INDEX = "ix_messages_run_id_role"
_EXHAUSTION_INDEX = "uq_events_repair_exhausted_run"
_PRIMARY_WHERE = "run_id IS NOT NULL AND message_kind = 'primary'"
_EXHAUSTION_WHERE = "type = 'task.repair_exhausted' AND run_id IS NOT NULL"

# The general python capability may publish CSV data, so the artifact media check
# widens for tool-owned rows only; uploads stay plain text and JSON.
_MEDIA_CHECK = "ck_artifacts_media_type"
_MEDIA_WIDE = (
    "media_type IN ('application/json', 'text/plain') "
    "OR (source = 'tool' AND media_type IN ('text/csv', 'image/jpeg', 'image/png'))"
)
_MEDIA_STRICT = (
    "media_type IN ('application/json', 'text/plain') "
    "OR (source = 'tool' AND media_type IN ('image/jpeg', 'image/png'))"
)
_CSV_ROWS = "SELECT COUNT(*) FROM artifacts WHERE media_type = 'text/csv'"


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in inspect(op.get_bind()).get_indexes(table)}


def _collisions(table: str, where: str, columns: str) -> int:
    bind = op.get_bind()
    total = bind.execute(
        sa.text(f"SELECT COUNT(*) FROM {table} WHERE {where}")
    ).scalar_one()
    distinct = bind.execute(
        sa.text(
            f"SELECT COUNT(*) FROM (SELECT DISTINCT {columns} FROM {table} "
            f"WHERE {where}) _distinct"
        )
    ).scalar_one()
    return total - distinct


def upgrade() -> None:
    names = _index_names("messages")
    if _PRIMARY_INDEX in names:
        op.drop_index(_PRIMARY_INDEX, table_name="messages")
    names = _index_names("events")
    if _EXHAUSTION_INDEX in names:
        op.drop_index(_EXHAUSTION_INDEX, table_name="events")
    with op.batch_alter_table("artifacts") as batch:
        batch.drop_constraint(_MEDIA_CHECK, type_="check")
        batch.create_check_constraint(_MEDIA_CHECK, _MEDIA_WIDE)


def downgrade() -> None:
    csv_rows = op.get_bind().execute(sa.text(_CSV_ROWS)).scalar_one()
    if csv_rows:
        raise RuntimeError("planning049_cannot_narrow_media_check_while_csv_rows_exist")
    if _collisions("messages", _PRIMARY_WHERE, "run_id, role") > 0:
        raise RuntimeError("planning049_cannot_restore_primary_message_uniqueness")
    if _collisions("events", _EXHAUSTION_WHERE, "conversation_id, run_id, type") > 0:
        raise RuntimeError("planning049_cannot_restore_exhaustion_uniqueness")
    names = _index_names("events")
    if _EXHAUSTION_INDEX not in names:
        op.create_index(
            _EXHAUSTION_INDEX,
            "events",
            ["conversation_id", "run_id", "type"],
            unique=True,
            postgresql_where=sa.text(_EXHAUSTION_WHERE),
            sqlite_where=sa.text(_EXHAUSTION_WHERE),
        )
    names = _index_names("messages")
    if _PRIMARY_INDEX not in names:
        op.create_index(
            _PRIMARY_INDEX,
            "messages",
            ["run_id", "role"],
            unique=True,
            postgresql_where=sa.text(_PRIMARY_WHERE),
            sqlite_where=sa.text(_PRIMARY_WHERE),
        )
    with op.batch_alter_table("artifacts") as batch:
        batch.drop_constraint(_MEDIA_CHECK, type_="check")
        batch.create_check_constraint(_MEDIA_CHECK, _MEDIA_STRICT)
