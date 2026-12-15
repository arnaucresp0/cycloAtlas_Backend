from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request, Response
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
    auth_prefix = f"{settings.api_v1_prefix}/auth"

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "no-referrer")
        if settings.is_deployed:
            h.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        if request.url.path.startswith(auth_prefix):
            h["Cache-Control"] = "no-store"  # never cache responses carrying tokens
            h["Pragma"] = "no-cache"
        return response

    app.include_router(api_router, prefix=settings.api_v1_prefix)
    return app


app = create_app()
