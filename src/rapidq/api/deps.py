from typing import Annotated

from fastapi import Depends
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from rapidq.core.errors import AuthenticationError, ForbiddenError
from rapidq.core.security import decode_access_token
from rapidq.db.session import get_db
from rapidq.models import ApiKey, User
from rapidq.services import api_keys as api_key_service

DbSession = Annotated[Session, Depends(get_db)]

_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    user_id = decode_access_token(credentials.credentials) if credentials else None
    user = db.get(User, user_id) if user_id else None
    if user is None:
        raise AuthenticationError("Not authenticated")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_verified_user(user: CurrentUser) -> User:
    if user.email_verified_at is None:
        raise ForbiddenError("Verify your email address first")
    return user


VerifiedUser = Annotated[User, Depends(get_verified_user)]


_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def get_api_key(
    db: DbSession, key: Annotated[str | None, Depends(_api_key_header)]
) -> ApiKey:
    if not key:
        raise AuthenticationError("Missing X-API-Key header")
    return api_key_service.authenticate_api_key(db, key)


CurrentApiKey = Annotated[ApiKey, Depends(get_api_key)]


def require_api_key_or_user(
    db: DbSession,
    key: Annotated[str | None, Depends(_api_key_header)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    # For platform-wide data that both API clients and the dashboard may read
    if key:
        api_key_service.authenticate_api_key(db, key)
        return
    get_verified_user(get_current_user(db, credentials))


ApiKeyOrUser = Annotated[None, Depends(require_api_key_or_user)]
