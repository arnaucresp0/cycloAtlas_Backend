from app.ingestion.adapters.base import ActivitySource
from app.ingestion.adapters.files.parsing import parse_activity_file
from app.ingestion.blobstore import BlobStore
from app.ingestion.domain import ActivityRef, CanonicalActivity, IngestionError, Source


class FileUploadSource(ActivitySource):
    """GPX / FIT files uploaded by the user. `external_id` is the SHA-256 of the file."""

    source = Source.UPLOAD

    def __init__(self, blobs: BlobStore) -> None:
        self._blobs = blobs

    async def fetch(self, ref: ActivityRef) -> CanonicalActivity:
        key = ref.hints.get("blob_key")
        if not isinstance(key, str):
            raise IngestionError("upload reference has no blob_key")
        try:
            data = await self._blobs.get(key)
        except FileNotFoundError as exc:
            raise IngestionError("uploaded file is no longer available") from exc
        return parse_activity_file(
            data, external_id=ref.external_id, filename=ref.hints.get("filename")
        )
