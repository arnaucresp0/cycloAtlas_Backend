from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute

from app.api.v1 import api_router
from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.logging import configure_logging
from app.ingestion.adapters.registry import SourceFactory
from app.ingestion.blobstore import LocalBlobStore


def _operation_id(route: APIRoute) -> str:
    """Stable, readable operationIds (e.g. `activities_list_activities`) for client codegen."""
    tag = route.tags[0] if route.tags else "default"
    return f"{tag}_{route.name}"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
        redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        blobs = LocalBlobStore(settings.upload_dir)
        app.state.sessionmaker = create_sessionmaker(engine)
        app.state.redis = redis
        app.state.blobs = blobs
        app.state.sources = SourceFactory(settings, http, blobs)
        try:
            yield
        finally:
            await redis.aclose()
            await http.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Cycling Atlas API",
        version="0.1.0",
        openapi_url=f"{settings.api_v1_prefix}/openapi.json",
        docs_url=f"{settings.api_v1_prefix}/docs",
        redoc_url=None,
        generate_unique_id_function=_operation_id,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    return app


app = create_app()
