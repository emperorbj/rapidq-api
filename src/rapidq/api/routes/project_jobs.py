import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from rapidq.api.deps import DbSession, VerifiedUser
from rapidq.api.routes.jobs import cancelled, retried
from rapidq.models import Job, JobStatus
from rapidq.schemas.common import ApiResponse
from rapidq.schemas.jobs import JobPage, JobResponse, JobSummaryResponse
from rapidq.schemas.metrics import MetricsWindow, ProjectMetrics
from rapidq.services import jobs as job_service
from rapidq.services import metrics as metrics_service
from rapidq.services import projects as project_service

# The dashboard's view of a project: signed in as its owner rather than with an API key
router = APIRouter(prefix="/v1/projects/{project_id}", tags=["dashboard"])


@router.get("/jobs")
def list_project_jobs(
    project_id: uuid.UUID,
    user: VerifiedUser,
    db: DbSession,
    status: JobStatus | None = None,
    type: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> JobPage:
    project = project_service.get_owned_project(db, user.id, project_id)
    jobs, next_cursor = job_service.list_jobs(
        db, project.id, status=status, job_type=type, limit=limit, cursor=cursor
    )
    return JobPage(
        items=[JobSummaryResponse.model_validate(job) for job in jobs],
        next_cursor=next_cursor,
    )


@router.get("/jobs/{job_id}", response_model=JobResponse)
def get_project_job(
    project_id: uuid.UUID, job_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> Job:
    project = project_service.get_owned_project(db, user.id, project_id)
    return job_service.get_job(db, project.id, job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_project_job(
    project_id: uuid.UUID, job_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> ApiResponse[JobResponse]:
    project = project_service.get_owned_project(db, user.id, project_id)
    return cancelled(job_service.cancel_job(db, project.id, job_id))


@router.post("/jobs/{job_id}/retry")
def retry_project_job(
    project_id: uuid.UUID, job_id: uuid.UUID, user: VerifiedUser, db: DbSession
) -> ApiResponse[JobResponse]:
    project = project_service.get_owned_project(db, user.id, project_id)
    return retried(job_service.retry_job(db, project.id, job_id))


@router.get("/metrics")
def get_project_metrics(
    project_id: uuid.UUID,
    user: VerifiedUser,
    db: DbSession,
    window: MetricsWindow = "24h",
) -> ProjectMetrics:
    project = project_service.get_owned_project(db, user.id, project_id)
    return metrics_service.project_metrics(db, project.id, window)
