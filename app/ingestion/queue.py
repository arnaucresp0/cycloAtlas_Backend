"""Enqueueing ingestion jobs. Any producer (upload endpoint, Strava sync, a future Strava
webhook or Garmin ping handler) creates an `ingestion_job` row, commits, then calls
`enqueue_ingestion`. The DB row is the source of truth; the queue only carries its id."""

import uuid

from arq.connections import ArqRedis

INGEST_TASK = "run_ingestion_job"


async def enqueue_ingestion(redis: ArqRedis, job_id: uuid.UUID, *, dedupe: bool = True) -> None:
    await redis.enqueue_job(
        INGEST_TASK, str(job_id), _job_id=f"ingest:{job_id}" if dedupe else None
    )
