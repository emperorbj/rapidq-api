import re
import uuid
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from rapidq.core.config import get_settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

# PRD FR-23d: input files are capped at 25 MB
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
URL_EXPIRES_SECONDS = 15 * 60
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


class StorageNotConfiguredError(RuntimeError):
    pass


@cache
def _s3_client() -> "S3Client":
    settings = get_settings()
    session = boto3.Session(
        profile_name=settings.aws_profile, region_name=settings.aws_region
    )
    # Regional endpoint + SigV4 so presigned URLs work for buckets outside us-east-1
    return session.client(
        "s3",
        endpoint_url=f"https://s3.{settings.aws_region}.amazonaws.com",
        config=Config(signature_version="s3v4"),
    )


def _bucket() -> str:
    bucket = get_settings().s3_bucket_name
    if not bucket:
        raise StorageNotConfiguredError("S3_BUCKET_NAME is not configured")
    return bucket


def belongs_to_project(project_id: uuid.UUID, key: str) -> bool:
    return key.startswith(f"{project_id}/") and ".." not in key.split("/")


def upload_key(project_id: uuid.UUID, filename: str) -> str:
    safe_name = _UNSAFE_FILENAME_CHARS.sub("_", filename).strip("._")[:100] or "file"
    return f"{project_id}/uploads/{uuid.uuid4()}/{safe_name}"


def presigned_upload(key: str, content_type: str) -> dict[str, Any]:
    # A presigned POST, unlike PUT, lets S3 itself reject files over the size limit
    return _s3_client().generate_presigned_post(
        Bucket=_bucket(),
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[
            {"Content-Type": content_type},
            ["content-length-range", 1, MAX_UPLOAD_BYTES],
        ],
        ExpiresIn=URL_EXPIRES_SECONDS,
    )


def presigned_download_url(key: str) -> str:
    return _s3_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": _bucket(), "Key": key},
        ExpiresIn=URL_EXPIRES_SECONDS,
    )


def output_key(project_id: uuid.UUID, job_id: uuid.UUID, filename: str) -> str:
    # Fixed per job, so a retry overwrites its output instead of duplicating it (PRD FR-23c)
    return f"{project_id}/{job_id}/{filename}"


def object_size(key: str) -> int | None:
    try:
        head = _s3_client().head_object(Bucket=_bucket(), Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in (
            "404",
            "NoSuchKey",
            "NotFound",
        ):
            return None
        raise
    return head["ContentLength"]


def download_file(key: str, destination: Path) -> None:
    _s3_client().download_file(_bucket(), key, str(destination))


def upload_file(source: Path, key: str, content_type: str) -> None:
    _s3_client().upload_file(
        str(source), _bucket(), key, ExtraArgs={"ContentType": content_type}
    )
