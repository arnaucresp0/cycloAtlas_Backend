"""Builds the right `ActivitySource` for a (source, user) pair.

This is the only place that knows the concrete adapter classes. Adding a provider means:
a new `Source` value, a new adapter module, and one branch here. No schema change.
"""

import uuid
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import TokenCipher
from app.ingestion.adapters.base import ActivitySource
from app.ingestion.adapters.files.source import FileUploadSource
from app.ingestion.adapters.garmin.source import GarminSource
from app.ingestion.adapters.strava.client import StravaClient
from app.ingestion.adapters.strava.source import StravaSource
from app.ingestion.blobstore import BlobStore
from app.ingestion.domain import Source
from app.integrations.service import ProviderConnectionRepository, StravaConnectionService


def build_strava_client(settings: Settings, http: httpx.AsyncClient) -> StravaClient:
    return StravaClient(
        http,
        client_id=settings.strava_client_id,
        client_secret=settings.strava_client_secret.get_secret_value(),
        api_base=settings.strava_api_base,
        oauth_base=settings.strava_oauth_base,
    )


@dataclass
class SourceFactory:
    settings: Settings
    http: httpx.AsyncClient
    blobs: BlobStore

    def strava_connections(
        self, session: AsyncSession, user_id: uuid.UUID
    ) -> StravaConnectionService:
        return StravaConnectionService(
            ProviderConnectionRepository(session, user_id),
            build_strava_client(self.settings, self.http),
            TokenCipher(self.settings.token_encryption_key.get_secret_value()),
        )

    def for_user(self, source: Source, session: AsyncSession, user_id: uuid.UUID) -> ActivitySource:
        match source:
            case Source.UPLOAD:
                return FileUploadSource(self.blobs)
            case Source.STRAVA:
                conns = self.strava_connections(session, user_id)
                return StravaSource(
                    build_strava_client(self.settings, self.http), conns.access_token
                )
            case Source.GARMIN:
                return GarminSource()
