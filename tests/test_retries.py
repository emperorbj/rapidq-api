import contextlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from rapidq.entrypoints import maintenance as maintenance_entrypoint
from rapidq.handlers import registry
from rapidq.handlers.catalog import JobContext, PermanentJobError
from rapidq.models import Job, JobStatus
from rapidq.services.jobs import enqueue_job, seconds_until
from rapidq.workers import runner
from rapidq.workers.maintenance import (
    STALLED_ERROR,
    recover_stalled_jobs,
    resend_unenqueued_jobs,
)
from rapidq.workers.policies import (
    JobTimeoutError,
    alarm_deferred,
    retry_delay_seconds,
    time_limit,
)
from rapidq.workers.runner import Outcome, process_job
from tests.conftest import MakeJob, SentJobMessage

FAILING = {"message": "boom", "sleep_seconds": 0, "fail": True}


def refreshed(db: Session, job: Job) -> Job:
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    return stored


@pytest.fixture(autouse=True)
def fixed_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "retry_delay_seconds", lambda attempt: 42)


# --- backoff and time limits -------------------------------------------------


@pytest.mark.parametrize(
    ("attempt", "ceiling"), [(1, 10), (2, 20), (3, 40), (7, 640), (8, 900), (20, 900)]
)
def test_backoff_ceiling_doubles_then_caps_at_sqs_limit(
    attempt: int, ceiling: int
) -> None:
    assert retry_delay_seconds(attempt, rng=lambda: 0.0) == 0
    assert retry_delay_seconds(attempt, rng=lambda: 0.9999) == ceiling - 1


def test_backoff_is_jittered() -> None:
    delays = {retry_delay_seconds(5) for _ in range(50)}
    assert len(delays) > 5 and all(0 <= d < 160 for d in delays)


def test_time_limit_interrupts_slow_code() -> None:
    started = time.monotonic()
    with (
        pytest.raises(JobTimeoutError, match="exceeded its 0.2s time limit"),
        time_limit(0.2),
    ):
        time.sleep(2)
    assert time.monotonic() - started < 1


def test_deferred_alarm_fires_only_after_the_block() -> None:
    finished_block = False
    with pytest.raises(JobTimeoutError), time_limit(0.1):
        with alarm_deferred():
            time.sleep(0.3)
            finished_block = True
        time.sleep(1)
    assert finished_block


def test_time_limit_is_cleared_after_fast_code() -> None:
    with time_limit(0.2):
        pass
    time.sleep(0.3)


# --- worker retry decisions --------------------------------------------------


def test_failure_with_attempts_left_schedules_a_delayed_retry(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job(payload=FAILING)
    assert process_job(db, job.id, worker_id="w1") == Outcome.RETRYING
    stored = refreshed(db, job)
    assert stored.status == JobStatus.RETRYING
    assert stored.run_at is not None and stored.enqueued_at is not None
    assert stored.locked_by is None and stored.completed_at is None
    (message,) = sqs_messages
    assert (message.job_id, message.delay_seconds) == (job.id, 42)
    (attempt,) = stored.attempt_history
    assert attempt.error and "EchoFailure" in attempt.error


def test_job_goes_dead_after_max_attempts(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job(payload=FAILING, max_attempts=3)
    outcomes = [process_job(db, job.id, worker_id=f"w{i}") for i in range(3)]
    assert outcomes == [Outcome.RETRYING, Outcome.RETRYING, Outcome.DEAD]
    stored = refreshed(db, job)
    assert stored.status == JobStatus.DEAD and stored.completed_at is not None
    assert [a.attempt_no for a in stored.attempt_history] == [1, 2, 3]
    assert len(sqs_messages) == 2


def test_timeout_counts_as_a_retryable_failure(db: Session, make_job: MakeJob) -> None:
    job = make_job(
        payload={"message": "slow", "sleep_seconds": 3, "fail": False},
        timeout_seconds=1,
    )
    assert process_job(db, job.id, worker_id="w1") == Outcome.RETRYING
    (attempt,) = refreshed(db, job).attempt_history
    assert attempt.error and "exceeded its 1s time limit" in attempt.error


def test_lambda_remaining_time_shortens_the_budget(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(
        payload={"message": "slow", "sleep_seconds": 3, "fail": False},
        timeout_seconds=30,
    )
    # 11.5s left minus the 10s safety margin leaves a 1.5s budget
    assert (
        process_job(db, job.id, worker_id="w1", remaining_seconds=11.5)
        == Outcome.RETRYING
    )
    (attempt,) = refreshed(db, job).attempt_history
    assert attempt.error and "1.5s time limit" in attempt.error


def test_invalid_stored_payload_fails_without_retry(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job(payload={"unexpected": True})
    assert process_job(db, job.id, worker_id="w1") == Outcome.FAILED
    assert refreshed(db, job).status == JobStatus.FAILED
    assert sqs_messages == []


def test_permanent_error_fails_without_retry(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def corrupt_input(_: Any, __: Any) -> dict[str, Any]:
        raise PermanentJobError("input file is corrupt")

    monkeypatch.setitem(registry.HANDLERS, "echo", corrupt_input)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.FAILED


def test_ordinary_bugs_are_still_retried(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def buggy(_: Any, __: Any) -> dict[str, Any]:
        empty: dict[str, int] = {}
        return {"value": empty["missing"]}

    monkeypatch.setitem(registry.HANDLERS, "echo", buggy)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.RETRYING


def test_claim_sets_and_completion_clears_the_lock(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def inspect_lock(_: Any, __: Any) -> dict[str, Any]:
        stored = refreshed(db, job)
        seen.update(locked_by=stored.locked_by, locked_until=stored.locked_until)
        return {}

    monkeypatch.setitem(registry.HANDLERS, "echo", inspect_lock)
    job = make_job(timeout_seconds=30)
    assert process_job(db, job.id, worker_id="w1") == Outcome.COMPLETED
    assert seen["locked_by"] == "w1"
    assert seen["locked_until"] > datetime.now(UTC) + timedelta(seconds=80)
    stored = refreshed(db, job)
    assert stored.locked_by is None and stored.locked_until is None


def test_late_worker_cannot_overwrite_a_recovered_job(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def sweep_steals_job(_: Any, __: Any) -> dict[str, Any]:
        db.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(status=JobStatus.RETRYING, locked_by=None)
        )
        db.commit()
        return {"late": True}

    monkeypatch.setitem(registry.HANDLERS, "echo", sweep_steals_job)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.LOST_LOCK
    stored = refreshed(db, job)
    assert stored.status == JobStatus.RETRYING and stored.result is None


# --- maintenance sweep -------------------------------------------------------


def active_job(make_job: MakeJob, *, lock_expired: bool, attempts: int = 1) -> Job:
    now = datetime.now(UTC)
    offset = timedelta(minutes=-1) if lock_expired else timedelta(minutes=5)
    return make_job(
        status=JobStatus.ACTIVE,
        attempts=attempts,
        locked_by="crashed-worker",
        locked_until=now + offset,
        started_at=now - timedelta(minutes=3),
    )


def test_stalled_job_is_recovered_and_retried(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    stalled = active_job(make_job, lock_expired=True)
    healthy = active_job(make_job, lock_expired=False)
    db.add(
        runner.JobAttempt(job_id=stalled.id, attempt_no=1, started_at=datetime.now(UTC))
    )
    db.commit()

    assert recover_stalled_jobs(db) == 1
    recovered = refreshed(db, stalled)
    assert recovered.status == JobStatus.RETRYING and recovered.locked_by is None
    (attempt,) = recovered.attempt_history
    assert attempt.error == STALLED_ERROR and attempt.finished_at is not None
    assert [m.job_id for m in sqs_messages] == [stalled.id]
    assert refreshed(db, healthy).status == JobStatus.ACTIVE


def test_stalled_job_on_last_attempt_goes_dead(db: Session, make_job: MakeJob) -> None:
    job = active_job(make_job, lock_expired=True, attempts=3)
    assert recover_stalled_jobs(db) == 1
    assert refreshed(db, job).status == JobStatus.DEAD


def test_outbox_resends_only_stale_unenqueued_jobs(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    old = datetime.now(UTC) - timedelta(minutes=5)
    lost = make_job(created_at=old)
    retry_due = make_job(status=JobStatus.RETRYING, created_at=old, run_at=old)
    make_job()  # just created: the API is still publishing it
    make_job(created_at=old, enqueued_at=old)  # already on the queue
    make_job(status=JobStatus.CANCELLED, created_at=old)

    assert resend_unenqueued_jobs(db) == 2
    assert {m.job_id for m in sqs_messages} == {lost.id, retry_due.id}
    assert refreshed(db, lost).enqueued_at is not None


def test_maintenance_handler_reports_counts(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        maintenance_entrypoint, "SessionLocal", lambda: contextlib.nullcontext(db)
    )
    active_job(make_job, lock_expired=True)
    make_job(created_at=datetime.now(UTC) - timedelta(minutes=5))
    result = maintenance_entrypoint.handler({}, None)
    # The recovered job is re-enqueued directly, so only the lost job counts as re-sent
    assert result == {
        "recovered_stalled": 1,
        "resent_unenqueued": 1,
        "pruned_invocations": 0,
        "pruned_rate_limit_windows": 0,
    }


# --- manual retry endpoint ---------------------------------------------------


def project_key(
    client: TestClient, auth_headers: dict[str, str]
) -> tuple[str, dict[str, str]]:
    project = client.post("/v1/projects", json={"name": "Retry"}, headers=auth_headers)
    project_id = project.json()["data"]["id"]
    key = client.post(
        f"/v1/projects/{project_id}/api-keys", json={"name": "ci"}, headers=auth_headers
    )
    return project_id, {"X-API-Key": key.json()["data"]["key"]}


def test_dead_job_can_be_retried_with_a_fresh_round(
    client: TestClient,
    auth_headers: dict[str, str],
    db: Session,
    sqs_messages: list[SentJobMessage],
) -> None:
    _, key = project_key(client, auth_headers)
    submitted = client.post(
        "/v1/jobs",
        json={"type": "echo", "payload": FAILING, "max_attempts": 1},
        headers=key,
    ).json()["data"]
    job_id = uuid.UUID(submitted["id"])
    assert process_job(db, job_id, worker_id="w1") == Outcome.DEAD

    response = client.post(f"/v1/jobs/{job_id}/retry", headers=key)
    assert response.status_code == 200
    assert "re-queued" in response.json()["message"]
    data = response.json()["data"]
    assert (data["status"], data["attempts"], data["completed_at"]) == (
        "queued",
        0,
        None,
    )
    assert data["enqueued_at"] is not None
    assert len(data["attempt_history"]) == 1
    assert sqs_messages[-1].job_id == job_id

    assert process_job(db, job_id, worker_id="w2") == Outcome.DEAD
    history = client.get(f"/v1/jobs/{job_id}", headers=key).json()["attempt_history"]
    assert [a["attempt_no"] for a in history] == [1, 2]


def test_only_dead_or_failed_jobs_can_be_retried(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    _, key = project_key(client, auth_headers)
    job = client.post(
        "/v1/jobs", json={"type": "echo", "payload": {"message": "hi"}}, headers=key
    ).json()["data"]
    response = client.post(f"/v1/jobs/{job['id']}/retry", headers=key)
    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "Only dead or failed jobs can be retried; this job is queued"
    )
    assert client.post(f"/v1/jobs/{uuid.uuid4()}/retry", headers=key).status_code == 404


# --- delayed jobs ------------------------------------------------------------


def test_seconds_until_rounds_up_and_never_goes_negative() -> None:
    now = datetime.now(UTC)
    assert seconds_until(None, now) == 0
    assert seconds_until(now + timedelta(seconds=41.2), now) == 42
    assert seconds_until(now - timedelta(minutes=5), now) == 0


def test_enqueue_holds_back_jobs_beyond_the_sqs_delay_limit(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job(run_at=datetime.now(UTC) + timedelta(minutes=20))
    assert enqueue_job(db, job) is False
    assert sqs_messages == [] and refreshed(db, job).enqueued_at is None


def test_sweep_hands_over_delayed_jobs_as_they_come_due(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(hours=1)
    due_soon = make_job(created_at=old, run_at=now + timedelta(minutes=7))
    make_job(created_at=old, run_at=now + timedelta(minutes=30))

    assert resend_unenqueued_jobs(db) == 1
    (message,) = sqs_messages
    assert message.job_id == due_soon.id
    assert 418 <= message.delay_seconds <= 420


# --- cancelling running jobs -------------------------------------------------


def test_running_job_stops_when_cancel_is_requested(
    db: Session, make_job: MakeJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled_midway(_: Any, ctx: JobContext) -> dict[str, Any]:
        db.execute(
            update(Job)
            .where(Job.id == ctx.job_id)
            .values(cancel_requested_at=datetime.now(UTC))
        )
        db.commit()
        ctx.raise_if_cancelled()
        return {"finished": True}

    monkeypatch.setitem(registry.HANDLERS, "echo", cancelled_midway)
    job = make_job()
    assert process_job(db, job.id, worker_id="w1") == Outcome.CANCELLED
    stored = refreshed(db, job)
    assert stored.status == JobStatus.CANCELLED and stored.result is None
    assert stored.locked_by is None and stored.completed_at is not None
    (attempt,) = stored.attempt_history
    assert attempt.error == "Cancelled by request while running"


def test_echo_checks_for_cancellation_while_sleeping(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(
        payload={"message": "long", "sleep_seconds": 30, "fail": False},
        cancel_requested_at=datetime.now(UTC),
    )
    started = time.monotonic()
    assert process_job(db, job.id, worker_id="w1") == Outcome.CANCELLED
    assert time.monotonic() - started < 2


def test_job_that_finishes_before_checking_still_completes(
    db: Session, make_job: MakeJob
) -> None:
    job = make_job(cancel_requested_at=datetime.now(UTC))
    assert process_job(db, job.id, worker_id="w1") == Outcome.COMPLETED


def test_pending_cancel_stops_retries(
    db: Session, make_job: MakeJob, sqs_messages: list[SentJobMessage]
) -> None:
    job = make_job(payload=FAILING, cancel_requested_at=datetime.now(UTC))
    assert process_job(db, job.id, worker_id="w1") == Outcome.CANCELLED
    assert sqs_messages == []


def test_stalled_job_with_pending_cancel_is_cancelled(
    db: Session, make_job: MakeJob
) -> None:
    job = active_job(make_job, lock_expired=True)
    job.cancel_requested_at = datetime.now(UTC)
    db.commit()
    assert recover_stalled_jobs(db) == 1
    assert refreshed(db, job).status == JobStatus.CANCELLED
