"""Source-agnostic ingestion: fetch via an adapter -> normalize -> dedup -> store.

Depends only on the `ActivitySource` interface and the `ActivityStore` protocol, so it is
unit-testable without a database or network and identical for every provider.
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
        self, activity: CanonicalActivity, fingerprint: str, duplicate_of: uuid.UUID | None
    ) -> uuid.UUID | None: ...


@dataclass(frozen=True, slots=True)
class IngestResult:
    outcome: JobOutcome
    activity_id: uuid.UUID | None
    duplicate_of: uuid.UUID | None = None


async def ingest_one(
    source: ActivitySource, ref: ActivityRef, store: ActivityStore
) -> IngestResult:
    """Import a single activity. `UnsupportedActivity` / `IngestionError` /
    `TransientSourceError` raised by the adapter propagate to the caller."""
    existing = await store.find_by_external(ref.source.value, ref.external_id)
    if existing is not None:
        return IngestResult(JobOutcome.ALREADY_IMPORTED, existing)

    activity = await source.fetch(ref)

    sig = RideSignature.of(activity)
    duplicate_of = find_duplicate(sig, await store.duplicate_candidates(sig))

    activity_id = await store.add_canonical(activity, sig.fingerprint(), duplicate_of)
    if activity_id is None:  # lost a race with a concurrent import of the same object
        existing = await store.find_by_external(activity.source.value, activity.external_id)
        return IngestResult(JobOutcome.ALREADY_IMPORTED, existing)

    outcome = JobOutcome.DUPLICATE if duplicate_of else JobOutcome.CREATED
    return IngestResult(outcome, activity_id, duplicate_of)
