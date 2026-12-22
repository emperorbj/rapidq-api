from pathlib import Path

from rapidq.aws import s3
from rapidq.handlers.catalog import JobContext, PermanentJobError


def download_input(ctx: JobContext, key: str, directory: Path) -> Path:
    # Same rule as the download endpoint: a job only reads its own project's files
    if not s3.belongs_to_project(ctx.project_id, key):
        raise PermanentJobError("Input file not found")
    size = s3.object_size(key)
    if size is None:
        raise PermanentJobError("Input file not found")
    if size > s3.MAX_UPLOAD_BYTES:
        raise PermanentJobError("Input file is larger than 25 MB")
    # A fixed local name keeps the user's filename out of filesystem paths
    path = directory / f"input{Path(key).suffix.lower()}"
    s3.download_file(key, path)
    return path


def upload_output(ctx: JobContext, path: Path, filename: str, content_type: str) -> str:
    key = s3.output_key(ctx.project_id, ctx.job_id, filename)
    s3.upload_file(path, key, content_type)
    return key
