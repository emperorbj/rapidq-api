import base64
import binascii
import logging
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.orm import Session, selectinload

from rapidq.aws import sqs
from rapidq.core.errors import ConflictError, InvalidRequestError, NotFoundError
from rapidq.handlers.catalog import get_job_type
from rapidq.models import Job, JobStatus
from rapidq.schemas.jobs import JobCreate
from rapidq.services.rate_limits import count_submission

logger = logging.getLogger(__name__)

CANCELLABLE_STATUSES = (JobStatus.QUEUED, JobStatus.RETRYING)
RETRYABLE_BY_USER_STATUSES = (JobStatus.DEAD, JobStatus.FAILED)


def submit_job(
    db: Session, project_id: uuid.UUID, api_key_id: uuid.UUID, request: JobCreate
) -> Job:
    spec = get_job_type(request.type)
    if spec is None:
        raise InvalidRequestError(f"Unknown job type '{request.type}'")
    count_submission(db, project_id)
    job = Job(
        project_id=project_id,
        api_key_id=api_key_id,
        type=spec.name,
        payload=request.payload,
        priority=request.priority,
        max_attempts=request.max_attempts or spec.default_max_attempts,
        timeout_seconds=request.timeout_seconds or spec.default_timeout_seconds,
        run_at=request.run_at,
    )
    db.add(job)
    db.commit()
    enqueue_job(db, job)
    return get_job(db, project_id, job.id)


def seconds_until(run_at: datetime | None, now: datetime | None = None) -> int:
    if run_at is None:
        return 0
    remaining = (run_at - (now or datetime.now(UTC))).total_seconds()
    return max(0, math.ceil(remaining))


def enqueue_job(db: Session, job: Job) -> bool:
    # Outbox: the job is already committed, so a failed send leaves it for the maintenance sweep
    spec = get_job_type(job.type)
    if spec is None:
        logger.error("Job %s has unknown type %r; not enqueued", job.id, job.type)
        return False
    delay_seconds = seconds_until(job.run_at)
    if delay_seconds > sqs.MAX_DELAY_SECONDS:
        # Too far ahead for SQS; the maintenance sweep sends it once it is close
        return False
    try:
        sqs.send_job_message(job.id, spec.worker_type, job.priority, delay_seconds)
    except Exception:
        logger.exception(
            "Could not enqueue job %s; it stays unenqueued for re-send", job.id
        )
        return False
    job.enqueued_at = datetime.now(UTC)
    db.commit()
    return True


def get_job(db: Session, project_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    query = (
        select(Job)
        .where(Job.id == job_id, Job.project_id == project_id)
        .options(selectinload(Job.attempt_history))
    )
    job = db.scalar(query)
    if job is None:
        raise NotFoundError("Job not found")
    return job


def _encode_cursor(job: Job) -> str:
    raw = f"{job.created_at.isoformat()}|{job.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created_at, job_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        return datetime.fromisoformat(created_at), uuid.UUID(job_id)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise InvalidRequestError("Invalid cursor") from exc


def list_jobs(
    db: Session,
    project_id: uuid.UUID,
    *,
    status: JobStatus | None,
    job_type: str | None,
    limit: int,
    cursor: str | None,
) -> tuple[Sequence[Job], str | None]:
    query = select(Job).where(Job.project_id == project_id)
    if status:
        query = query.where(Job.status == status)
    if job_type:
        query = query.where(Job.type == job_type)
    if cursor:
        # Keyset pagination: continue strictly after the last row of the previous page
        query = query.where(tuple_(Job.created_at, Job.id) < _decode_cursor(cursor))
    query = query.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit + 1)
    jobs = db.scalars(query).all()
    if len(jobs) > limit:
        return jobs[:limit], _encode_cursor(jobs[limit - 1])
    return jobs, None


def cancel_job(db: Session, project_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    # Single conditional UPDATEs so a worker can't change the job between our check and write
    now = datetime.now(UTC)
    owned = (Job.id == job_id, Job.project_id == project_id)
    changed = db.scalar(
        update(Job)
        .where(*owned, Job.status.in_(CANCELLABLE_STATUSES))
        .values(status=JobStatus.CANCELLED, completed_at=now)
        .returning(Job.id)
    )
    if changed is None:
        # A running job can only be asked to stop; its handler ends it at the next check
        changed = db.scalar(
            update(Job)
            .where(*owned, Job.status == JobStatus.ACTIVE)
            .values(cancel_requested_at=func.coalesce(Job.cancel_requested_at, now))
            .returning(Job.id)
        )
    db.commit()
    job = get_job(db, project_id, job_id)
    if changed is None:
        raise ConflictError(f"Job is {job.status.value} and can no longer be cancelled")
    return job


def retry_job(db: Session, project_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    # Starts a new round of attempts; earlier attempts stay in the history
    statement = (
        update(Job)
        .where(
            Job.id == job_id,
            Job.project_id == project_id,
            Job.status.in_(RETRYABLE_BY_USER_STATUSES),
        )
        .values(
            status=JobStatus.QUEUED,
            attempts=0,
            result=None,
            run_at=None,
            completed_at=None,
            enqueued_at=None,
            locked_by=None,
            locked_until=None,
        )
        .returning(Job.id)
    )
    retried_id = db.scalar(statement)
    db.commit()
    job = get_job(db, project_id, job_id)
    if retried_id is None:
        raise ConflictError(
            f"Only dead or failed jobs can be retried; this job is {job.status.value}"
        )
    enqueue_job(db, job)
    return get_job(db, project_id, job_id)
