"""The one interface every provider adapter implements.

An adapter instance is bound to a single user (it holds that user's credentials or blob
access), and its only job is translation: provider data in, `CanonicalActivity` out. It
never touches the activity tables; storage and dedup belong to the ingestion pipeline.

Two ways activities reach an adapter, both ending in `fetch()`:
- push: a file upload or provider webhook creates an `ActivityRef` directly;
- pull: `list_recent()` enumerates refs (Strava sync now, Garmin ping/pull later).
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime

from app.ingestion.domain import ActivityRef, CanonicalActivity, Source


class ActivitySource(ABC):
    source: Source

    @abstractmethod
    async def fetch(self, ref: ActivityRef) -> CanonicalActivity:
        """Fetch one activity and normalize it.

        Raises `UnsupportedActivity` for out-of-scope activities (indoor, non-ride, no GPS),
        `IngestionError` for permanent failures and `TransientSourceError` for retryable ones.
        """

    def list_recent(
        self, *, after: datetime | None = None, limit: int = 30
    ) -> AsyncIterator[ActivityRef]:
        """Enumerate the user's recent activities at the provider, newest first.

        Push-only sources (file uploads) do not support listing.
        """
        raise NotImplementedError(f"{self.source} does not support listing activities")
