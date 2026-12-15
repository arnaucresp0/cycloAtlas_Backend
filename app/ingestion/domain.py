"""Provider-agnostic ingestion domain.

Every adapter, whatever the provider, produces a `CanonicalActivity`. Nothing downstream
(storage, dedup, geo compute, API) knows which provider an activity came from beyond the
opaque `source` string, so adding a provider never needs a schema change.
"""

import enum
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.geo.tracks import Coord, track_length_m


class Source(enum.StrEnum):
    """Known providers. Stored as plain text (not a PG enum) so adding one is code-only."""

    UPLOAD = "upload"  # GPX / FIT file uploaded by the user
    STRAVA = "strava"
    GARMIN = "garmin"


class ActivityRef(BaseModel):
    """A pointer to one activity at a provider: enough for its adapter to fetch it.

    `hints` carries optional provider data already in hand (e.g. a Strava summary from a
    list call, or the blob key of an uploaded file) so adapters can skip API calls.
    """

    source: Source
    external_id: str
    hints: dict[str, Any] = Field(default_factory=dict)


class CanonicalActivity(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Source
    external_id: str = Field(min_length=1, max_length=128)
    start_time: datetime
    distance_m: float = Field(ge=0)
    coordinates: list[Coord] = Field(description="LineString (lon, lat), EPSG:4326")
    name: str | None = None
    sport_type: str | None = None
    elapsed_time_s: int | None = Field(default=None, ge=0)

    @field_validator("start_time")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("start_time must be timezone-aware")
        return v.astimezone(UTC)

    @model_validator(mode="after")
    def _geometry(self) -> "CanonicalActivity":
        if len(self.coordinates) < 2:
            raise ValueError("an activity needs at least two distinct GPS points")
        return self

    @property
    def start_point(self) -> Coord:
        return self.coordinates[0]

    @property
    def end_point(self) -> Coord:
        return self.coordinates[-1]

    @classmethod
    def build(
        cls,
        *,
        coordinates: list[Coord],
        distance_m: float | None = None,
        **kwargs: Any,
    ) -> "CanonicalActivity":
        """Construct, falling back to the geodesic track length when no distance is given."""
        if distance_m is None:
            distance_m = track_length_m(coordinates)
        return cls(coordinates=coordinates, distance_m=distance_m, **kwargs)


# ----------------------------------------------------------------------------- errors
class IngestionError(Exception):
    """Permanent failure: retrying will not help (bad file, unsupported activity...)."""


class UnsupportedActivity(IngestionError):
    """The activity is valid but out of scope (indoor ride, run, no GPS...)."""


class TransientSourceError(Exception):
    """Temporary provider failure (rate limit, 5xx, network); the job should be retried."""

    def __init__(self, message: str, retry_after_s: int = 60) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
