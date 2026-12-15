from fastapi import APIRouter, HTTPException, status

from app.api.deps import SessionDep, SettingsDep
from app.auth import service
from app.auth.schemas import LoginRequest, RegisterRequest, TokenResponse
from app.core.security import create_access_token
from app.users.schemas import UserRead

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, session: SessionDep, settings: SettingsDep) -> UserRead:
    try:
        user = await service.register(
            session,
            settings,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
        )
    except service.RegistrationClosed as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Registration is closed") from exc
    except service.EmailTaken as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered") from exc
    return UserRead.model_validate(user)


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, session: SessionDep, settings: SettingsDep) -> TokenResponse:
    user = await service.authenticate(session, email=body.email, password=body.password)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    return TokenResponse(
        access_token=create_access_token(settings, user.id),
        expires_in=settings.access_token_ttl_minutes * 60,
    )
