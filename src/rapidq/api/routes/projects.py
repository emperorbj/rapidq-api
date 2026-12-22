import uuid
from collections.abc import Sequence

from fastapi import APIRouter, status

from rapidq.api.deps import DbSession, VerifiedUser
from rapidq.models import ApiKey, Project
from rapidq.schemas.common import ApiResponse
from rapidq.schemas.projects import (
    ApiKeyCreate,
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    ProjectCreate,
    ProjectResponse,
    ProjectWithKeysResponse,
)
from rapidq.services import api_keys as api_key_service
from rapidq.services import projects as project_service

router = APIRouter(prefix="/v1/projects", tags=["projects"])

SHOWN_ONCE = "Copy it now: it will not be shown again."


def _created_key(api_key: ApiKey, plaintext: str) -> ApiKeyCreatedResponse:
    response = ApiKeyResponse.model_validate(api_key)
    return ApiKeyCreatedResponse(
        **response.model_dump(exclude={"masked_key"}), key=plaintext
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_project(
    body: ProjectCreate, user: VerifiedUser, db: DbSession
) -> ApiResponse[ProjectResponse]:
    project = project_service.create_project(db, user.id, body.name)
    return ApiResponse(
        message=f"Project '{project.name}' created.",
        data=ProjectResponse.model_validate(project),
    )


@router.get("", response_model=list[ProjectWithKeysResponse])
def list_projects(user: VerifiedUser, db: DbSession) -> Sequence[Project]:
    return project_service.list_projects(db, user.id)


@router.post("/{project_id}/api-keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    project_id: uuid.UUID, body: ApiKeyCreate, user: VerifiedUser, db: DbSession
) -> ApiResponse[ApiKeyCreatedResponse]:
    project = project_service.get_owned_project(db, user.id, project_id)
    api_key, plaintext = api_key_service.create_api_key(db, project.id, body.name)
    return ApiResponse(
        message=f"API key created. {SHOWN_ONCE}",
        data=_created_key(api_key, plaintext),
    )


@router.get("/{project_id}/api-keys", response_model=list[ApiKeyResponse])
def list_api_keys(
    project_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> Sequence[ApiKey]:
    project = project_service.get_owned_project(db, user.id, project_id)
    return api_key_service.list_api_keys(db, project.id)


@router.delete("/{project_id}/api-keys/{key_id}")
def revoke_api_key(
    project_id: uuid.UUID, key_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> ApiResponse[ApiKeyResponse]:
    project = project_service.get_owned_project(db, user.id, project_id)
    api_key = api_key_service.revoke_api_key(db, project.id, key_id)
    return ApiResponse(
        message="API key revoked. Requests using it will now be rejected.",
        data=ApiKeyResponse.model_validate(api_key),
    )


@router.post(
    "/{project_id}/api-keys/{key_id}/rotate", status_code=status.HTTP_201_CREATED
)
def rotate_api_key(
    project_id: uuid.UUID, key_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> ApiResponse[ApiKeyCreatedResponse]:
    project = project_service.get_owned_project(db, user.id, project_id)
    api_key, plaintext = api_key_service.rotate_api_key(db, project.id, key_id)
    return ApiResponse(
        message=f"API key rotated; the old key no longer works. {SHOWN_ONCE}",
        data=_created_key(api_key, plaintext),
    )
