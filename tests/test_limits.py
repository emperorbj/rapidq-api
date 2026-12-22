import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from rapidq.models import ApiKey, Job, JobAttempt, JobStatus, Project, RateLimitWindow
from rapidq.services.rate_limits import delete_old_windows
from rapidq.workers.runner import Outcome, process_job
from tests.conftest import MakeJob, SentJobMessage, make_api_key

ECHO = {"type": "echo", "payload": {"message": "hi"}}


def project_of(db: Session, headers: dict[str, str]) -> uuid.UUID:
    prefix = headers["X-API-Key"][:11]
    key = db.scalars(select(ApiKey).where(ApiKey.prefix == prefix)).one()
    return key.project_id


def set_limits(db: Session, project_id: uuid.UUID, **limits: int) -> None:
    db.execute(update(Project).where(Project.id == project_id).values(**limits))
    db.commit()


# --- submission rate limit ---------------------------------------------------


def test_project_shows_its_limits(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    project = client.post("/v1/projects", json={"name": "Limits"}, headers=auth_headers)
    data = project.json()["data"]
    assert (data["submit_rate_per_minute"], data["max_concurrent_jobs"]) == (60, 5)


def test_submissions_over_the_limit_get_429(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    project_id = project_of(db, key_headers)
    set_limits(db, project_id, submit_rate_per_minute=2)
    for _ in range(2):
        assert (
            client.post("/v1/jobs", json=ECHO, headers=key_headers).status_code == 202
        )

    rejected = client.post("/v1/jobs", json=ECHO, headers=key_headers)
    assert rejected.status_code == 429
    assert (
        rejected.json()["detail"]
        == "Rate limit of 2 job submissions per minute exceeded"
    )
    assert 1 <= int(rejected.headers["Retry-After"]) <= 61

    jobs = db.scalar(
        select(func.count()).select_from(Job).where(Job.project_id == project_id)
    )
    window = db.scalars(select(RateLimitWindow)).one()
    # The rejected request created no job and was not counted
    assert (jobs, window.count) == (2, 2)


def test_each_project_has_its_own_counter(
    client: TestClient, auth_headers: dict[str, str], db: Session
) -> None:
    first = make_api_key(client, auth_headers, "First")
    second = make_api_key(client, auth_headers, "Second")
    set_limits(db, project_of(db, first), submit_rate_per_minute=1)
    assert client.post("/v1/jobs", json=ECHO, headers=first).status_code == 202
    assert client.post("/v1/jobs", json=ECHO, headers=first).status_code == 429
    assert client.post("/v1/jobs", json=ECHO, headers=second).status_code == 202


def test_counter_starts_again_each_minute(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    project_id = project_of(db, key_headers)
    set_limits(db, project_id, submit_rate_per_minute=1)
    last_minute = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(
        minutes=1
    )
    db.add(RateLimitWindow(project_id=project_id, window_start=last_minute, count=50))
    db.commit()
    assert client.post("/v1/jobs", json=ECHO, headers=key_headers).status_code == 202


def test_old_windows_are_pruned(
    client: TestClient, key_headers: dict[str, str], db: Session
) -> None:
    project_id = project_of(db, key_headers)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    for age in (timedelta(minutes=5), timedelta(hours=2)):
        db.add(RateLimitWindow(project_id=project_id, window_start=now - age, count=1))
    db.commit()
    assert delete_old_windows(db) == 1
    assert db.scalar(select(func.count()).select_from(RateLimitWindow)) == 1


# --- concurrent jobs per project ---------------------------------------------


@pytest.fixture
def one_slot(db: Session, make_job: MakeJob) -> Job:
    running = make_job(status=JobStatus.ACTIVE)
    set_limits(db, running.project_id, max_concurrent_jobs=1)
    return running


def test_job_waits_when_its_project_is_at_capacity(
    db: Session, make_job: MakeJob, one_slot: Job, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.THROTTLED
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    assert (stored.status, stored.attempts) == (JobStatus.QUEUED, 0)
    assert stored.run_at is not None and stored.enqueued_at is not None
    assert db.scalar(select(func.count()).select_from(JobAttempt)) == 0
    (message,) = sqs_messages
    assert message.job_id == job.id and 10 <= message.delay_seconds <= 31


def test_job_runs_once_a_slot_frees_up(
    db: Session, make_job: MakeJob, one_slot: Job
) -> None:
    job = make_job()
    one_slot.status = JobStatus.COMPLETED
    db.commit()
    assert process_job(db, job.id, worker_id="w1") == Outcome.COMPLETED


def test_duplicate_delivery_at_capacity_is_skipped_not_requeued(
    db: Session, one_slot: Job, sqs_messages: list[SentJobMessage]
) -> None:
    assert process_job(db, one_slot.id, worker_id="w2") == Outcome.SKIPPED
    assert sqs_messages == []
