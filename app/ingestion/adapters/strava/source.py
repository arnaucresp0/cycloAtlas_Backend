from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

from app.geo.tracks import clean_track
from app.ingestion.adapters.base import ActivitySource
from app.ingestion.adapters.strava.client import StravaClient
from app.ingestion.domain import (
    ActivityRef,
    CanonicalActivity,
    IngestionError,
    Source,
    UnsupportedActivity,
)

# Outdoor-capable cycling sport types (VirtualRide is indoor and excluded).
OUTDOOR_RIDE_TYPES = frozenset(
    {
        "Ride",
        "GravelRide",
        "MountainBikeRide",
        "EBikeRide",
        "EMountainBikeRide",
        "Velomobile",
        "Handcycle",
    }
)

# Returns a currently valid access token, refreshing (and persisting) it if needed.
AccessTokenProvider = Callable[[], Awaitable[str]]


def is_outdoor_ride(summary: dict[str, Any]) -> bool:
    sport = summary.get("sport_type") or summary.get("type")
    return (
        sport in OUTDOOR_RIDE_TYPES
        and not summary.get("trainer", False)
        and not summary.get("manual", False)
    )


class StravaSource(ActivitySource):
    source = Source.STRAVA

    def __init__(self, client: StravaClient, access_token: AccessTokenProvider) -> None:
        self._client = client
        self._token = access_token

    async def fetch(self, ref: ActivityRef) -> CanonicalActivity:
        token = await self._token()
        # A summary from a list call is enough; webhooks only give us the id.
        summary = ref.hints.get("summary") or await self._client.get_json(
            token, f"/activities/{ref.external_id}"
        )
        if not is_outdoor_ride(summary):
            raise UnsupportedActivity(
                f"not an outdoor ride ({summary.get('sport_type') or summary.get('type')})"
            )

        streams = await self._client.get_json(
            token,
            f"/activities/{ref.external_id}/streams",
            keys="latlng,time",
            key_by_type="true",
        )
        latlng = (streams.get("latlng") or {}).get("data") or []
        coords = clean_track((p[1], p[0]) for p in latlng if len(p) == 2)  # Strava: [lat, lng]
        if len(coords) < 2:
            raise UnsupportedActivity("Strava activity has no GPS stream")

        try:
            start = datetime.fromisoformat(summary["start_date"])
        except (KeyError, ValueError) as exc:
            raise IngestionError("Strava activity has no valid start_date") from exc

        return CanonicalActivity.build(
            source=Source.STRAVA,
            external_id=str(summary.get("id", ref.external_id)),
            start_time=start,
            distance_m=summary.get("distance"),
            coordinates=coords,
            name=summary.get("name"),
            sport_type=summary.get("sport_type") or summary.get("type"),
            elapsed_time_s=summary.get("elapsed_time"),
        )

    async def list_recent(
        self, *, after: datetime | None = None, limit: int = 30
    ) -> AsyncIterator[ActivityRef]:
        token = await self._token()
        page, yielded = 1, 0
        per_page = min(max(limit, 1), 100)
        while yielded < limit:
            params: dict[str, Any] = {"page": page, "per_page": per_page}
            if after is not None:
                params["after"] = int(after.timestamp())
            batch = await self._client.get_json(token, "/athlete/activities", **params)
            if not batch:
                return
            for summary in batch:
                if yielded >= limit:
                    return
                if is_outdoor_ride(summary):
                    yield ActivityRef(
                        source=Source.STRAVA,
                        external_id=str(summary["id"]),
                        hints={"summary": summary},
                    )
                    yielded += 1
            page += 1
