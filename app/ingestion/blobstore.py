"""Storage for raw uploaded files, shared by the API (writer) and the worker (reader).

Originals are kept after import so activities can be re-processed later (e.g. when the
canonical model gains fields). Local disk now; an S3-compatible implementation can be
swapped in behind the same interface when the app goes public.
"""

import asyncio
import hashlib
from pathlib import Path
from typing import Protocol


class BlobStore(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str) -> bytes: ...


class LocalBlobStore:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError("blob key escapes the store root")
        return path

    async def put(self, key: str, data: bytes) -> None:
        path = self._path(key)

        def _write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(path)

        await asyncio.to_thread(_write)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._path(key).read_bytes)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload_blob_key(user_id: object, content_hash: str) -> str:
    return f"uploads/{user_id}/{content_hash}"
