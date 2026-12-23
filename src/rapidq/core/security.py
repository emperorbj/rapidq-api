import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache

import jwt
from pwdlib import PasswordHash

from rapidq.core.config import get_settings, require_jwt_secret

JWT_ALGORITHM = "HS256"
API_KEY_PREFIX = "rq_"
API_KEY_DISPLAY_LENGTH = 11

_password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return _password_hash.verify(password, password_hash)


@cache
def _dummy_password_hash() -> str:
    return _password_hash.hash(secrets.token_urlsafe(16))


def burn_password_check(password: str) -> None:
    # Spend the same time as a real check so unknown emails can't be detected by timing
    _password_hash.verify(password, _dummy_password_hash())


def create_access_token(user_id: uuid.UUID) -> tuple[str, int]:
    settings = get_settings()
    expires_in = settings.access_token_expire_minutes * 60
    now = datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
    }
    token = jwt.encode(claims, require_jwt_secret(), JWT_ALGORITHM)
    return token, expires_in


@dataclass(frozen=True)
class AccessToken:
    user_id: uuid.UUID
    issued_at: datetime


def decode_access_token(token: str) -> AccessToken | None:
    try:
        claims = jwt.decode(
            token,
            require_jwt_secret(),
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "exp", "iat"]},
        )
        return AccessToken(
            user_id=uuid.UUID(claims["sub"]),
            issued_at=datetime.fromtimestamp(claims["iat"], UTC),
        )
    except (jwt.InvalidTokenError, ValueError):
        return None


@dataclass(frozen=True)
class GeneratedApiKey:
    plaintext: str
    display_prefix: str
    key_hash: str


def hash_api_key(api_key: str) -> str:
    # Keys are long and random, so a fast hash is safe here (unlike passwords)
    return hashlib.sha256(api_key.encode()).hexdigest()


def generate_api_key() -> GeneratedApiKey:
    plaintext = API_KEY_PREFIX + secrets.token_urlsafe(32)
    return GeneratedApiKey(
        plaintext=plaintext,
        display_prefix=plaintext[:API_KEY_DISPLAY_LENGTH],
        key_hash=hash_api_key(plaintext),
    )


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(user_id: uuid.UUID, code: str) -> str:
    # Keyed hash: a 6-digit code is trivially brute-forced from a plain hash if the DB leaks
    key = require_jwt_secret().encode()
    return hmac.new(
        key, f"email-otp:{user_id}:{code}".encode(), hashlib.sha256
    ).hexdigest()


def otp_matches(user_id: uuid.UUID, code: str, code_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(user_id, code), code_hash)


def generate_reset_token() -> str:
    # 128 random bits: unlike a 6-digit code, it can't be guessed however often someone tries
    return secrets.token_urlsafe(16)


def hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
