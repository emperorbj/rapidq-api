from typing import Annotated

from fastapi import APIRouter, Query, status

from rapidq.api.deps import CurrentApiKey
from rapidq.aws import s3
from rapidq.core.errors import NotFoundError
from rapidq.schemas.common import ApiResponse
from rapidq.schemas.files import (
    FileDownloadResponse,
    FileUploadCreate,
    FileUploadResponse,
)

router = APIRouter(prefix="/v1/files", tags=["files"])


@router.post("", status_code=status.HTTP_201_CREATED)
def create_upload(
    body: FileUploadCreate, api_key: CurrentApiKey
) -> ApiResponse[FileUploadResponse]:
    key = s3.upload_key(api_key.project_id, body.filename)
    upload = s3.presigned_upload(key, body.content_type)
    return ApiResponse(
        message=(
            "Upload URL created. POST the file to upload_url as multipart form data "
            "with upload_fields, then pass key in a job payload."
        ),
        data=FileUploadResponse(
            key=key,
            upload_url=upload["url"],
            upload_fields=upload["fields"],
            max_size_bytes=s3.MAX_UPLOAD_BYTES,
            expires_in_seconds=s3.URL_EXPIRES_SECONDS,
        ),
    )


@router.get("/download")
def create_download_url(
    api_key: CurrentApiKey, key: Annotated[str, Query(min_length=1, max_length=1024)]
) -> FileDownloadResponse:
    # 404 rather than 403 so other projects' keys aren't confirmed to exist
    if not s3.belongs_to_project(api_key.project_id, key):
        raise NotFoundError("File not found")
    return FileDownloadResponse(
        key=key,
        url=s3.presigned_download_url(key),
        expires_in_seconds=s3.URL_EXPIRES_SECONDS,
    )
