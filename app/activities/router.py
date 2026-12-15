import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.activities.repository import ActivityRepository
from app.activities.schemas import (
    ActivityFeature,
    ActivityPage,
    ActivitySummary,
    LineStringGeometry,
)
from app.api.deps import CurrentUser, SessionDep
from app.core.pagination import PageParams, encode_cursor, page_params

router = APIRouter(prefix="/activities", tags=["activities"])


@router.get("", response_model=ActivityPage)
async def list_activities(
    user: CurrentUser,
    session: SessionDep,
    page: Annotated[PageParams, Depends(page_params)],
) -> ActivityPage:
    """The current user's activities, newest first."""
    rows = await ActivityRepository(session, user.id).list_page(page)
    has_more = len(rows) > page.limit
    rows = rows[: page.limit]
    return ActivityPage(
        items=[ActivitySummary.model_validate(r) for r in rows],
        next_cursor=encode_cursor(rows[-1].start_time, rows[-1].id) if has_more else None,
    )


@router.get("/{activity_id}", response_model=ActivityFeature)
async def get_activity(
    activity_id: uuid.UUID, user: CurrentUser, session: SessionDep
) -> ActivityFeature:
    """One activity as a GeoJSON Feature with a LineString geometry."""
    found = await ActivityRepository(session, user.id).get_with_geojson(activity_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    activity, geometry = found
    return ActivityFeature(
        id=activity.id,
        geometry=LineStringGeometry.model_validate(geometry),
        properties=ActivitySummary.model_validate(activity),
    )
