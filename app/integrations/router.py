from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import CurrentUser, RedisDep, SessionDep, SettingsDep, SourcesDep
from app.core.security import InvalidTokenError, create_oauth_state, verify_oauth_state
from app.ingestion.adapters.registry import build_strava_client
from app.ingestion.adapters.strava.client import StravaAuthError
from app.ingestion.domain import Source, TransientSourceError
from app.ingestion.models import JobKind
from app.ingestion.queue import enqueue_ingestion
from app.ingestion.repository import IngestionJobRepository
from app.ingestion.schemas import IngestionJobRead
from app.integrations.service import AccountAlreadyLinked, ProviderConnectionRepository

router = APIRouter(prefix="/integrations", tags=["integrations"])


class ConnectionRead(BaseModel):
    provider: str
    provider_account_id: str
    connected_at: datetime
    last_synced_at: datetime | None


class AuthorizeUrl(BaseModel):
    url: str


class StravaExchange(BaseModel):
    code: str = Field(description="`code` query param Strava appended to the redirect URI")
    state: str = Field(description="`state` query param, echoed back unchanged")


class SyncRequest(BaseModel):
    after: datetime | None = Field(default=None, description="Only activities started after")
    limit: int = Field(default=30, ge=1, le=200)


def _require_strava(settings: SettingsDep) -> None:
    if not settings.strava_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Strava is not configured")


@router.get("", response_model=list[ConnectionRead])
async def list_connections(user: CurrentUser, session: SessionDep) -> list[ConnectionRead]:
    conns = await ProviderConnectionRepository(session, user.id).list_all()
    return [
        ConnectionRead(
            provider=c.provider,
            provider_account_id=c.provider_account_id,
            connected_at=c.created_at,
            last_synced_at=c.last_synced_at,
        )
        for c in conns
    ]


@router.get("/strava/authorize-url", response_model=AuthorizeUrl)
async def strava_authorize_url(
    user: CurrentUser, settings: SettingsDep, sources: SourcesDep
) -> AuthorizeUrl:
    """Step 1 of OAuth2: send the browser here. Strava redirects back to
    `STRAVA_REDIRECT_URI` (a frontend route) with `code` and `state`."""
    _require_strava(settings)
    client = build_strava_client(settings, sources.http)
    url = client.authorize_url(
        redirect_uri=settings.strava_redirect_uri,
        scope=settings.strava_scopes,
        state=create_oauth_state(settings, user.id, Source.STRAVA),
    )
    return AuthorizeUrl(url=url)


@router.post("/strava/exchange", response_model=ConnectionRead)
async def strava_exchange(
    body: StravaExchange,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    sources: SourcesDep,
) -> ConnectionRead:
    """Step 2 of OAuth2: the frontend posts the `code` + `state` it received."""
    _require_strava(settings)
    try:
        if verify_oauth_state(settings, body.state, Source.STRAVA) != user.id:
            raise InvalidTokenError("state belongs to another user")
    except InvalidTokenError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired OAuth state") from exc

    service = sources.strava_connections(session, user.id)
    try:
        conn = await service.connect(body.code)
    except AccountAlreadyLinked as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except StravaAuthError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except TransientSourceError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await session.commit()
    return ConnectionRead(
        provider=conn.provider,
        provider_account_id=conn.provider_account_id,
        connected_at=conn.created_at,
        last_synced_at=conn.last_synced_at,
    )


@router.post("/strava/sync", response_model=IngestionJobRead, status_code=status.HTTP_202_ACCEPTED)
async def strava_sync(
    user: CurrentUser,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    body: Annotated[SyncRequest | None, Body()] = None,
) -> IngestionJobRead:
    """Enqueue a sync of recent Strava rides. The sync job lists activities and enqueues one
    `provider_activity` job per new ride (the same job a Strava webhook will create)."""
    _require_strava(settings)
    if await ProviderConnectionRepository(session, user.id).get_for(Source.STRAVA) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Strava is not connected")
    req = body or SyncRequest()
    job = IngestionJobRepository(session, user.id).create(
        JobKind.PROVIDER_SYNC, Source.STRAVA, req.model_dump(mode="json")
    )
    await session.commit()
    await enqueue_ingestion(redis, job.id)
    return IngestionJobRead.model_validate(job)


@router.delete("/strava", status_code=status.HTTP_204_NO_CONTENT)
async def strava_disconnect(user: CurrentUser, session: SessionDep) -> None:
    """Forget the Strava link (tokens). Imported activities are kept."""
    conn = await ProviderConnectionRepository(session, user.id).get_for(Source.STRAVA)
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Strava is not connected")
    await session.delete(conn)
    await session.commit()
