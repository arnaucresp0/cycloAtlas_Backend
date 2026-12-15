"""initial schema: user_account, activity, ingestion_job, provider_connection

Revision ID: 0001
Revises:
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")

    op.create_table(
        "user_account",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(100), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_user_account"),
        sa.UniqueConstraint("email", name="uq_user_account_email"),
    )

    op.create_table(
        "activity",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(128), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("name", sa.String(255), nullable=True),
        sa.Column("sport_type", sa.String(64), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("elapsed_time_s", sa.Integer(), nullable=True),
        sa.Column("distance_m", sa.Float(), nullable=False),
        sa.Column(
            "geom",
            geoalchemy2.Geometry(geometry_type="LINESTRING", srid=4326, spatial_index=False),
            nullable=False,
        ),
        sa.Column("duplicate_of_id", sa.Uuid(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_activity"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["user_account.id"], ondelete="CASCADE",
            name="fk_activity_user_id_user_account",
        ),
        sa.ForeignKeyConstraint(
            ["duplicate_of_id"], ["activity.id"], ondelete="SET NULL",
            name="fk_activity_duplicate_of_id_activity",
        ),
        sa.UniqueConstraint(
            "user_id", "source", "external_id", name="uq_activity_user_id_source_external_id"
        ),
    )
    op.create_index("ix_activity_user_id", "activity", ["user_id"])
    op.create_index("ix_activity_duplicate_of_id", "activity", ["duplicate_of_id"])
    op.create_index("ix_activity_user_start", "activity", ["user_id", "start_time", "id"])
    op.create_index("ix_activity_user_fingerprint", "activity", ["user_id", "fingerprint"])
    op.create_index("ix_activity_geom", "activity", ["geom"], postgresql_using="gist")

    op.create_table(
        "ingestion_job",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingestion_job"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["user_account.id"], ondelete="CASCADE",
            name="fk_ingestion_job_user_id_user_account",
        ),
        sa.ForeignKeyConstraint(
            ["activity_id"], ["activity.id"], ondelete="SET NULL",
            name="fk_ingestion_job_activity_id_activity",
        ),
    )
    op.create_index("ix_ingestion_job_user_id", "ingestion_job", ["user_id"])
    op.create_index(
        "ix_ingestion_job_user_created", "ingestion_job", ["user_id", "created_at", "id"]
    )
    op.create_index("ix_ingestion_job_status_created", "ingestion_job", ["status", "created_at"])

    op.create_table(
        "provider_connection",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("provider_account_id", sa.String(64), nullable=False),
        sa.Column("access_token_enc", sa.Text(), nullable=False),
        sa.Column("refresh_token_enc", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scope", sa.String(255), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_provider_connection"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["user_account.id"], ondelete="CASCADE",
            name="fk_provider_connection_user_id_user_account",
        ),
        sa.UniqueConstraint(
            "user_id", "provider", name="uq_provider_connection_user_id_provider"
        ),
        sa.UniqueConstraint(
            "provider", "provider_account_id",
            name="uq_provider_connection_provider_provider_account_id",
        ),
    )
    op.create_index("ix_provider_connection_user_id", "provider_connection", ["user_id"])


def downgrade() -> None:
    op.drop_table("provider_connection")
    op.drop_table("ingestion_job")
    op.drop_table("activity")
    op.drop_table("user_account")
    # The postgis extension is intentionally left installed.
