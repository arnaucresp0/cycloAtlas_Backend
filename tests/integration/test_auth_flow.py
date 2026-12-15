"""Sessions, refresh-token rotation, reuse detection, logout and abuse protection.

The test client talks plain http, so its cookie jar never sends the Secure refresh cookie
by itself; tests read Set-Cookie and send the cookie explicitly, which also proves the
cookie is flagged Secure.
"""

import pytest

from tests.integration.conftest import Harness

pytestmark = pytest.mark.integration

COOKIE = "atlas_refresh"


def _cookie_value(set_cookie: str) -> str:
    return set_cookie.split(";", 1)[0].split("=", 1)[1]


def _bearer(r) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _refresh_with_cookie(h: Harness, value: str):  # type: ignore[no-untyped-def]
    return await h.client.post("/api/v1/auth/refresh", headers={"Cookie": f"{COOKIE}={value}"})


async def test_login_sets_hardened_refresh_cookie(harness: Harness) -> None:
    r = await harness.login(await harness.register())
    body = r.json()
    assert body["refresh_token"] is None  # never exposed to JavaScript in cookie mode
    sc = r.headers["set-cookie"].lower()
    for flag in ("httponly", "secure", "samesite=strict", "path=/api/v1/auth"):
        assert flag in sc
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_refresh_rotates_and_reuse_revokes_the_session(harness: Harness) -> None:
    h = harness
    login = await h.login(await h.register())
    first = _cookie_value(login.headers["set-cookie"])

    r = await _refresh_with_cookie(h, first)
    assert r.status_code == 200, r.text
    second = _cookie_value(r.headers["set-cookie"])
    assert second != first
    access = _bearer(r)
    assert (await h.client.get("/api/v1/users/me", headers=access)).status_code == 200

    # Replaying the already-used first token = theft signal -> whole session revoked.
    replay = await _refresh_with_cookie(h, first)
    assert replay.status_code == 401
    assert 'atlas_refresh=""' in replay.headers["set-cookie"]  # cookie cleared
    assert (await _refresh_with_cookie(h, second)).status_code == 401
    assert (await h.client.get("/api/v1/users/me", headers=access)).status_code == 401


async def test_body_transport_for_native_clients(harness: Harness) -> None:
    h = harness
    login = await h.login(await h.register(), transport="body")
    assert "set-cookie" not in login.headers
    token = login.json()["refresh_token"]
    r = await h.client.post("/api/v1/auth/refresh", json={"refresh_token": token})
    assert r.status_code == 200
    assert r.json()["refresh_token"] not in (None, token)


async def test_garbage_or_missing_refresh_token(harness: Harness) -> None:
    assert (await harness.client.post("/api/v1/auth/refresh")).status_code == 401
    r = await harness.client.post("/api/v1/auth/refresh", json={"refresh_token": "nope"})
    assert r.status_code == 401


async def test_logout_revokes_immediately(harness: Harness) -> None:
    h = harness
    login = await h.login(await h.register())
    access, refresh = _bearer(login), _cookie_value(login.headers["set-cookie"])
    r = await h.client.post("/api/v1/auth/logout", headers={"Cookie": f"{COOKIE}={refresh}"})
    assert r.status_code == 204
    # The access token has not expired yet, but its session is gone.
    assert (await h.client.get("/api/v1/users/me", headers=access)).status_code == 401
    assert (await _refresh_with_cookie(h, refresh)).status_code == 401


async def test_sessions_list_revoke_one_and_logout_all(harness: Harness) -> None:
    h = harness
    email = await h.register()
    laptop, phone = _bearer(await h.login(email)), _bearer(await h.login(email))

    sessions = (await h.client.get("/api/v1/auth/sessions", headers=laptop)).json()
    assert len(sessions) == 2
    assert sum(s["current"] for s in sessions) == 1
    phone_id = next(s["id"] for s in sessions if not s["current"])

    r = await h.client.delete(f"/api/v1/auth/sessions/{phone_id}", headers=laptop)
    assert r.status_code == 204
    assert (await h.client.get("/api/v1/users/me", headers=phone)).status_code == 401
    assert (await h.client.get("/api/v1/users/me", headers=laptop)).status_code == 200

    tablet = _bearer(await h.login(email))
    assert (await h.client.post("/api/v1/auth/logout-all", headers=laptop)).status_code == 204
    for device in (laptop, tablet):
        assert (await h.client.get("/api/v1/users/me", headers=device)).status_code == 401


async def test_cannot_revoke_another_users_session(harness: Harness) -> None:
    h = harness
    alice = _bearer(await h.login(await h.register()))
    bob = _bearer(await h.login(await h.register()))
    bob_session = (await h.client.get("/api/v1/auth/sessions", headers=bob)).json()[0]["id"]
    r = await h.client.delete(f"/api/v1/auth/sessions/{bob_session}", headers=alice)
    assert r.status_code == 404
    assert (await h.client.get("/api/v1/users/me", headers=bob)).status_code == 200


async def test_foreign_origin_is_rejected(harness: Harness) -> None:
    r = await harness.client.post(
        "/api/v1/auth/refresh", headers={"Origin": "https://evil.example"}
    )
    assert r.status_code == 403


async def test_login_is_rate_limited_per_email(harness: Harness) -> None:
    email = await harness.register()
    codes = [
        (
            await harness.client.post(
                "/api/v1/auth/login", json={"email": email, "password": "wrong-password"}
            )
        ).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [401] * 10
    assert codes[10] == 429
