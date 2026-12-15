import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import utcnow
from app.core.pagination import PageParams
from app.core.scoping import UserScopedRepository
from app.ingestion.domain import ActivityRef, Source
from app.ingestion.models import IngestionJob, JobKind, JobOutcome, JobStatus


class IngestionJobRepository(UserScopedRepository[IngestionJob]):
    model = IngestionJob

    def create(
        self,
        kind: JobKind,
        source: Source,
        payload: dict[str, object],
        external_id: str | None = None,
    ) -> IngestionJob:
        job = IngestionJob(
            id=uuid.uuid4(),
            user_id=self.user_id,
            kind=kind.value,
            source=source.value,
            external_id=external_id,
            status=JobStatus.QUEUED.value,
            payload=payload,
            attempts=0,
        )
        return self.add(job)

    def create_for_ref(self, kind: JobKind, ref: ActivityRef) -> IngestionJob:
        return self.create(kind, ref.source, ref.model_dump(mode="json"), ref.external_id)

    async def find_dropped_duplicate(self, source: str, external_id: str) -> uuid.UUID | None:
        """If this provider object was already dropped as a duplicate, the id of the
        activity it duplicates (None if that activity has since been deleted)."""
        stmt = (
            self.select(IngestionJob.activity_id)
            .where(
                IngestionJob.source == source,
                IngestionJob.external_id == external_id,
                IngestionJob.outcome == JobOutcome.DUPLICATE.value,
                IngestionJob.activity_id.is_not(None),
            )
            .limit(1)
        )
        found: uuid.UUID | None = (await self.session.execute(stmt)).scalar_one_or_none()
        return found

    async def list_page(self, page: PageParams) -> list[IngestionJob]:
        stmt = self.select().order_by(IngestionJob.created_at.desc(), IngestionJob.id.desc())
        if page.cursor is not None:
            stmt = stmt.where(
                tuple_(IngestionJob.created_at, IngestionJob.id) < tuple_(*page.cursor)
            )
        return list((await self.session.execute(stmt.limit(page.limit + 1))).scalars())


# ------------------------------------------------------------------ system (unscoped) access
async def claim_job_unscoped(session: AsyncSession, job_id: uuid.UUID) -> IngestionJob | None:
    """Atomically move a job queued -> running. None if it is not claimable (already
    running elsewhere, finished, or missing) which makes duplicate enqueues harmless."""
    stmt = (
        update(IngestionJob)
        .where(IngestionJob.id == job_id, IngestionJob.status == JobStatus.QUEUED.value)
        .values(
            status=JobStatus.RUNNING.value,
            started_at=utcnow(),
            attempts=IngestionJob.attempts + 1,
        )
        .returning(IngestionJob)
    )
    job: IngestionJob | None = (await session.execute(stmt)).scalar_one_or_none()
    return job


async def reset_stale_jobs_unscoped(
    session: AsyncSession, *, queued_before: datetime, running_before: datetime
) -> list[uuid.UUID]:
    """Find jobs that were never picked up (enqueue lost) or whose worker died mid-run,
    put them back to `queued` and return their ids for re-enqueueing."""
    stmt = select(IngestionJob.id).where(
        or_(
            (IngestionJob.status == JobStatus.QUEUED.value)
            & (IngestionJob.updated_at < queued_before),
            (IngestionJob.status == JobStatus.RUNNING.value)
            & (IngestionJob.started_at < running_before),
        )
    )
    ids = list((await session.execute(stmt.limit(500))).scalars())
    if ids:
        await session.execute(
            update(IngestionJob)
            .where(IngestionJob.id.in_(ids))
            .values(status=JobStatus.QUEUED.value, updated_at=utcnow())
        )
    return ids


def stale_cutoffs(requeue_after_s: int, job_timeout_s: int) -> tuple[datetime, datetime]:
    now = utcnow()
    return now - timedelta(seconds=requeue_after_s), now - timedelta(seconds=job_timeout_s * 2)
