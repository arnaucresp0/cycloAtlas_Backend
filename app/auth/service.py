from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import hash_password, password_needs_rehash, verify_password
from app.users.models import User

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256

_email_adapter: TypeAdapter[str] = TypeAdapter(EmailStr)


class RegistrationClosed(Exception):
    pass


class EmailTaken(Exception):
    pass


class InvalidCredentialsInput(ValueError):
    pass


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_new_credentials(email: str, password: str) -> str:
    """Same rules for the API and the CLI. Returns the normalized email."""
    try:
        _email_adapter.validate_python(email)
    except ValidationError as exc:
        raise InvalidCredentialsInput(f"invalid email address: {email!r}") from exc
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise InvalidCredentialsInput(
            f"password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters"
        )
    return normalize_email(email)


async def register(
    session: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    display_name: str | None,
) -> User:
    """Public self-registration. Closed unless REGISTRATION_OPEN=true: the owner account
    is created with `python -m app.cli create-user`, so a freshly deployed server has no
    window in which a stranger could claim it."""
    if not settings.registration_open:
        raise RegistrationClosed
    return await create_user(session, email=email, password=password, display_name=display_name)


async def create_user(
    session: AsyncSession, *, email: str, password: str, display_name: str | None
) -> User:
    email = validate_new_credentials(email, password)
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise EmailTaken from exc
    return user


async def set_password(session: AsyncSession, *, email: str, password: str) -> User | None:
    """Operator password reset. The caller must also revoke the user's sessions."""
    validate_new_credentials(email, password)
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None:
        return None
    user.password_hash = hash_password(password)
    await session.commit()
    return user


async def authenticate(session: AsyncSession, *, email: str, password: str) -> User | None:
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    ok = verify_password(password, user.password_hash if user else None)
    if user is None or not ok or not user.is_active:
        return None
    if password_needs_rehash(user.password_hash):  # transparently upgrade argon2 params
        user.password_hash = hash_password(password)
        await session.commit()
    return user
