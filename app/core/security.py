"""Password hashing, JWT issuing/verification, refresh tokens and at-rest encryption."""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings

_hasher = PasswordHasher()

# A real argon2 hash of a random value, verified against when the user does not exist so
# login timing does not reveal which emails are registered.
_DUMMY_HASH = _hasher.hash(uuid.uuid4().hex)


class InvalidTokenError(Exception):
    pass


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    """True when the hash uses outdated argon2 parameters (re-hash on next login)."""
    return _hasher.check_needs_rehash(password_hash)


def _encode(settings: Settings, claims: dict[str, Any], ttl: timedelta) -> str:
    now = datetime.now(UTC)
    payload = {"iss": settings.jwt_issuer, "iat": now, "exp": now + ttl, **claims}
    return jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm
    )


def _decode(settings: Settings, token: str, expected_type: str) -> dict[str, Any]:
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "typ"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(str(exc)) from exc
    if claims.get("typ") != expected_type:
        raise InvalidTokenError("wrong token type")
    return claims


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: uuid.UUID
    session_id: uuid.UUID


def create_access_token(settings: Settings, user_id: uuid.UUID, session_id: uuid.UUID) -> str:
    """Access JWT bound to a login session (`sid`), so revoking the session revokes it."""
    return _encode(
        settings,
        {"sub": str(user_id), "sid": str(session_id), "typ": "access"},
        timedelta(minutes=settings.access_token_ttl_minutes),
    )


def decode_access_token(settings: Settings, token: str) -> AccessClaims:
    claims = _decode(settings, token, "access")
    try:
        return AccessClaims(uuid.UUID(claims["sub"]), uuid.UUID(claims["sid"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise InvalidTokenError("bad subject or session") from exc


def new_refresh_token() -> str:
    """Opaque 256-bit random refresh token. Only its hash is ever stored."""
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> str:
    # A fast hash is enough: the input has 256 bits of entropy, so it cannot be brute-forced
    # (unlike passwords, which need argon2).
    return hashlib.sha256(token.encode()).hexdigest()


def create_oauth_state(settings: Settings, user_id: uuid.UUID, provider: str) -> str:
    """Signed, short-lived OAuth `state` binding the consent flow to the user who started it."""
    return _encode(
        settings,
        {"sub": str(user_id), "typ": f"oauth_state:{provider}", "nonce": uuid.uuid4().hex},
        timedelta(minutes=15),
    )


def verify_oauth_state(settings: Settings, state: str, provider: str) -> uuid.UUID:
    claims = _decode(settings, state, f"oauth_state:{provider}")
    return uuid.UUID(claims["sub"])


class TokenCipher:
    """Encrypts provider access/refresh tokens before they are stored in the database."""

    def __init__(self, key: str) -> None:
        if not key:
            raise RuntimeError(
                "TOKEN_ENCRYPTION_KEY is not set; it is required to store provider tokens."
            )
        self._fernet = Fernet(key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise RuntimeError("could not decrypt provider token (key rotated?)") from exc
