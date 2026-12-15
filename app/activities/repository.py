import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, tuple_
from sqlalchemy.exc import IntegrityError

from app.activities.models import Activity
from app.core.pagination import PageParams
from app.core.scoping import UserScopedRepository
from app.geo.tracks import to_ewkt
from app.ingestion.dedup import START_TIME_TOLERANCE, RideSignature
from app.ingestion.domain import CanonicalActivity


class ActivityRepository(UserScopedRepository[Activity]):
    model = Activity

    async def list_page(self, page: PageParams) -> list[Activity]:
        """Newest first, keyset-paginated on (start_time, id). Returns up to limit+1 rows."""
        stmt = self.select().order_by(Activity.start_time.desc(), Activity.id.desc())
        if page.cursor is not None:
            stmt = stmt.where(tuple_(Activity.start_time, Activity.id) < tuple_(*page.cursor))
        result = await self.session.execute(stmt.limit(page.limit + 1))
        return list(result.scalars())

    async def get_with_geojson(
        self, activity_id: uuid.UUID
    ) -> tuple[Activity, dict[str, Any]] | None:
        stmt = self.select(Activity, func.ST_AsGeoJSON(Activity.geom, 6)).where(
            Activity.id == activity_id
        )
        row = (await self.session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return row[0], json.loads(row[1])

    # ---------------------------------------------------- ingestion (ActivityStore protocol)
    async def find_by_external(self, source: str, external_id: str) -> uuid.UUID | None:
        stmt = self.select(Activity.id).where(
            Activity.source == source, Activity.external_id == external_id
        )
        found: uuid.UUID | None = (await self.session.execute(stmt)).scalar_one_or_none()
        return found

    async def duplicate_candidates(
        self, sig: RideSignature
    ) -> list[tuple[uuid.UUID, RideSignature]]:
        """Canonical (non-duplicate) activities that could be the same ride as `sig`."""
        window = START_TIME_TOLERANCE + timedelta(minutes=1)
        stmt = self.select(
            Activity.id,
            Activity.start_time,
            Activity.distance_m,
            func.ST_X(func.ST_StartPoint(Activity.geom)),
            func.ST_Y(func.ST_StartPoint(Activity.geom)),
            func.ST_X(func.ST_EndPoint(Activity.geom)),
            func.ST_Y(func.ST_EndPoint(Activity.geom)),
        ).where(
            Activity.duplicate_of_id.is_(None),
            or_(
                Activity.fingerprint == sig.fingerprint(),
                Activity.start_time.between(sig.start_time - window, sig.start_time + window),
            ),
        )
        rows = (await self.session.execute(stmt)).all()
        return [(r[0], RideSignature(r[1], r[2], (r[3], r[4]), (r[5], r[6]))) for r in rows]

    async def add_canonical(
        self, activity: CanonicalActivity, fingerprint: str, duplicate_of: uuid.UUID | None
    ) -> uuid.UUID | None:
        """Insert; returns None if (source, external_id) already exists (concurrent import)."""
        row = Activity(
            user_id=self.user_id,
            source=activity.source.value,
            external_id=activity.external_id,
            fingerprint=fingerprint,
            name=activity.name,
            sport_type=activity.sport_type,
            start_time=activity.start_time,
            elapsed_time_s=activity.elapsed_time_s,
            distance_m=activity.distance_m,
            geom=to_ewkt(activity.coordinates),
            duplicate_of_id=duplicate_of,
        )
        try:
            async with self.session.begin_nested():
                self.add(row)
        except IntegrityError:
            return None
        return row.id
