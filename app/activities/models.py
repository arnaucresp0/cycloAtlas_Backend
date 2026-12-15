import uuid
from datetime import datetime

from geoalchemy2 import Geometry, WKBElement
from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, deferred, mapped_column

from app.core.db import Base, Timestamps, UUIDPk


class Activity(UUIDPk, Timestamps, Base):
    """A canonical, provider-agnostic ride."""

    __tablename__ = "activity"
    __table_args__ = (
        # The same provider object is imported at most once per user.
        UniqueConstraint("user_id", "source", "external_id"),
        Index("ix_activity_user_start", "user_id", "start_time", "id"),
        Index("ix_activity_user_fingerprint", "user_id", "fingerprint"),
        Index("ix_activity_geom", "geom", postgresql_using="gist"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    # Plain text, validated in code (app.ingestion.domain.Source): new providers need no
    # migration.
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64))

    name: Mapped[str | None] = mapped_column(String(255))
    sport_type: Mapped[str | None] = mapped_column(String(64))
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    elapsed_time_s: Mapped[int | None] = mapped_column(Integer)
    distance_m: Mapped[float] = mapped_column(Float)
    geom: Mapped[WKBElement] = deferred(
        mapped_column(Geometry("LINESTRING", srid=4326, spatial_index=False), nullable=False)
    )

    # Set when this row is the same physical ride as another, already-stored activity
    # (e.g. imported from a second provider). Stats and geo compute skip such rows.
    duplicate_of_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="SET NULL"), index=True
    )
