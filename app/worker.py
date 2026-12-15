"""arq worker: runs ingestion (and, later, geospatial compute) jobs off the request path.

Run with:  arq app.worker.WorkerSettings
"""

import logging
import uuid
from typing import Any, ClassVar

import httpx
from arq import Retry, cron, func
from arq.connections import RedisSettings

from app.auth.sessions import purge_expired_unscoped
from app.core.config import get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.logging import configure_logging
from app.ingestion.adapters.registry import SourceFactory
from app.ingestion.blobstore import LocalBlobStore
from app.ingestion.queue import INGEST_TASK, enqueue_ingestion
from app.ingestion.repository import reset_stale_jobs_unscoped, stale_cutoffs
from app.ingestion.runner import RetryLater, RunnerDeps, run_job

log = logging.getLogger(__name__)
settings = get_settings()


async def startup(ctx: dict[str, Any]) -> None:
    configure_logging(settings.log_level)
    engine = create_engine(settings)
    http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
    ctx["engine"], ctx["http"] = engine, http
    ctx["deps"] = RunnerDeps(
        sessionmaker=create_sessionmaker(engine),
        sources=SourceFactory(settings, http, LocalBlobStore(settings.upload_dir)),
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


async def run_ingestion_job(ctx: dict[str, Any], job_id: str) -> None:
    try:
        children = await run_job(ctx["deps"], uuid.UUID(job_id))
    except RetryLater as exc:
        raise Retry(defer=exc.retry_after_s) from exc
    for child in children:
        await enqueue_ingestion(ctx["redis"], child)


async def requeue_stale_jobs(ctx: dict[str, Any]) -> None:
    """Safety net for a lost enqueue (DB commit succeeded, Redis push did not) or a worker
    that died mid-job. Job claiming is atomic, so a spurious re-enqueue is harmless."""
    deps: RunnerDeps = ctx["deps"]
    queued_before, running_before = stale_cutoffs(
        settings.stale_job_requeue_after_s, settings.worker_job_timeout_s
    )
    async with deps.sessionmaker() as session:
        ids = await reset_stale_jobs_unscoped(
            session, queued_before=queued_before, running_before=running_before
        )
        await session.commit()
    for job_id in ids:
        await enqueue_ingestion(ctx["redis"], job_id, dedupe=False)
    if ids:
        log.warning("re-enqueued %d stale ingestion jobs", len(ids))


async def purge_expired_sessions(ctx: dict[str, Any]) -> None:
    deps: RunnerDeps = ctx["deps"]
    async with deps.sessionmaker() as session:
        count = await purge_expired_unscoped(session)
    if count:
        log.info("purged %d ended auth sessions", count)


class WorkerSettings:
    functions: ClassVar = [func(run_ingestion_job, name=INGEST_TASK)]
    cron_jobs: ClassVar = [
        cron(requeue_stale_jobs, minute=set(range(0, 60, 5))),
        cron(purge_expired_sessions, hour=3, minute=17),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.worker_max_jobs
    job_timeout = settings.worker_job_timeout_s
    # Our own attempt counter (runner.MAX_ATTEMPTS) decides when to give up; keep arq's
    # higher so it never drops a job we still intend to retry.
    max_tries = 20
