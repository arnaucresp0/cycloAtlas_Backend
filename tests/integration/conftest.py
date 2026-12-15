"""Integration tests against a real PostGIS. Skipped unless TEST_DATABASE_URL is set, e.g.

    docker compose up -d postgis
    TEST_DATABASE_URL=postgresql+asyncpg://atlas:atlas@localhost:5432/atlas_test \
        pytest -m integration

The database is wiped (schema dropped and re-migrated) at the start of the session.
Redis is replaced by a fake that records enqueued job ids; tests run the worker's
`run_job` directly, so the whole API -> job -> worker -> DB path is exercised.
"""

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.ingestion.adapters.registry import SourceFactory
from app.ingestion.blobstore import LocalBlobStore
from app.ingestion.runner import RunnerDeps, run_job
from app.main import create_app

DB_URL = os.environ.get("TEST_DATABASE_URL")
PASSWORD = "long-enough-pw"
ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.integration


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if DB_URL:
        return
    skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def migrated_db() -> str:
    assert DB_URL
    import asyncio

    async def reset() -> None:
        engine = create_async_engine(DB_URL)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(reset())
    subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-m", "alembic", "-x", f"db_url={DB_URL}", "upgrade", "head"],
        cwd=ROOT,
        check=True,
    )
    return DB_URL


class FakeRedis:
    def __init__(self) -> None:
        self.enqueued: list[str] = []
        self.counters: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """Rate-limiter script: INCR (TTL is irrelevant within one test)."""
        self.counters[args[0]] = self.counters.get(args[0], 0) + 1
        return self.counters[args[0]]

    async def enqueue_job(self, name: str, job_id: str, **_: Any) -> None:
        self.enqueued.append(job_id)

    async def ping(self) -> bool:
        return True


class Harness:
    def __init__(
        self, client: httpx.AsyncClient, deps: RunnerDeps, redis: FakeRedis, upload_dir: Path
    ) -> None:
        self.client = client
        self.deps = deps
        self.redis = redis
        self.upload_dir = upload_dir

    def stored_upload_files(self) -> list[Path]:
        return [p for p in self.upload_dir.rglob("*") if p.is_file()]

    async def drain_queue(self) -> None:
        """Run every enqueued job (and the jobs they enqueue) like the worker would."""
        while self.redis.enqueued:
            job_id = uuid.UUID(self.redis.enqueued.pop(0))
            for child in await run_job(self.deps, job_id):
                self.redis.enqueued.append(str(child))

    async def register(self, email: str | None = None) -> str:
        email = email or f"{uuid.uuid4().hex[:10]}@example.com"
        r = await self.client.post(
            "/api/v1/auth/register", json={"email": email, "password": PASSWORD}
        )
        assert r.status_code == 201, r.text
        return email

    async def login(self, email: str, transport: str = "cookie") -> httpx.Response:
        r = await self.client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": PASSWORD, "refresh_token_transport": transport},
        )
        assert r.status_code == 200, r.text
        return r

    async def register_and_login(self, email: str | None = None) -> dict[str, str]:
        r = await self.login(await self.register(email))
        return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
async def harness(migrated_db: str, tmp_path: Path) -> AsyncIterator[Harness]:
    settings = Settings(
        database_url=migrated_db,
        registration_open=True,
        upload_dir=tmp_path,
        token_encryption_key=Fernet.generate_key().decode(),  # type: ignore[arg-type]
        environment="test",
    )
    engine = create_async_engine(migrated_db)
    maker = create_sessionmaker(engine)
    redis = FakeRedis()
    blobs = LocalBlobStore(tmp_path)
    async with httpx.AsyncClient() as http:
        sources = SourceFactory(settings, http, blobs)
        app = create_app(settings)
        # ASGITransport does not run the lifespan; wire state directly.
        app.state.sessionmaker = maker
        app.state.redis = redis
        app.state.blobs = blobs
        app.state.sources = sources
        from app.core.config import get_settings

        app.dependency_overrides[get_settings] = lambda: settings
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            deps = RunnerDeps(sessionmaker=maker, sources=sources)
            yield Harness(client, deps, redis, tmp_path)
    await engine.dispose()
