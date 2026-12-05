"""Add immutable Python source lineage and complete nullable input references."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "planning041"
down_revision: str | None = "planning040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("task_input_bindings") as batch:
        batch.add_column(sa.Column("artifact_size_bytes", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("artifact_media_type", sa.String(127), nullable=True))

    with op.batch_alter_table("artifacts") as batch:
        batch.create_unique_constraint(
            "uq_artifacts_exact_reference",
            ["id", "sha256", "size_bytes", "media_type"],
        )

    op.create_table(
        "python_source_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("series_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("step_id", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column(
            "capture_state", sa.String(16), server_default="capturing", nullable=False
        ),
        sa.Column("artifact_id", sa.Uuid(), nullable=True),
        sa.Column("artifact_sha256", sa.String(64), nullable=True),
        sa.Column("artifact_size_bytes", sa.Integer(), nullable=True),
        sa.Column("artifact_media_type", sa.String(127), nullable=True),
        sa.Column("parent_source_id", sa.Uuid(), nullable=True),
        sa.Column("originating_operation_id", sa.Uuid(), nullable=False),
        sa.Column("reason_digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["task_records.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            [
                "artifact_id",
                "artifact_sha256",
                "artifact_size_bytes",
                "artifact_media_type",
            ],
            [
                "artifacts.id",
                "artifacts.sha256",
                "artifacts.size_bytes",
                "artifacts.media_type",
            ],
            ondelete="RESTRICT",
            name="fk_python_source_versions_exact_artifact",
        ),
        sa.ForeignKeyConstraint(
            ["parent_source_id"], ["python_source_versions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["originating_operation_id"], ["tool_operations.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id", "step_id", "version",
            name="uq_python_source_versions_task_step_version",
        ),
        sa.UniqueConstraint(
            "series_id", "version", name="uq_python_source_versions_series_version"
        ),
        sa.UniqueConstraint(
            "originating_operation_id", name="uq_python_source_versions_operation"
        ),
        sa.CheckConstraint("version >= 1", name="ck_python_source_versions_version"),
        sa.CheckConstraint(
            "capture_state IN ('capturing', 'ready')",
            name="ck_python_source_versions_capture_state",
        ),
        sa.CheckConstraint(
            "length(source_sha256) = 64",
            name="ck_python_source_versions_source_digest",
        ),
        sa.CheckConstraint(
            "(capture_state = 'capturing' AND artifact_id IS NULL "
            "AND artifact_sha256 IS NULL AND artifact_size_bytes IS NULL "
            "AND artifact_media_type IS NULL) OR "
            "(capture_state = 'ready' AND artifact_id IS NOT NULL "
            "AND artifact_sha256 IS NOT NULL AND artifact_size_bytes >= 0 "
            "AND artifact_media_type IS NOT NULL)",
            name="ck_python_source_versions_artifact_shape",
        ),
        sa.CheckConstraint(
            "artifact_sha256 IS NULL OR length(artifact_sha256) = 64",
            name="ck_python_source_versions_digest",
        ),
        sa.CheckConstraint(
            "length(reason_digest) = 64",
            name="ck_python_source_versions_reason_digest",
        ),
    )
    op.create_index(
        "ix_python_source_versions_series", "python_source_versions",
        ["series_id", "version"],
    )
    with op.batch_alter_table("task_step_attempts") as batch:
        batch.add_column(sa.Column("source_version_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("diagnostic_artifact_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("diagnostic_digest", sa.String(64), nullable=True))
        batch.create_foreign_key(
            "fk_task_step_attempts_source_version",
            "python_source_versions", ["source_version_id"], ["id"], ondelete="RESTRICT",
        )
        batch.create_foreign_key(
            "fk_task_step_attempts_diagnostic_artifact",
            "artifacts", ["diagnostic_artifact_id"], ["id"], ondelete="RESTRICT",
        )


def downgrade() -> None:
    bind = op.get_bind()
    source_versions = bind.execute(
        sa.text("SELECT COUNT(*) FROM python_source_versions")
    ).scalar_one()
    attempt_refs = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM task_step_attempts "
            "WHERE source_version_id IS NOT NULL OR diagnostic_artifact_id IS NOT NULL "
            "OR diagnostic_digest IS NOT NULL"
        )
    ).scalar_one()
    complete_input_refs = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM task_input_bindings "
            "WHERE artifact_size_bytes IS NOT NULL OR artifact_media_type IS NOT NULL"
        )
    ).scalar_one()
    if source_versions or attempt_refs or complete_input_refs:
        raise RuntimeError(
            "refusing to downgrade: source lineage, diagnostic pointers or complete "
            "input references would be discarded"
        )
    with op.batch_alter_table("task_step_attempts") as batch:
        batch.drop_constraint("fk_task_step_attempts_diagnostic_artifact", type_="foreignkey")
        batch.drop_constraint("fk_task_step_attempts_source_version", type_="foreignkey")
        batch.drop_column("diagnostic_digest")
        batch.drop_column("diagnostic_artifact_id")
        batch.drop_column("source_version_id")
    op.drop_index("ix_python_source_versions_series", table_name="python_source_versions")
    op.drop_table("python_source_versions")
    with op.batch_alter_table("artifacts") as batch:
        batch.drop_constraint("uq_artifacts_exact_reference", type_="unique")
    with op.batch_alter_table("task_input_bindings") as batch:
        batch.drop_column("artifact_media_type")
        batch.drop_column("artifact_size_bytes")
