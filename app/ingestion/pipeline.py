"""Source-agnostic ingestion: fetch via an adapter -> normalize -> dedup -> store.

Depends only on the `ActivitySource` interface and the `ActivityStore` /
`DuplicateLedger` protocols, so it is unit-testable without a database or network and
identical for every provider.

Dedup policy: a ride that is the same physical ride as an already-stored activity (e.g.
the Strava copy of an uploaded FIT file) is dropped, not stored. The job records which
activity it duplicated, so later re-syncs skip it without calling the provider again.
The same route ridden at another time is a different ride: it is stored and adds its
distance (coverage area is a union, so it does not grow).
"""

import uuid
from dataclasses import dataclass
from typing import Protocol

from app.ingestion.adapters.base import ActivitySource
from app.ingestion.dedup import RideSignature, find_duplicate
from app.ingestion.domain import ActivityRef, CanonicalActivity
from app.ingestion.models import JobOutcome


class ActivityStore(Protocol):
    """Per-user activity storage, as needed by ingestion (see ActivityRepository)."""

    async def find_by_external(self, source: str, external_id: str) -> uuid.UUID | None: ...

    async def duplicate_candidates(
        self, sig: RideSignature
    ) -> list[tuple[uuid.UUID, RideSignature]]: ...

    async def add_canonical(
        self, activity: CanonicalActivity, fingerprint: str
    ) -> uuid.UUID | None: ...


class DuplicateLedger(Protocol):
    """Memory of provider objects already dropped as duplicates (see IngestionJobRepository)."""

    async def find_dropped_duplicate(self, source: str, external_id: str) -> uuid.UUID | None: ...


@dataclass(frozen=True, slots=True)
class IngestResult:
    outcome: JobOutcome
    # created / already_imported: the stored activity; duplicate: the one it duplicates.
    activity_id: uuid.UUID | None


async def ingest_one(
    source: ActivitySource, ref: ActivityRef, store: ActivityStore, ledger: DuplicateLedger
) -> IngestResult:
    """Import a single activity. `UnsupportedActivity` / `IngestionError` /
    `TransientSourceError` raised by the adapter propagate to the caller."""
    existing = await store.find_by_external(ref.source.value, ref.external_id)
    if existing is not None:
        return IngestResult(JobOutcome.ALREADY_IMPORTED, existing)
    kept = await ledger.find_dropped_duplicate(ref.source.value, ref.external_id)
    if kept is not None:
        return IngestResult(JobOutcome.DUPLICATE, kept)

    activity = await source.fetch(ref)

    sig = RideSignature.of(activity)
    duplicate_of = find_duplicate(sig, await store.duplicate_candidates(sig))
    if duplicate_of is not None:
        return IngestResult(JobOutcome.DUPLICATE, duplicate_of)

    activity_id = await store.add_canonical(activity, sig.fingerprint())
    if activity_id is None:  # lost a race with a concurrent import of the same object
        existing = await store.find_by_external(activity.source.value, activity.external_id)
        return IngestResult(JobOutcome.ALREADY_IMPORTED, existing)
    return IngestResult(JobOutcome.CREATED, activity_id)
