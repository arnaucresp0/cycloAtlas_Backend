"""Imports every ORM model so `Base.metadata` is complete (used by Alembic)."""

from app.activities.models import Activity
from app.auth.models import AuthSession, RefreshToken
from app.core.db import Base
from app.ingestion.models import IngestionJob
from app.integrations.models import ProviderConnection
from app.users.models import User

__all__ = [
    "Activity",
    "AuthSession",
    "Base",
    "IngestionJob",
    "ProviderConnection",
    "RefreshToken",
    "User",
]
