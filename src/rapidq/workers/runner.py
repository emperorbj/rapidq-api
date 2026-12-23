import logging
import time
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from rapidq.handlers.catalog import (
    Continuation,
    JobCancelledError,
    JobContext,
    PermanentJobError,
    get_job_type,
)
from rapidq.handlers.registry import get_handler
from rapidq.models import Job, JobAttempt, JobStatus, Project
from rapidq.services.jobs import enqueue_job
from rapidq.workers.policies import (
    alarm_deferred,
    retry_delay_seconds,
    throttle_delay_seconds,
    time_limit,
)

logger = logging.getLogger(__name__)

CLAIMABLE_STATUSES = (JobStatus.QUEUED, JobStatus.RETRYING)
MAX_ERROR_LENGTH = 4000
CANCELLED_ERROR = "Cancelled by request while running"
# Extra time past the job timeout before the sweep may declare a job stalled
LOCK_GRACE = timedelta(seconds=60)
# Stop the job this long before Lambda's own hard timeout so we can still record the result
LAMBDA_SAFETY_MARGIN_SECONDS = 10
NON_RETRYABLE_ERRORS = (PermanentJobError, ValidationError)


class Outcome(StrEnum):
    COMPLETED = "completed"
    CONTINUED = "continued"
    RETRYING = "retrying"
    DEAD = "dead"
    FAILED = "failed"
    CANCELLED = "cancelled"
    THROTTLED = "throttled"
    SKIPPED = "skipped"
    LOST_LOCK = "lost_lock"


def _project_at_capacity(db: Session, job_id: uuid.UUID) -> bool:
    # Locking the project row serialises claims, so two workers can't both take the last slot
    project = db.execute(
        select(Project.id, Project.max_concurrent_jobs)
        .join(Job, Job.project_id == Project.id)
        .where(Job.id == job_id)
        .with_for_update(of=Project)
    ).first()
    if project is None:
        return False
    running = db.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.project_id == project.id, Job.status == JobStatus.ACTIVE)
    )
    return (running or 0) >= project.max_concurrent_jobs


def _throttle(db: Session, job_id: uuid.UUID) -> Outcome:
    # Put the job back for later without using an attempt
    delay = throttle_delay_seconds()
    job = db.scalar(
        update(Job)
        .where(Job.id == job_id, Job.status.in_(CLAIMABLE_STATUSES))
        .values(run_at=datetime.now(UTC) + timedelta(seconds=delay), enqueued_at=None)
        .returning(Job)
    )
    db.commit()
    if job is None:
        return Outcome.SKIPPED
    enqueue_job(db, job)
    logger.info("Job %s throttled: project at its concurrency limit", job_id)
    return Outcome.THROTTLED


def _claim(
    db: Session, job_id: uuid.UUID, worker_id: str
) -> tuple[Job, JobAttempt] | None:
    # Atomic claim: duplicate SQS deliveries and cancelled jobs match no row and are skipped
    now = datetime.now(UTC)
    claimed = db.execute(
        update(Job)
        .where(Job.id == job_id, Job.status.in_(CLAIMABLE_STATUSES))
        .values(
            status=JobStatus.ACTIVE,
            attempts=Job.attempts + 1,
            started_at=now,
            run_at=None,
        )
        .returning(Job.id)
    ).first()
    if claimed is None:
        db.rollback()
        return None
    job = db.scalars(select(Job).where(Job.id == job_id)).one()
    job.locked_by = worker_id
    job.locked_until = now + timedelta(seconds=job.timeout_seconds) + LOCK_GRACE
    # Numbered across all rounds, since a manual retry resets job.attempts
    previous = db.scalar(
        select(func.coalesce(func.max(JobAttempt.attempt_no), 0)).where(
            JobAttempt.job_id == job_id
        )
    )
    attempt = JobAttempt(
        job_id=job.id,
        attempt_no=(previous or 0) + 1,
        worker_id=worker_id,
        started_at=now,
    )
    db.add(attempt)
    db.commit()
    return job, attempt


def latest_attempt(db: Session, job_id: uuid.UUID) -> JobAttempt | None:
    return db.scalars(
        select(JobAttempt)
        .where(JobAttempt.job_id == job_id)
        .order_by(JobAttempt.attempt_no.desc())
        .limit(1)
    ).first()


def _still_owned(db: Session, job: Job, worker_id: str) -> bool:
    # Fencing: if the sweep already recovered this job, a late worker must not overwrite it
    db.refresh(job, with_for_update=True)
    return job.status == JobStatus.ACTIVE and job.locked_by == worker_id


def finish_failed_attempt(
    db: Session, job: Job, attempt: JobAttempt | None, error: str, *, retryable: bool
) -> Outcome:
    now = datetime.now(UTC)
    if attempt is not None:
        attempt.finished_at = now
        attempt.error = error[-MAX_ERROR_LENGTH:]
    job.locked_by = None
    job.locked_until = None

    delay = 0
    if job.cancel_requested_at is not None:
        # A pending cancel wins over retrying, whatever stopped this attempt
        outcome, job.status, job.completed_at = (
            Outcome.CANCELLED,
            JobStatus.CANCELLED,
            now,
        )
    elif not retryable:
        outcome, job.status, job.completed_at = Outcome.FAILED, JobStatus.FAILED, now
    elif job.attempts >= job.max_attempts:
        outcome, job.status, job.completed_at = Outcome.DEAD, JobStatus.DEAD, now
    else:
        delay = retry_delay_seconds(job.attempts)
        outcome, job.status = Outcome.RETRYING, JobStatus.RETRYING
        job.run_at = now + timedelta(seconds=delay)
        job.enqueued_at = None
    db.commit()

    if outcome == Outcome.RETRYING:
        enqueue_job(db, job)
    logger.info("Job %s attempt %s -> %s", job.id, job.attempts, outcome)
    return outcome


def _continue_later(
    db: Session, job: Job, attempt: JobAttempt, checkpoint: dict[str, Any]
) -> Outcome:
    now = datetime.now(UTC)
    attempt.finished_at = now
    job.checkpoint = checkpoint
    job.locked_by = None
    job.locked_until = None
    if job.cancel_requested_at is not None:
        attempt.error = CANCELLED_ERROR
        job.status, job.completed_at = JobStatus.CANCELLED, now
        db.commit()
        return Outcome.CANCELLED
    job.status = JobStatus.QUEUED
    # The chunk succeeded, so the next chunk gets a full set of retries
    job.attempts = 0
    job.enqueued_at = None
    db.commit()
    enqueue_job(db, job)
    logger.info("Job %s saved a checkpoint and will continue", job.id)
    return Outcome.CONTINUED


def _cancel_checker(db: Session, job_id: uuid.UUID) -> Callable[[], bool]:
    def is_cancel_requested() -> bool:
        with alarm_deferred():
            requested = db.scalar(
                select(Job.cancel_requested_at).where(Job.id == job_id)
            )
            # End the read transaction so no connection sits idle in a transaction
            db.commit()
        return requested is not None

    return is_cancel_requested


def process_job(
    db: Session,
    job_id: uuid.UUID,
    worker_id: str,
    remaining_seconds: float | None = None,
) -> Outcome:
    if _project_at_capacity(db, job_id):
        return _throttle(db, job_id)
    claimed = _claim(db, job_id, worker_id)
    if claimed is None:
        logger.info("Skipping job %s: not in a claimable state", job_id)
        return Outcome.SKIPPED
    job, attempt = claimed

    budget = float(job.timeout_seconds)
    if remaining_seconds is not None:
        budget = min(budget, remaining_seconds - LAMBDA_SAFETY_MARGIN_SECONDS)
    spec = get_job_type(job.type)
    handler = get_handler(job.type)
    try:
        if spec is None or handler is None:
            raise PermanentJobError(f"No handler registered for job type '{job.type}'")
        payload = spec.payload_model.model_validate(job.payload)
        ctx = JobContext(
            job_id=job.id,
            project_id=job.project_id,
            attempt=job.attempts,
            is_cancel_requested=_cancel_checker(db, job.id),
            checkpoint=job.checkpoint,
            deadline=time.monotonic() + budget,
            db=db,
        )
        with time_limit(max(budget, 1.0)):
            result = handler(payload, ctx)
    except Exception as exc:
        # Anything the job's own code raises fails the attempt; our DB writes stay outside this try
        logger.exception("Job %s attempt %s raised", job.id, job.attempts)
        # Drop anything the handler wrote but didn't commit
        db.rollback()
        if not _still_owned(db, job, worker_id):
            db.rollback()
            return Outcome.LOST_LOCK
        if isinstance(exc, JobCancelledError):
            error = CANCELLED_ERROR
        else:
            error = "".join(traceback.format_exception(exc))
        return finish_failed_attempt(
            db, job, attempt, error, retryable=not isinstance(exc, NON_RETRYABLE_ERRORS)
        )

    if not _still_owned(db, job, worker_id):
        logger.warning(
            "Job %s finished after losing its lock; result discarded", job.id
        )
        db.rollback()
        return Outcome.LOST_LOCK
    if isinstance(result, Continuation):
        return _continue_later(db, job, attempt, result.checkpoint)
    now = datetime.now(UTC)
    job.status = JobStatus.COMPLETED
    job.result = result
    job.checkpoint = None
    job.completed_at = now
    job.locked_by = None
    job.locked_until = None
    attempt.finished_at = now
    db.commit()
    logger.info("Job %s completed on attempt %s", job.id, job.attempts)
    return Outcome.COMPLETED
