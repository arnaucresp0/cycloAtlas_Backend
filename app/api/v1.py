from fastapi import APIRouter

from app.activities.router import router as activities_router
from app.api.health import router as health_router
from app.auth.router import router as auth_router
from app.ingestion.router import router as ingestion_router
from app.integrations.router import router as integrations_router
from app.users.router import router as users_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(users_router)
# ingestion before activities so POST /activities/uploads is matched before /{activity_id}
api_router.include_router(ingestion_router)
api_router.include_router(activities_router)
api_router.include_router(integrations_router)
