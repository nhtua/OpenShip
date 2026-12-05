"""Enforce source-lineage identity, scope, and immutability."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning042"
down_revision: str | None = "planning041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_READY_SHAPE = (
    "(capture_state = 'capturing' AND artifact_id IS NULL "
    "AND artifact_sha256 IS NULL AND artifact_size_bytes IS NULL "
    "AND artifact_media_type IS NULL) OR "
    "(capture_state = 'ready' AND artifact_id IS NOT NULL "
    "AND artifact_sha256 IS NOT NULL AND artifact_size_bytes IS NOT NULL "
    "AND artifact_size_bytes >= 0 AND artifact_media_type IS NOT NULL "
    "AND source_sha256 = artifact_sha256)"
)


def _assert_existing_rows_are_compatible(bind) -> None:
    invalid = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM python_source_versions source "
            "LEFT JOIN python_source_versions parent ON parent.id=source.parent_source_id "
            "WHERE (source.capture_state='ready' AND "
            "(source.artifact_size_bytes IS NULL OR source.artifact_size_bytes < 0 "
            "OR source.source_sha256 <> source.artifact_sha256)) "
            "OR (source.parent_source_id IS NOT NULL AND "
            "(parent.id IS NULL OR parent.series_id <> source.series_id "
            "OR parent.task_id <> source.task_id OR parent.step_id <> source.step_id "
            "OR parent.capture_state <> 'ready'))"
        )
    ).scalar_one()
    duplicate_task_steps = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM (SELECT task_id, step_id FROM python_source_versions "
            "GROUP BY task_id, step_id HAVING COUNT(DISTINCT series_id) > 1) conflicts"
        )
    ).scalar_one()
    duplicate_series = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM (SELECT series_id FROM ("
            "SELECT DISTINCT series_id, task_id, step_id FROM python_source_versions"
            ") identities GROUP BY series_id HAVING COUNT(*) > 1) conflicts"
        )
    ).scalar_one()
    if invalid or duplicate_task_steps or duplicate_series:
        raise RuntimeError(
            "cannot harden python source lineage: existing rows violate ready-reference, "
            "ready-parent scope, or stable-series invariants"
        )


def _create_source_series(bind) -> None:
    op.create_table(
        "python_source_series",
        sa.Column("series_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["task_id"], ["task_records.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("series_id"),
        sa.UniqueConstraint(
            "task_id", "step_id", name="uq_python_source_series_task_step"
        ),
        sa.UniqueConstraint(
            "series_id",
            "task_id",
            "step_id",
            name="uq_python_source_series_scoped_identity",
        ),
    )
    bind.execute(
        sa.text(
            "INSERT INTO python_source_series (series_id, task_id, step_id) "
            "SELECT DISTINCT series_id, task_id, step_id FROM python_source_versions"
        )
    )


def _create_sqlite_triggers() -> None:
    op.execute(
        """
        CREATE TRIGGER ck_python_source_series_mapping_insert
        BEFORE INSERT ON python_source_versions
        WHEN NOT EXISTS (
            SELECT 1 FROM python_source_series series
            WHERE series.series_id=NEW.series_id
              AND series.task_id=NEW.task_id
              AND series.step_id=NEW.step_id
        )
        BEGIN SELECT RAISE(ABORT, 'source version does not match its series identity'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_series_mapping_update
        BEFORE UPDATE ON python_source_versions
        WHEN NOT EXISTS (
            SELECT 1 FROM python_source_series series
            WHERE series.series_id=NEW.series_id
              AND series.task_id=NEW.task_id
              AND series.step_id=NEW.step_id
        )
        BEGIN SELECT RAISE(ABORT, 'source version does not match its series identity'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_series_immutable_update
        BEFORE UPDATE ON python_source_series
        BEGIN SELECT RAISE(ABORT, 'python source series identity is immutable'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_series_immutable_delete
        BEFORE DELETE ON python_source_series
        BEGIN SELECT RAISE(ABORT, 'python source series identity is immutable'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_parent_scope_insert
        BEFORE INSERT ON python_source_versions
        WHEN NEW.parent_source_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM python_source_versions parent
            WHERE parent.id=NEW.parent_source_id
              AND parent.series_id=NEW.series_id
              AND parent.task_id=NEW.task_id
              AND parent.step_id=NEW.step_id
              AND parent.capture_state='ready'
        )
        BEGIN SELECT RAISE(ABORT, 'source parent must be ready and same-series'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_parent_scope_update
        BEFORE UPDATE ON python_source_versions
        WHEN NEW.parent_source_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM python_source_versions parent
            WHERE parent.id=NEW.parent_source_id
              AND parent.series_id=NEW.series_id
              AND parent.task_id=NEW.task_id
              AND parent.step_id=NEW.step_id
              AND parent.capture_state='ready'
        )
        BEGIN SELECT RAISE(ABORT, 'source parent must be ready and same-series'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_immutable_update
        BEFORE UPDATE ON python_source_versions
        WHEN NOT (
            OLD.capture_state='capturing' AND NEW.capture_state='ready'
            AND OLD.id=NEW.id AND OLD.series_id=NEW.series_id
            AND OLD.task_id=NEW.task_id AND OLD.step_id=NEW.step_id
            AND OLD.version=NEW.version AND OLD.source_sha256=NEW.source_sha256
            AND OLD.parent_source_id IS NEW.parent_source_id
            AND OLD.originating_operation_id=NEW.originating_operation_id
            AND OLD.reason_digest=NEW.reason_digest
            AND OLD.artifact_id IS NULL AND OLD.artifact_sha256 IS NULL
            AND OLD.artifact_size_bytes IS NULL AND OLD.artifact_media_type IS NULL
            AND NEW.artifact_id IS NOT NULL AND NEW.artifact_sha256 IS NOT NULL
            AND NEW.artifact_size_bytes IS NOT NULL AND NEW.artifact_size_bytes >= 0
            AND NEW.artifact_media_type IS NOT NULL
            AND NEW.source_sha256=NEW.artifact_sha256
        )
        BEGIN SELECT RAISE(ABORT, 'python source lineage is immutable'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_immutable_delete
        BEFORE DELETE ON python_source_versions
        BEGIN SELECT RAISE(ABORT, 'python source lineage is immutable'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER ck_python_source_ready_insert
        BEFORE INSERT ON python_source_versions
        WHEN NEW.capture_state='ready' AND (
            NEW.artifact_size_bytes IS NULL OR NEW.artifact_size_bytes < 0
            OR NEW.source_sha256 <> NEW.artifact_sha256
        )
        BEGIN SELECT RAISE(ABORT, 'ready source artifact reference is incomplete'); END
        """
    )


def _create_postgresql_triggers() -> None:
    op.execute(
        """
        CREATE FUNCTION enforce_python_source_lineage() RETURNS trigger AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'python source lineage is immutable';
          END IF;
          IF TG_OP = 'UPDATE' THEN
            IF NOT (
              OLD.capture_state='capturing' AND NEW.capture_state='ready'
              AND OLD.id=NEW.id AND OLD.series_id=NEW.series_id
              AND OLD.task_id=NEW.task_id AND OLD.step_id=NEW.step_id
              AND OLD.version=NEW.version AND OLD.source_sha256=NEW.source_sha256
              AND OLD.parent_source_id IS NOT DISTINCT FROM NEW.parent_source_id
              AND OLD.originating_operation_id=NEW.originating_operation_id
              AND OLD.reason_digest=NEW.reason_digest
              AND OLD.artifact_id IS NULL AND OLD.artifact_sha256 IS NULL
              AND OLD.artifact_size_bytes IS NULL AND OLD.artifact_media_type IS NULL
              AND NEW.artifact_id IS NOT NULL AND NEW.artifact_sha256 IS NOT NULL
              AND NEW.artifact_size_bytes IS NOT NULL AND NEW.artifact_size_bytes >= 0
              AND NEW.artifact_media_type IS NOT NULL
              AND NEW.source_sha256=NEW.artifact_sha256
            ) THEN
              RAISE EXCEPTION 'python source lineage is immutable';
            END IF;
          END IF;
          IF NEW.parent_source_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM python_source_versions parent
            WHERE parent.id=NEW.parent_source_id
              AND parent.series_id=NEW.series_id
              AND parent.task_id=NEW.task_id
              AND parent.step_id=NEW.step_id
              AND parent.capture_state='ready'
          ) THEN
            RAISE EXCEPTION 'source parent must be ready and same-series';
          END IF;
          IF NEW.capture_state='ready' AND (
            NEW.artifact_size_bytes IS NULL OR NEW.artifact_size_bytes < 0
            OR NEW.source_sha256 <> NEW.artifact_sha256
          ) THEN
            RAISE EXCEPTION 'ready source artifact reference is incomplete';
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER enforce_python_source_lineage
        BEFORE INSERT OR UPDATE OR DELETE ON python_source_versions
        FOR EACH ROW EXECUTE FUNCTION enforce_python_source_lineage()
        """
    )
    op.execute(
        """
        CREATE FUNCTION reject_python_source_series_mutation() RETURNS trigger AS $$
        BEGIN
          RAISE EXCEPTION 'python source series identity is immutable';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER enforce_python_source_series_immutable
        BEFORE UPDATE OR DELETE ON python_source_series
        FOR EACH ROW EXECUTE FUNCTION reject_python_source_series_mutation()
        """
    )


def upgrade() -> None:
    bind = op.get_bind()
    _assert_existing_rows_are_compatible(bind)

    _create_source_series(bind)
    with op.batch_alter_table("python_source_versions") as batch:
        batch.create_foreign_key(
            "fk_python_source_versions_series_identity",
            "python_source_series",
            ["series_id", "task_id", "step_id"],
            ["series_id", "task_id", "step_id"],
            ondelete="RESTRICT",
        )
        batch.create_check_constraint(
            "ck_python_source_versions_artifact_shape_v2", _READY_SHAPE
        )
    if bind.dialect.name == "sqlite":
        _create_sqlite_triggers()
    elif bind.dialect.name == "postgresql":
        _create_postgresql_triggers()
    else:
        raise RuntimeError(
            f"python source lineage triggers are unsupported on {bind.dialect.name}"
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql(
            "LOCK TABLE python_source_series IN ACCESS EXCLUSIVE MODE"
        )
    elif bind.dialect.name == "sqlite":
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        raise RuntimeError(
            f"python source lineage downgrade is unsupported on {bind.dialect.name}"
        )
    unrecoverable_mappings = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM python_source_series series "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM python_source_versions source "
            "WHERE source.series_id = series.series_id "
            "AND source.task_id = series.task_id "
            "AND source.step_id = series.step_id)"
        )
    ).scalar_one()
    if unrecoverable_mappings:
        raise RuntimeError(
            "refusing to downgrade: source series mappings without source rows "
            "would be discarded"
        )
    if bind.dialect.name == "sqlite":
        for trigger in (
            "ck_python_source_series_mapping_insert",
            "ck_python_source_series_mapping_update",
            "ck_python_source_series_immutable_update",
            "ck_python_source_series_immutable_delete",
            "ck_python_source_parent_scope_insert",
            "ck_python_source_parent_scope_update",
            "ck_python_source_immutable_update",
            "ck_python_source_immutable_delete",
            "ck_python_source_ready_insert",
        ):
            op.execute(f"DROP TRIGGER {trigger}")
    elif bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER enforce_python_source_lineage ON python_source_versions")
        op.execute("DROP FUNCTION enforce_python_source_lineage()")
        op.execute(
            "DROP TRIGGER enforce_python_source_series_immutable ON python_source_series"
        )
        op.execute("DROP FUNCTION reject_python_source_series_mutation()")
    with op.batch_alter_table("python_source_versions") as batch:
        batch.drop_constraint(
            "fk_python_source_versions_series_identity", type_="foreignkey"
        )
        batch.drop_constraint(
            "ck_python_source_versions_artifact_shape_v2", type_="check"
        )
    op.drop_table("python_source_series")
