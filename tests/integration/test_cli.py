import uuid

import pytest

from app import cli
from app.core.config import Settings
from tests.integration.conftest import Harness

pytestmark = pytest.mark.integration


@pytest.fixture
def cli_db(monkeypatch: pytest.MonkeyPatch, migrated_db: str) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(database_url=migrated_db))


async def _login(h: Harness, email: str, password: str):  # type: ignore[no-untyped-def]
    return await h.client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password, "refresh_token_transport": "body"},
    )


@pytest.mark.usefixtures("cli_db")
async def test_create_user_then_login(harness: Harness) -> None:
    email = f"owner-{uuid.uuid4().hex[:8]}@example.com"
    msg = await cli._create_user(email.upper(), "owner-password-1", "Owner")
    assert email in msg
    assert (await _login(harness, email, "owner-password-1")).status_code == 200

    with pytest.raises(cli.CliError, match="already exists"):
        await cli._create_user(email, "owner-password-1", None)


@pytest.mark.usefixtures("cli_db")
async def test_reset_password_signs_out_everywhere(harness: Harness) -> None:
    email = f"owner-{uuid.uuid4().hex[:8]}@example.com"
    await cli._create_user(email, "old-password-1", None)
    login = await _login(harness, email, "old-password-1")
    access = {"Authorization": f"Bearer {login.json()['access_token']}"}

    await cli._reset_password(email, "new-password-1")

    assert (await harness.client.get("/api/v1/users/me", headers=access)).status_code == 401
    r = await harness.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login.json()["refresh_token"]}
    )
    assert r.status_code == 401
    assert (await _login(harness, email, "old-password-1")).status_code == 401
    assert (await _login(harness, email, "new-password-1")).status_code == 200

    with pytest.raises(cli.CliError, match="no user"):
        await cli._reset_password("nobody@example.com", "new-password-1")
