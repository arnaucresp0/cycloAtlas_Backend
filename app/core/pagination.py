"""Keyset (cursor) pagination shared by all list endpoints.

Cursors are opaque to clients: base64 JSON of the sort key of the last item returned.
Keyset pagination stays fast and stable as tables grow and rows are inserted meanwhile,
which offset pagination does not.
"""

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import HTTPException, Query, status
from pydantic import BaseModel, Field

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to fetch the next page; null when there are no more items."
    )


class PageParams(BaseModel):
    limit: int
    cursor: tuple[datetime, uuid.UUID] | None


def encode_cursor(sort_value: datetime, row_id: uuid.UUID) -> str:
    raw = json.dumps([sort_value.isoformat(), str(row_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        ts, row_id = json.loads(base64.urlsafe_b64decode(padded))
        return datetime.fromisoformat(ts), uuid.UUID(row_id)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("invalid cursor") from exc


def page_params(
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query(description="Opaque cursor from `next_cursor`.")] = None,
) -> PageParams:
    """FastAPI dependency: validated `limit` + decoded `cursor`."""
    try:
        decoded = decode_cursor(cursor) if cursor else None
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from exc
    return PageParams(limit=limit, cursor=decoded)
