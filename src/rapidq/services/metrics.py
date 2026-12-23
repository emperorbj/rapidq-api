import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import Float, and_, cast, extract, func, select
from sqlalchemy.orm import Session

from rapidq.models import Job, JobAttempt, JobStatus
from rapidq.schemas.metrics import (
    JobTypeMetrics,
    MetricsBucket,
    MetricsWindow,
    ProjectMetrics,
)

# Window length and timeline bucket size
WINDOWS: dict[MetricsWindow, tuple[timedelta, timedelta]] = {
    "1h": (timedelta(hours=1), timedelta(minutes=5)),
    "24h": (timedelta(hours=24), timedelta(hours=1)),
    "7d": (timedelta(days=7), timedelta(days=1)),
}
BUCKET_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)
FINAL_STATUSES = (
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.DEAD,
    JobStatus.CANCELLED,
)
FAILED_STATUSES = (JobStatus.FAILED, JobStatus.DEAD)
OPEN_STATUSES = (JobStatus.QUEUED, JobStatus.RETRYING, JobStatus.ACTIVE)


def _round(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


def project_metrics(
    db: Session,
    project_id: uuid.UUID,
    window: MetricsWindow,
    now: datetime | None = None,
) -> ProjectMetrics:
    span, step = WINDOWS[window]
    now = now or datetime.now(UTC)
    since = now - span
    in_project = Job.project_id == project_id
    finished_in_window = and_(
        in_project, Job.completed_at >= since, Job.status.in_(FINAL_STATUSES)
    )

    submitted = db.scalar(
        select(func.count()).where(in_project, Job.created_at >= since)
    )
    finished = {s.value: 0 for s in FINAL_STATUSES} | {
        status.value: count
        for status, count in db.execute(
            select(Job.status, func.count())
            .where(finished_in_window)
            .group_by(Job.status)
        ).all()
    }
    current = {s.value: 0 for s in OPEN_STATUSES} | {
        status.value: count
        for status, count in db.execute(
            select(Job.status, func.count())
            .where(in_project, Job.status.in_(OPEN_STATUSES))
            .group_by(Job.status)
        ).all()
    }

    run_seconds = (
        select(
            JobAttempt.job_id,
            func.sum(
                extract("epoch", JobAttempt.finished_at - JobAttempt.started_at)
            ).label("seconds"),
        )
        .where(JobAttempt.finished_at.is_not(None))
        .group_by(JobAttempt.job_id)
        .subquery()
    )
    seconds = cast(run_seconds.c.seconds, Float)
    is_completed = Job.status == JobStatus.COMPLETED
    avg_run, p95_run = db.execute(
        select(
            func.avg(seconds),
            func.percentile_cont(0.95).within_group(seconds),
        )
        .select_from(Job)
        .join(run_seconds, run_seconds.c.job_id == Job.id)
        .where(finished_in_window, is_completed)
    ).one()

    by_type = [
        JobTypeMetrics(
            type=job_type,
            completed=completed,
            failed=failed,
            avg_run_seconds=_round(avg),
        )
        for job_type, completed, failed, avg in db.execute(
            select(
                Job.type,
                func.count().filter(is_completed),
                func.count().filter(Job.status.in_(FAILED_STATUSES)),
                func.avg(seconds).filter(is_completed),
            )
            .select_from(Job)
            .outerjoin(run_seconds, run_seconds.c.job_id == Job.id)
            .where(finished_in_window)
            .group_by(Job.type)
            .order_by(Job.type)
        ).all()
    ]

    bucket = func.date_bin(step, Job.completed_at, BUCKET_ORIGIN)
    counts = {
        start: (completed, failed)
        for start, completed, failed in db.execute(
            select(
                bucket,
                func.count().filter(is_completed),
                func.count().filter(Job.status.in_(FAILED_STATUSES)),
            )
            .where(finished_in_window)
            .group_by(bucket)
        ).all()
    }
    # Every bucket appears, with zeros when nothing finished, so charts have no gaps
    start = BUCKET_ORIGIN + ((since - BUCKET_ORIGIN) // step) * step
    timeline = []
    while start <= now:
        completed, failed = counts.get(start, (0, 0))
        timeline.append(MetricsBucket(start=start, completed=completed, failed=failed))
        start += step

    done = finished["completed"]
    failed_total = finished["failed"] + finished["dead"]
    return ProjectMetrics(
        window=window,
        since=since,
        submitted=submitted or 0,
        finished=finished,
        failure_rate=_round(failed_total / (done + failed_total))
        if done + failed_total
        else None,
        completed_per_minute=_round(done / (span.total_seconds() / 60)) or 0.0,
        avg_run_seconds=_round(avg_run),
        p95_run_seconds=_round(p95_run),
        current=current,
        by_type=by_type,
        timeline=timeline,
    )
