import uuid
from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.activities.models import Activity
from app.activities.repository import ActivityRepository
from app.core.pagination import PageParams
from app.ingestion.repository import IngestionJobRepository


def _sql(stmt) -> str:  # type: ignore[no-untyped-def]
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_every_select_is_filtered_by_owner() -> None:
    uid = uuid.uuid4()
    repo = ActivityRepository(MagicMock(), uid)
    for stmt in (repo.select(), repo.select(Activity.id)):
        sql = _sql(stmt)
        assert "activity.user_id = " in sql
        assert uid.hex in sql.replace("-", "")


def test_jobs_repository_is_scoped_too() -> None:
    uid = uuid.uuid4()
    assert "ingestion_job.user_id = " in _sql(IngestionJobRepository(MagicMock(), uid).select())


def test_cannot_write_another_users_row() -> None:
    repo = ActivityRepository(MagicMock(), uuid.uuid4())
    with pytest.raises(PermissionError):
        repo.add(Activity(user_id=uuid.uuid4()))


def test_page_params_type() -> None:
    assert PageParams(limit=10, cursor=None).limit == 10
