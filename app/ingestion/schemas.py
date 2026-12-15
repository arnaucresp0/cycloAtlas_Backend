import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.pagination import Page
from app.ingestion.models import JobKind, JobOutcome, JobStatus


class IngestionJobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: JobKind
    source: str
    external_id: str | None
    status: JobStatus
    outcome: JobOutcome | None
    activity_id: uuid.UUID | None
    result: dict[str, Any] | None
    error: str | None
    attempts: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class UploadAccepted(BaseModel):
    jobs: list[IngestionJobRead] = Field(description="One ingestion job per uploaded file")


class IngestionJobPage(Page[IngestionJobRead]):
    pass
