"""Executes one `ingestion_job` row: claim -> dispatch by kind -> record the outcome.

Called by the arq worker task; contains no arq specifics so it can be driven directly in
tests. Error policy:
- `UnsupportedActivity`  -> succeeded / outcome=skipped (not an error, just out of scope)
- `IngestionError`       -> failed (permanent; retrying will not help)
- `TransientSourceError` -> back to queued and `RetryLater` raised, until MAX_ATTEMPTS
- anything else          -> failed with a generic message; logged with traceback
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.repository import ActivityRepository
from app.core.db import utcnow
from app.ingestion.adapters.registry import SourceFactory
from app.ingestion.domain import (
    ActivityRef,
    IngestionError,
    Source,
    TransientSourceError,
    UnsupportedActivity,
)
from app.ingestion.models import IngestionJob, JobKind, JobOutcome, JobStatus
from app.ingestion.pipeline import ingest_one
from app.ingestion.repository import IngestionJobRepository, claim_job_unscoped
from app.integrations.service import ProviderConnectionRepository

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6


class RetryLater(Exception):
    def __init__(self, retry_after_s: int) -> None:
        super().__init__(f"retry in {retry_after_s}s")
        self.retry_after_s = retry_after_s


@dataclass
class RunnerDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    sources: SourceFactory


async def run_job(deps: RunnerDeps, job_id: uuid.UUID) -> list[uuid.UUID]:
    """Run a job. Returns ids of follow-up jobs it created (already committed), which the
    caller must enqueue."""
    async with deps.sessionmaker() as session:
        job = await claim_job_unscoped(session, job_id)
        await session.commit()
        if job is None:
            log.info("job %s not claimable (missing, running or finished)", job_id)
            return []

        user_id, kind, attempts = job.user_id, JobKind(job.kind), job.attempts
        source, payload = Source(job.source), dict(job.payload)
        children: list[uuid.UUID] = []
        try:
            if kind is JobKind.PROVIDER_SYNC:
                result, children = await _sync(deps, session, user_id, source, payload)
                values: dict[str, Any] = {"outcome": JobOutcome.SYNCED, "result": result}
            else:
                ref = ActivityRef.model_validate(payload)
                adapter = deps.sources.for_user(ref.source, session, user_id)
                res = await ingest_one(adapter, ref, ActivityRepository(session, user_id))
                values = {
                    "outcome": res.outcome,
                    "activity_id": res.activity_id,
                    "result": {"duplicate_of": str(res.duplicate_of) if res.duplicate_of else None},
                }
            # Commits the activity / child jobs and the job status in one transaction.
            await _finish(session, job_id, JobStatus.SUCCEEDED, keep_work=True, **values)
        except UnsupportedActivity as exc:
            await _finish(
                session, job_id, JobStatus.SUCCEEDED, outcome=JobOutcome.SKIPPED, error=str(exc)
            )
        except IngestionError as exc:
            await _finish(session, job_id, JobStatus.FAILED, error=str(exc))
        except NotImplementedError as exc:
            await _finish(session, job_id, JobStatus.FAILED, error=str(exc))
        except TransientSourceError as exc:
            if attempts >= MAX_ATTEMPTS:
                await _finish(
                    session,
                    job_id,
                    JobStatus.FAILED,
                    error=f"gave up after {attempts} attempts: {exc}",
                )
            else:
                await _finish(session, job_id, JobStatus.QUEUED, error=str(exc), finished=False)
                raise RetryLater(exc.retry_after_s) from exc
        except Exception:
            log.exception("ingestion job %s crashed", job_id)
            await _finish(session, job_id, JobStatus.FAILED, error="internal error")
        return children


async def _finish(
    session: AsyncSession,
    job_id: uuid.UUID,
    status: JobStatus,
    *,
    finished: bool = True,
    keep_work: bool = False,
    **values: Any,
) -> None:
    if keep_work:
        values.setdefault("error", None)
    else:
        await session.rollback()  # discard partial work of the failed step
    await session.execute(
        update(IngestionJob)
        .where(IngestionJob.id == job_id)
        .values(status=status.value, finished_at=utcnow() if finished else None, **values)
    )
    await session.commit()


async def _sync(
    deps: RunnerDeps,
    session: AsyncSession,
    user_id: uuid.UUID,
    source: Source,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[uuid.UUID]]:
    """List recent activities at the provider and create one provider_activity job each."""
    adapter = deps.sources.for_user(source, session, user_id)
    activities = ActivityRepository(session, user_id)
    jobs = IngestionJobRepository(session, user_id)

    after = datetime.fromisoformat(payload["after"]) if payload.get("after") else None
    found = already = 0
    children: list[uuid.UUID] = []
    async for ref in adapter.list_recent(after=after, limit=int(payload.get("limit", 30))):
        found += 1
        if await activities.find_by_external(ref.source.value, ref.external_id):
            already += 1
            continue
        children.append(jobs.create_for_ref(JobKind.PROVIDER_ACTIVITY, ref).id)

    conn = await ProviderConnectionRepository(session, user_id).get_for(source)
    if conn is not None:
        conn.last_synced_at = utcnow()
    result = {
        "found": found,
        "already_imported": already,
        "queued": len(children),
        "job_ids": [str(c) for c in children],
    }
    return result, children
