import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from rapidq.api.deps import CurrentApiKey, DbSession
from rapidq.models import Job, JobStatus
from rapidq.schemas.common import ApiResponse
from rapidq.schemas.jobs import JobCreate, JobPage, JobResponse, JobSummaryResponse
from rapidq.services import jobs as job_service

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def submit_job(
    body: JobCreate, api_key: CurrentApiKey, db: DbSession
) -> ApiResponse[JobResponse]:
    job = job_service.submit_job(db, api_key.project_id, api_key.id, body)
    when = "queued"
    if body.run_at and job_service.seconds_until(body.run_at) > 0:
        when = f"scheduled for {body.run_at.isoformat()}"
    return ApiResponse(
        message=f"Job accepted and {when}. Poll GET /v1/jobs/{{id}} for its status.",
        data=JobResponse.model_validate(job),
    )


@router.get("")
def list_jobs(
    api_key: CurrentApiKey,
    db: DbSession,
    status: JobStatus | None = None,
    type: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> JobPage:
    jobs, next_cursor = job_service.list_jobs(
        db, api_key.project_id, status=status, job_type=type, limit=limit, cursor=cursor
    )
    return JobPage(
        items=[JobSummaryResponse.model_validate(job) for job in jobs],
        next_cursor=next_cursor,
    )


@router.get("/{job_id}", response_model=JobResponse)
def get_job(job_id: uuid.UUID, api_key: CurrentApiKey, db: DbSession) -> Job:
    return job_service.get_job(db, api_key.project_id, job_id)


@router.post("/{job_id}/cancel")
def cancel_job(
    job_id: uuid.UUID, api_key: CurrentApiKey, db: DbSession
) -> ApiResponse[JobResponse]:
    return cancelled(job_service.cancel_job(db, api_key.project_id, job_id))


@router.post("/{job_id}/retry")
def retry_job(
    job_id: uuid.UUID, api_key: CurrentApiKey, db: DbSession
) -> ApiResponse[JobResponse]:
    return retried(job_service.retry_job(db, api_key.project_id, job_id))


def cancelled(job: Job) -> ApiResponse[JobResponse]:
    message = "Job cancelled. It will not be processed."
    if job.status == JobStatus.ACTIVE:
        message = "Cancellation requested. The running job will stop at its next check."
    return ApiResponse(message=message, data=JobResponse.model_validate(job))


def retried(job: Job) -> ApiResponse[JobResponse]:
    return ApiResponse(
        message="Job re-queued with a fresh set of attempts.",
        data=JobResponse.model_validate(job),
    )
