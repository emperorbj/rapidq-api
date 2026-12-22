import contextlib
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rapidq.entrypoints import worker
from rapidq.models import Job, JobStatus, WorkerInvocation
from rapidq.workers.runner import Outcome, process_job
from tests.conftest import MakeJob


def refreshed(db: Session, job: Job) -> Job:
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    return stored


def test_successful_job_completes_with_result(db: Session, make_job: MakeJob) -> None:
    job = make_job()
    assert process_job(db, job.id, worker_id="req-1") == Outcome.COMPLETED
    stored = refreshed(db, job)
    assert stored.status == JobStatus.COMPLETED
    assert stored.result == {"message": "hi", "steps": 1, "slept_seconds": 0}
    assert stored.attempts == 1 and stored.completed_at is not None
    (attempt,) = stored.attempt_history
    assert (attempt.attempt_no, attempt.worker_id, attempt.error) == (1, "req-1", None)
    assert attempt.finished_at is not None


def test_unknown_job_type_fails_instead_of_crashing(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(type="retired_type")
    assert process_job(db, job.id, worker_id="req-1") == Outcome.FAILED
    (attempt,) = refreshed(db, job).attempt_history
    assert attempt.error and "No handler registered" in attempt.error


@pytest.mark.parametrize(
    "status", [JobStatus.CANCELLED, JobStatus.ACTIVE, JobStatus.COMPLETED]
)
def test_unclaimable_jobs_are_skipped(
    db: Session, make_job: MakeJob, status: JobStatus
) -> None:
    job = make_job(status=status)
    assert process_job(db, job.id, worker_id="req-1") == Outcome.SKIPPED
    stored = refreshed(db, job)
    assert stored.status == status and stored.attempts == 0


def test_duplicate_delivery_runs_job_once(db: Session, make_job: MakeJob) -> None:
    job = make_job()
    assert process_job(db, job.id, worker_id="req-1") == Outcome.COMPLETED
    assert process_job(db, job.id, worker_id="req-2") == Outcome.SKIPPED
    assert len(refreshed(db, job).attempt_history) == 1


def sqs_event(*bodies: str) -> dict[str, Any]:
    return {
        "Records": [
            {"messageId": f"m{i}", "body": body} for i, body in enumerate(bodies)
        ]
    }


def test_lambda_handler_reports_only_bad_messages(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "SessionLocal", lambda: contextlib.nullcontext(db))
    good = make_job()
    event = sqs_event(
        json.dumps({"job_id": str(good.id)}),
        "not json",
        json.dumps({"no_job_id": True}),
    )
    response = worker.handler(event, SimpleNamespace(aws_request_id="req-9"))
    assert response == {
        "batchItemFailures": [{"itemIdentifier": "m1"}, {"itemIdentifier": "m2"}]
    }
    assert refreshed(db, good).status == JobStatus.COMPLETED


def test_lambda_handler_returns_message_on_infrastructure_error(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_process(*_: Any, **__: Any) -> Outcome:
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(worker, "SessionLocal", lambda: contextlib.nullcontext(db))
    monkeypatch.setattr(worker, "process_job", broken_process)
    job = make_job()
    response = worker.handler(
        sqs_event(json.dumps({"job_id": str(job.id)})),
        SimpleNamespace(aws_request_id="r"),
    )
    assert response == {"batchItemFailures": [{"itemIdentifier": "m0"}]}
    invocation = db.scalars(select(WorkerInvocation)).one()
    assert invocation.outcome == "error" and invocation.finished_at is not None


def test_lambda_handler_records_each_invocation(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "SessionLocal", lambda: contextlib.nullcontext(db))
    job = make_job()
    context = SimpleNamespace(
        aws_request_id="req-1",
        function_name="rapidq-data-worker",
        function_version="$LATEST",
    )
    worker.handler(sqs_event(json.dumps({"job_id": str(job.id)})), context)

    invocation = db.scalars(select(WorkerInvocation)).one()
    assert (invocation.worker_type, invocation.request_id) == ("data", "req-1")
    assert invocation.function_name == "rapidq-data-worker"
    assert invocation.function_version == "$LATEST"
    assert invocation.job_id == job.id and invocation.outcome == "completed"
    assert invocation.finished_at is not None
    assert invocation.finished_at >= invocation.started_at
