import uuid
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.pagination import decode_cursor, encode_cursor
from app.core.security import (
    AccessClaims,
    InvalidTokenError,
    TokenCipher,
    create_access_token,
    create_oauth_state,
    decode_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_oauth_state,
    verify_password,
)


@pytest.fixture
def settings() -> Settings:
    return Settings(jwt_secret="x" * 48, access_token_ttl_minutes=5)  # type: ignore[arg-type]


def test_password_hashing() -> None:
    h = hash_password("correct horse battery")
    assert h != "correct horse battery"
    assert verify_password("correct horse battery", h)
    assert not verify_password("wrong", h)
    assert not verify_password("anything", None)


def test_access_token_roundtrip_carries_session(settings: Settings) -> None:
    uid, sid = uuid.uuid4(), uuid.uuid4()
    token = create_access_token(settings, uid, sid)
    assert decode_access_token(settings, token) == AccessClaims(uid, sid)


def test_access_token_rejects_tampering_and_other_secrets(settings: Settings) -> None:
    token = create_access_token(settings, uuid.uuid4(), uuid.uuid4())
    with pytest.raises(InvalidTokenError):
        decode_access_token(settings, token[:-2] + "aa")
    other = Settings(jwt_secret="y" * 48)  # type: ignore[arg-type]
    with pytest.raises(InvalidTokenError):
        decode_access_token(other, token)


def test_expired_token_is_rejected(settings: Settings) -> None:
    expired = settings.model_copy(update={"access_token_ttl_minutes": -1})
    with pytest.raises(InvalidTokenError):
        decode_access_token(settings, create_access_token(expired, uuid.uuid4(), uuid.uuid4()))


def test_unsigned_token_is_rejected(settings: Settings) -> None:
    """alg=none must never be accepted."""
    import jwt

    forged = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "sid": str(uuid.uuid4()),
            "typ": "access",
            "iss": settings.jwt_issuer,
            "iat": 0,
            "exp": 9_999_999_999,
        },
        key=None,
        algorithm="none",
    )
    with pytest.raises(InvalidTokenError):
        decode_access_token(settings, forged)


def test_refresh_tokens_are_random_and_only_hashes_are_stored() -> None:
    a, b = new_refresh_token(), new_refresh_token()
    assert a != b
    assert len(a) >= 43  # 32 random bytes, base64url
    assert hash_refresh_token(a) == hash_refresh_token(a)
    assert a not in hash_refresh_token(a)
    assert len(hash_refresh_token(a)) == 64


def test_oauth_state_is_not_an_access_token(settings: Settings) -> None:
    uid = uuid.uuid4()
    state = create_oauth_state(settings, uid, "strava")
    assert verify_oauth_state(settings, state, "strava") == uid
    with pytest.raises(InvalidTokenError):
        decode_access_token(settings, state)
    with pytest.raises(InvalidTokenError):
        verify_oauth_state(settings, state, "garmin")


def test_token_cipher() -> None:
    cipher = TokenCipher(Fernet.generate_key().decode())
    enc = cipher.encrypt("secret-token")
    assert "secret-token" not in enc
    assert cipher.decrypt(enc) == "secret-token"
    with pytest.raises(RuntimeError, match="TOKEN_ENCRYPTION_KEY"):
        TokenCipher("")


def test_cursor_roundtrip() -> None:
    ts, rid = datetime(2026, 6, 1, 7, 30, tzinfo=UTC), uuid.uuid4()
    assert decode_cursor(encode_cursor(ts, rid)) == (ts, rid)
    with pytest.raises(ValueError, match="invalid cursor"):
        decode_cursor("not-a-cursor")
