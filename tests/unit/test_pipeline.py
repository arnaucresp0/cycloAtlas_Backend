"""The source-agnostic pipeline: normalize -> dedup -> store, with in-memory storage."""

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from app.ingestion.adapters.base import ActivitySource
from app.ingestion.adapters.garmin.source import GarminSource
from app.ingestion.dedup import RideSignature
from app.ingestion.domain import ActivityRef, CanonicalActivity, Source, UnsupportedActivity
from app.ingestion.models import JobOutcome
from app.ingestion.pipeline import IngestResult, ingest_one
from tests.fixtures.builders import LOOP, START


@dataclass
class Stored:
    activity: CanonicalActivity
    fingerprint: str


@dataclass
class Memory:
    """Implements both ActivityStore (activities) and DuplicateLedger (job history)."""

    rows: dict[uuid.UUID, Stored] = field(default_factory=dict)
    dropped: dict[tuple[str, str], uuid.UUID] = field(default_factory=dict)
    race_on_insert: bool = False

    async def find_by_external(self, source: str, external_id: str) -> uuid.UUID | None:
        for k, r in self.rows.items():
            if r.activity.source == source and r.activity.external_id == external_id:
                return k
        return None

    async def duplicate_candidates(
        self, sig: RideSignature
    ) -> list[tuple[uuid.UUID, RideSignature]]:
        return [(k, RideSignature.of(r.activity)) for k, r in self.rows.items()]

    async def add_canonical(
        self, activity: CanonicalActivity, fingerprint: str
    ) -> uuid.UUID | None:
        if self.race_on_insert:  # someone else inserted the same object meanwhile
            self.race_on_insert = False
            self.rows[uuid.uuid4()] = Stored(activity, fingerprint)
            return None
        key = uuid.uuid4()
        self.rows[key] = Stored(activity, fingerprint)
        return key

    async def find_dropped_duplicate(self, source: str, external_id: str) -> uuid.UUID | None:
        return self.dropped.get((source, external_id))


async def ingest(src: ActivitySource, ref: ActivityRef, mem: Memory) -> IngestResult:
    """Like the runner: run the pipeline, then record a dropped duplicate in the job."""
    res = await ingest_one(src, ref, mem, mem)
    if res.outcome is JobOutcome.DUPLICATE and res.activity_id is not None:
        mem.dropped[(ref.source.value, ref.external_id)] = res.activity_id
    return res


class StaticSource(ActivitySource):
    def __init__(self, source: Source, activity: CanonicalActivity | Exception) -> None:
        self.source = source
        self._activity = activity
        self.fetches = 0

    async def fetch(self, ref: ActivityRef) -> CanonicalActivity:
        self.fetches += 1
        if isinstance(self._activity, Exception):
            raise self._activity
        return self._activity


def _activity(source: Source, external_id: str, **kw) -> CanonicalActivity:  # type: ignore[no-untyped-def]
    return CanonicalActivity.build(
        source=source,
        external_id=external_id,
        start_time=kw.pop("start_time", START),
        coordinates=LOOP,
        distance_m=kw.pop("distance_m", 5000.0),
        **kw,
    )


def _ref(source: Source, external_id: str) -> ActivityRef:
    return ActivityRef(source=source, external_id=external_id)


async def test_new_activity_is_created() -> None:
    mem = Memory()
    act = _activity(Source.UPLOAD, "sha1")
    res = await ingest(StaticSource(Source.UPLOAD, act), _ref(Source.UPLOAD, "sha1"), mem)
    assert res.outcome is JobOutcome.CREATED
    stored = mem.rows[res.activity_id]  # type: ignore[index]
    assert stored.activity == act
    assert stored.fingerprint == RideSignature.of(act).fingerprint()


async def test_same_source_object_is_not_fetched_twice() -> None:
    mem = Memory()
    src = StaticSource(Source.STRAVA, _activity(Source.STRAVA, "1"))
    first = await ingest(src, _ref(Source.STRAVA, "1"), mem)
    second = await ingest(src, _ref(Source.STRAVA, "1"), mem)
    assert second.outcome is JobOutcome.ALREADY_IMPORTED
    assert second.activity_id == first.activity_id
    assert src.fetches == 1
    assert len(mem.rows) == 1


async def test_same_ride_from_second_source_is_dropped() -> None:
    mem = Memory()
    up = await ingest(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "sha")),
        _ref(Source.UPLOAD, "sha"),
        mem,
    )
    strava_copy = _activity(
        Source.STRAVA, "999", start_time=START + timedelta(seconds=3), distance_m=4960.0
    )
    res = await ingest(StaticSource(Source.STRAVA, strava_copy), _ref(Source.STRAVA, "999"), mem)
    assert res.outcome is JobOutcome.DUPLICATE
    assert res.activity_id == up.activity_id  # points at the ride that was kept
    assert len(mem.rows) == 1  # nothing stored for the copy


async def test_dropped_duplicate_is_not_fetched_again_on_resync() -> None:
    mem = Memory()
    await ingest(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "sha")),
        _ref(Source.UPLOAD, "sha"),
        mem,
    )
    strava = StaticSource(Source.STRAVA, _activity(Source.STRAVA, "999"))
    await ingest(strava, _ref(Source.STRAVA, "999"), mem)
    again = await ingest(strava, _ref(Source.STRAVA, "999"), mem)
    assert again.outcome is JobOutcome.DUPLICATE
    assert strava.fetches == 1
    assert len(mem.rows) == 1


async def test_same_route_ridden_again_later_is_stored() -> None:
    """Repeating a route is a new ride: it counts its km (the area union is unchanged)."""
    mem = Memory()
    await ingest(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "monday")),
        _ref(Source.UPLOAD, "monday"),
        mem,
    )
    next_week = _activity(Source.UPLOAD, "next-monday", start_time=START + timedelta(days=7))
    res = await ingest(
        StaticSource(Source.UPLOAD, next_week), _ref(Source.UPLOAD, "next-monday"), mem
    )
    assert res.outcome is JobOutcome.CREATED
    assert len(mem.rows) == 2
    assert sum(r.activity.distance_m for r in mem.rows.values()) == pytest.approx(10_000.0)


async def test_unsupported_activity_propagates_and_stores_nothing() -> None:
    mem = Memory()
    with pytest.raises(UnsupportedActivity):
        await ingest(
            StaticSource(Source.STRAVA, UnsupportedActivity("indoor")),
            _ref(Source.STRAVA, "1"),
            mem,
        )
    assert mem.rows == {}


async def test_concurrent_insert_race_resolves_to_already_imported() -> None:
    mem = Memory(race_on_insert=True)
    res = await ingest(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "sha")),
        _ref(Source.UPLOAD, "sha"),
        mem,
    )
    assert res.outcome is JobOutcome.ALREADY_IMPORTED
    assert res.activity_id is not None


async def test_garmin_stub_implements_the_interface_but_is_not_implemented() -> None:
    src = GarminSource()
    assert isinstance(src, ActivitySource)
    assert src.source is Source.GARMIN
    with pytest.raises(NotImplementedError):
        await ingest(src, _ref(Source.GARMIN, "g1"), Memory())
