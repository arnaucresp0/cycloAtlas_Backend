import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamps, UUIDPk


class JobKind(enum.StrEnum):
    FILE_UPLOAD = "file_upload"  # payload: ActivityRef with hints.blob_key
    PROVIDER_ACTIVITY = "provider_activity"  # payload: ActivityRef (webhook or sync)
    PROVIDER_SYNC = "provider_sync"  # payload: {"after": iso|None, "limit": int}


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class JobOutcome(enum.StrEnum):
    CREATED = "created"  # new activity stored
    DUPLICATE = "duplicate"  # same ride as an existing activity: dropped, not stored
    ALREADY_IMPORTED = "already_imported"  # same (source, external_id) existed; no-op
    SKIPPED = "skipped"  # out of scope (indoor, not a ride, no GPS)
    SYNCED = "synced"  # provider_sync finished; see result


class IngestionJob(UUIDPk, Timestamps, Base):
    __tablename__ = "ingestion_job"
    __table_args__ = (
        Index("ix_ingestion_job_user_created", "user_id", "created_at", "id"),
        Index("ix_ingestion_job_status_created", "status", "created_at"),
        # Lets a re-sync see that a provider object was already dropped as a duplicate.
        Index("ix_ingestion_job_user_source_external", "user_id", "source", "external_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(32))
    # The provider object this job imports (null for provider_sync jobs).
    external_id: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default=JobStatus.QUEUED)
    outcome: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # created / already_imported: the stored activity. duplicate: the activity it duplicates.
    activity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="SET NULL")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
