import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from rapidq.core.errors import AuthenticationError, ConflictError, NotFoundError
from rapidq.core.security import generate_api_key, hash_api_key
from rapidq.models import ApiKey

# Coarse last-used tracking avoids a DB write on every authenticated request
LAST_USED_RESOLUTION = timedelta(minutes=1)


def _new_api_key(project_id: uuid.UUID, name: str) -> tuple[ApiKey, str]:
    generated = generate_api_key()
    api_key = ApiKey(
        project_id=project_id,
        name=name,
        prefix=generated.display_prefix,
        key_hash=generated.key_hash,
    )
    return api_key, generated.plaintext


def create_api_key(db: Session, project_id: uuid.UUID, name: str) -> tuple[ApiKey, str]:
    api_key, plaintext = _new_api_key(project_id, name)
    db.add(api_key)
    db.commit()
    return api_key, plaintext


def list_api_keys(db: Session, project_id: uuid.UUID) -> Sequence[ApiKey]:
    query = (
        select(ApiKey)
        .where(ApiKey.project_id == project_id)
        .order_by(ApiKey.created_at)
    )
    return db.scalars(query).all()


def revoke_api_key(db: Session, project_id: uuid.UUID, key_id: uuid.UUID) -> ApiKey:
    api_key = db.get(ApiKey, key_id)
    if api_key is None or api_key.project_id != project_id:
        raise NotFoundError("API key not found")
    if api_key.revoked_at is None:
        api_key.revoked_at = datetime.now(UTC)
        db.commit()
    return api_key


def rotate_api_key(
    db: Session, project_id: uuid.UUID, key_id: uuid.UUID
) -> tuple[ApiKey, str]:
    query = select(ApiKey).where(ApiKey.id == key_id, ApiKey.project_id == project_id)
    # Row lock so a double-submitted rotate can't mint two replacement keys
    old_key = db.scalar(query.with_for_update())
    if old_key is None:
        raise NotFoundError("API key not found")
    if old_key.revoked_at is not None:
        raise ConflictError("API key is already revoked")
    old_key.revoked_at = datetime.now(UTC)
    new_key, plaintext = _new_api_key(project_id, old_key.name)
    db.add(new_key)
    db.commit()
    return new_key, plaintext


def authenticate_api_key(db: Session, plaintext: str) -> ApiKey:
    query = select(ApiKey).where(
        ApiKey.key_hash == hash_api_key(plaintext), ApiKey.revoked_at.is_(None)
    )
    api_key = db.scalar(query)
    if api_key is None:
        raise AuthenticationError("Invalid API key")
    now = datetime.now(UTC)
    if (
        api_key.last_used_at is None
        or now - api_key.last_used_at > LAST_USED_RESOLUTION
    ):
        api_key.last_used_at = now
        db.commit()
    return api_key
