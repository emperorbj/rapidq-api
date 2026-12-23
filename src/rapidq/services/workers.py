import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast, get_args

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.orm import Session

from rapidq.aws import sqs
from rapidq.handlers.catalog import JOB_TYPES, WorkerType
from rapidq.models import Job, JobStatus, WorkerInvocation
from rapidq.schemas.workers import QueueDepths, WorkerTypeStatus

INVOCATION_RETENTION = timedelta(days=7)
RECENT_WINDOW = timedelta(hours=1)
LANES = ("high", "standard", "dlq")


def start_invocation(
    db: Session, worker_type: str, context: Any, job_id: uuid.UUID
) -> uuid.UUID:
    invocation = WorkerInvocation(
        worker_type=worker_type,
        function_name=getattr(context, "function_name", None),
        function_version=getattr(context, "function_version", None),
        request_id=context.aws_request_id,
        job_id=job_id,
        started_at=datetime.now(UTC),
    )
    db.add(invocation)
    db.commit()
    return invocation.id


def finish_invocation(db: Session, invocation_id: uuid.UUID, outcome: str) -> None:
    db.execute(
        update(WorkerInvocation)
        .where(WorkerInvocation.id == invocation_id)
        .values(finished_at=datetime.now(UTC), outcome=outcome)
    )
    db.commit()


def delete_old_invocations(db: Session) -> int:
    cutoff = datetime.now(UTC) - INVOCATION_RETENTION
    result = cast(
        CursorResult[Any],
        db.execute(
            delete(WorkerInvocation).where(WorkerInvocation.started_at < cutoff)
        ),
    )
    deleted = result.rowcount
    db.commit()
    return deleted


def worker_statuses(db: Session) -> list[WorkerTypeStatus]:
    since = datetime.now(UTC) - RECENT_WINDOW
    last_seen = dict(
        db.execute(
            select(
                WorkerInvocation.worker_type, func.max(WorkerInvocation.started_at)
            ).group_by(WorkerInvocation.worker_type)
        ).all()
    )
    outcomes: dict[str, dict[str, int]] = {}
    for worker_type, outcome, count in db.execute(
        select(
            WorkerInvocation.worker_type,
            func.coalesce(WorkerInvocation.outcome, "running"),
            func.count(),
        )
        .where(WorkerInvocation.started_at >= since)
        .group_by(WorkerInvocation.worker_type, WorkerInvocation.outcome)
    ).all():
        outcomes.setdefault(worker_type, {})[outcome] = count
    running: dict[str, int] = {}
    for job_type, count in db.execute(
        select(Job.type, func.count())
        .where(Job.status == JobStatus.ACTIVE)
        .group_by(Job.type)
    ).all():
        spec = JOB_TYPES.get(job_type)
        if spec:
            running[spec.worker_type] = running.get(spec.worker_type, 0) + count
    try:
        depths = sqs.queue_depths()
    except sqs.QueueNotConfiguredError:
        depths = None
    return [
        WorkerTypeStatus(
            worker_type=worker_type,
            last_seen_at=last_seen.get(worker_type),
            running_jobs=running.get(worker_type, 0),
            invocations_last_hour=sum(outcomes.get(worker_type, {}).values()),
            outcomes_last_hour=outcomes.get(worker_type, {}),
            queues=QueueDepths.model_validate(
                {lane: depths[f"{worker_type}-{lane}"] for lane in LANES}
            )
            if depths is not None
            else None,
        )
        for worker_type in get_args(WorkerType)
    ]
