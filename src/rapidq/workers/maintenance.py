import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rapidq.models import Job, JobStatus
from rapidq.services.jobs import enqueue_job
from rapidq.workers.runner import finish_failed_attempt, latest_attempt

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
# Leave the API's own immediate publish time to succeed before re-sending
OUTBOX_GRACE = timedelta(minutes=1)
# Must exceed the 5-minute sweep interval and stay under SQS's 15-minute delay limit
DELAYED_JOB_LOOKAHEAD = timedelta(minutes=10)
STALLED_ERROR = "Stalled: the worker stopped before finishing (crash or hard timeout)"


def recover_stalled_jobs(db: Session) -> int:
    now = datetime.now(UTC)
    stalled_ids = db.scalars(
        select(Job.id)
        .where(Job.status == JobStatus.ACTIVE, Job.locked_until < now)
        .limit(BATCH_SIZE)
    ).all()
    recovered = 0
    for job_id in stalled_ids:
        # Re-check under a row lock: the worker may have finished since we listed it
        job = db.scalar(
            select(Job)
            .where(
                Job.id == job_id, Job.status == JobStatus.ACTIVE, Job.locked_until < now
            )
            .with_for_update(skip_locked=True)
        )
        if job is None:
            db.rollback()
            continue
        finish_failed_attempt(
            db, job, latest_attempt(db, job.id), STALLED_ERROR, retryable=True
        )
        recovered += 1
    return recovered


def resend_unenqueued_jobs(db: Session) -> int:
    # Covers lost sends and delayed jobs coming due; enqueue_job applies the remaining delay
    now = datetime.now(UTC)
    jobs = db.scalars(
        select(Job)
        .where(
            Job.status.in_((JobStatus.QUEUED, JobStatus.RETRYING)),
            Job.enqueued_at.is_(None),
            Job.created_at < now - OUTBOX_GRACE,
            func.coalesce(Job.run_at, Job.created_at) < now + DELAYED_JOB_LOOKAHEAD,
        )
        .order_by(Job.created_at)
        .limit(BATCH_SIZE)
    ).all()
    return sum(enqueue_job(db, job) for job in jobs)
