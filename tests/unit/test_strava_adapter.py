import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.ingestion.adapters.strava.client import StravaAuthError, StravaClient
from app.ingestion.adapters.strava.source import StravaSource
from app.ingestion.domain import (
    ActivityRef,
    IngestionError,
    Source,
    TransientSourceError,
    UnsupportedActivity,
)
from tests.fixtures.builders import LOOP

SUMMARY: dict[str, Any] = {
    "id": 123456789,
    "name": "Montjuïc loop",
    "sport_type": "Ride",
    "type": "Ride",
    "start_date": "2026-06-01T07:30:00Z",
    "distance": 5123.4,
    "elapsed_time": 1260,
    "trainer": False,
    "manual": False,
}
STREAMS = {
    "latlng": {"data": [[lat, lon] for lon, lat in LOOP], "series_type": "distance"},
    "time": {"data": list(range(0, len(LOOP) * 60, 60))},
}


class FakeStrava:
    """In-memory Strava API served through httpx.MockTransport."""

    def __init__(self, summary: dict[str, Any] = SUMMARY, streams: Any = STREAMS) -> None:
        self.summary = summary
        self.streams = streams
        self.requests: list[httpx.Request] = []
        self.status_override: int | None = None
        self.activities_pages: list[list[dict[str, Any]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status_override:
            return httpx.Response(self.status_override, json={"message": "nope"})
        path = request.url.path
        if path == "/oauth/token":
            form = dict(x.split("=") for x in request.content.decode().split("&"))
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{form['grant_type']}",
                    "refresh_token": "refresh-2",
                    "expires_at": 1_900_000_000,
                    "athlete": {"id": 42},
                },
            )
        if path.endswith("/streams"):
            return httpx.Response(200, json=self.streams)
        if path == "/api/v3/athlete/activities":
            page = int(request.url.params["page"])
            batch = self.activities_pages[page - 1] if page <= len(self.activities_pages) else []
            return httpx.Response(200, json=batch)
        if path.startswith("/api/v3/activities/"):
            return httpx.Response(200, json=self.summary)
        return httpx.Response(404)

    def source(self) -> StravaSource:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        client = StravaClient(http, client_id="1", client_secret="s")

        async def token() -> str:
            return "tok"

        return StravaSource(client, token)


def _ref(**hints: Any) -> ActivityRef:
    return ActivityRef(source=Source.STRAVA, external_id="123456789", hints=hints)


async def test_fetch_normalizes_activity_and_stream() -> None:
    fake = FakeStrava()
    a = await fake.source().fetch(_ref())

    assert a.source is Source.STRAVA
    assert a.external_id == "123456789"
    assert a.start_time == datetime(2026, 6, 1, 7, 30, tzinfo=UTC)
    assert a.distance_m == pytest.approx(5123.4)
    assert a.elapsed_time_s == 1260
    assert a.name == "Montjuïc loop"
    assert a.coordinates == LOOP  # Strava's [lat, lng] flipped to (lon, lat)
    assert all(r.headers["authorization"] == "Bearer tok" for r in fake.requests)
    stream_req = fake.requests[-1]
    assert stream_req.url.params["keys"] == "latlng,time"


async def test_summary_hint_skips_detail_call() -> None:
    fake = FakeStrava()
    await fake.source().fetch(_ref(summary=SUMMARY))
    assert [r.url.path for r in fake.requests] == ["/api/v3/activities/123456789/streams"]


@pytest.mark.parametrize(
    "override",
    [{"sport_type": "Run"}, {"sport_type": "VirtualRide"}, {"trainer": True}, {"manual": True}],
)
async def test_non_outdoor_rides_are_skipped(override: dict[str, Any]) -> None:
    with pytest.raises(UnsupportedActivity):
        await FakeStrava({**SUMMARY, **override}).source().fetch(_ref())


async def test_missing_gps_stream_is_skipped() -> None:
    with pytest.raises(UnsupportedActivity, match="GPS"):
        await FakeStrava(streams={"time": {"data": [0, 1]}}).source().fetch(_ref())


@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (429, TransientSourceError),
        (503, TransientSourceError),
        (401, StravaAuthError),
        (404, IngestionError),
    ],
)
async def test_http_errors_map_to_ingestion_errors(status: int, exc: type[Exception]) -> None:
    fake = FakeStrava()
    fake.status_override = status
    with pytest.raises(exc):
        await fake.source().fetch(_ref())


async def test_rate_limit_retry_waits_for_next_window() -> None:
    fake = FakeStrava()
    fake.status_override = 429
    with pytest.raises(TransientSourceError) as info:
        await fake.source().fetch(_ref())
    assert 0 < info.value.retry_after_s <= 15 * 60 + 5


async def test_list_recent_filters_rides_and_paginates() -> None:
    fake = FakeStrava()
    fake.activities_pages = [
        [{**SUMMARY, "id": 1}, {**SUMMARY, "id": 2, "sport_type": "Run"}],
        [{**SUMMARY, "id": 3}],
    ]
    refs = [r async for r in fake.source().list_recent(limit=10)]
    assert [r.external_id for r in refs] == ["1", "3"]
    assert refs[0].hints["summary"]["id"] == 1


async def test_list_recent_respects_limit_and_after() -> None:
    fake = FakeStrava()
    fake.activities_pages = [[{**SUMMARY, "id": i} for i in range(5)]]
    after = datetime(2026, 1, 1, tzinfo=UTC)
    refs = [r async for r in fake.source().list_recent(after=after, limit=2)]
    assert len(refs) == 2
    assert fake.requests[0].url.params["after"] == str(int(after.timestamp()))


async def test_oauth_exchange_and_refresh() -> None:
    fake = FakeStrava()
    client = StravaClient(
        httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        client_id="1",
        client_secret="s",
    )
    tokens = await client.exchange_code("the-code")
    assert tokens.access_token == "access-authorization_code"
    assert tokens.athlete_id == "42"
    assert tokens.expires_at.tzinfo is UTC
    refreshed = await client.refresh("refresh-1")
    assert refreshed.access_token == "access-refresh_token"

    url = client.authorize_url(redirect_uri="http://x/cb", scope="activity:read_all", state="st")
    assert "client_id=1" in url
    assert "state=st" in url
    assert "response_type=code" in url


async def test_oauth_bad_code_is_auth_error() -> None:
    fake = FakeStrava()
    fake.status_override = 400
    client = StravaClient(
        httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        client_id="1",
        client_secret="s",
    )
    with pytest.raises(StravaAuthError):
        await client.exchange_code("bad")


def test_summary_roundtrips_through_job_payload() -> None:
    """Refs are stored as JSONB in ingestion_job.payload and rebuilt in the worker."""
    ref = _ref(summary=SUMMARY)
    rebuilt = ActivityRef.model_validate(json.loads(json.dumps(ref.model_dump(mode="json"))))
    assert rebuilt == ref
