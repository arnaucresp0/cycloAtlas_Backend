"""The source-agnostic pipeline: normalize -> dedup -> store, with an in-memory store."""

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from app.ingestion.adapters.base import ActivitySource
from app.ingestion.adapters.garmin.source import GarminSource
from app.ingestion.dedup import RideSignature
from app.ingestion.domain import ActivityRef, CanonicalActivity, Source, UnsupportedActivity
from app.ingestion.models import JobOutcome
from app.ingestion.pipeline import ingest_one
from tests.fixtures.builders import LOOP, START


@dataclass
class Stored:
    activity: CanonicalActivity
    fingerprint: str
    duplicate_of: uuid.UUID | None


@dataclass
class MemoryStore:
    rows: dict[uuid.UUID, Stored] = field(default_factory=dict)
    race_on_insert: bool = False

    async def find_by_external(self, source: str, external_id: str) -> uuid.UUID | None:
        for k, r in self.rows.items():
            if r.activity.source == source and r.activity.external_id == external_id:
                return k
        return None

    async def duplicate_candidates(
        self, sig: RideSignature
    ) -> list[tuple[uuid.UUID, RideSignature]]:
        return [
            (k, RideSignature.of(r.activity))
            for k, r in self.rows.items()
            if r.duplicate_of is None
        ]

    async def add_canonical(
        self, activity: CanonicalActivity, fingerprint: str, duplicate_of: uuid.UUID | None
    ) -> uuid.UUID | None:
        if self.race_on_insert:  # someone else inserted the same object meanwhile
            self.race_on_insert = False
            self.rows[uuid.uuid4()] = Stored(activity, fingerprint, None)
            return None
        key = uuid.uuid4()
        self.rows[key] = Stored(activity, fingerprint, duplicate_of)
        return key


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
    store = MemoryStore()
    act = _activity(Source.UPLOAD, "sha1")
    res = await ingest_one(StaticSource(Source.UPLOAD, act), _ref(Source.UPLOAD, "sha1"), store)
    assert res.outcome is JobOutcome.CREATED
    stored = store.rows[res.activity_id]  # type: ignore[index]
    assert stored.activity == act
    assert stored.fingerprint == RideSignature.of(act).fingerprint()
    assert stored.duplicate_of is None


async def test_same_source_object_is_not_fetched_twice() -> None:
    store = MemoryStore()
    src = StaticSource(Source.STRAVA, _activity(Source.STRAVA, "1"))
    first = await ingest_one(src, _ref(Source.STRAVA, "1"), store)
    second = await ingest_one(src, _ref(Source.STRAVA, "1"), store)
    assert second.outcome is JobOutcome.ALREADY_IMPORTED
    assert second.activity_id == first.activity_id
    assert src.fetches == 1
    assert len(store.rows) == 1


async def test_same_ride_from_second_source_is_flagged_duplicate() -> None:
    store = MemoryStore()
    up = await ingest_one(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "sha")),
        _ref(Source.UPLOAD, "sha"),
        store,
    )
    strava_copy = _activity(
        Source.STRAVA, "999", start_time=START + timedelta(seconds=3), distance_m=4960.0
    )
    res = await ingest_one(
        StaticSource(Source.STRAVA, strava_copy), _ref(Source.STRAVA, "999"), store
    )
    assert res.outcome is JobOutcome.DUPLICATE
    assert res.duplicate_of == up.activity_id
    # Stored (provenance + re-sync short-circuit) but excluded from stats via duplicate_of.
    assert store.rows[res.activity_id].duplicate_of == up.activity_id  # type: ignore[index]


async def test_unsupported_activity_propagates_and_stores_nothing() -> None:
    store = MemoryStore()
    with pytest.raises(UnsupportedActivity):
        await ingest_one(
            StaticSource(Source.STRAVA, UnsupportedActivity("indoor")),
            _ref(Source.STRAVA, "1"),
            store,
        )
    assert store.rows == {}


async def test_concurrent_insert_race_resolves_to_already_imported() -> None:
    store = MemoryStore(race_on_insert=True)
    res = await ingest_one(
        StaticSource(Source.UPLOAD, _activity(Source.UPLOAD, "sha")),
        _ref(Source.UPLOAD, "sha"),
        store,
    )
    assert res.outcome is JobOutcome.ALREADY_IMPORTED
    assert res.activity_id is not None


async def test_garmin_stub_implements_the_interface_but_is_not_implemented() -> None:
    src = GarminSource()
    assert isinstance(src, ActivitySource)
    assert src.source is Source.GARMIN
    with pytest.raises(NotImplementedError):
        await ingest_one(src, _ref(Source.GARMIN, "g1"), MemoryStore())
