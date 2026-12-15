import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status

from app.api.deps import CurrentUser, RedisDep, SessionDep, SettingsDep
from app.core.pagination import PageParams, encode_cursor, page_params
from app.ingestion.blobstore import BlobStore, sha256_hex, upload_blob_key
from app.ingestion.domain import ActivityRef, Source
from app.ingestion.models import JobKind
from app.ingestion.queue import enqueue_ingestion
from app.ingestion.repository import IngestionJobRepository
from app.ingestion.schemas import IngestionJobPage, IngestionJobRead, UploadAccepted

router = APIRouter(tags=["ingestion"])

MAX_FILES_PER_REQUEST = 100
_CHUNK = 1024 * 1024


def get_blob_store(request: Request) -> BlobStore:
    blobs: BlobStore = request.app.state.blobs
    return blobs


async def _read_capped(upload: UploadFile, limit: int) -> bytes:
    buf = bytearray()
    while chunk := await upload.read(_CHUNK):
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"{upload.filename}: file too large"
            )
    return bytes(buf)


@router.post(
    "/activities/uploads",
    response_model=UploadAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_activity_files(
    user: CurrentUser,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    blobs: Annotated[BlobStore, Depends(get_blob_store)],
    files: Annotated[list[UploadFile], File(description="GPX or FIT files (optionally .gz)")],
) -> UploadAccepted:
    """Store the files and enqueue one ingestion job each. Parsing, normalization and
    dedup happen in the worker; poll the returned jobs for the outcome."""
    if len(files) > MAX_FILES_PER_REQUEST:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"at most {MAX_FILES_PER_REQUEST} files per request"
        )
    repo = IngestionJobRepository(session, user.id)
    jobs = []
    for upload in files:
        data = await _read_capped(upload, settings.max_upload_bytes)
        if not data:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{upload.filename}: empty file")
        digest = sha256_hex(data)
        key = upload_blob_key(user.id, digest)
        await blobs.put(key, data)
        ref = ActivityRef(
            source=Source.UPLOAD,
            external_id=digest,
            hints={"blob_key": key, "filename": upload.filename},
        )
        jobs.append(repo.create_for_ref(JobKind.FILE_UPLOAD, ref))
    await session.commit()
    for job in jobs:
        await enqueue_ingestion(redis, job.id)
    return UploadAccepted(jobs=[IngestionJobRead.model_validate(j) for j in jobs])


@router.get("/ingestion-jobs", response_model=IngestionJobPage)
async def list_ingestion_jobs(
    user: CurrentUser,
    session: SessionDep,
    page: Annotated[PageParams, Depends(page_params)],
) -> IngestionJobPage:
    rows = await IngestionJobRepository(session, user.id).list_page(page)
    has_more = len(rows) > page.limit
    rows = rows[: page.limit]
    return IngestionJobPage(
        items=[IngestionJobRead.model_validate(r) for r in rows],
        next_cursor=encode_cursor(rows[-1].created_at, rows[-1].id) if has_more else None,
    )


@router.get("/ingestion-jobs/{job_id}", response_model=IngestionJobRead)
async def get_ingestion_job(
    job_id: uuid.UUID, user: CurrentUser, session: SessionDep
) -> IngestionJobRead:
    job = await IngestionJobRepository(session, user.id).get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ingestion job not found")
    return IngestionJobRead.model_validate(job)
