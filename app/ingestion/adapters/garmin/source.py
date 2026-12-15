"""Garmin Connect adapter — STUB.

Implements the `ActivitySource` interface so it can be registered and wired into the
pipeline; the provider calls are not implemented yet.

Plan for filling it in:
- Garmin's Activity API is ping/pull: Garmin POSTs a ping (or the activity file URL, in
  "push" mode) to our webhook; the webhook creates `ActivityRef(source=GARMIN,
  external_id=<summaryId>, hints={"callback_url": ...})` and enqueues the *same*
  `provider_activity` ingestion job used by Strava.
- `fetch()` downloads the activity FIT file from the callback URL with the user's OAuth
  credentials and reuses `parse_fit()` from the file adapter, then overrides `source` and
  `external_id` on the result.
- Credentials: `GARMIN_CONSUMER_KEY` / `GARMIN_CONSUMER_SECRET` in settings, per-user
  tokens in `provider_connection` (provider="garmin"), exactly like Strava.
"""

from collections.abc import AsyncIterator
from datetime import datetime

from app.ingestion.adapters.base import ActivitySource
from app.ingestion.domain import ActivityRef, CanonicalActivity, Source


class GarminSource(ActivitySource):
    source = Source.GARMIN

    async def fetch(self, ref: ActivityRef) -> CanonicalActivity:
        raise NotImplementedError("Garmin adapter is not implemented yet")

    def list_recent(
        self, *, after: datetime | None = None, limit: int = 30
    ) -> AsyncIterator[ActivityRef]:
        raise NotImplementedError("Garmin adapter is not implemented yet")
