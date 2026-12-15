import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.pagination import Page


class ActivitySummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source: str
    external_id: str
    name: str | None
    sport_type: str | None
    start_time: datetime
    elapsed_time_s: int | None
    distance_m: float
    duplicate_of_id: uuid.UUID | None = Field(
        description="Set when this is the same ride as another activity (from another source)."
    )
    created_at: datetime


class LineStringGeometry(BaseModel):
    type: Literal["LineString"]
    coordinates: list[tuple[float, float]] = Field(description="[lon, lat] pairs, EPSG:4326")


class ActivityFeature(BaseModel):
    """A GeoJSON Feature (RFC 7946) for one activity."""

    type: Literal["Feature"] = "Feature"
    id: uuid.UUID
    geometry: LineStringGeometry
    properties: ActivitySummary


class ActivityPage(Page[ActivitySummary]):
    pass
