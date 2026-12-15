"""Thin Strava HTTP client: OAuth2 + the few v3 API calls we need.

Maps HTTP failures onto the ingestion error taxonomy so the pipeline can decide whether
to retry (`TransientSourceError`) or fail permanently (`IngestionError`).
"""

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from app.ingestion.domain import IngestionError, TransientSourceError

STRAVA_RATE_WINDOW_S = 15 * 60


@dataclass(frozen=True, slots=True)
class StravaTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime
    athlete_id: str | None = None
    scope: str | None = None


class StravaAuthError(IngestionError):
    """The user's Strava authorization is missing, revoked or lacks a required scope."""


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    if resp.status_code == 429:
        # Strava limits reset on 15-minute wall-clock boundaries.
        retry = STRAVA_RATE_WINDOW_S - int(time.time()) % STRAVA_RATE_WINDOW_S + 5
        raise TransientSourceError("Strava rate limit reached", retry_after_s=retry)
    if resp.status_code >= 500:
        raise TransientSourceError(f"Strava server error {resp.status_code}")
    if resp.status_code in (401, 403):
        raise StravaAuthError("Strava authorization was revoked or lacks activity:read_all")
    if resp.status_code == 404:
        raise IngestionError("Strava activity not found (deleted or private)")
    raise IngestionError(f"Strava request failed with {resp.status_code}: {resp.text[:200]}")


class StravaClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        client_id: str,
        client_secret: str,
        api_base: str = "https://www.strava.com/api/v3",
        oauth_base: str = "https://www.strava.com/oauth",
    ) -> None:
        self._http = http
        self._client_id = client_id
        self._client_secret = client_secret
        self._api = api_base.rstrip("/")
        self._oauth = oauth_base.rstrip("/")

    # ------------------------------------------------------------------ OAuth2
    def authorize_url(self, *, redirect_uri: str, scope: str, state: str) -> str:
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "approval_prompt": "auto",
                "scope": scope,
                "state": state,
            }
        )
        return f"{self._oauth}/authorize?{query}"

    async def exchange_code(self, code: str) -> StravaTokens:
        return await self._token_request({"grant_type": "authorization_code", "code": code})

    async def refresh(self, refresh_token: str) -> StravaTokens:
        return await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

    async def _token_request(self, form: dict[str, str]) -> StravaTokens:
        body = {"client_id": self._client_id, "client_secret": self._client_secret, **form}
        resp = await self._request("POST", f"{self._oauth}/token", data=body)
        if resp.status_code in (400, 401):
            raise StravaAuthError("Strava rejected the authorization code / refresh token")
        _raise_for_status(resp)
        payload = resp.json()
        athlete = payload.get("athlete") or {}
        return StravaTokens(
            access_token=payload["access_token"],
            refresh_token=payload["refresh_token"],
            expires_at=datetime.fromtimestamp(int(payload["expires_at"]), tz=UTC),
            athlete_id=str(athlete["id"]) if "id" in athlete else None,
        )

    # ------------------------------------------------------------------ API
    async def get_json(self, access_token: str, path: str, **params: Any) -> Any:
        resp = await self._request(
            "GET",
            f"{self._api}{path}",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        _raise_for_status(resp)
        return resp.json()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            raise TransientSourceError(f"network error talking to Strava: {exc}") from exc
