import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, computed_field

Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class ProjectCreate(BaseModel):
    name: Name


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    submit_rate_per_minute: int
    max_concurrent_jobs: int
    created_at: datetime


class ApiKeyCreate(BaseModel):
    name: Name


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def masked_key(self) -> str:
        return f"{self.prefix}{'*' * 8}"


class ProjectWithKeysResponse(ProjectResponse):
    api_keys: list[ApiKeyResponse]


class ApiKeyCreatedResponse(ApiKeyResponse):
    # Returned only once, at creation; it cannot be retrieved again
    key: str
