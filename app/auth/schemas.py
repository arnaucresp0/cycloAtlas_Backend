import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field

from app.auth.service import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH

RefreshTransport = Literal["cookie", "body"]


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    display_name: str | None = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)
    refresh_token_transport: RefreshTransport = Field(
        default="cookie",
        description=(
            "`cookie` (browsers, recommended): the refresh token is set as an httpOnly "
            "cookie that JavaScript cannot read. `body`: returned in the response, for "
            "native/mobile clients that keep it in secure OS storage."
        ),
    )


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(
        default=None,
        max_length=128,
        description="Only for the `body` transport; browsers send the cookie instead.",
    )


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int = Field(description="Seconds until the access token expires")
    refresh_token: str | None = Field(
        default=None, description="Present only with the `body` transport"
    )
    refresh_expires_at: datetime = Field(description="When the refresh token expires")


class SessionRead(BaseModel):
    id: uuid.UUID
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    user_agent: str | None
    ip: str | None
    current: bool = Field(description="The session making this request")
